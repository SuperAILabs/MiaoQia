"""Real-PostgreSQL P1 #5 project fragmentation regression tests using production notice fixtures."""
from __future__ import annotations

import copy
import dataclasses
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from miaoqia.kernel import ids, reqctx

from test_facts import plane  # noqa: F401
from test_projects import _materialize, _revisions

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "p1_5_fragmentation_cases.json"
_WRAPPER_META_KEYS = frozenset({
    "id",
    "version",
    "info_domain",
    "classification",
    "observed_at",
    "recorded_at",
    "revision_ref",
    "rights_tags",
    "schema_version",
    "snapshot_ref",
})

CASES: tuple[dict, ...] = (
    {
        "group": "qianshan_main_epc",
        "expected_notices": 4,
        "expected_active_award_sum": Decimal("1400188700.00"),
        "expected_active_rows": 4,
        "expected_active_budget_sum": Decimal("1450750000.00"),
        "uscc": "91340824MA2T8X410K",
    },
    {
        "group": "qianshan_supervision",
        "expected_notices": 3,
        "expected_active_award_sum": Decimal("2080000.00"),
        "expected_active_rows": 1,
        "expected_active_budget_sum": Decimal("3070000.00"),
        "uscc": "91340824MA2T8X410K",
    },
    {
        "group": "huoqiu_jinzhai_expressway",
        "expected_notices": 3,
        "expected_active_award_sum": Decimal("0"),
        "expected_active_rows": 6,
        "expected_active_budget_sum": Decimal("7983000000.00"),
        "uscc": "11341500003152194D",
    },
    {
        "group": "guangzhou_jingshui_epc",
        "expected_notices": 8,
        "expected_active_award_sum": Decimal("8920363259.25"),
        "expected_active_rows": 17,
        "expected_active_budget_sum": Decimal("0"),
        "uscc": "91440101791009998A",
    },
)


def _load_fixture_groups() -> dict[str, list[dict]]:
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    grouped: dict[str, list[dict]] = {}
    for row in raw:
        grouped.setdefault(row["case_group"], []).append(row)
    return grouped


def _build_revision_from_fixture(base_rev, row: dict, *, buyer_uscc_override: str | None = None):
    fact = {k: copy.deepcopy(v) for k, v in row["content"].items() if k not in _WRAPPER_META_KEYS}
    if buyer_uscc_override is not None and isinstance(fact.get("buyer"), dict):
        fact["buyer"]["uscc"] = buyer_uscc_override
    obs_dt = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
    return dataclasses.replace(
        base_rev,
        id=ids.new("exr"),
        snapshot_ref=ids.new("snp"),
        snapshot_seq=0,
        source_id=row["source_id"],
        source_key=row["source_key"],
        observed_at=obs_dt,
        published_on=obs_dt.date(),
        rights_tags=tuple(row["rights_tags"]),
        facts=(fact,),
    )


def _ingest_group(plane, rows: list[dict], *, first_buyer_uscc: str | None = None) -> list[str]:
    base_rev, _ = _revisions(plane)
    fact_ids: list[str] = []
    for idx, row in enumerate(rows):
        rev = _build_revision_from_fixture(
            base_rev,
            row,
            buyer_uscc_override=first_buyer_uscc if idx == 0 else None,
        )
        published = _materialize(plane, rev)
        assert len(published) == 1
        fact_ids.append(published[0]["id"])
    return fact_ids


def _assert_group_invariants(plane, fact_ids: list[str], spec: dict) -> str:
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        memberships = conn.execute(
            text("SELECT fact_id, cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
            {"fids": fact_ids},
        ).mappings().all()
        member_fids = [m["fact_id"] for m in memberships]
        # Every notice assigned once, zero omissions, zero duplicates
        assert len(member_fids) == len(fact_ids)
        assert set(member_fids) == set(fact_ids)

        cluster_ids = {m["cluster_id"] for m in memberships}
        assert len(cluster_ids) == 1, f"expected 1 cluster for {spec['group']}, got {cluster_ids}"
        cid = next(iter(cluster_ids))

        active_rows = conn.execute(
            text("""
                SELECT line_id, fact_id, lot_key_norm, stage, is_project_active, is_budget_active, effective_amount_cny
                FROM dom_award_lines
                WHERE cluster_id = :cid
            """),
            {"cid": cid},
        ).mappings().all()
        proj_active = [r for r in active_rows if r["is_project_active"]]
        assert len(proj_active) == spec["expected_active_rows"]
        award_sum = sum((Decimal(str(r["effective_amount_cny"])) for r in proj_active if r["effective_amount_cny"] is not None), Decimal("0"))
        assert award_sum == spec["expected_active_award_sum"]

        budget_sum = sum(
            (Decimal(str(r["effective_amount_cny"])) for r in active_rows if r["is_budget_active"] and r["effective_amount_cny"] is not None),
            Decimal("0"),
        )
        assert budget_sum == spec["expected_active_budget_sum"]
        return cid


@pytest.mark.parametrize(
    "spec",
    [
        c
        if c["group"] != "guangzhou_jingshui_epc"
        else pytest.param(
            c,
            marks=pytest.mark.xfail(
                strict=True,
                reason="Milestone E1.2: guangzhou_jingshui_epc currently fragments into 3 clusters",
            ),
        )
        for c in CASES
    ],
    ids=[c["group"] for c in CASES],
)
def test_p1_5_fragmentation_single_cluster_and_amount_invariants(plane, spec):
    groups = _load_fixture_groups()
    rows = groups[spec["group"]]
    assert len(rows) == spec["expected_notices"]
    fact_ids = _ingest_group(plane, rows)
    _assert_group_invariants(plane, fact_ids, spec)


def test_p1_5_qianshan_epc_and_supervision_keep_two_clean_clusters(plane):
    groups = _load_fixture_groups()
    main_ids = _ingest_group(plane, groups["qianshan_main_epc"])
    sup_ids = _ingest_group(plane, groups["qianshan_supervision"])

    c_main = _assert_group_invariants(plane, main_ids, CASES[0])
    c_sup = _assert_group_invariants(plane, sup_ids, CASES[1])
    assert c_main != c_sup


@pytest.mark.parametrize(
    "spec",
    [
        c
        if c["group"] != "guangzhou_jingshui_epc"
        else pytest.param(
            c,
            marks=pytest.mark.xfail(
                strict=True,
                reason="Milestone E1.2: _buyers_compatible(uscc, name) fragments guangzhou_jingshui_epc into 4 clusters",
            ),
        )
        for c in CASES
    ],
    ids=[c["group"] for c in CASES],
)
def test_p1_5_uscc_vs_name_buyer_asymmetry_must_not_fragment(plane, spec):
    groups = _load_fixture_groups()
    rows = groups[spec["group"]]
    fact_ids = _ingest_group(plane, rows, first_buyer_uscc=spec["uscc"])
    _assert_group_invariants(plane, fact_ids, spec)
