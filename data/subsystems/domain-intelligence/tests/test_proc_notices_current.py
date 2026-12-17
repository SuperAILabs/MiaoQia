"""Tests for dom_proc_notices_current structured projection, migration backfill, and queries."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from miaoqia import evidence
from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.domain_intelligence.application.current_notices import (
    list_current_notices,
    upsert_proc_notice_current,
    winner_award_summary,
)
from miaoqia.domain_intelligence.application.facts import Materializer
from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current
from miaoqia.evidence import MIGRATIONS as EVD_MIGRATIONS
from miaoqia.evidence.application.pipeline import Pipeline
from miaoqia.evidence.extensions import packs
from miaoqia.evidence.replay import replay
from miaoqia.kernel import db, ids, reqctx
from miaoqia.kernel.objectstore import FilesystemObjectStore

REPO = Path(__file__).resolve().parents[4]
CORPUS = REPO / "packs/information_domains/procurement/corpus"


def _prov() -> dict:
    return {"evidence_ref": ids.new("ev"), "method": "rule", "confidence": 0.99}


def _sample_award_fact(
    *,
    fact_id: str | None = None,
    version: int = 1,
    winner_name: str = "中建三局第一建设工程有限责任公司",
    winner_uscc: str | None = "91420100177685046C",
    buyer_name: str = "江山市水务有限公司",
    award_amount: dict | None = None,
    include_candidate_loser: bool = True,
) -> dict:
    bid_results: list[dict] = [
        {
            "id": ids.new("bdr"),
            "stage": "award",
            "is_winner": True,
            "bidder": {
                "name_raw": winner_name,
                **({"uscc": winner_uscc, "uscc_prov": _prov()} if winner_uscc else {}),
                "prov": _prov(),
            },
        }
    ]
    if include_candidate_loser:
        bid_results.append({
            "id": ids.new("bdr"),
            "stage": "candidate",
            "is_winner": False,
            "bidder": {"name_raw": "陪标候选公司", "prov": _prov()},
        })
    now_iso = "2026-11-22T08:00:00Z"
    return {
        "id": fact_id or ids.new("ntc"),
        "schema_version": "1.2.0",
        "version": version,
        "info_domain": "INF-PROC",
        "notice_type": "award",
        "trading_system": "government_procurement",
        "method": "open_tender",
        "procurement_category": "works",
        "title": {"value": "某给排水管网工程中标公告", "prov": _prov()},
        "project_code": {"value": "XCXCG-2026-001", "prov": _prov()},
        "buyer": {"name_raw": buyer_name, "prov": _prov()},
        "location": {"code": "330881", "prov": _prov()},
        "budget": {"value": "5000000", "currency": "USD", "prov": _prov()},
        **({"award_amount": award_amount} if award_amount is not None else {}),
        "lots": [
            {
                "lot_key": "1",
                "deadlines": [
                    {"id": ids.new("ddl"), "type": "publicity_end", "at": {"value": "2026-11-25T00:00:00Z", "precision": "day", "prov": _prov()}},
                    {"id": ids.new("ddl"), "type": "bid_submission", "at": {"value": "2026-11-10T01:30:00Z", "precision": "minute", "prov": _prov()}},
                ],
                "bid_results": bid_results,
            }
        ],
        "subject_categories": [
            {
                "category": {"scheme": "industry:building-materials", "scheme_version": "0.1.0", "code": "CAT-PIPE-PE"},
                "prov": _prov(),
                "scope": "notice_subject",
                "source_field": "/title/value",
            }
        ],
        "snapshot_ref": ids.new("snp"),
        "revision_ref": ids.new("exr"),
        "rights_tags": ["public:open"],
        "classification": "public",
        "observed_at": now_iso,
        "recorded_at": now_iso,
    }


def test_extract_notice_current_respects_currency_and_winner_semantics():
    fact = _sample_award_fact(award_amount={"value": "1234567.50", "currency": "CNY", "prov": _prov()})
    row = extract_notice_current(fact, source_id="src-zj")

    assert row["notice_type"] == "award"
    assert row["region_code"] == "330881"
    assert row["buyer_name"] == "江山市水务有限公司"
    assert row["winner_names"] == ["中建三局第一建设工程有限责任公司"]
    assert row["winner_usccs"] == ["91420100177685046C"]
    assert row["categories"] == ["CAT-PIPE-PE"]
    # USD budget must remain None rather than coerced into CNY.
    assert row["budget_cny"] is None
    assert row["award_amount_cny"] == Decimal("1234567.50")
    assert row["bid_submission_at"] == datetime(2026, 11, 10, 1, 30, tzinfo=timezone.utc)


def test_migration_0002_backfills_existing_facts_and_supports_queries(pg_factory):
    dom = pg_factory()
    # Run kernel + migration 0001 only.
    db.migrate(dom["owner"], None)
    cfg = Config()
    cfg.set_main_option("script_location", DOM_MIGRATIONS)
    cfg.set_main_option("sqlalchemy.url", db._url(dom["owner"]).replace("%", "%%"))
    command.upgrade(cfg, "0001")

    fact1 = _sample_award_fact(award_amount={"value": "8000000", "currency": "CNY", "prov": _prov()})
    fact2 = _sample_award_fact(buyer_name="合肥水务集团", award_amount=None)

    dom_app = db.Database(dom["app"], pool_size=2, max_overflow=1)
    try:
        with reqctx.use(reqctx.service("domain-intelligence")), dom_app.tx() as conn:
            for idx, fact in enumerate((fact1, fact2)):
                conn.execute(text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 'src-test', :sk, 0, 1)
                """), {"id": fact["id"], "sk": f"key-{idx}"})
                conn.execute(text("""
                    INSERT INTO dom_fact_versions (
                        fact_id, version, content, value_hash, schema_version, snapshot_ref,
                        revision_ref, changed_fields, rights_tags, observed_at, recorded_at
                    ) VALUES (
                        :id, 1, CAST(:c AS jsonb), :vh, '1.2.0', :snp, :exr, '["/title"]'::jsonb,
                        '["public:open"]'::jsonb, :obs, :rec
                    )
                """), {
                    "id": fact["id"],
                    "c": json.dumps(fact, ensure_ascii=False),
                    "vh": "sha256:" + ("0" * 64),
                    "snp": fact["snapshot_ref"],
                    "exr": fact["revision_ref"],
                    "obs": datetime(2026, 11, 22, 8, idx, tzinfo=timezone.utc),
                    "rec": datetime(2026, 11, 22, 8, idx, tzinfo=timezone.utc),
                })

        # Now run migration 0002; existing rows must be backfilled automatically.
        command.upgrade(cfg, "head")

        with reqctx.use(reqctx.service("domain-intelligence")), dom_app.tx() as conn:
            by_uscc = list_current_notices(conn, winner_uscc="91420100177685046C", category="CAT-PIPE-PE")
            assert len(by_uscc) == 2

            by_buyer = list_current_notices(conn, buyer_name="合肥水务集团")
            assert len(by_buyer) == 1
            assert by_buyer[0]["fact_id"] == fact2["id"]
            assert by_buyer[0]["award_amount_cny"] is None

            summary = winner_award_summary(conn, winner_uscc="91420100177685046C")
            assert summary["award_count"] == 2
            assert summary["distinct_buyer_count"] == 2
            assert summary["known_cny_amount_count"] == 1
            assert summary["unknown_amount_count"] == 1
            assert summary["known_cny_amount_sum"] == Decimal("8000000")
    finally:
        dom_app.close()


def test_materializer_populates_dom_proc_notices_current(pg_factory, tmp_path):
    evd, dom = pg_factory(), pg_factory()
    db.migrate(evd["owner"], EVD_MIGRATIONS)
    db.migrate(dom["owner"], DOM_MIGRATIONS)
    evd_db = db.Database(evd["app"], pool_size=2, max_overflow=1)
    dom_db = db.Database(dom["app"], pool_size=2, max_overflow=1)
    pipeline = Pipeline(FilesystemObjectStore(tmp_path / "objects"), packs.load(REPO / "packs"))
    reader = evidence.extractions(evd["app"])
    try:
        replay(evd_db, pipeline, [CORPUS / "official-building-award-20261026"])
        with reqctx.use(reqctx.service("test")), evd_db.tx() as conn:
            envs = [
                e for e in conn.execute(text("SELECT envelope FROM kernel_outbox ORDER BY seq")).scalars().all()
                if e["type"] == "evidence.extraction.revised.v1"
            ]
        mat = Materializer(reader)
        for env in envs:
            with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
                mat.on_extraction_revised(conn, env)

        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            rows = list_current_notices(conn, notice_type="award")
            assert len(rows) == 1
            assert rows[0]["current_version"] == 1
            assert rows[0]["buyer_name"] == "江山市水务有限公司"
            assert len(rows[0]["winner_names"]) >= 1
    finally:
        reader.close()
        evd_db.close()
        dom_db.close()


def test_award_amount_cny_derivation_semantics():
    # Single-lot CNY total winner derives award_amount_cny when top-level award_amount is absent.
    single = _sample_award_fact(award_amount=None)
    single["lots"][0]["bid_results"][0].update(
        price={"value": "4453348.33", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(single, source_id="src-ah")["award_amount_cny"] == Decimal("4453348.33")

    # Multi-lot CNY total winners sum cleanly.
    multi = _sample_award_fact(award_amount=None)
    multi["lots"][0]["bid_results"][0].update(
        price={"value": "100000.50", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    multi["lots"].append({
        "lot_key": "2",
        "bid_results": [{
            "id": ids.new("bdr"),
            "stage": "award",
            "result_kind": "contract_award",
            "is_winner": True,
            "bidder": {"name_raw": "第二标段中标公司", "prov": _prov()},
            "price": {"value": "250000.25", "currency": "CNY", "prov": _prov()},
            "price_kind": "total",
        }],
    })
    assert extract_notice_current(multi, source_id="src-ah")["award_amount_cny"] == Decimal("350000.75")

    # annual_unit_sum must stay None (never summed into total award amount).
    unit_sum = _sample_award_fact(award_amount=None)
    unit_sum["lots"][0]["bid_results"][0].update(
        price={"value": "88000", "currency": "CNY", "prov": _prov()},
        price_kind="annual_unit_sum",
    )
    assert extract_notice_current(unit_sum, source_id="src-ah")["award_amount_cny"] is None

    # framework_shortlist must stay None.
    shortlist = _sample_award_fact(award_amount=None)
    shortlist["lots"][0]["bid_results"][0].update(
        result_kind="framework_shortlist",
        is_winner=False,
        price={"value": "88000", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(shortlist, source_id="src-ah")["award_amount_cny"] is None

    # Non-CNY currency must stay None.
    usd = _sample_award_fact(award_amount=None)
    usd["lots"][0]["bid_results"][0].update(
        price={"value": "88000", "currency": "USD", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(usd, source_id="src-ah")["award_amount_cny"] is None

    # Candidate notice must stay None even if bid_results carry prices.
    cand = _sample_award_fact(award_amount=None, include_candidate_loser=False)
    cand["notice_type"] = "candidate"
    cand["lots"][0]["bid_results"][0].update(
        stage="candidate",
        price={"value": "88000", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(cand, source_id="src-ah")["award_amount_cny"] is None

    # Partial lot prices (one winner priced, one unpriced) must stay None.
    partial = _sample_award_fact(award_amount=None)
    partial["lots"][0]["bid_results"][0].update(
        price={"value": "100000", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    partial["lots"].append({
        "lot_key": "2",
        "bid_results": [{
            "id": ids.new("bdr"),
            "stage": "award",
            "is_winner": True,
            "bidder": {"name_raw": "无报价中标公司", "prov": _prov()},
        }],
    })
    assert extract_notice_current(partial, source_id="src-ah")["award_amount_cny"] is None

    # result_details_pending=True must stay None (never emit a partial sum when attachments are pending).
    pending = _sample_award_fact(award_amount=None)
    pending["result_details_pending"] = True
    pending["lots"][0]["bid_results"][0].update(
        price={"value": "100000", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(pending, source_id="src-ah")["award_amount_cny"] is None

    # Explicit non-CNY top-level award_amount must NOT fall through to bid_results.
    non_cny_top = _sample_award_fact(award_amount={"value": "50000", "currency": "USD", "prov": _prov()})
    non_cny_top["lots"][0]["bid_results"][0].update(
        price={"value": "350000", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )
    assert extract_notice_current(non_cny_top, source_id="src-ah")["award_amount_cny"] is None

    # Non-finite decimals ("NaN", "Infinity", "-Infinity") must be rejected as None.
    for bad_num in ("NaN", "Infinity", "-Infinity"):
        bad = _sample_award_fact(award_amount={"value": bad_num, "currency": "CNY", "prov": _prov()})
        bad["budget"] = {"value": bad_num, "currency": "CNY", "prov": _prov()}
        projected = extract_notice_current(bad, source_id="src-ah")
        assert projected["award_amount_cny"] is None
        assert projected["budget_cny"] is None

        bad_br = _sample_award_fact(award_amount=None)
        bad_br["lots"][0]["bid_results"][0].update(
            price={"value": bad_num, "currency": "CNY", "prov": _prov()},
            price_kind="total",
        )
        assert extract_notice_current(bad_br, source_id="src-ah")["award_amount_cny"] is None

    # Contract notice: CNY total or omitted amount_kind populates award_amount_cny; ceiling/estimated/USD stay None.
    base_contract = _sample_award_fact(award_amount=None, include_candidate_loser=False)
    base_contract["notice_type"] = "contract"
    base_contract["lots"] = [{"lot_key": "1"}]
    base_contract["contract"] = {
        "id": ids.new("ctr"),
        "supplier": {"name_raw": "合同中标供应商", "prov": _prov()},
        "amount": {"value": "520000.50", "currency": "CNY", "prov": _prov()},
    }
    projected_contract = extract_notice_current(base_contract, source_id="src-ah")
    assert projected_contract["award_amount_cny"] == Decimal("520000.50")
    assert projected_contract["winner_names"] == ["合同中标供应商"]

    total_contract = copy.deepcopy(base_contract)
    total_contract["contract"]["amount_kind"] = "total"
    assert extract_notice_current(total_contract, source_id="src-ah")["award_amount_cny"] == Decimal("520000.50")

    for non_actual_kind in ("ceiling", "estimated"):
        capped = copy.deepcopy(base_contract)
        capped["contract"]["amount_kind"] = non_actual_kind
        assert extract_notice_current(capped, source_id="src-ah")["award_amount_cny"] is None

    usd_contract = copy.deepcopy(base_contract)
    usd_contract["contract"]["amount"]["currency"] = "USD"
    assert extract_notice_current(usd_contract, source_id="src-ah")["award_amount_cny"] is None


def test_oversized_dirty_project_code_and_buyer_name_guard_prevents_btree_crash(pg_factory):
    dom = pg_factory()
    db.migrate(dom["owner"], DOM_MIGRATIONS)
    dom_app = db.Database(dom["app"], pool_size=2, max_overflow=1)
    try:
        dirty_code = "脏项目编号-" + ("甲" * 1500)  # >4KB UTF-8 (would crash unguarded B-tree!)
        dirty_buyer = "超长采购人-" + ("乙" * 1500)  # >4KB UTF-8
        fact = _sample_award_fact(buyer_name=dirty_buyer, award_amount=None)
        fact["project_code"] = {"value": dirty_code, "prov": _prov()}
        fact["lots"][0]["bid_results"][0].update(
            price={"value": "4453348.33", "currency": "CNY", "prov": _prov()},
            price_kind="total",
        )

        # Also check newline-containing project_code projects None.
        newline_fact = _sample_award_fact()
        newline_fact["project_code"] = {"value": "CODE-1\n第二行", "prov": _prov()}
        assert extract_notice_current(newline_fact, source_id="src-test")["project_code"] is None

        with reqctx.use(reqctx.service("domain-intelligence")), dom_app.tx() as conn:
            conn.execute(text("""
                INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                VALUES (:id, 'INF-PROC', 'tendering.notice', 'src-test', 'dirty-1', 0, 1)
            """), {"id": fact["id"]})
            conn.execute(text("""
                INSERT INTO dom_fact_versions (
                    fact_id, version, content, value_hash, schema_version, snapshot_ref,
                    revision_ref, changed_fields, rights_tags, observed_at, recorded_at
                ) VALUES (
                    :id, 1, CAST(:c AS jsonb), :vh, '1.2.0', :snp, :exr, '["/title"]'::jsonb,
                    '["public:open"]'::jsonb, now(), now()
                )
            """), {
                "id": fact["id"],
                "c": json.dumps(fact, ensure_ascii=False),
                "vh": "sha256:" + ("1" * 64),
                "snp": fact["snapshot_ref"],
                "exr": fact["revision_ref"],
            })
            # Must NOT trigger PostgreSQL ProgramLimitExceeded!
            upsert_proc_notice_current(conn, fact, source_id="src-test")

            row = conn.execute(text("""
                SELECT project_code, buyer_name, award_amount_cny
                FROM dom_proc_notices_current WHERE fact_id = :id
            """), {"id": fact["id"]}).mappings().one()
            assert row["project_code"] is None
            assert row["buyer_name"] is None
            assert row["award_amount_cny"] == Decimal("4453348.33")

            # Original full JSONB in dom_fact_versions stays intact.
            stored_code = conn.execute(text("""
                SELECT content->'project_code'->>'value' FROM dom_fact_versions WHERE fact_id = :id AND version = 1
            """), {"id": fact["id"]}).scalar_one()
            assert stored_code == dirty_code

            # Verify partial B-tree index guards exist in PostgreSQL catalog.
            idx_defs = dict(conn.execute(text("""
                SELECT indexname, indexdef FROM pg_indexes
                WHERE tablename = 'dom_proc_notices_current'
                  AND indexname IN ('dom_proc_notices_current_project_code', 'dom_proc_notices_current_buyer')
            """)).all())
            assert "octet_length(project_code) <= 512" in idx_defs["dom_proc_notices_current_project_code"]
            assert "octet_length(buyer_name) <= 1024" in idx_defs["dom_proc_notices_current_buyer"]
    finally:
        dom_app.close()


def test_migration_0003_backfills_derived_award_amount_and_clears_dirty_values(pg_factory):
    dom = pg_factory()
    db.migrate(dom["owner"], None)
    cfg = Config()
    cfg.set_main_option("script_location", DOM_MIGRATIONS)
    cfg.set_main_option("sqlalchemy.url", db._url(dom["owner"]).replace("%", "%%"))
    command.upgrade(cfg, "0002")

    fact = _sample_award_fact(award_amount=None)
    fact["project_code"] = {"value": "BAD\nCODE-" + ("x" * 150), "prov": _prov()}
    fact["lots"][0]["bid_results"][0].update(
        price={"value": "512000.80", "currency": "CNY", "prov": _prov()},
        price_kind="total",
    )

    dom_app = db.Database(dom["app"], pool_size=2, max_overflow=1)
    try:
        with reqctx.use(reqctx.service("domain-intelligence")), dom_app.tx() as conn:
            conn.execute(text("""
                INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                VALUES (:id, 'INF-PROC', 'tendering.notice', 'src-test', 'backfill-0003', 0, 1)
            """), {"id": fact["id"]})
            conn.execute(text("""
                INSERT INTO dom_fact_versions (
                    fact_id, version, content, value_hash, schema_version, snapshot_ref,
                    revision_ref, changed_fields, rights_tags, observed_at, recorded_at
                ) VALUES (
                    :id, 1, CAST(:c AS jsonb), :vh, '1.2.0', :snp, :exr, '["/title"]'::jsonb,
                    '["public:open"]'::jsonb, now(), now()
                )
            """), {
                "id": fact["id"],
                "c": json.dumps(fact, ensure_ascii=False),
                "vh": "sha256:" + ("2" * 64),
                "snp": fact["snapshot_ref"],
                "exr": fact["revision_ref"],
            })
            # Simulate pre-0003 row with stale dirty project_code and NULL award_amount_cny.
            conn.execute(text("""
                INSERT INTO dom_proc_notices_current (
                    fact_id, current_version, source_id, notice_type, title, project_code,
                    buyer_name, award_amount_cny, observed_at, recorded_at
                ) VALUES (
                    :id, 1, 'src-test', 'award', '旧行', :dirty_code, '江山市水务有限公司', NULL, now(), now()
                )
            """), {"id": fact["id"], "dirty_code": fact["project_code"]["value"]})

        command.upgrade(cfg, "head")

        with reqctx.use(reqctx.service("domain-intelligence")), dom_app.tx() as conn:
            row = conn.execute(text("""
                SELECT project_code, award_amount_cny FROM dom_proc_notices_current WHERE fact_id = :id
            """), {"id": fact["id"]}).mappings().one()
            assert row["project_code"] is None
            assert row["award_amount_cny"] == Decimal("512000.80")

        # Clean downgrade and re-upgrade.
        command.downgrade(cfg, "0002")
        command.upgrade(cfg, "head")
    finally:
        dom_app.close()


def test_wave1_cny_cap_wanyuan_typo_published_at_and_fallback_stage(tmp_path):
    from miaoqia.domain_intelligence.domain.notice_projection import (
        derive_fallback_project_stage,
        sanitize_published_at,
    )

    assert derive_fallback_project_stage({"notice_type": "tender"}) == "announced"
    assert derive_fallback_project_stage({"notice_type": "intent"}) == "intent"
    assert derive_fallback_project_stage({"notice_type": "amendment"}) == "amended"
    assert derive_fallback_project_stage({"notice_type": "candidate"}) == "candidate_published"
    assert derive_fallback_project_stage({"notice_type": "award"}) == "awarded"
    assert derive_fallback_project_stage({"notice_type": "contract"}) == "contracted"
    assert derive_fallback_project_stage({"notice_type": "failure"}) == "failed"
    assert derive_fallback_project_stage({"notice_type": "termination"}) == "terminated"
    assert derive_fallback_project_stage({"notice_type": "acceptance"}) == "accepted"
    assert derive_fallback_project_stage({"notice_type": "acceptance", "acceptance": {"result": "partial"}}) == "partially_accepted"
    assert derive_fallback_project_stage({"notice_type": "acceptance", "acceptance": {"result": "failed"}}) == "acceptance_failed"

    obs = datetime(2026, 11, 20, tzinfo=timezone.utc)
    assert sanitize_published_at(datetime(2009, 12, 31, tzinfo=timezone.utc), obs) is None
    assert sanitize_published_at(datetime(2029, 10, 29, tzinfo=timezone.utc), obs) is None
    assert sanitize_published_at(datetime(2026, 11, 25, tzinfo=timezone.utc), obs) is None
    valid_pub = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    assert sanitize_published_at(valid_pub, obs) == valid_pub

    # 1) >=100亿 wanyuan typo rejected, >500亿 rejected, 500亿 exactly accepted; future date falls back cleanly.
    typo_fact = _sample_award_fact(
        award_amount={"value": "152445376900", "currency": "CNY", "raw": "15244537.69万元"},
    )
    typo_fact["budget"] = {"value": "50000000001", "currency": "CNY", "raw": "50000000001元"}
    typo_fact["published_at"] = {"value": "2029-10-29T00:00:00Z", "precision": "second", **_prov()}
    row_typo = extract_notice_current(typo_fact, source_id="src-test")
    assert row_typo["award_amount_cny"] is None
    assert row_typo["budget_cny"] is None
    assert row_typo["published_at"] == row_typo["observed_at"]
    assert row_typo["published_at_source"] == "observed_fallback"
    assert row_typo["published_at_estimated"] is True
    assert row_typo["project_stage"] == "awarded"

    # 2) 3-tier fallback & candidate rank-1 amount derivation
    portal_fact = _sample_award_fact(award_amount=None)
    portal_fact.pop("published_at", None)
    portal_fact["notice_type"] = "candidate"
    portal_fact["lots"] = [
        {
            "lot_key": "1",
            "bid_results": [
                {
                    "id": ids.new("bdr"),
                    "stage": "candidate",
                    "rank": 1,
                    "bidder": {"name_raw": "第一候选人有限公司", "prov": _prov()},
                    "price": {"value": "1880000", "currency": "CNY", "prov": _prov()},
                    "price_kind": "total",
                },
                {
                    "id": ids.new("bdr"),
                    "stage": "candidate",
                    "rank": 2,
                    "bidder": {"name_raw": "第二候选人有限公司", "prov": _prov()},
                    "price": {"value": "1950000", "currency": "CNY", "prov": _prov()},
                    "price_kind": "total",
                },
            ],
        }
    ]
    row_portal = extract_notice_current(portal_fact, source_id="src-test", portal_published_on="2026-11-21")
    assert row_portal["published_at_source"] == "portal_list"
    assert row_portal["published_at_estimated"] is False
    assert row_portal["published_at"] == datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)
    assert row_portal["candidate_rank1_amount_cny"] == Decimal("1880000")

    valid_cap_fact = _sample_award_fact(
        award_amount={"value": "50000000000", "currency": "CNY", "raw": "500亿元"},
    )
    valid_cap_fact["published_at"] = {"value": "2026-01-01T00:00:00Z", "precision": "second", **_prov()}
    valid_cap_fact["observed_at"] = "2026-01-02T00:00:00Z"
    row_cap = extract_notice_current(valid_cap_fact, source_id="src-test")
    assert row_cap["award_amount_cny"] == Decimal("50000000000")
    assert row_cap["published_at"] is not None

    # Multi-lot derived award sum > 500亿 is also suppressed in extract_notice_current.
    multi_over_fact = _sample_award_fact()
    multi_over_fact["lots"] = [
        {"lot_key": "1", "bid_results": [{"id": "bdr_1", "stage": "award", "price_kind": "total", "price": {"value": "30000000000", "currency": "CNY", "prov": _prov()}}]},
        {"lot_key": "2", "bid_results": [{"id": "bdr_2", "stage": "award", "price_kind": "total", "price": {"value": "30000000000", "currency": "CNY", "prov": _prov()}}]},
    ]
    assert extract_notice_current(multi_over_fact, source_id="src-test")["award_amount_cny"] is None

    # Single-lot ancillary notice with inflated notice budget vs lot budget (300M vs 2.33M)
    sup_fact = _sample_award_fact(award_amount=None)
    sup_fact["notice_type"] = "tender"
    sup_fact["title"] = {"value": "中信银行合肥智算中心项目施工监理服务招标公告", "prov": _prov()}
    sup_fact["budget"] = {"value": "300000000", "currency": "CNY", "raw": "30000万元"}
    sup_fact["lots"] = [
        {"lot_key": "1", "budget": {"value": "2330000", "currency": "CNY", "raw": "233万元"}},
    ]
    assert extract_notice_current(sup_fact, source_id="src-test")["budget_cny"] == Decimal("2330000")


def test_queries_notice_temporals_roundtrip_real_pg(pg_factory):
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.sdk.derivation import fingerprint

    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])
    try:
        fact = _sample_award_fact()
        fact.pop("published_at", None)
        fact["id"] = ids.new("ntc")
        fact["version"] = 1
        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, current_version, source_id, source_key, ordinal)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 1, 'src-test', 'k-temporal-1', 1)
                """),
                {"id": fact["id"]},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at)
                    VALUES (:id, 1, CAST(:c AS jsonb), :vh, :s, :r, '1.0.0', '["/id"]'::jsonb, '["public:src-test"]'::jsonb, now(), now())
                """),
                {"id": fact["id"], "c": json.dumps(fact), "vh": fingerprint(fact), "s": fact["snapshot_ref"], "r": fact["revision_ref"]},
            )
            upsert_proc_notice_current(conn, fact, source_id="src-test", portal_published_on="2026-11-21")
            # Immutable fact fingerprint must remain unchanged while notice_temporals_batch serves portal_list metadata.
            assert fingerprint(fact) == fingerprint(
                conn.execute(text("SELECT content FROM dom_fact_versions WHERE fact_id = :id"), {"id": fact["id"]}).scalar_one()
            )
        q = Queries(dom_db, allowed=lambda *_: True)
        with reqctx.use(reqctx.Context(reqctx.Principal("u", "user"), "tenant", "cell", "interactive")):
            batch = q.notice_temporals_batch([fact])
            single = q.notice_temporal_for_fact(fact)
        assert single == batch[fact["id"]]
        assert single["published_at_source"] == "portal_list"
        assert single["published_at_estimated"] is False
        assert single["published_at"] == "2026-11-20T16:00:00Z"
        assert "first_observed_at" in single
    finally:
        dom_db.close()


def test_upsert_validates_v2_published_at_against_observed_at_and_clamps_future(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])
    try:
        fact_v1 = _sample_award_fact()
        fact_v1["id"] = ids.new("ntc")
        fact_v1["version"] = 1
        fact_v1["published_at"] = {"value": "2026-12-01T08:00:00Z", "precision": "second", **_prov()}
        fact_v1["observed_at"] = "2026-12-01T08:55:00Z"
        fact_v1["recorded_at"] = "2026-12-01T08:55:00Z"

        # (a) Valid v2 where published_at (Dec 5) <= observed_at (Dec 5) even though first_observed_at is Dec 1.
        fact_v2_valid = copy.deepcopy(fact_v1)
        fact_v2_valid["version"] = 2
        fact_v2_valid["snapshot_ref"] = ids.new("snp")
        fact_v2_valid["revision_ref"] = ids.new("exr")
        fact_v2_valid["published_at"] = {"value": "2026-12-05T00:00:00Z", "precision": "second", **_prov()}
        fact_v2_valid["observed_at"] = "2026-12-05T08:00:00Z"
        fact_v2_valid["recorded_at"] = "2026-12-05T08:00:00Z"

        # (b) Future v3 where published_at (Dec 8) > observed_at (Dec 5) + 24h -> clamps to first_observed_at (Dec 1).
        fact_v3_future = copy.deepcopy(fact_v1)
        fact_v3_future["version"] = 3
        fact_v3_future["snapshot_ref"] = ids.new("snp")
        fact_v3_future["revision_ref"] = ids.new("exr")
        fact_v3_future["published_at"] = {"value": "2026-12-08T00:00:00Z", "precision": "day", **_prov()}
        fact_v3_future["observed_at"] = "2026-12-05T08:00:00Z"
        fact_v3_future["recorded_at"] = "2026-12-05T08:00:00Z"

        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 'crccep-bidding-mat', :sk, 0, 1)
                """),
                {"id": fact_v1["id"], "sk": f"notice:{fact_v1['id']}"},
            )
            for fobj, vh in ((fact_v1, "sha256:" + "1" * 64), (fact_v2_valid, "sha256:" + "2" * 64), (fact_v3_future, "sha256:" + "3" * 64)):
                conn.execute(
                    text("""
                        INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at)
                        VALUES (:id, :ver, CAST(:c AS jsonb), :vh, :s, :r, '1.3.0', '["/title"]'::jsonb, '["public:crccep-bidding-mat"]'::jsonb, :obs, :rec)
                    """),
                    {
                        "id": fobj["id"],
                        "ver": fobj["version"],
                        "c": json.dumps(fobj),
                        "vh": vh,
                        "s": fobj["snapshot_ref"],
                        "r": fobj["revision_ref"],
                        "obs": fobj["observed_at"],
                        "rec": fobj["recorded_at"],
                    },
                )
            upsert_proc_notice_current(conn, fact_v1, source_id="crccep-bidding-mat")
            upsert_proc_notice_current(conn, fact_v2_valid, source_id="crccep-bidding-mat")
            row_v2 = conn.execute(
                text("""
                    SELECT published_at, published_at_source, published_at_estimated, first_observed_at
                    FROM dom_proc_notices_current WHERE fact_id = :fid
                """),
                {"fid": fact_v1["id"]},
            ).mappings().one()
            assert row_v2["first_observed_at"] == datetime(2026, 12, 1, 8, 55, tzinfo=timezone.utc)
            assert row_v2["published_at"] == datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
            assert row_v2["published_at_source"] == "notice_body"
            assert row_v2["published_at_estimated"] is False

            upsert_proc_notice_current(conn, fact_v3_future, source_id="crccep-bidding-mat")
            row_v3 = conn.execute(
                text("""
                    SELECT published_at, published_at_source, published_at_estimated, first_observed_at
                    FROM dom_proc_notices_current WHERE fact_id = :fid
                """),
                {"fid": fact_v1["id"]},
            ).mappings().one()
        assert row_v3["first_observed_at"] == datetime(2026, 12, 1, 8, 55, tzinfo=timezone.utc)
        assert row_v3["published_at"] == row_v3["first_observed_at"]
        assert row_v3["published_at_source"] == "observed_fallback"
        assert row_v3["published_at_estimated"] is True
    finally:
        dom_db.close()


def test_wave14c_migration_0009_persists_brands_column(pg_factory):
    """Wave 14C Step 4: migration 0009 adds dom_proc_notices_current.brands (GIN) and populates canonical brands."""
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])
    try:
        fact = _sample_award_fact()
        fact["id"] = ids.new("ntc")
        fact["version"] = 1
        fact["title"] = {"value": "某医院64排螺旋CT及超声设备采购中标公告", **_prov()}
        fact["lots"][0]["items"] = [
            {
                "id": ids.new("itm"),
                "name": {"value": "彩色多普勒超声诊断仪", **_prov()},
                "brand_required": {"value": "迈瑞", **_prov()},
            }
        ]
        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 'crccep-bidding-mat', :sk, 0, 1)
                """),
                {"id": fact["id"], "sk": f"notice:{fact['id']}"},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at)
                    VALUES (:id, 1, CAST(:c AS jsonb), :vh, :s, :r, '1.3.0', '["/title"]'::jsonb, '["public:crccep-bidding-mat"]'::jsonb, :obs, :rec)
                """),
                {
                    "id": fact["id"],
                    "c": json.dumps(fact),
                    "vh": "sha256:" + "9" * 64,
                    "s": fact["snapshot_ref"],
                    "r": fact["revision_ref"],
                    "obs": fact["observed_at"],
                    "rec": fact["recorded_at"],
                },
            )
            upsert_proc_notice_current(conn, fact, source_id="crccep-bidding-mat")
            brands = conn.execute(
                text("SELECT brands FROM dom_proc_notices_current WHERE fact_id = :fid"),
                {"fid": fact["id"]},
            ).scalar_one()
        assert isinstance(brands, list) and "迈瑞" in brands
    finally:
        dom_db.close()


def test_wave15h_repair_fact_money_fields_and_queries_roundtrip(pg_factory):
    from miaoqia.acquisition.api import SourceInput
    from miaoqia.domain_intelligence.api import Basis
    from miaoqia.domain_intelligence.application import requirements
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.notice_projection import repair_fact_money_fields
    from miaoqia.evidence.api.provenance import Closure
    from miaoqia.sdk.derivation import fingerprint

    # Pure helper: repairs all 6 malformed-zero forms while keeping genuine 0 fee untouched.
    sample = {
        "document_fee": {"value": "0", "currency": "CNY", "raw": "本招标文件售价为人民币0元/包件，平台使用费人民币400元/包件。"},
        "lots": [
            {
                "lot_key": "1",
                "budget": {"value": "0", "currency": "CNY", "raw": "33060000\n.00元"},
                "bid_results": [
                    {"id": "bdr_1", "price": {"value": "0", "currency": "CNY", "raw": "925047800 .00元"}},
                    {"id": "bdr_2", "price": {"value": "0", "currency": "CNY", "raw": "210000. 00 元"}},
                    {"id": "bdr_3", "price": {"value": "0", "currency": "CNY", "raw": "53000.0\n0元"}},
                    {"id": "bdr_4", "price": {"value": "0", "currency": "CNY", "raw": "472796.00.00元"}},
                    {"id": "bdr_5", "price": {"value": "0", "currency": "CNY", "raw": "1260000.00.00元"}},
                ],
            }
        ],
    }
    repaired = repair_fact_money_fields(sample)
    assert repaired["document_fee"]["value"] == "0"
    assert repaired["lots"][0]["budget"]["value"] == "33060000"
    assert [r["price"]["value"] for r in repaired["lots"][0]["bid_results"]] == [
        "925047800", "210000", "53000", "472796", "1260000",
    ]
    assert sample["lots"][0]["bid_results"][0]["price"]["value"] == "0"

    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])
    try:
        fact = _sample_award_fact(award_amount=None)
        fact["notice_type"] = "candidate"
        fact["id"] = ids.new("ntc")
        fact["version"] = 1
        fact["lots"] = [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "id": ids.new("bdr"),
                        "stage": "candidate",
                        "rank": 1,
                        "bidder": {"name_raw": "测试联合体有限公司", "prov": _prov()},
                        "price": {"value": "0", "currency": "CNY", "raw": "925047800 .00元", "prov": _prov()},
                        "price_kind": "total",
                    }
                ],
            }
        ]
        vh = fingerprint(fact)
        closure = Closure(sources=(SourceInput("src-test", ("public:src-test",)),))
        with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
            conn.execute(
                text("""
                    INSERT INTO dom_facts (id, info_domain, object_type, current_version, source_id, source_key, ordinal)
                    VALUES (:id, 'INF-PROC', 'tendering.notice', 1, 'src-test', 'k-w15h-1', 1)
                """),
                {"id": fact["id"]},
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, snapshot_ref, revision_ref, schema_version, changed_fields, rights_tags, observed_at, recorded_at)
                    VALUES (:id, 1, CAST(:c AS jsonb), :vh, :s, :r, '1.3.0', '["/id"]'::jsonb, '["public:src-test"]'::jsonb, :obs, :rec)
                """),
                {
                    "id": fact["id"], "c": json.dumps(fact), "vh": vh,
                    "s": fact["snapshot_ref"], "r": fact["revision_ref"],
                    "obs": fact["observed_at"], "rec": fact["recorded_at"],
                },
            )
            requirements.put(conn, fact, closure)
            upsert_proc_notice_current(conn, fact, source_id="src-test")
            cand_cny = conn.execute(
                text("SELECT candidate_rank1_amount_cny FROM dom_proc_notices_current WHERE fact_id = :fid"),
                {"fid": fact["id"]},
            ).scalar_one()
        assert cand_cny == Decimal("925047800")

        prov_stub = type(
            "_Prov",
            (),
            {"resolve": staticmethod(lambda closure, deadline=None: (SourceInput("src-test", ("public:src-test",)),))},
        )()
        reader = Queries(
            dom_db,
            authorize=lambda groups, purpose: purpose == "interactive",
            provenance=prov_stub,
        )
        with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "t1", "cell1", "interactive")):
            got = reader.get_fact(fact["id"], Basis("current"))
            assert got is not None
            assert got.fact["lots"][0]["bid_results"][0]["price"]["value"] == "925047800"
            batch, _, _, _ = reader.prepare_facts_batch_bundle([(fact["id"], 1)])
            assert len(batch) == 1
            assert batch[0][0]["lots"][0]["bid_results"][0]["price"]["value"] == "925047800"
    finally:
        dom_db.close()


def test_wave16b_candidate_floor_budget_mismatch_deadline_and_works_medical_filter():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    # 1. 70.23 "零星维修" candidate rank-1 suppressed (< 1000 CNY unconditional candidate floor)
    cand_fact = {
        "id": "ntc_" + "C" * 26,
        "version": 1,
        "notice_type": "candidate",
        "title": {"value": "某单位零星维修工程中标候选人公示"},
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "price_kind": "total", "price": {"value": "70.23", "currency": "CNY"}},
        ]}],
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert "candidate_rank1_amount_cny" not in extract_search_metadata_fields(cand_fact)
    assert extract_notice_current(cand_fact, source_id="anhui-ggzy")["candidate_rank1_amount_cny"] is None

    # 2. Budget-mismatch tiny award (< 10,000 when budget >= 1,000,000) suppressed
    bm_fact = {
        "id": "ntc_" + "B" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某医院设备采购中标结果公告"},
        "budget": {"value": "5000000", "currency": "CNY"},
        "award_amount": {"value": "2500", "currency": "CNY"},
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
    }
    assert "award_amount_cny" not in extract_search_metadata_fields(bm_fact)
    assert extract_notice_current(bm_fact, source_id="anhui-ggzy")["award_amount_cny"] is None

    # 3. Body-published -1d inverted deadline suppressed + procurement_category='works' drops non-medical leak
    works_fact = {
        "id": "ntc_" + "W" * 26,
        "version": 1,
        "notice_type": "tender",
        "procurement_category": "works",
        "published_at": {"value": "2026-12-10T00:00:00Z"},
        "title": {"value": "某人民医院综合大楼改扩建施工工程招标公告"},
        "subject_categories": [
            {"category": {"code": "construction_engineering"}},
            {"category": {"code": "medical_equipment"}},
        ],
        "lots": [{"lot_key": "1", "deadlines": [
            {"type": "bid_submission", "at": {"value": "2026-12-01T00:00:00Z"}},
        ]}],
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
    }
    meta = extract_search_metadata_fields(works_fact)
    cur = extract_notice_current(works_fact, source_id="anhui-ggzy")
    assert "bid_submission_at" not in meta and cur["bid_submission_at"] is None
    assert meta["categories"] == ["construction_engineering"]
    assert cur["categories"] == ["construction_engineering"]


def test_multilot_budget_sums_when_all_lots_exceed_partial_top_level_budget():
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    multi_lot_partial_top = {
        "id": "ntc_" + "M" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "多标段预算合计测试招标公告"},
        "budget": {"value": "3610840", "currency": "CNY"},
        "lots": [
            {"lot_key": "1", "budget": {"value": "3610840", "currency": "CNY"}},
            {"lot_key": "2", "budget": {"value": "1247133.33", "currency": "CNY"}},
            {"lot_key": "3", "budget": {"value": "5689330", "currency": "CNY"}},
            {"lot_key": "4", "budget": {"value": "3480000", "currency": "CNY"}},
            {"lot_key": "5", "budget": {"value": "2383600", "currency": "CNY"}},
            {"lot_key": "6", "budget": {"value": "1860650", "currency": "CNY"}},
        ],
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
    }
    assert extract_search_metadata_fields(multi_lot_partial_top)["budget_cny"] == 18271553.33
    assert float(extract_notice_current(multi_lot_partial_top, source_id="shenzhen-ggzy")["budget_cny"]) == 18271553.33

    single_lot_fact = {
        "id": "ntc_" + "S" * 26,
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "单标段顶层预算保持测试"},
        "budget": {"value": "5000000", "currency": "CNY"},
        "lots": [{"lot_key": "1", "budget": {"value": "3000000", "currency": "CNY"}}],
        "observed_at": "2026-12-10T01:00:00Z",
        "recorded_at": "2026-12-10T01:00:00Z",
    }
    assert extract_search_metadata_fields(single_lot_fact)["budget_cny"] == 5000000.0
