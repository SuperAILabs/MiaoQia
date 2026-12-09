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
    normalize_procurement_category,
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


def test_normalize_procurement_category_blocks_agency_works_leakage_and_classifies_packaged_software():
    # R15: 建设工程 agency/company names in title must NEVER classify UAV/gala/bus as works
    assert normalize_procurement_category("works", "XX建设工程咨询有限公司关于应急无人机运维服务采购公告") == "services"
    assert normalize_procurement_category(None, "XX建设工程项目管理有限公司受委托关于建军节文艺汇演演出服务项目") == "services"
    assert normalize_procurement_category("works", "XX建设工程咨询有限公司关于某小学2026年学生校车租赁接送服务") == "services"
    # Genuine construction works with 建设工程 / 施工总承包 remain works
    assert normalize_procurement_category(None, "XX中学教学楼建设工程施工招标公告") == "works"
    assert normalize_procurement_category(None, "XX建设工程有限公司关于市民中心消防改造工程施工总承包") == "works"
    # R15: Packaged commercial software (WPS/OFD) -> goods, custom dev/ops -> services
    assert normalize_procurement_category("services", "某市财政局WPS办公软件及OFD版式软件采购项目") == "goods"
    assert normalize_procurement_category(None, "某省政务局正版操作系统与WPS软件许可采购") == "goods"
    assert normalize_procurement_category(None, "某医院OA办公软件定制开发与运维服务项目") == "services"
    # Agency prefix must not pollute packaged software or platform integration classification, and must be idempotent
    t_sw = "浙江致信招标代理有限公司关于浙江中医药大学软件正版化升级服务中标(成交)结果公告"
    t_int = "浙江求是招标代理有限公司关于浙江省公安厅（本级）浙江公安浙警智治操作系统--超级搜图整合项目中标结果公告"
    assert normalize_procurement_category(None, t_sw) == "goods"
    assert normalize_procurement_category("services", t_sw) == "goods"
    assert normalize_procurement_category(None, t_int) == "services"
    assert normalize_procurement_category("services", t_int) == "services"
    assert normalize_procurement_category(None, "XX建设工程咨询有限公司关于某局WPS办公软件采购项目") == "goods"
    assert normalize_procurement_category(None, "XX建设工程咨询有限公司关于某园区物业管理服务项目") == "services"
    assert normalize_procurement_category(None, "XX建设工程咨询有限公司关于某医院彩超医疗设备采购项目") == "goods"
    assert normalize_procurement_category(None, "浙江省交通规划设计研究院彩超医疗设备采购") == "goods"
    for raw_cat in (None, "goods", "works", "services"):
        for title in (t_sw, t_int, "某局正版WPS软件采购项目", "XX建设工程咨询有限公司关于无人机运维服务采购"):
            once = normalize_procurement_category(raw_cat, title)
            twice = normalize_procurement_category(once, title)
            assert once == twice, (raw_cat, title, once, twice)


def test_regions_counties_defaults_uscc_and_junk_org():
    from miaoqia.sdk.canon import resolve_region_from_uscc, source_default_region

    for name, want in (
        ("国电投莱阳核能有限公司", "370682"),
        ("福清核电5、6号机组项目", "350181"),
        ("綦江智能弱电工程项目", "500110"),
        ("永川分公司2026年度项目", "500118"),
        ("中电鸿信宝应智能化升级", "321023"),
        ("中国电信股份有限公司泗阳分公司", "321323"),
        ("中国电信股份有限公司沭阳分公司", "321322"),
        ("中国电信昌吉分公司", "652300"),
        ("中车数智科技(雄安)有限公司", "130600"),
    ):
        assert resolve_region(name) == want, name

    assert source_default_region("bfjsjt-tender") == "650000"
    assert source_default_region("crccep-bidding-mat") == "100000"
    assert source_default_region("national-public-resources") is None
    assert resolve_region_from_uscc("91410800MA40TEST1X") == "410800"
    assert (
        effective_region_code(
            None,
            source_id="national-public-resources",
            buyer_name="中国建筑集团有限公司",
            buyer_uscc="91110000100001001X",
            title="集团统采项目",
        )
        == "100000"
    )
    assert effective_region_code(None, rights_tags=["public:ccgp"], title="无区划全国集采项目") is None
    assert is_junk_org("保证投标人的资格条件满足招标文件的有关要求") is True
    assert clean_org_name("保证投标人的资格条件满足招标文件的有关要求") == ""
