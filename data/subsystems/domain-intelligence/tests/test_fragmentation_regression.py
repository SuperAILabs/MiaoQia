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
        # Production truth ledger (4 notices):
        #   1) ntc_01M85FW0D8A2817TD4E3W69H5R (招标): 预算 1,450,750,000.00 CNY (14.5075亿元)
        #   2) ntc_01M83SZCN1QF5GRW59N61P82B6 (安徽公共资源交易 候选人公示) & 镜像 ntc_01M9D4CKWPZH6AA414M2H8MXGF (全国公共资源平台)
        #   3) ntc_01M86CHFFE6S0G6N5J8Z09RA94 (中标结果): 安徽慧儒、中基基固、十一科技、江西中检 4 家联合体成员共 4 行 active rows,
        #      中标总额 = 1,400,188,700.00 CNY (按联合体按比例分摊后之和), 有效预算 = 1,450,750,000.00 CNY.
        "group": "qianshan_main_epc",
        "expected_notices": 4,
        "expected_active_award_sum": Decimal("1400188700.00"),
        "expected_active_rows": 4,
        "expected_active_budget_sum": Decimal("1450750000.00"),
        "uscc": "91340824MA2T8X410K",
    },
    {
        # Production truth ledger (3 notices, kept as a separate cluster from qianshan_main_epc):
        #   1) ntc_01M83SZ8TJV6BF788G8EWXQNZQ (监理招标): 最高限价 3,070,000.00 CNY
        #   2) ntc_01M8XNDFHG1YP019BGR1ZPJMA2 (监理候选人公示)
        #   3) ntc_01M9AN2MKD25Q28301ENNQHEFE (监理中标结果): 六安市建工建设监理有限公司 独立中标 1 行 active row = 2,080,000.00 CNY.
        "group": "qianshan_supervision",
        "expected_notices": 3,
        "expected_active_award_sum": Decimal("2080000.00"),
        "expected_active_rows": 1,
        "expected_active_budget_sum": Decimal("3070000.00"),
        "uscc": "91340824MA2T8X410K",
    },
    {
        # Production truth ledger (3 notices, Highway BOT Concession / 特许经营项目):
        #   1) ntc_01M83T423BC4QRQHN06RJAK75K (招标): 估算总投资 7,983,000,000.00 CNY (79.83亿元)
        #   2) ntc_01M8RGN78TWGJ5ZHM07WVD7YS2 (候选人): 最高限价 7,982,705,400.00 CNY
        #   3) ntc_01M97VGACTFJTYZKHEJDDTVEZM (中标结果): 安徽省交通控股集团有限公司牵头 6 家联合体中标，
        #      标的为 BOT 特许经营收费期而非人民币总价合同额（winner.price = None），故 6 个联合体成员各占 1 行
        #      active award row 且 expected_active_award_sum == 0，项目金额锚定招标估算总投资 7,983,000,000.00 CNY.
        "group": "huoqiu_jinzhai_expressway",
        "expected_notices": 3,
        "expected_active_award_sum": Decimal("0"),
        "expected_active_rows": 6,
        "expected_active_budget_sum": Decimal("7983000000.00"),
        "uscc": "11341500003152194D",
    },
    {
        # Exact 5-sublot / 15-active-row ledger across the 8 fixture notices (24 raw consortium rows):
        #   1) 南侧厂区 (Notice 0 mirrored by Notice 6): 4 consortium members = 2,372,233,664.26 CNY (4 deduped rows)
        #   2) 广州大道—科韵路区间 (Notice 1 mirrored by Notice 3): 2 consortium members = 1,833,491,346.01 CNY (2 deduped rows)
        #   3) 东圃—化龙区间 (Notice 2 mirrored by Notice 4): 3 consortium members = 1,507,772,963.13 CNY (3 deduped rows)
        #   4) 北侧厂区 (Notice 5): 4 consortium members = 3,157,390,843.78 CNY
        #   5) 临时用电 (Notice 7): 2 consortium members = 49,474,442.07 CNY
        #   Total active rows = 4 + 2 + 3 + 4 + 2 = 15 rows = 8,920,363,259.25 CNY.
        "group": "guangzhou_jingshui_epc",
        "expected_notices": 8,
        "expected_active_award_sum": Decimal("8920363259.25"),
        "expected_active_rows": 15,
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


def _ingest_group(
    plane,
    rows: list[dict],
    *,
    uscc_index: int | None = None,
    buyer_uscc: str | None = None,
) -> list[str]:
    base_rev, _ = _revisions(plane)
    fact_ids: list[str] = []
    for idx, row in enumerate(rows):
        rev = _build_revision_from_fixture(
            base_rev,
            row,
            buyer_uscc_override=buyer_uscc if (uscc_index is not None and idx == uscc_index) else None,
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
    list(CASES),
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
    list(CASES),
    ids=[c["group"] for c in CASES],
)
def test_p1_5_uscc_vs_name_buyer_asymmetry_must_not_fragment(plane, spec):
    groups = _load_fixture_groups()
    rows = groups[spec["group"]]
    fact_ids = _ingest_group(plane, rows, uscc_index=0, buyer_uscc=spec["uscc"])
    _assert_group_invariants(plane, fact_ids, spec)


@pytest.mark.parametrize(
    "spec",
    list(CASES),
    ids=[c["group"] for c in CASES],
)
def test_p1_5_late_arriving_uscc_after_name_only_must_not_fragment(plane, spec):
    groups = _load_fixture_groups()
    rows = groups[spec["group"]]
    fact_ids = _ingest_group(plane, rows, uscc_index=len(rows) - 1, buyer_uscc=spec["uscc"])
    _assert_group_invariants(plane, fact_ids, spec)
