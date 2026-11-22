"""Tests for dom_proc_notices_current structured projection, migration backfill, and queries."""
from __future__ import annotations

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
