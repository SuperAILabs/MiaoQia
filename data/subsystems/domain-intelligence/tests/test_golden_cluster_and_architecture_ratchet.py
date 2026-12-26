"""R32-R38 Golden-Cluster Anti-Regression Ratchet & AST GoF Architecture Guard.

Two permanent ratchets ("只许变好、不许变差"):
1. Frozen R32-R38 real failure-archetype multi-notice corpus verified in BOTH forward and
   reverse notice arrival order (commutativity / permutation invariance + LAW-01..08 conservation).
2. AST structural complexity & GoF design-pattern guard preventing `if/elif/else` procedural
   monoliths or banned synthetic winner lot keys (`::w:`, `A:L*:(name|uscc):`) from ever returning.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Any

import pytest

from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
    ProjectLedgerReducer,
    apply_reduced_project_to_award_lines,
    notice_fact_to_ledger_record,
)

_TESTS_DIR = Path(__file__).resolve().parent
_DOMAIN_DIR = _TESTS_DIR.parent / "src" / "miaoqia" / "domain_intelligence" / "domain"
_FIXTURE_PATH = _TESTS_DIR / "fixtures" / "golden_clusters_r32_r38.json"
_EV = {
    "evidence_ref": "ev_01HZYXWVUTSRQPONMLKJIHGFED",
    "method": "rule",
    "confidence": 0.98,
    "extractor": "golden_ratchet@1",
}
_BANNED_LOT_KEY_RE = re.compile(r"(::w:|::d:|(^|:)(name|uscc):|^A:L\d+:|^u:)", re.IGNORECASE)


def _ev_str(val: str | None) -> dict[str, Any] | None:
    return {"value": val, "prov": _EV} if val is not None else None


def _ev_money(val: str | None) -> dict[str, Any] | None:
    return {"value": val, "currency": "CNY", "raw": f"{val}元", "prov": _EV} if val is not None else None


def _ev_org(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw:
        return None
    out: dict[str, Any] = {"name_raw": raw["name_raw"], "prov": _EV}
    if raw.get("uscc"):
        out["uscc"] = raw["uscc"]
    return out


def _inflate_notice_spec(spec: dict[str, Any]) -> dict[str, Any]:
    if spec.get("_raw_fact"):
        fc = dict(spec["content"])
        fc.setdefault("source_id", spec.get("source_id") or "public-portal")
        if spec.get("cur_pub") and not fc.get("published_at"):
            fc["_portal_published_at"] = spec["cur_pub"]
        return fc
    lots_out: list[dict[str, Any]] = []
    for lot in spec.get("lots") or ():
        brs_out: list[dict[str, Any]] = []
        for br in lot.get("bid_results") or ():
            br_d: dict[str, Any] = {
                "stage": br["stage"],
                "is_winner": br.get("is_winner"),
                "rank": br.get("rank"),
                "result_kind": br.get("result_kind"),
                "price_kind": br.get("price_kind"),
                "bidder": _ev_org(br.get("bidder")),
                "consortium_members": [_ev_org(m) for m in (br.get("consortium_members") or ()) if m],
                "price": _ev_money(br.get("price")),
            }
            brs_out.append(br_d)
        lot_d: dict[str, Any] = {
            "lot_key": lot.get("lot_key", "1"),
            "name": _ev_str(lot.get("name")),
            "budget": _ev_money(lot.get("budget")),
            "max_price": _ev_money(lot.get("max_price")),
            "award_amount": _ev_money(lot.get("award_amount")),
            "bid_results": brs_out,
        }
        if lot.get("ending"):
            lot_d["ending"] = dict(lot["ending"])
        lots_out.append(lot_d)

    ctr_spec = spec.get("contract")
    ctr_out = None
    if isinstance(ctr_spec, dict):
        ctr_out = {
            "code": _ev_str(ctr_spec.get("code")),
            "amount": _ev_money(ctr_spec.get("amount")),
            "term_start": _ev_str(ctr_spec.get("term_start")),
            "term_end": _ev_str(ctr_spec.get("term_end")),
            "supplier": _ev_org(ctr_spec.get("supplier")),
        }

    fact: dict[str, Any] = {
        "id": spec["id"],
        "version": int(spec.get("version", 1)),
        "source_id": spec["source_id"],
        "notice_type": spec["notice_type"],
        "title": _ev_str(spec["title"]),
        "project_code": _ev_str(spec.get("project_code")),
        "published_at": _ev_str(spec["published_at"]),
        "observed_at": spec["published_at"],
        "recorded_at": spec["published_at"],
        "budget": _ev_money(spec.get("budget")),
        "max_price": _ev_money(spec.get("max_price")),
        "award_amount": _ev_money(spec.get("award_amount")),
        "buyer": _ev_org(spec.get("buyer")),
        "contract": ctr_out,
        "lots": lots_out,
        "rights_tags": [f"public:{spec['source_id']}"],
        "classification": "public",
    }
    if spec.get("ending"):
        fact["ending"] = dict(spec["ending"])
    return fact


def _load_golden_cases() -> list[dict[str, Any]]:
    return json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("reverse_order", [False, True], ids=["forward", "reversed"])
@pytest.mark.parametrize("case", _load_golden_cases(), ids=lambda c: c["case_id"])
def test_golden_clusters_r32_r38_conservation_and_order_invariance(
    case: dict[str, Any],
    reverse_order: bool,
) -> None:
    cluster_id = f"pcl_{case['case_id'].lower().replace('-', '_')}"
    specs = list(reversed(case["notices"])) if reverse_order else list(case["notices"])
    facts = [_inflate_notice_spec(s) for s in specs]

    ledger_records = [
        notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"])
        for f in facts
    ]
    raw_lines: list[dict[str, Any]] = []
    for f in facts:
        raw_lines.extend(extract_award_lines(f, source_id=f["source_id"], cluster_id=cluster_id))

    reduced = ProjectLedgerReducer().reduce(cluster_id, ledger_records)
    resolved = apply_reduced_project_to_award_lines(reduced, raw_lines)
    exp = case["expected"]

    assert reduced.stage == exp["stage"], f"{case['case_id']} stage mismatch"
    if "budget_cny" in exp:
        expected_b = Decimal(exp["budget_cny"]) if exp["budget_cny"] is not None else None
        assert reduced.budget_cny == expected_b
    if "award_amount_cny" in exp:
        expected_aw = Decimal(exp["award_amount_cny"]) if exp["award_amount_cny"] is not None else None
        assert reduced.award_amount_cny == expected_aw

    # Universal LAW-03 invariant: zero winner-encoded synthetic lot keys on any row
    for row in resolved:
        lk = str(row.get("lot_key_norm") or "")
        assert not _BANNED_LOT_KEY_RE.search(lk), f"Banned synthetic lot_key_norm {lk!r} in {case['case_id']}"

    proj_active = [r for r in resolved if r.get("is_project_active") and not r.get("is_content_dup")]
    stage_active = [r for r in resolved if r.get("is_stage_active") and not r.get("is_content_dup")]
    budget_active = [r for r in resolved if r.get("is_budget_active") and not r.get("is_content_dup")]

    if "active_project_row_count" in exp:
        assert len(proj_active) == exp["active_project_row_count"]
    if "active_project_sum_cny" in exp:
        total_eff = sum(
            (Decimal(str(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or "0")) for r in proj_active),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        assert total_eff == Decimal(exp["active_project_sum_cny"])
    if "active_winner_usccs" in exp:
        assert sorted({r["winner_uscc"] for r in proj_active if r.get("winner_uscc")}) == exp["active_winner_usccs"]
    if "active_lot_keys" in exp:
        assert sorted({str(r["lot_key_norm"]) for r in proj_active}) == exp["active_lot_keys"]
    if "active_project_stages" in exp:
        assert sorted({str(r["stage"]) for r in proj_active}) == exp["active_project_stages"]
    if "active_stage_rep_stages" in exp:
        assert sorted({str(r["stage"]) for r in stage_active}) == exp["active_stage_rep_stages"]
    if "active_allocation_methods" in exp:
        assert sorted({str(r["allocation_method"]) for r in proj_active}) == exp["active_allocation_methods"]
    if "active_lead_count" in exp:
        assert sum(1 for r in proj_active if r.get("is_lead")) == exp["active_lead_count"]
    if "active_award_or_contract_count" in exp:
        ac_cnt = sum(1 for r in proj_active if r.get("stage") in ("award", "contract"))
        assert ac_cnt == exp["active_award_or_contract_count"]
    if "active_budget_row_count" in exp:
        assert len(budget_active) == exp["active_budget_row_count"]


def _max_if_elif_chain_branches(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count maximum `if/elif/...` chain length inside a single function (excluding nested defs)."""
    chained_elifs: set[int] = set()
    max_branches = 0

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        nonlocal max_branches
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If) and id(stmt) not in chained_elifs:
                branches = 1
                cur = stmt
                while len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                    nxt = cur.orelse[0]
                    chained_elifs.add(id(nxt))
                    branches += 1
                    cur = nxt
                if cur.orelse:
                    branches += 1
                max_branches = max(max_branches, branches)
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if hasattr(child, "body") and isinstance(getattr(child, "body"), list):
                    _walk_stmts(getattr(child, "body"))
                if hasattr(child, "orelse") and isinstance(getattr(child, "orelse"), list):
                    _walk_stmts(getattr(child, "orelse"))

    _walk_stmts(func_node.body)
    return max_branches


def test_gof_pattern_architecture_and_complexity_ratchet() -> None:
    """Enforce hard LOC & `if/elif` branch ceilings so procedural monoliths can never creep back."""
    entry_ceilings: dict[tuple[str, str], tuple[int, int]] = {
        ("award_lines.py", "extract_award_lines"): (110, 3),
        ("award_lines.py", "stage_for_notice_type"): (20, 2),
        ("project_ledger_reducer.py", "reduce"): (60, 2),
        ("project_ledger_reducer.py", "apply_reduced_project_to_award_lines"): (45, 2),
    }
    pattern_modules: dict[str, tuple[int, int]] = {
        "stage_classification.py": (90, 5),
        "line_extraction_strategies.py": (130, 6),
        "ledger_reduction_phases.py": (135, 6),
        "line_activity_policies.py": (130, 6),
        "award_lines.py": (165, 6),
        "project_ledger_reducer.py": (210, 6),
    }

    for (fname, fn_name), (max_loc, max_chain) in entry_ceilings.items():
        tree = ast.parse((_DOMAIN_DIR / fname).read_text(encoding="utf-8"), filename=fname)
        matches = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == fn_name
        ]
        assert matches, f"Missing {fn_name} in {fname}"
        for node in matches:
            loc = (node.end_lineno or node.lineno) - node.lineno + 1
            chain = _max_if_elif_chain_branches(node)
            assert loc <= max_loc, f"{fname}:{fn_name} grew to {loc} LOC (ceiling {max_loc})"
            assert chain <= max_chain, f"{fname}:{fn_name} has {chain}-branch if/elif chain (ceiling {max_chain})"

    for fname, (max_fn_loc, max_fn_chain) in pattern_modules.items():
        fpath = _DOMAIN_DIR / fname
        assert fpath.exists(), f"Missing pattern module {fname}"
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                loc = (node.end_lineno or node.lineno) - node.lineno + 1
                chain = _max_if_elif_chain_branches(node)
                assert loc <= max_fn_loc, (
                    f"{fname}:{node.name} is {loc} LOC (max {max_fn_loc}); split into a dedicated Strategy/Policy"
                )
                assert chain <= max_fn_chain, (
                    f"{fname}:{node.name} has {chain}-branch if/elif chain (max {max_fn_chain}); use Factory/Table dispatch"
                )


def test_zero_production_callers_of_legacy_line_activity() -> None:
    """Ensure deprecated `legacy_line_activity` / `resolve_cluster_line_activity` has ZERO callers in production src/."""
    repo_root = _TESTS_DIR.parents[3]
    src_roots = [
        *repo_root.glob("data/**/src"),
        *repo_root.glob("packs/**/src"),
    ]
    violations: list[str] = []
    for sroot in src_roots:
        for py_path in sroot.rglob("*.py"):
            if py_path.name == "legacy_line_activity.py":
                continue
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    if fn_name == "resolve_cluster_line_activity":
                        violations.append(f"{py_path.relative_to(repo_root)}:{node.lineno} calls resolve_cluster_line_activity")
                elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("legacy_line_activity"):
                    if py_path.name != "award_lines.py" or py_path.parent != _DOMAIN_DIR:
                        violations.append(f"{py_path.relative_to(repo_root)}:{node.lineno} imports legacy_line_activity")
    assert not violations, f"Deprecated legacy_line_activity leaked into production src/: {violations}"


def test_resolve_post_award_reopened_stage_facade() -> None:
    """Verify public `resolve_post_award_reopened_stage` facade executes cleanly without private cross-module imports."""
    from miaoqia.domain_intelligence.application.award_lines import resolve_post_award_reopened_stage

    award_fact = _inflate_notice_spec({
        "id": "ntc_01F3REOPEN0000000000000001",
        "source_id": "ccgp-central",
        "notice_type": "award",
        "title": "某医院设备采购中标公告",
        "published_at": "2026-10-01T02:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司"}, "price": "1000000.00"}]}],
    })
    rebid_fact = _inflate_notice_spec({
        "id": "ntc_01F3REOPEN0000000000000002",
        "source_id": "ccgp-central",
        "notice_type": "tender",
        "title": "某医院设备采购（二次）公开招标公告",
        "published_at": "2026-10-20T02:00:00Z",
        "lots": [{"lot_key": "1", "budget": "1200000.00"}],
    })
    assert resolve_post_award_reopened_stage("awarded", [award_fact], "pcl_reopen_1") is None
    assert resolve_post_award_reopened_stage("awarded", [award_fact, rebid_fact], "pcl_reopen_2") == "announced"


def test_partial_contract_residual_and_shared_consortium_member_conservation() -> None:
    """Verify LAW-09 parity on partial-contract residuals and distinct consortium contracts sharing one member."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    # 1. Multi-winner award (1,765,500 = 1,192,000 + 573,500) + single contract (573,500) -> residual 1,192,000 conserved
    aw_fact = _inflate_notice_spec({
        "id": "ntc_01F3PARTIAL000000000000001",
        "source_id": "ccgp-dl",
        "notice_type": "award",
        "title": "某学院中央奖补资金采购项目中标结果公告",
        "published_at": "2026-11-12T00:00:00Z",
        "award_amount": "1765500.00",
        "lots": [{
            "lot_key": "1",
            "award_amount": "1765500.00",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司"}, "price": "1765500.00"},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙书店有限公司"}, "price": "573500.00"},
            ],
        }],
    })
    ctr_fact = _inflate_notice_spec({
        "id": "ntc_01F3PARTIAL000000000000002",
        "source_id": "ccgp-dl",
        "notice_type": "contract",
        "title": "某学院中央奖补资金采购项目合同公告",
        "published_at": "2026-12-09T00:00:00Z",
        "contract": {"amount": "573500.00", "supplier": {"name_raw": "乙书店有限公司"}},
        "lots": [{"lot_key": "1"}],
    })
    facts_p = [aw_fact, ctr_fact]
    recs_p = [notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"]) for f in facts_p]
    lines_p = [r for f in facts_p for r in extract_award_lines(f, source_id=f["source_id"], cluster_id="pcl_partial_1")]
    red_p = ProjectLedgerReducer().reduce("pcl_partial_1", recs_p)
    res_p = apply_reduced_project_to_award_lines(red_p, lines_p)
    act_sum_p = sum(
        (Decimal(str(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or "0")) for r in res_p if r["is_project_active"]),
        Decimal("0.00"),
    )
    body_p = _build_project_body(facts_p, "pp_01F3PARTIAL000000000000001")
    assert red_p.award_amount_cny == Decimal("1765500.00")
    assert act_sum_p == Decimal("1765500.00")
    assert Decimal(body_p["award_amount"]["value"]) == Decimal("1765500.00")

    # 2. Two distinct contracts (600,000 each) with different consortiums sharing one member (甲研究院)
    c1_fact = _inflate_notice_spec({
        "id": "ntc_01F3CONSK00000000000000001",
        "source_id": "ccgp-zj",
        "notice_type": "contract",
        "title": "标准化战略重大项目辅助服务合同公告",
        "published_at": "2026-12-09T01:00:00Z",
        "contract": {"contract_code": "ZJ-CTR-01", "amount": "600000.00", "supplier": {"name_raw": "乙大学,甲研究院"}},
        "lots": [{"lot_key": "1"}],
    })
    c2_fact = _inflate_notice_spec({
        "id": "ntc_01F3CONSK00000000000000002",
        "source_id": "ccgp-zj",
        "notice_type": "contract",
        "title": "标准化战略重大项目辅助服务合同公告",
        "published_at": "2026-12-10T01:00:00Z",
        "contract": {"contract_code": "ZJ-CTR-02", "amount": "600000.00", "supplier": {"name_raw": "甲研究院,丙协会"}},
        "lots": [{"lot_key": "1"}],
    })
    facts_c = [c1_fact, c2_fact]
    recs_c = [notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"]) for f in facts_c]
    lines_c = [r for f in facts_c for r in extract_award_lines(f, source_id=f["source_id"], cluster_id="pcl_consk_1")]
    red_c = ProjectLedgerReducer().reduce("pcl_consk_1", recs_c)
    res_c = apply_reduced_project_to_award_lines(red_c, lines_c)
    act_sum_c = sum(
        (Decimal(str(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or "0")) for r in res_c if r["is_project_active"]),
        Decimal("0.00"),
    )
    assert red_c.award_amount_cny == Decimal("1200000.00")
    assert act_sum_c == Decimal("1200000.00")

    # 3. Flattened multi-winner summary notice (4 winners = 34,932,500) + dedicated lot-2 notice (8,469,500) -> aw_cover trims suppressed duplicate share
    lot2_first = _inflate_notice_spec({
        "id": "ntc_01F3FLATSUM00000000000001",
        "source_id": "ccgp-nj",
        "notice_type": "award",
        "title": "医疗设备集中采购中标公告采购包2",
        "published_at": "2026-12-03T04:32:00Z",
        "lots": [{"lot_key": "2", "bid_results": [{"stage": "award", "is_winner": True, "bidder": {"name_raw": "丁国际工程公司"}, "price": "8469500.00"}]}],
    })
    flat_second = _inflate_notice_spec({
        "id": "ntc_01F3FLATSUM00000000000002",
        "source_id": "ccgp-nj",
        "notice_type": "award",
        "title": "医疗设备集中采购中标公告采购包1",
        "published_at": "2026-12-03T00:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲医健园公司"}, "price": "10590000.00"},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "丁国际工程公司"}, "price": "8469500.00"},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙赛诺医疗公司"}, "price": "8360000.00"},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "丙苏豪科技公司"}, "price": "7513000.00"},
            ],
        }],
    })
    facts_f = [lot2_first, flat_second]
    recs_f = [notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"]) for f in facts_f]
    lines_f = [r for f in facts_f for r in extract_award_lines(f, source_id=f["source_id"], cluster_id="pcl_flatsum_1")]
    red_f = ProjectLedgerReducer().reduce("pcl_flatsum_1", recs_f)
    res_f = apply_reduced_project_to_award_lines(red_f, lines_f)
    act_sum_f = sum(
        (Decimal(str(r.get("pro_rata_amount_cny") or r.get("effective_amount_cny") or "0")) for r in res_f if r["is_project_active"]),
        Decimal("0.00"),
    )
    body_f = _build_project_body(facts_f, "pp_01F3FLATSUM00000000000001")
    assert red_f.award_amount_cny == Decimal("34932500.00")
    assert act_sum_f == Decimal("34932500.00")
    assert Decimal(body_f["award_amount"]["value"]) == Decimal("34932500.00")


def test_post_award_sibling_candidate_does_not_regress_project_stage() -> None:
    """Verify LAW-05 parity: a post-award candidate notice (with no later tender) keeps project stage `awarded`."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    t_fact = _inflate_notice_spec({
        "id": "ntc_01F3SIBCAND000000000000001",
        "source_id": "ggzy-gov",
        "notice_type": "tender",
        "title": "某供电局配网设备材料7个标的框架公开招标公告",
        "published_at": "2026-11-09T11:50:00Z",
        "lots": [{"lot_key": str(i), "budget": "1000000.00"} for i in range(1, 5)],
    })
    c1_fact = _inflate_notice_spec({
        "id": "ntc_01F3SIBCAND000000000000002",
        "source_id": "csg-bidding",
        "notice_type": "candidate",
        "title": "某供电局配网设备材料（标的3、4）中标公示",
        "published_at": "2026-12-10T16:00:00Z",
        "lots": [
            {"lot_key": "标的3", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "甲通信公司"}}]},
            {"lot_key": "标的4", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "乙塑胶公司"}}]},
        ],
    })
    aw_fact = _inflate_notice_spec({
        "id": "ntc_01F3SIBCAND000000000000003",
        "source_id": "csg-bidding",
        "notice_type": "award",
        "title": "某供电局配网设备材料框架公开招标中标公告",
        "published_at": "2026-12-16T16:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲通信公司"}},
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙塑胶公司"}},
            ],
        }],
    })
    c2_fact = _inflate_notice_spec({
        "id": "ntc_01F3SIBCAND000000000000004",
        "source_id": "csg-bidding",
        "notice_type": "candidate",
        "title": "某供电局配网设备材料框架公开招标中标公示",
        "published_at": "2026-12-22T16:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "丙电气公司"}}]}],
    })
    facts = [t_fact, c1_fact, aw_fact, c2_fact]
    recs = [notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"]) for f in facts]
    red = ProjectLedgerReducer().reduce("pcl_sibcand_1", recs)
    body = _build_project_body(facts, "pp_01F3SIBCAND000000000000001")
    assert red.stage == "awarded"
    assert body["stage"] == "awarded"



