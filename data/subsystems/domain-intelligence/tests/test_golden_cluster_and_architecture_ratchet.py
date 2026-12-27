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
    """Ensure deprecated `legacy_line_activity` is physically absent from production src/ and has ZERO callers."""
    assert not (_DOMAIN_DIR / "legacy_line_activity.py").exists(), "legacy_line_activity.py must be deleted from production src/"
    repo_root = _TESTS_DIR.parents[3]
    src_roots = [
        *repo_root.glob("data/**/src"),
        *repo_root.glob("packs/**/src"),
    ]
    violations: list[str] = []
    for sroot in src_roots:
        for py_path in sroot.rglob("*.py"):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    if fn_name == "resolve_cluster_line_activity":
                        violations.append(f"{py_path.relative_to(repo_root)}:{node.lineno} calls resolve_cluster_line_activity")
                elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("legacy_line_activity"):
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


def test_stage_f4_consortium_norm_rebid_quarantine_orphan_org_and_sku() -> None:
    """Regression ratchet for Stage F4: LAW-04g consortium norm, intervening rebid quarantine, non-empty cluster, lot_total parity, org junk, tiny awards & SKU synonyms."""
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.line_activity_policies import NonEmptyClusterActivityPolicy
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import ReducedProject
    from miaoqia.runtime_data.quality_common import is_junk_procurement_org
    from miaoqia.sdk import canon as _canon

    # 1. Consortium uniform consortium_size & sole lead (LAW-04g)
    raw_cons = [
        {"line_id": "awl_1", "fact_id": "ntc_01F4CONS1", "source_id": "s", "notice_type": "award", "stage": "award",
         "lot_key_norm": "1", "winner_name": "中铁二十三局集团有限公司", "consortium_size": 3, "is_lead": True,
         "winner_role": "winner", "allocation_method": "consortium_pro_rata", "full_lot_award_cny": "3000.00",
         "pro_rata_amount_cny": "1000.00", "effective_amount_cny": "1000.00", "published_at": "2026-12-01T00:00:00Z"},
        {"line_id": "awl_2", "fact_id": "ntc_01F4CONS1", "source_id": "s", "notice_type": "award", "stage": "award",
         "lot_key_norm": "1", "winner_name": "中建港航局集团有限公司", "consortium_size": 3, "is_lead": False,
         "winner_role": "consortium_member", "allocation_method": "consortium_pro_rata", "full_lot_award_cny": "3000.00",
         "pro_rata_amount_cny": "1000.00", "effective_amount_cny": "1000.00", "published_at": "2026-12-01T00:00:00Z"},
        {"line_id": "awl_3", "fact_id": "ntc_01F4CONS1", "source_id": "s", "notice_type": "award", "stage": "award",
         "lot_key_norm": "1", "winner_name": "机械工业第六设计研究院有限公司", "consortium_size": 1, "is_lead": True,
         "winner_role": "winner", "allocation_method": "consortium_pro_rata", "full_lot_award_cny": "3000.00",
         "pro_rata_amount_cny": "1000.00", "effective_amount_cny": "1000.00", "published_at": "2026-12-01T00:00:00Z"},
    ]
    red_cons = ReducedProject(
        cluster_id="pcl_f4_cons",
        member_fids=["ntc_01F4CONS1"],
        atomic_basis=["L1"],
        stage="awarded",
        budget_cny=None,
        max_price_cny=None,
        award_amount_cny=Decimal("3000.00"),
        lot_statuses={"L1": "awarded"},
        active_winner_lines=[
            {"fid": "ntc_01F4CONS1", "lk": "L1", "stage": "award", "wk": "", "wn": "中铁二十三局集团有限公司", "pr": "1000.00", "fl": "3000.00", "am": "consortium_pro_rata", "csz": 3, "lead": True},
            {"fid": "ntc_01F4CONS1", "lk": "L1", "stage": "award", "wk": "", "wn": "中建港航局集团有限公司", "pr": "1000.00", "fl": "3000.00", "am": "consortium_pro_rata", "csz": 3, "lead": False},
            {"fid": "ntc_01F4CONS1", "lk": "L1", "stage": "award", "wk": "", "wn": "机械工业第六设计研究院有限公司", "pr": "1000.00", "fl": "3000.00", "am": "consortium_pro_rata", "csz": 1, "lead": True},
        ],
        budget_cover=[],
        max_price_cover=[],
        award_cover=[(["L1"], "3000.00", "ntc_01F4CONS1")],
        cell_lot_keys={},
    )
    res_cons = apply_reduced_project_to_award_lines(red_cons, raw_cons)
    assert all(r["consortium_size"] == 3 for r in res_cons)
    assert sum(1 for r in res_cons if r["is_lead"]) == 1
    assert next(r for r in res_cons if "第六设计研究院" in r["winner_name"])["winner_role"] == "consortium_member"

    # 2. Intervening rebid candidate + identical title re-award must NOT sum into 2x (p:L1:1 + p:L1:2)
    aw1 = _inflate_notice_spec({
        "id": "ntc_01F4XZ00000000000000000001", "source_id": "xuzhou-ggzy", "notice_type": "award",
        "title": "某市中心医院集团康复医院新院建设项目施工中标结果公告", "published_at": "2026-11-09T02:00:00Z",
        "award_amount": "276222484.25",
        "lots": [{"lot_key": "1", "award_amount": "276222484.25", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲建工有限公司"},
             "consortium_members": [{"name_raw": "乙建筑有限公司"}], "price": "276222484.25"},
        ]}],
    })
    rebid_c = _inflate_notice_spec({
        "id": "ntc_01F4XZ00000000000000000002", "source_id": "xuzhou-ggzy", "notice_type": "candidate",
        "title": "某市中心医院集团康复医院新院建设项目施工中标候选人公示第2次", "published_at": "2026-12-15T02:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "bidder": {"name_raw": "丙建工有限公司"}},
        ]}],
    })
    aw2 = _inflate_notice_spec({
        "id": "ntc_01F4XZ00000000000000000003", "source_id": "xuzhou-ggzy", "notice_type": "award",
        "title": "某市中心医院集团康复医院新院建设项目施工中标结果公告", "published_at": "2026-12-22T02:00:00Z",
        "award_amount": "275282025.25",
        "lots": [{"lot_key": "1", "award_amount": "275282025.25", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": {"name_raw": "丙建工有限公司"},
             "consortium_members": [{"name_raw": "丁建筑有限公司"}], "price": "275282025.25"},
        ]}],
    })
    recs_xz = [notice_fact_to_ledger_record(f["id"], f["source_id"], f, observed_at=f["observed_at"]) for f in (aw1, rebid_c, aw2)]
    red_xz = ProjectLedgerReducer().reduce("pcl_f4_xz", recs_xz)
    assert red_xz.award_amount_cny == Decimal("275282025.25")

    # 3. NonEmptyClusterActivityPolicy guarantees awarded cluster with empty active_winner_lines keeps >=1 active row
    red_empty = ReducedProject(
        cluster_id="pcl_f4_emp",
        member_fids=["ntc_e1"],
        atomic_basis=["L1"],
        stage="awarded",
        budget_cny=None,
        max_price_cny=None,
        award_amount_cny=None,
        lot_statuses={"L1": "awarded"},
        active_winner_lines=[],
        budget_cover=[],
        max_price_cover=[],
        award_cover=[],
        cell_lot_keys={},
    )
    rows_emp = [
        {"line_id": "awl_e1", "fact_id": "ntc_e1", "source_id": "s", "notice_type": "award", "stage": "award",
         "lot_key_norm": "1", "winner_name": "某设计院有限公司", "published_at": "2026-12-01T00:00:00Z"},
    ]
    res_emp = apply_reduced_project_to_award_lines(red_empty, rows_emp)
    assert any(r["is_project_active"] for r in res_emp)
    assert NonEmptyClusterActivityPolicy is not None

    # 4. Org junk & hash stripping + genuine agency preservation
    assert _canon.clean_org_name("#中铁十四局集团有限公司#") == "中铁十四局集团有限公司"
    assert _canon.clean_org_name("#招标人名称#") == ""
    assert is_junk_procurement_org("完全响应招标文件")
    assert is_junk_procurement_org("核心交换机")
    assert is_junk_procurement_org("文件售价(元)")
    assert not is_junk_procurement_org("深圳市光明区建筑工务署")
    assert not is_junk_procurement_org("Elsevier B.V.")

    # 5. Medical taxonomy excludes sterilant / disinfectant from medical_equipment
    assert "medical_equipment" not in _canon.reconcile_notice_categories(
        ["medical_equipment"], "某中医院内镜灭菌剂中标(成交)结果公告", procurement_category="goods"
    )

    # 6. SKU synonym expansion in _build_award_item_where
    sql_mri, params_mri = Queries._build_award_item_where(query="MRI")
    assert "q_syn_0" in params_mri and "磁共振" in params_mri["q_syn_0"] and "q_syn_0" in sql_mri
    sql_nb, params_nb = Queries._build_award_item_where(query="笔记本")
    assert "q_syn_0" in params_nb and "便携式计算机" in params_nb["q_syn_0"] and "q_syn_0" in sql_nb

    # 7. Non-e-mall < 1000 unit-rate award suppressed vs e-mall small order preserved
    tiny_non_emall = _inflate_notice_spec({
        "id": "ntc_01F4TINY1", "source_id": "s", "notice_type": "award",
        "title": "某市不动产登记档案数字化项目成交公告", "published_at": "2026-12-01T00:00:00Z",
        "award_amount": "0.48",
        "lots": [{"lot_key": "1", "award_amount": "0.48", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司"}, "price": "0.48", "price_kind": "total"},
        ]}],
    })
    tiny_emall = _inflate_notice_spec({
        "id": "ntc_01F4TINY2", "source_id": "s", "notice_type": "award",
        "title": "某单位关于交换机的网上超市采购项目成交公告", "published_at": "2026-12-01T00:00:00Z",
        "award_amount": "200.00",
        "lots": [{"lot_key": "1", "award_amount": "200.00", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙公司"}, "price": "200.00", "price_kind": "total"},
        ]}],
    })
    lines_ne = extract_award_lines(tiny_non_emall, source_id="s", cluster_id="pcl_t1")
    assert all(r["effective_amount_cny"] is None for r in lines_ne)
    lines_em = extract_award_lines(tiny_emall, source_id="s", cluster_id="pcl_t2")
    assert lines_em[0]["effective_amount_cny"] == Decimal("200.00")


def test_stage_f4_works_renorm_and_multilot_award_conservation() -> None:
    """Verify post-category works->services renorm and exact multi-lot award_amount conservation."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.domain_intelligence.domain.notice_projection import (
        extract_notice_current,
        extract_search_metadata_fields,
    )

    # 1. works -> services re-normalization once reconcile_notice_categories infers consulting_design
    works_fact = _inflate_notice_spec({
        "id": "ntc_01F4WL00000000000000000001",
        "source_id": "s",
        "notice_type": "failure",
        "title": "关于深汕合作区智慧交通提升工程项目第三方测评服务的采购失败公告",
        "published_at": "2026-12-01T00:00:00Z",
    })
    works_fact["version"] = 1
    works_fact["procurement_category"] = "works"
    works_fact["subject_categories"] = [{"category": {"code": "consulting_design"}}]
    meta = extract_search_metadata_fields(works_fact, source_id="s")
    cur = extract_notice_current(works_fact, source_id="s")
    assert "consulting_design" in (meta.get("categories") or [])
    assert meta.get("procurement_category") == "services"
    assert cur.get("procurement_category") == "services"

    # 2. _build_project_body aligns top-level award_amount to exact sum(lots[].award_amount) when <1% drift exists
    aw_fact = _inflate_notice_spec({
        "id": "ntc_01F4ML00000000000000000001",
        "source_id": "s",
        "notice_type": "award",
        "title": "某单位双标段设备采购中标公告",
        "published_at": "2026-12-10T02:00:00Z",
        "award_amount": "4255014.00",
        "lots": [
            {
                "lot_key": "1",
                "award_amount": "2000000.00",
                "bid_results": [
                    {"stage": "award", "is_winner": True, "bidder": {"name_raw": "甲公司"}, "price": "2000000.00"},
                ],
            },
            {
                "lot_key": "2",
                "award_amount": "2254964.00",
                "bid_results": [
                    {"stage": "award", "is_winner": True, "bidder": {"name_raw": "乙公司"}, "price": "2254964.00"},
                ],
            },
        ],
    })
    aw_fact["version"] = 1
    body = _build_project_body([aw_fact], "pp_01F4ML00000000000000000001")
    assert body["stage"] == "awarded"
    lot_sum = sum((Decimal(str(lt["award_amount"]["value"])) for lt in body["lots"]), Decimal(0))
    pp_aw = Decimal(str(body["award_amount"]["value"]))
    assert lot_sum == Decimal("4254964.00")
    assert abs(pp_aw - lot_sum) <= Decimal("0.01")


def test_shared_he_buyer_witness() -> None:
    from miaoqia.domain_intelligence.application.clusters import _shared_he_buyer_witness

    row_a = [
        {"code_high_entropy": True, "code_norm": "E4512002876004242", "buyer_equiv_key": "name:某投资公司"},
        {"code_high_entropy": False, "code_norm": None, "buyer_equiv_key": "name:某旧名公司"},
    ]
    row_b = [{"code_high_entropy": True, "code_norm": "E4512002876004242", "buyer_equiv_key": "name:某投资公司"}]
    assert _shared_he_buyer_witness(row_a, row_b) is True
    assert _shared_he_buyer_witness(row_a, [{"code_high_entropy": True, "code_norm": "E4512002876009999", "buyer_equiv_key": "name:某投资公司"}]) is False
    assert _shared_he_buyer_witness(row_a, [{"code_high_entropy": True, "code_norm": "E4512002876004242", "buyer_equiv_key": "name:另一家公司"}]) is False
    assert _shared_he_buyer_witness(row_a, [{"code_high_entropy": True, "code_norm": "SHORT1", "buyer_equiv_key": "name:某投资公司"}]) is False


def test_stage_f4_sku_word_boundary_and_consortium_lead_budget() -> None:
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.line_activity_policies import (
        ConsortiumShareConservationPolicy,
        LineActivityContext,
    )

    # 1. CT and 磁共振 must NOT emit ILIKE for short ASCII acronyms (preserves word boundary)
    sql_ct, params_ct = Queries._build_award_item_where(query="CT")
    assert "ILIKE :q_syn_0" in sql_ct and params_ct["q_syn_0"] == "%计算机断层%"
    assert "q_syn_1" not in params_ct
    assert "~* :q_re" in sql_ct

    sql_mri_zh, params_mri_zh = Queries._build_award_item_where(query="磁共振")
    assert "q_syn_0" in params_mri_zh and "[^A-Za-z0-9_-]" in params_mri_zh["q_syn_0"]
    assert "~* :q_syn_0" in sql_mri_zh
    assert "ILIKE :q_syn_0" not in sql_mri_zh

    # 2. ConsortiumShareConservationPolicy migrates budget/max_price to sole lead & clears non-leads
    rows = [
        {
            "line_id": "awl_1", "fact_id": "ntc_1", "source_id": "s", "notice_type": "award",
            "stage": "award", "lot_key_norm": "1", "winner_name": "牵头方", "is_lead": True,
            "is_project_active": True, "is_content_dup": False, "consortium_size": 2,
            "allocation_method": "consortium_pro_rata", "budget_cny": None, "max_price_cny": None,
            "lot_amount_cny": Decimal("2000000"), "full_lot_award_cny": Decimal("2000000"),
            "pro_rata_amount_cny": Decimal("1000000"),
        },
        {
            "line_id": "awl_2", "fact_id": "ntc_1", "source_id": "s", "notice_type": "award",
            "stage": "award", "lot_key_norm": "1", "winner_name": "成员方", "is_lead": False,
            "is_project_active": True, "is_content_dup": False, "consortium_size": 2,
            "allocation_method": "consortium_pro_rata", "budget_cny": Decimal("2000000"),
            "max_price_cny": Decimal("1900000"), "lot_amount_cny": Decimal("2000000"),
            "full_lot_award_cny": Decimal("2000000"), "pro_rata_amount_cny": Decimal("1000000"),
        },
    ]
    ctx = LineActivityContext(
        reduced=None,
        out=rows,
        excluded_sources=frozenset(),
        reopened_stage=None,
        cluster_uscc_map={},
        canonical_db_lot_key=lambda k: str(k or "1"),
        row_winner_key_fn=lambda r, _u=None: str(r.get("winner_name") or ""),
        row_winner_norm_name_fn=lambda r: str(r.get("winner_name") or ""),
        row_has_valid_amount_fn=lambda r, *_ks: None,
        split_dec_fn=lambda d, n: [d / n] * n,
        projection_rule_ver="test",
    )
    ctx.usable_idxs = [0, 1]
    ctx.by_fid["ntc_1"] = [0, 1]
    ctx.activated_idxs = {0, 1}
    ConsortiumShareConservationPolicy().apply(ctx)
    lead = next(r for r in ctx.out if r["is_lead"])
    non_lead = next(r for r in ctx.out if not r["is_lead"])
    assert lead["budget_cny"] == Decimal("2000000")
    assert lead["max_price_cny"] == Decimal("1900000")
    assert non_lead["budget_cny"] is None
    assert non_lead["max_price_cny"] is None


def test_stage_f45_p0_p1_p2_structural_guards() -> None:
    """Verify Stage F4.5 guards: org prefix junk, paren unit-rate, portal test stub, hybrid consortium, multi-token SKU, partial-lot award."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.notice_projection import _cny_decimal, is_empty_portal_test_stub
    from miaoqia.runtime_data.quality_common import is_junk_procurement_org
    from miaoqia.sdk import canon

    # P2-5: 对项目 rejected symmetrically without hurting real orgs
    assert canon.is_junk_org("对项目") is True
    assert canon.clean_org_name("对项目") == ""
    assert is_junk_procurement_org("对项目") is True
    assert canon.is_junk_org("对外经济贸易大学") is False

    # P1-1: parenthesized currency unit-rate rejected
    assert _cny_decimal({"raw": "投标单价（人民币）：115（元）", "value": "115", "currency": "CNY"}) is None
    assert _cny_decimal({"raw": "115万元", "value": "1150000", "currency": "CNY"}) == Decimal("1150000")

    # P1-2: literal empty portal QA test stubs only
    assert is_empty_portal_test_stub("测试任务01") is True
    assert is_empty_portal_test_stub("中南招标测试") is True
    assert is_empty_portal_test_stub("【测试数据】1204测试项目请勿点击") is True
    assert is_empty_portal_test_stub("四川测试项目-水利监理-20261119招标公告") is True
    assert is_empty_portal_test_stub("软件性能测试服务采购") is False
    assert is_empty_portal_test_stub("测试任务01", buyer_name="某单位") is False
    assert is_empty_portal_test_stub("测试任务01", budget_cny=Decimal("10000")) is False

    # P2-1: hybrid multi-winner + consortium single-lot notice keeps solo co-winner distinct
    hybrid = _inflate_notice_spec({
        "id": "ntc_01F45HYBRID000000000000001",
        "source_id": "beijing-ggzy",
        "notice_type": "award",
        "title": "某区政府法律顾问服务成交公告",
        "published_at": "2026-12-20T02:00:00Z",
        "budget": "2000000",
        "lots": [{
            "lot_key": "1",
            "budget": "2000000",
            "bid_results": [
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": "200000",
                 "bidder": {"name_raw": "北京青葵律师事务所、北京市中伦文德律师事务所"}},
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": "200000",
                 "bidder": {"name_raw": "北京观韬律师事务所", "uscc": "31110000400841036J"}},
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": "2000000",
                 "bidder": {"name_raw": "北京市三维律师事务所、北京市中迈律师事务所、北京市炜衡律师事务所"}},
            ],
        }],
    })
    al_rows = extract_award_lines(hybrid, source_id="beijing-ggzy", cluster_id="pcl_f45_hybrid")
    rec = notice_fact_to_ledger_record("ntc_01F45HYBRID000000000000001", "beijing-ggzy", hybrid)
    red = ProjectLedgerReducer().reduce("pcl_f45_hybrid", [rec])
    res_rows = apply_reduced_project_to_award_lines(red, al_rows)
    act = [r for r in res_rows if r["is_project_active"]]
    assert len(act) == 6
    assert sum(r["pro_rata_amount_cny"] for r in act) == Decimal("2400000.00")
    for r in act:
        assert not _BANNED_LOT_KEY_RE.search(str(r.get("lot_key_norm") or ""))
    solo = [r for r in act if r["winner_name"] == "北京观韬律师事务所"]
    assert len(solo) == 1
    assert solo[0]["lot_key_norm"] == "1::b2"
    assert solo[0]["consortium_size"] == 1
    assert solo[0]["winner_role"] == "winner"
    assert solo[0]["allocation_method"] == "lot_total"
    assert solo[0]["pro_rata_amount_cny"] == Decimal("200000.00")
    assert sorted(r["lot_key_norm"] for r in act) == ["1::b1", "1::b1", "1::b2", "1::b3", "1::b3", "1::b3"]
    assert sum(1 for r in res_rows if r.get("budget_cny") is not None and not r.get("is_lead")) == 0
    assert sum(1 for r in res_rows if r.get("budget_cny") is not None) == 1

    # P2-2: multi-token SKU query ANDs independent predicates with short-acronym boundary
    sql_bm, params_bm = Queries._build_award_item_where(query="贝克曼 DXC700AU")
    assert "q_t0_pat" in params_bm and params_bm["q_t0_pat"] == "%贝克曼%"
    assert "q_t1_pat" in params_bm and params_bm["q_t1_pat"] == "%DXC700AU%"
    assert " AND " in sql_bm

    sql_uc, params_uc = Queries._build_award_item_where(query="联影 CT")
    assert "q_t0_pat" in params_uc and params_uc["q_t0_pat"] == "%联影%"
    assert "q_t1_re" in params_uc and "[^A-Za-z0-9_-]" in params_uc["q_t1_re"]
    assert "~* :q_t1_re" in sql_uc

    # P2-3: partial-lot award_amount never shrinks a higher unpartitioned award cover
    ev = {"evidence_ref": "ev_01HZYXWVUTSRQPONMLKJIHGFED", "method": "rule", "confidence": 0.95, "extractor": "test@1"}
    m_all_priced = {
        "id": "ntc_01F45ALLPRICED000000000001", "version": 1, "source_id": "s", "notice_type": "award",
        "title": {"value": "双标段测试项目", "prov": ev}, "published_at": {"value": "2026-12-10T01:00:00Z", "prov": ev},
        "observed_at": "2026-12-10T01:00:00Z", "recorded_at": "2026-12-10T01:00:00Z",
        "lots": [
            {"lot_key": "1", "status": "awarded", "award_amount": {"value": "2000000", "currency": "CNY", "prov": ev}},
            {"lot_key": "2", "status": "awarded", "award_amount": {"value": "1000000", "currency": "CNY", "prov": ev}},
        ],
    }
    body_all = _build_project_body([m_all_priced], None)
    assert Decimal(str(body_all["award_amount"]["value"])) == Decimal("3000000")
    m_partial_with_ctr = [
        {
            "id": "ntc_01F45PARTIAL00000000000001", "version": 1, "source_id": "s", "notice_type": "award",
            "title": {"value": "多标段测试项目", "prov": ev}, "published_at": {"value": "2026-12-10T01:00:00Z", "prov": ev},
            "observed_at": "2026-12-10T01:00:00Z", "recorded_at": "2026-12-10T01:00:00Z",
            "award_amount": {"value": "5000000", "currency": "CNY", "raw": "500万元", "prov": ev},
            "lots": [
                {"lot_key": "1", "status": "awarded", "award_amount": {"value": "2000000", "currency": "CNY", "prov": ev}},
                {"lot_key": "2", "status": "awarded", "award_amount": {"value": "1000000", "currency": "CNY", "prov": ev}},
                {"lot_key": "3", "status": "awarded"},
            ],
        },
    ]
    body_partial = _build_project_body(m_partial_with_ctr, None)
    assert Decimal(str(body_partial["award_amount"]["value"])) == Decimal("5000000")


def test_stage_f5_ws1_money_sanity_and_left_boundary_guards() -> None:
    """Verify Stage F5 WS1 MoneySanityPolicy, numeric left-boundary quote guard, and bid_opening fallback."""
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.domain.award_item_quotes import build_item_quote_row
    from miaoqia.domain_intelligence.domain.notice_projection import (
        _derive_award_amount_cny,
        derive_project_effective_deadlines,
    )
    from miaoqia.sdk.canon.amount_policy import PARENT_OVERVIEW_CONTRACT_RE
    from miaoqia.sdk.document import Document
    from miaoqia.sdk.extraction import verify_quote_span
    from miaoqia.sdk.testing import html_to_document

    # 1. Numeric left-boundary quote verification rejects leading-digit truncation ("14.946亿元" -> "4.946亿元")
    doc_inv = Document(html_to_document("<p>项目估算总投资14.946亿元，计划工期730日历天</p>", "snp_01HZYXWVUTSRQPONMLKJIHGFED"))
    assert verify_quote_span(doc_inv, "4.946亿元", numeric_left_boundary=True) is None
    assert verify_quote_span(doc_inv, "14.946亿元", numeric_left_boundary=True) is not None
    assert PARENT_OVERVIEW_CONTRACT_RE.search("主线起讫里程K0+000~K48+200，全长48.2公里，合同工期36个月，签约合同价500000万元")

    # 2. ¥297 Hospital Water Supply Pump Room facility notice rejected across projection, award_lines, and reducer
    pump_ctr = _inflate_notice_spec({
        "id": "ntc_01F5PUMP00000000000000001",
        "source_id": "ccgp-local",
        "notice_type": "contract",
        "title": "某人民医院二次供水泵房设备维修改造工程合同公告",
        "published_at": "2026-12-10T02:00:00Z",
        "award_amount": "297.00",
        "contract": {"amount": "297.00", "supplier": {"name_raw": "某水务工程有限公司"}},
        "lots": [{"lot_key": "1"}],
    })
    assert _derive_award_amount_cny(pump_ctr) is None
    pump_lines = extract_award_lines(pump_ctr, source_id="ccgp-local", cluster_id="pcl_f5_pump")
    assert all(r["full_lot_award_cny"] is None and r["pro_rata_amount_cny"] is None for r in pump_lines)
    pump_rec = notice_fact_to_ledger_record("ntc_01F5PUMP00000000000000001", "ccgp-local", pump_ctr)
    assert pump_rec["aw"] is None and pump_rec["ctr"]["amt"] is None

    # 3. Unscaled works 10,000x unit mismatch rejected ("7856.32" vs 100M budget)
    unscaled_works = _inflate_notice_spec({
        "id": "ntc_01F5UNSCALED0000000000001",
        "source_id": "ggzy-local",
        "notice_type": "award",
        "procurement_category": "works",
        "title": "某市政道路及排水管网建设工程施工中标结果公告",
        "published_at": "2026-12-10T02:00:00Z",
        "budget": "100000000.00",
        "lots": [{
            "lot_key": "1",
            "budget": "100000000.00",
            "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "price": "7856.32", "bidder": {"name_raw": "某路桥建设有限公司"}}],
        }],
    })
    assert _derive_award_amount_cny(unscaled_works) is None

    # 4. Unsplit multi-lot title ("第1包、第2包、第3包") vs single-lot partial amount rejected
    unsplit_ml = _inflate_notice_spec({
        "id": "ntc_01F5UNSPLIT00000000000001",
        "source_id": "ccgp-local",
        "notice_type": "award",
        "title": "某中心医疗设备采购项目第1包、第2包、第3包中标公告",
        "published_at": "2026-12-10T02:00:00Z",
        "budget": "3600000.00",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "price": "450000.00", "bidder": {"name_raw": "某医疗器械有限公司"}}],
        }],
    })
    assert _derive_award_amount_cny(unsplit_ml) is None

    # 5. bid_opening conservative fallback when bid_submission is absent on solicitation notice
    ev = {"evidence_ref": "ev_01HZYXWVUTSRQPONMLKJIHGFED", "method": "rule", "confidence": 0.95, "extractor": "test@1"}
    open_only_tender = {
        "id": "ntc_01F5BIDOPEN00000000000001",
        "version": 1,
        "notice_type": "tender",
        "title": {"value": "某市智慧政务云平台采购项目公开招标公告", "prov": ev},
        "published_at": {"value": "2026-12-10T01:00:00Z", "prov": ev},
        "observed_at": "2026-12-10T01:00:00Z",
        "lots": [{
            "lot_key": "1",
            "deadlines": [{"type": "bid_opening", "at": {"value": "2026-12-30T01:30:00Z", "precision": "minute", "prov": ev}}],
        }],
    }
    ddls = derive_project_effective_deadlines("announced", [open_only_tender])
    assert ddls.get("bid_submission_at") == "2026-12-30T01:30:00Z"

    # 6. Discrete medical equipment unit inference ("台") when qty * unit_price == total_price without division
    quote_row = build_item_quote_row(
        item_dict={
            "name": {"value": "64排螺旋CT", "prov": ev},
            "brand": {"value": "United Imaging", "prov": ev},
            "model": {"value": "uCT 760", "prov": ev},
            "quantity": {"value": "2", "prov": ev},
            "unit_price": {"value": "4500000.00", "currency": "CNY", "prov": ev},
            "total_price": {"value": "9000000.00", "currency": "CNY", "prov": ev},
        },
        fact_id="ntc_01F5CTQUOTE00000000000001",
        fact_version=1,
        snapshot_ref="snp_01HZYXWVUTSRQPONMLKJIHGFED",
        revision_ref="exr_01HZYXWVUTSRQPONMLKJIHGFED",
        source_id="ccgp-guangxi",
        notice_type="award",
        project_id="pp_01F5CTQUOTE00000000000001",
        cluster_id="pcl_01F5CTQUOTE00000000000001",
        lot_key_norm="1",
        quote_source="body_item",
        row_ordinal=0,
        winner_name="广西某医疗设备有限公司",
        winner_org_id=None,
        winner_evidence_ref=ev["evidence_ref"],
        buyer_name="某壮族自治区卫生健康委员会",
        buyer_org_id=None,
        region_code="450100",
        province_code="450000",
        categories=["medical_equipment"],
        published_at=None,
        observed_at=datetime(2026, 12, 10, 2, 0, 0, tzinfo=timezone.utc),
        is_medical=True,
    )
    assert quote_row is not None
    assert quote_row["brand_canonical"] == "联影"
    assert quote_row["unit_price_unit_norm"] == "台"
    assert quote_row["is_comparable_unit_price"] is True


def test_stage_f5_ws2_ws5_lot_scope_algebra_umbrella_candidate_and_9col_ccgp() -> None:
    """Verify Stage F5 WS2 LotScopeAlgebra, umbrella/candidate dedup, has_open_lots, and WS5/WS6 canon/table fixes."""
    from miaoqia.domain_intelligence.application.projects import _build_project_body
    from miaoqia.domain_intelligence.domain.notice_projection import derive_project_effective_deadlines
    from miaoqia.domain_intelligence.domain.project_lots import LotKeyCanonicalizer
    from miaoqia.sdk import canon as _canon
    from miaoqia.sdk.fingerprint import is_footnote_or_junk_lot_key

    ev = {"evidence_ref": "ev_01HZYXWVUTSRQPONMLKJIHGFED", "method": "rule", "confidence": 0.95, "extractor": "test@1"}

    # 1. Sibling open lot tender after Lot 1 award preserves stage='awarded', award_amount=25.18M, and has_open_lots=True
    m_lot1_aw = {
        "id": "ntc_01F5LOT1AW000000000000001", "version": 1, "source_id": "s", "notice_type": "award",
        "project_code": {"value": "2026BFFGZ51515", "prov": ev},
        "title": {"value": "某市数字底座建设项目第1包中标结果公告", "prov": ev},
        "buyer": {"name_raw": "某市大数据局", "prov": ev},
        "published_at": {"value": "2026-12-05T01:00:00Z", "prov": ev}, "observed_at": "2026-12-05T01:00:00Z",
        "lots": [{
            "lot_key": "2026BFFGZ51515-1",
            "name": {"value": "第1包", "prov": ev},
            "award_amount": {"value": "25180000.00", "currency": "CNY", "prov": ev},
            "bid_results": [{"stage": "award", "is_winner": True, "price_kind": "total", "price": {"value": "25180000.00", "currency": "CNY", "prov": ev}, "bidder": {"name_raw": "甲数字科技有限公司", "prov": ev}}],
        }],
    }
    m_lot3_open = {
        "id": "ntc_01F5LOT3OP000000000000002", "version": 1, "source_id": "s", "notice_type": "tender",
        "project_code": {"value": "2026BFFGZ51515", "prov": ev},
        "title": {"value": "某市数字底座建设项目第3包公开招标公告", "prov": ev},
        "buyer": {"name_raw": "某市大数据局", "prov": ev},
        "published_at": {"value": "2026-12-15T01:00:00Z", "prov": ev}, "observed_at": "2026-12-15T01:00:00Z",
        "lots": [{
            "lot_key": "2026BFFGZ51515-3",
            "name": {"value": "第3包", "prov": ev},
            "budget": {"value": "8000000.00", "currency": "CNY", "prov": ev},
            "deadlines": [{"type": "bid_submission", "at": {"value": "2027-01-10T01:30:00Z", "precision": "minute", "prov": ev}}],
        }],
    }
    assert LotKeyCanonicalizer.canonical_lot_key("2026BFFGZ51515-1") == "1"
    assert LotKeyCanonicalizer.canonical_lot_key("2026BFFGZ51515-3") == "3"
    body_sib = _build_project_body([m_lot1_aw, m_lot3_open], "pp_" + "S" * 26)
    assert body_sib["stage"] == "awarded"
    assert body_sib["has_open_lots"] is True
    assert Decimal(str(body_sib["award_amount"]["value"])) == Decimal("25180000")
    eff_ddls = derive_project_effective_deadlines("awarded", [m_lot1_aw, m_lot3_open], has_open_lots=True)
    assert eff_ddls.get("bid_submission_at") == "2027-01-10T01:30:00Z"

    # 2. Umbrella award (lot_key='1', 35M) + 2 per-lot contracts (lot 1: 20M, lot 2: 15M) -> umbrella suppressed (LAW-12)
    umb_aw = _inflate_notice_spec({
        "id": "ntc_01F5UMBAW0000000000000001", "source_id": "ccgp-anhui", "notice_type": "award",
        "project_code": "2026BFFGZ51515",
        "title": "某高校实验室建设项目中标结果公告",
        "published_at": "2026-11-01T02:00:00Z",
        "award_amount": "35000000.00",
        "lots": [{
            "lot_key": "1",
            "award_amount": "35000000.00",
            "bid_results": [
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": "20000000.00", "bidder": {"name_raw": "甲仪器有限公司"}},
                {"stage": "award", "is_winner": True, "price_kind": "total", "price": "15000000.00", "bidder": {"name_raw": "乙设备有限公司"}},
            ],
        }],
    })
    ctr_l1 = _inflate_notice_spec({
        "id": "ntc_01F5UMBCTR100000000000002", "source_id": "ccgp-anhui", "notice_type": "contract",
        "project_code": "2026BFFGZ51515",
        "title": "某高校实验室建设项目第1包合同公告",
        "published_at": "2026-11-15T02:00:00Z",
        "contract": {"amount": "20000000.00", "supplier": {"name_raw": "甲仪器有限公司"}},
        "lots": [{"lot_key": "2026BFFGZ51515-1"}],
    })
    ctr_l2 = _inflate_notice_spec({
        "id": "ntc_01F5UMBCTR200000000000003", "source_id": "ccgp-anhui", "notice_type": "contract",
        "project_code": "2026BFFGZ51515",
        "title": "某高校实验室建设项目第2包合同公告",
        "published_at": "2026-11-16T02:00:00Z",
        "contract": {"amount": "15000000.00", "supplier": {"name_raw": "乙设备有限公司"}},
        "lots": [{"lot_key": "2026BFFGZ51515-2"}],
    })
    umb_cluster = "pcl_f5_umbrella"
    raw_umb_lines = [
        *extract_award_lines(umb_aw, source_id="ccgp-anhui", cluster_id=umb_cluster),
        *extract_award_lines(ctr_l1, source_id="ccgp-anhui", cluster_id=umb_cluster),
        *extract_award_lines(ctr_l2, source_id="ccgp-anhui", cluster_id=umb_cluster),
    ]
    umb_red = ProjectLedgerReducer().reduce(umb_cluster, [
        notice_fact_to_ledger_record("ntc_01F5UMBAW0000000000000001", "ccgp-anhui", umb_aw),
        notice_fact_to_ledger_record("ntc_01F5UMBCTR100000000000002", "ccgp-anhui", ctr_l1),
        notice_fact_to_ledger_record("ntc_01F5UMBCTR200000000000003", "ccgp-anhui", ctr_l2),
    ])
    res_umb = apply_reduced_project_to_award_lines(umb_red, raw_umb_lines)
    act_umb = [r for r in res_umb if r["is_project_active"]]
    assert sum(r["pro_rata_amount_cny"] for r in act_umb) == Decimal("35000000.00")
    assert all(r["fact_id"] != "ntc_01F5UMBAW0000000000000001" for r in act_umb)

    # 3. Cross-source candidate stage dedup (LAW-11: <=1 active candidate fact_id per cluster_id + lot_key_norm)
    cand_a = _inflate_notice_spec({
        "id": "ntc_01F5CANDA0000000000000001", "source_id": "ggzy-prov", "notice_type": "candidate",
        "title": "某水库除险加固工程中标候选人公示",
        "published_at": "2026-12-01T02:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "is_winner": False, "price_kind": "total", "price": "18000000.00", "bidder": {"name_raw": "甲水利工程有限公司"}},
        ]}],
    })
    cand_b = _inflate_notice_spec({
        "id": "ntc_01F5CANDB0000000000000002", "source_id": "ggzy-nat", "notice_type": "candidate",
        "title": "某水库除险加固工程中标候选人公示",
        "published_at": "2026-12-01T03:00:00Z",
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "candidate", "rank": 1, "is_winner": False, "price_kind": "total", "price": "18000000.00", "bidder": {"name_raw": "甲水利工程有限公司"}},
        ]}],
    })
    cand_cl = "pcl_f5_cand_dedup"
    raw_cand = [
        *extract_award_lines(cand_a, source_id="ggzy-prov", cluster_id=cand_cl),
        *extract_award_lines(cand_b, source_id="ggzy-nat", cluster_id=cand_cl),
    ]
    cand_red = ProjectLedgerReducer().reduce(cand_cl, [
        notice_fact_to_ledger_record("ntc_01F5CANDA0000000000000001", "ggzy-prov", cand_a, source_tier=2),
        notice_fact_to_ledger_record("ntc_01F5CANDB0000000000000002", "ggzy-nat", cand_b, source_tier=3),
    ])
    res_cand = apply_reduced_project_to_award_lines(cand_red, raw_cand)
    active_cand_fids = {r["fact_id"] for r in res_cand if r["stage"] == "candidate" and r["is_stage_active"]}
    assert len(active_cand_fids) == 1

    # 4. WS5: Junk lot headers, org conjunction/enumeration hygiene, brand/taxonomy aliases
    assert is_footnote_or_junk_lot_key("一、项目基本情况")
    assert is_footnote_or_junk_lot_key("二、采购需求目录")
    assert _canon.clean_org_name("与中国中元国际工程有限公司") == "中国中元国际工程有限公司"
    assert _canon.split_consortium_orgs("甲工程有限公、乙建设集团有限公司") == ["甲工程有限公司", "乙建设集团有限公司"]
    assert _canon.org_profile_key("甲工程有限公司、乙建设集团有限公司", None) is None
    assert _canon.is_junk_org("品目名称") and _canon.is_junk_org("采购标的")
    assert _canon.classify_brand("United Imaging", is_medical=True).canonical == "联影"
    assert _canon.classify_brand("GE 医疗", is_medical=True).canonical == "GE"
    assert _canon.classify_brand("安科医疗", is_medical=True).canonical == "安科"
    assert "security_weak_current" in _canon.classify_title_subject_categories("某大厦电子与智能化专业承包工程招标公告")

    # 5. Same-bidder multi-lot candidate notice must never collide lot_key_norm or rewrite candidate winner_role
    cand_ml = _inflate_notice_spec({
        "id": "ntc_01F5CANDML000000000000001", "source_id": "china-tower-cg", "notice_type": "candidate",
        "title": "某通信光缆迁改项目中标候选人公示",
        "published_at": "2026-12-20T02:00:00Z",
        "lots": [
            {
                "lot_key": "2",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "is_winner": False, "bidder": {"name_raw": "南京欣网通信科技股份有限公司"}},
                    {"stage": "candidate", "rank": 2, "is_winner": False, "bidder": {"name_raw": "浙江岩亨信息技术有限公司"}},
                ],
            },
            {
                "lot_key": "1",
                "bid_results": [
                    {"stage": "candidate", "rank": 1, "is_winner": False, "bidder": {"name_raw": "湖南天辰建设有限责任公司"}},
                    {"stage": "candidate", "rank": 2, "is_winner": False, "bidder": {"name_raw": "南京欣网通信科技股份有限公司"}},
                ],
            },
        ],
    })
    tender_l2 = _inflate_notice_spec({
        "id": "ntc_01F5TENDL2000000000000002", "source_id": "china-tower-cg", "notice_type": "tender",
        "title": "某通信光缆迁改项目标段2招标公告",
        "published_at": "2026-12-01T02:00:00Z",
        "lots": [{"lot_key": "2", "name": "标段2"}],
    })
    ml_cl = "pcl_f5_cand_multilot_no_dup"
    raw_ml = [
        *extract_award_lines(tender_l2, source_id="china-tower-cg", cluster_id=ml_cl),
        *extract_award_lines(cand_ml, source_id="china-tower-cg", cluster_id=ml_cl),
    ]
    ml_red = ProjectLedgerReducer().reduce(ml_cl, [
        notice_fact_to_ledger_record("ntc_01F5TENDL2000000000000002", "china-tower-cg", tender_l2, source_tier=2),
        notice_fact_to_ledger_record("ntc_01F5CANDML000000000000001", "china-tower-cg", cand_ml, source_tier=2),
    ])
    res_ml = apply_reduced_project_to_award_lines(ml_red, raw_ml)
    lead_cand_pairs = [
        (r["fact_id"], r["lot_key_norm"], r["winner_name"])
        for r in res_ml
        if r["stage"] == "candidate" and r["is_lead"] and r["winner_name"]
    ]
    assert len(lead_cand_pairs) == len(set(lead_cand_pairs))
    assert all(r["winner_role"] == "candidate" for r in res_ml if r["stage"] == "candidate" and r["winner_name"])

    # 6. Multi-lot partial award (Lot A awarded, Lot B/C failed & reopened) stays stage='awarded' with has_open_lots=True
    from miaoqia.domain_intelligence.application.projects import _build_project_body

    part_t1 = _inflate_notice_spec({
        "id": "ntc_01F5PARTT1000000000000001", "source_id": "yantai-ggzy", "notice_type": "tender",
        "title": "某血站宣传品采购公开招标公告", "published_at": "2026-11-13T00:00:00Z",
        "lots": [{"lot_key": "A", "name": "A包"}, {"lot_key": "C", "name": "C包"}],
    })
    part_aw = _inflate_notice_spec({
        "id": "ntc_01F5PARTAW000000000000002", "source_id": "yantai-ggzy", "notice_type": "award",
        "title": "某血站宣传品采购（A包）中标结果公告", "published_at": "2026-12-04T00:00:00Z",
        "award_amount": "371000.00",
        "lots": [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "price_kind": "total", "price": "371000.00", "bidder": {"name_raw": "济南特美一刻信息科技有限公司"}},
        ]}],
    })
    part_fl = _inflate_notice_spec({
        "id": "ntc_01F5PARTFL000000000000003", "source_id": "yantai-ggzy", "notice_type": "failure",
        "title": "某血站宣传品采购（B、C包）废标公告", "published_at": "2026-12-04T01:00:00Z",
        "lots": [{"lot_key": "1"}],
    })
    part_t2 = _inflate_notice_spec({
        "id": "ntc_01F5PARTT2000000000000004", "source_id": "yantai-ggzy", "notice_type": "tender",
        "title": "某血站宣传品采购（B、C包）公开招标公告", "published_at": "2026-12-09T00:00:00Z",
        "lots": [{"lot_key": "1", "budget": "1453000.00"}],
    })
    part_body = _build_project_body([part_t1, part_aw, part_fl, part_t2], "pp_01F5PARTIALOPEN0000000001")
    assert part_body["stage"] == "awarded"
    assert part_body.get("has_open_lots") is True
    assert Decimal(part_body["award_amount"]["value"]) == Decimal("371000.00")







