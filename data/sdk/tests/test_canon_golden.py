"""Cross-language golden test runner for miaoqia.sdk.canon."""
from __future__ import annotations

from pathlib import Path
import re

import yaml

from miaoqia.sdk.canon import (
    classify_brand,
    classify_title_subject_categories,
    clean_org_name,
    effective_region_code,
    expand_org_aliases,
    extract_brands_from_text,
    is_junk_org,
    map_evaluation_method,
    map_notice_type,
    map_procurement_category,
    map_project_stage,
    map_subject_category,
    map_trading_system,
    normalize_methods_slice,
    normalize_regions_slice,
    normalize_watch_region_list,
    org_match_key,
    region_code_to_name,
    region_matches,
    resolve_region,
    split_consortium_orgs,
)

ROOT = Path(__file__).resolve().parents[3]
GOLDEN_PATH = ROOT / "contracts/canon/golden_cases.yaml"
PY_BUNDLE = ROOT / "data/sdk/src/miaoqia/sdk/canon/canon_bundle.json"
GO_BUNDLE = ROOT / "services/contracts/canon/canon_bundle.json"


def _golden() -> dict:
    return yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))


def test_python_and_go_canon_bundles_are_byte_identical():
    assert PY_BUNDLE.read_bytes() == GO_BUNDLE.read_bytes()


def test_golden_region_resolve():
    for case in _golden()["region_resolve"]:
        assert resolve_region(case["raw"]) == case["expected"], case["id"]


def test_golden_region_filter():
    for case in _golden()["region_filter"]:
        op = case["op"]
        if op == "normalize_regions_slice":
            single, lst, conf = normalize_regions_slice(case["single"], case["values"])
            assert single == case["exp_single"], case["id"]
            assert lst == case["exp_list"], case["id"]
            assert bool(conf) == case["exp_conflict"], case["id"]
        elif op == "normalize_watch_regions":
            assert normalize_watch_region_list(case["values"]) == case["exp_list"], case["id"]
        elif op == "region_matches":
            assert region_matches(case["fact_code"], case["query_code"]) is case["expected"], case["id"]
        elif op == "code_to_name":
            assert region_code_to_name(case["code"]) == case["expected"], case["id"]
        elif op == "effective_region":
            assert effective_region_code(case["raw_code"], source_id=case["source_id"]) == case["expected"], case["id"]
        else:
            raise AssertionError(f"unknown op: {op}")


def test_golden_brand_classify():
    for case in _golden()["brand_classify"]:
        res = classify_brand(case["raw"], is_medical=bool(case.get("medical", False)))
        assert res.tier == case["exp_tier"], case["id"]
        assert res.canonical == case["exp_canonical"], case["id"]


def test_golden_brand_extract_text():
    for case in _golden()["brand_extract_text"]:
        got = extract_brands_from_text(
            case["text"],
            strong_only=bool(case["strong_only"]),
            is_medical=bool(case["medical"]),
        )
        assert got == case["expected"], case["id"]


def test_golden_org_clean():
    for case in _golden()["org_clean"]:
        op = case.get("op", "clean")
        if op == "clean":
            assert is_junk_org(case["raw"]) is case["exp_junk"], case["id"]
            assert clean_org_name(case["raw"]) == case["exp_clean"], case["id"]
            assert org_match_key(case["raw"]) == case["exp_key"], case["id"]
        elif op == "split_consortium":
            assert split_consortium_orgs(case["raw"]) == case["expected"], case["id"]
        elif op == "expand_aliases":
            got = expand_org_aliases(case["raw"])
            for wanted in case["exp_contains"]:
                assert wanted in got, (case["id"], wanted, got)
        else:
            raise AssertionError(f"unknown op: {op}")


def test_golden_taxonomy():
    for case in _golden()["taxonomy"]:
        op = case["op"]
        if op == "notice_type":
            assert map_notice_type(case["raw"]) == case["expected"], case["id"]
        elif op == "procurement_category":
            assert map_procurement_category(case["raw"]) == case["expected"], case["id"]
        elif op == "method_slice":
            single, lst, conf = normalize_methods_slice(case["single"], case["values"])
            assert single == case["exp_single"], case["id"]
            assert lst == case["exp_list"], case["id"]
            assert bool(conf) == case["exp_conflict"], case["id"]
        elif op == "trading_system":
            assert map_trading_system(case["raw"]) == case["expected"], case["id"]
        elif op == "evaluation_method":
            assert map_evaluation_method(case["raw"]) == case["expected"], case["id"]
        elif op == "project_stage":
            assert map_project_stage(case["raw"]) == case["expected"], case["id"]
        elif op == "subject_category":
            assert map_subject_category(case["raw"]) == case["expected"], case["id"]
        elif op == "classify_title":
            assert classify_title_subject_categories(case["title"]) == case["expected"], case["id"]
        else:
            raise AssertionError(f"unknown op: {op}")


def test_commit2b_anti_drift_no_hardcoded_canon_tables():
    """Ensure runtime modules never re-introduce hardcoded brand/region/taxonomy alias tables."""
    runtime_files = [
        ROOT / "data/sdk/src/miaoqia/sdk/regions.py",
        ROOT / "data/subsystems/domain-intelligence/src/miaoqia/domain_intelligence/domain/notice_projection.py",
        ROOT / "data/subsystems/domain-intelligence/src/miaoqia/domain_intelligence/domain/views.py",
        ROOT / "packs/information_domains/procurement/src/miaoqia_pack_procurement/extractors/_common.py",
        ROOT / "packs/information_domains/procurement/src/miaoqia_pack_procurement/extractors/tender_notice.py",
        ROOT / "packs/information_domains/procurement/src/miaoqia_pack_procurement/extractors/llm_verified.py",
        ROOT / "services/subsystems/search/filter_normalize.go",
        ROOT / "services/subsystems/gateway/internal/dataplane/dataplane.go",
        ROOT / "services/cmd/platform/public_search_authority.go",
    ]
    forbidden_markers = (
        "SOURCE_FALLBACK_REGION = {",
        "_CANONICAL_BRAND_SPECS =",
        "_STRONG_TEXT_BRAND_SPECS =",
        "canonicalBrandSpecs =",
        "var sourceFallbackRegion = map[",
        "dpWinnerSplitRe",
    )
    forbidden_regexes = (
        r"RegionNameToCode\s*=\s*map\[string\]string\{\s*[^}\s]",
        r"SubjectCategoryAliases\s*=\s*map\[string\]string\{\s*[^}\s]",
    )
    for path in runtime_files:
        text = path.read_text(encoding="utf-8")
        collapsed = " ".join(text.split())
        for marker in forbidden_markers:
            assert marker not in text and marker not in collapsed, (
                f"Found hardcoded canon table {marker!r} in {path}"
            )
        for pattern in forbidden_regexes:
            assert not re.search(pattern, text), (
                f"Found populated hardcoded canon map {pattern!r} in {path}"
            )
