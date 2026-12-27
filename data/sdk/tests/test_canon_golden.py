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
    expand_org_query,
    extract_brands_from_text,
    is_junk_org,
    is_valid_org,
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
        elif op == "expand_org_query":
            got, got_ex = expand_org_query(case["raw"])
            for wanted in case.get("exp_contains", ()):
                assert wanted in got, (case["id"], wanted, got)
            for forbidden in case.get("exp_not_contains", ()):
                assert forbidden not in got, (case["id"], forbidden, got)
            assert got_ex == list(case.get("exp_excludes", ())), (case["id"], got_ex)
        elif op == "is_valid_org":
            assert is_valid_org(case["raw"], uscc=case.get("uscc")) is case["expected"], case["id"]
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
    # Phase 5C symmetric taxonomy parity (no works leakage on supervision/design, no packaged SW leak)
    for title, expected in (
        ("漳州市长泰区排水防涝能力提升工程", "works"),
        ("三明市东乾路片区雨污分流改造项目", "works"),
        ("三明市东乾路片区雨污分流改造工程监理", "services"),
        ("烟台市牟平区中医医院眼底广角相机采购公开招标公告", "goods"),
        ("栖霞市林业局森林灭火网络蓄水罐项目采购成交公告", "goods"),
        ("湖北省无人机运营维护服务项目", "services"),
        ("三明市农用地土壤重金属污染溯源项目", "services"),
        ("武汉市儿童福利院2027年儿童奶粉米粉和儿童零食采购项目", "goods"),
        ("2027-2028年度三明市长期护理保险经办服务公开招标公告", "services"),
        ("某某部门安保设备采购项目", "goods"),
        ("三明市检验检测中心食品设备更新项目（质谱类）", "goods"),
        ("武汉儿童医院武汉市托育综合服务中心玩教具采购项目", "goods"),
        ("平和县老旧小区配套基础设施改造项目施工图设计", "services"),
        ("平和县老旧小区配套基础设施改造项目（二期提升）", "works"),
        ("武汉市水务局水务项目竣工财务决算审核公开招标公告", "services"),
        ("托育综合服务中心物业服务项目", "services"),
        ("南沙分输站与黄阁门站互联互通工程项目工程设计中标候选人公示", "services"),
        ("烟台市蓬莱中医医院信创数据库采购项目招标公告", "goods"),
        ("烟台市标准计量检验检测中心市场监管重点领域食品检验检测设备更新项目", "goods"),
        ("尤溪县总医院（含中医医院）免陪照护服务公开招标招标公告", "services"),
        ("2027年工会会员福利采购项目（FCZ2026-5031）采购公告", "goods"),
        ("烟台市蓬莱人民医院血管造影X射线系统（DSA）及血管内超声诊断系统采购中标结果公告", "goods"),
        ("烟台卫生健康职业学院信息中心便携录播系统项目（政府采购货物+专门面向中小企业）招标公告", "goods"),
        ("烟台市蓬莱区大数据服务中心电子政务云平台服务单一来源采购公示", "services"),
        ("烟台市牟平区王格庄镇下费格庄村水利设施改造及村庄美化工程竞争性磋商公告", "works"),
    ):
        assert normalize_procurement_category(None, title) == expected, title
    # Design-build stays works while pure-design (without construction) normalizes to services
    design_build = "中国化学国际工程智能装备制造基地项目西泽塘地块（一期）地基处理专项设计及施工工程采购招标公告"
    pure_design = "天门山污水处理厂三期配套管网改造工程设计中标结果公告"
    assert normalize_procurement_category("works", design_build) == "works"
    assert normalize_procurement_category(None, design_build) == "works"
    assert normalize_procurement_category("works", pure_design) == "services"
    assert normalize_procurement_category(None, pure_design) == "services"
    for neg_svc in (
        "某项目初步设计及施工图设计招标公告",
        "某项目方案设计及施工图设计",
        "某项目设计及施工图审查服务",
        "某市政施工工程监理招标公告",
    ):
        assert normalize_procurement_category(None, neg_svc) == "services", neg_svc
        assert normalize_procurement_category("works", neg_svc) == "services", neg_svc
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

    # Wave 13D: residual consortium junk tags, role labels, glued unspaced metadata tails, and joint org splits
    for junk in ("【联合体牵头人】", "【联合体成员】", "/(非联合体)", "拉萨市项目负责人"):
        assert is_junk_org(junk) is True, junk
        assert clean_org_name(junk) == "", junk

    for raw, want in (
        ("上海东航招标咨询有限公司地址:上海市虹桥机场空港三路180号", "上海东航招标咨询有限公司"),
        ("公诚管理咨询有限公司招标代理机构地址:广州市天河区...", "公诚管理咨询有限公司"),
        ("中国华能集团有限公司北京睿采数动科技分公司地址:北京市昌平区联系人:王女士电话:400-010-1086", "中国华能集团有限公司北京睿采数动科技分公司"),
    ):
        assert clean_org_name(raw) == want, raw

    assert split_consortium_orgs("天长市住房和城乡建设局、天长市重点工程建设管理处") == [
        "天长市住房和城乡建设局",
        "天长市重点工程建设管理处",
    ]
    assert split_consortium_orgs("庐江县柯坦镇人民政府、庐江县美江建设有限公司") == [
        "庐江县柯坦镇人民政府",
        "庐江县美江建设有限公司",
    ]
    assert split_consortium_orgs("合肥市重点工程建设管理局、某实验室、安徽建工三建集团有限公司") == [
        "合肥市重点工程建设管理局",
        "某实验室",
        "安徽建工三建集团有限公司",
    ]
    assert split_consortium_orgs("歙县新溪口乡人民政府、歙县新溪口乡塔坑村集体经济组织") == [
        "歙县新溪口乡人民政府",
        "歙县新溪口乡塔坑村集体经济组织",
    ]

    for raw, want in (
        ("安庆市水利水电规划设计院有限公司(联合体)", "安庆市水利水电规划设计院有限公司"),
        ("遵义医康医药有限公司 ,联合体: 无", "遵义医康医药有限公司"),
    ):
        assert clean_org_name(raw) == want, raw
    assert split_consortium_orgs("投标联合体:中移系统集成有限公司") == ["中移系统集成有限公司"]
    assert split_consortium_orgs("【联合体牵头人】湖北顺安") == ["湖北顺安"]
    assert split_consortium_orgs("中色科技股份有限公司(联合体牵头人)中国有色金属工业昆明勘察设计研究院有限公司") == [
        "中色科技股份有限公司",
        "中国有色金属工业昆明勘察设计研究院有限公司",
    ]
    assert split_consortium_orgs("河北建设集团股份有限公司和中冀轩辕建设科技有限公司联合体单位") == [
        "河北建设集团股份有限公司",
        "中冀轩辕建设科技有限公司",
    ]
    assert split_consortium_orgs("陆丰市市政建设工程公司/广东省建筑设计研究院集团股份有限公司/中国二冶集团有限公司<联合体>") == [
        "陆丰市市政建设工程公司",
        "广东省建筑设计研究院集团股份有限公司",
        "中国二冶集团有限公司",
    ]

    # Wave 14A: mid-token wrapped single-org newlines unwrap cleanly while stacked multi-orgs stay rejected
    assert clean_org_name("北京蓝波今朝科技\n有限公司") == "北京蓝波今朝科技有限公司"
    assert is_junk_org("北京蓝波今朝科技\n有限公司") is False
    assert clean_org_name("中船海通电子科技（沈阳）有限\n责任公司") == "中船海通电子科技(沈阳)有限责任公司"
    assert split_consortium_orgs("北京蓝波今朝科技\n有限公司") == ["北京蓝波今朝科技有限公司"]
    assert clean_org_name("甲科技有限公司\n乙科技有限公司") == ""
    assert is_junk_org("甲科技有限公司\n乙科技有限公司") is True

    # Wave 14B: cross-province title/buyer corroboration & taxonomy precision
    from miaoqia.sdk.canon import filter_blocked_categories

    assert (
        effective_region_code(
            "440300",
            source_id="national-public-resources",
            buyer_name="南京市城市建设投资控股（集团）有限责任公司秦淮东河一期工程建设管理中心",
            title="江苏省秦淮河防洪治理工程（南京市秦淮东河一期工程）施工7标",
        )
        == "320100"
    )
    assert (
        effective_region_code(
            "620000",
            source_id="national-public-resources",
            buyer_name="茂县住房和城乡建设局",
            title="茂县某道路及排水改造工程招标公告",
        )
        == "513223"
    )
    assert (
        effective_region_code(
            "110000",
            source_id="national-public-resources",
            buyer_name="北京市财政局",
            title="深圳迈瑞设备北京医院采购项目",
        )
        == "110000"
    )
    assert (
        effective_region_code(
            "650400",
            source_id="national-public-resources",
            buyer_name="吐鲁番市人民医院",
            title="新疆维吾尔自治区吐鲁番市医疗设备采购",
        )
        == "650400"
    )
    assert filter_blocked_categories(["office_supplies"], "河南省司法厅2026年警服采购项目合同") == []
    assert filter_blocked_categories(["office_supplies", "construction_engineering"], "盐边县中学校校园提升改造工程-合同公告") == [
        "construction_engineering"
    ]
    assert filter_blocked_categories(
        ["medical_equipment"],
        "F1中国核建中核二二北京核工业医院核技术医学应用项目（一期）项目标识标牌服务常规采购变更公告",
    ) == []
    assert filter_blocked_categories(["medical_equipment"], "山西省民政厅机关竞争性磋商养老护理员培训结果公告") == []

    for svc_title in (
        "2027年土默特右旗高标准农田建设项目设计服务中标（成交）结果公告",
        "澄迈县新兴中心渔港及基础设施建设项目（一期）设计中标候选人公示",
        "彭州市城北片区老旧绿地系统生态修复提升项目设计/标段中标候选人公示",
        "浙江东周工程咨询有限公司关于瑞安市2027-2029年度水利工程物业化管理项目的公开招标公告",
        "浙江省建设工程设备招标有限公司关于杭州市公安局拱墅区分局拱墅区公务无人机服务平台运维项目的公开招标公告",
    ):
        assert normalize_procurement_category("works", svc_title) == "services", svc_title
    assert normalize_procurement_category("works", "某高速公路项目设计施工总承包（EPC）") == "works"

    # Wave 15F: recursive split_consortium_orgs idempotence across mixed separators
    mixed_cases = [
        (
            "北京城建投资发展股份有限公司、北京城建设计发展集团股份有限公司和北京京城佳业物业股份有限公司",
            ["北京城建投资发展股份有限公司", "北京城建设计发展集团股份有限公司", "北京京城佳业物业股份有限公司"],
        ),
        (
            "合肥市公共就业服务中心、合肥市人事考试中心及合肥市人才综合服务中心",
            ["合肥市公共就业服务中心", "合肥市人事考试中心", "合肥市人才综合服务中心"],
        ),
        (
            "阜阳市重点工程建设管理处,阜阳市颍州区城市管理局（阜阳市颍州区城市管理行政执法局）",
            ["阜阳市重点工程建设管理处", "阜阳市颍州区城市管理局(阜阳市颍州区城市管理行政执法局)"],
        ),
        (
            "安徽省不动产登记中心（安徽省国土资源储备发展中心）和安徽建筑大学联合体",
            ["安徽省不动产登记中心(安徽省国土资源储备发展中心)", "安徽建筑大学"],
        ),
        (
            "天长市农业农村局（天长市乡村振兴局）、天长市石梁镇人民政府",
            ["天长市农业农村局(天长市乡村振兴局)", "天长市石梁镇人民政府"],
        ),
        (
            "甲建筑工程有限公司（乙勘察设计有限公司）",
            ["甲建筑工程有限公司", "乙勘察设计有限公司"],
        ),
    ]
    for raw_mixed, want_parts in mixed_cases:
        parts = split_consortium_orgs(raw_mixed)
        assert parts == want_parts, (raw_mixed, parts)
        for part in parts:
            assert clean_org_name(part) == part
            assert split_consortium_orgs(part) == [part]

    # Wave 15H: consortium role prefixes (联合体协办方/联合体方) and bare consortium labels (联合体施工/设计)
    assert clean_org_name("联合体协办方:滁州市虹信工程监理有限公司") == "滁州市虹信工程监理有限公司"
    assert split_consortium_orgs("联合体协办方:滁州市虹信工程监理有限公司") == ["滁州市虹信工程监理有限公司"]
    assert clean_org_name("联合体方:福建省工大规划设计院有限公司") == "福建省工大规划设计院有限公司"
    assert split_consortium_orgs("联合体方:福建省工大规划设计院有限公司") == ["福建省工大规划设计院有限公司"]
    for bare_role in ("联合体施工", "联合体设计"):
        assert is_junk_org(bare_role) is True
        assert clean_org_name(bare_role) == ""
        assert split_consortium_orgs(bare_role) == []
    for legit_dept in (
        "中国铁建投资集团有限公司广西鱼宜高速公路联合体工程总承包部",
        "中铁十一局集团电务工程有限公司联合体沪昆铁路贵阳至昆明(成都局管段)改造工程项目经理部",
    ):
        assert clean_org_name(legit_dept) == legit_dept
        assert split_consortium_orgs(legit_dept) == [legit_dept]


def test_wave16c_prefix_aliases_dash_guard_and_ge_brand_context():
    from miaoqia.sdk.canon import expand_org_aliases, extract_brands_from_text

    assert clean_org_name("广东电网公司江门供电局") == "广东电网有限责任公司江门供电局"
    assert clean_org_name("广西电网公司河池供电局") == "广西电网有限责任公司河池供电局"
    gd_aliases = expand_org_aliases("广东电网公司江门供电局")
    assert "广东电网有限责任公司江门供电局" in gd_aliases
    assert "广东电网公司江门供电局" in gd_aliases
    gx_aliases = expand_org_aliases("广西电网有限责任公司河池供电局")
    assert "广西电网公司河池供电局" in gx_aliases

    assert split_consortium_orgs("中国电力技术装备有限公司-物资供应部") == ["中国电力技术装备有限公司-物资供应部"]

    assert extract_brands_from_text("General text GE interface", is_medical=False, strong_only=True) == []
    assert "GE" in extract_brands_from_text("64排CT及GE彩超采购", is_medical=True, strong_only=True)
    assert extract_brands_from_text("GE医疗设备维护项目", is_medical=False, strong_only=True) == ["GE"] or "GE" in extract_brands_from_text("GE医疗设备维护项目", is_medical=False, strong_only=True)
    assert "GE" in extract_brands_from_text("通用电气监测系统采购", is_medical=False, strong_only=True)

    # Wave 16A-4 procurement_category additions & idempotence
    for title, expected_cat in (
        ("邵岙水库扩容工程（二标段）招标公告", "works"),
        ("东滨村污水完善工程（施工）的竞争性磋商公告", "works"),
        ("合肥路217号保障性租赁住房项目中标结果公示", "works"),
        ("机舱分段预舾装工场项目中标结果公示", "works"),
        ("2025年高标准设施菜田建设项目招标公告", "works"),
        ("基础力学试验装置(第二次)中标公告", "goods"),
        ("深海弱光潜标系统中标公告", "goods"),
        ("大连市消防救援支队救生类器材采购项目招标公告", "goods"),
        ("上海交通大学工会生日蛋糕采购项目中标公告", "goods"),
        ("2027Wiley电子期刊数据库中标公告", "services"),
        ("三林前滩区域交通辅警服务的竞争性磋商公告", "services"),
        ("瓦房店市城乡养老服务设施抗震安全鉴定采购项目更正公告", "services"),
        ("福建省分公司全省清分机设备维护服务公开询比公告", "services"),
        ("某单位医疗设备维护项目", "services"),
        ("2027年食堂米、面、油定点供应商项目", "goods"),
    ):
        got = normalize_procurement_category(None, title)
        assert got == expected_cat, title
        assert normalize_procurement_category(got, title) == expected_cat, title

    # Wave 16E: packaged software / database titles with consulting_design tag (e.g. from agency name)
    for sw_title in (
        "浙江求是招标代理有限公司关于浙江工业大学2027年图书馆数据库资源采购项目-ACS等6个数据库采购任务中标(成交)结果公告",
        "浙江致信招标代理有限公司关于浙江中医药大学软件正版化升级服务中标(成交)结果公告",
        "浙江科佳工程咨询有限公司关于浙江海洋大学2026年校园软件正版化服务中标(成交)结果公告",
    ):
        got_sw = normalize_procurement_category(None, sw_title, ["consulting_design"])
        assert got_sw == "goods", sw_title
        assert normalize_procurement_category(got_sw, sw_title, ["consulting_design"]) == "goods", sw_title


def test_wave17a_agency_prefix_taxonomy_and_region_self_heal():
    from miaoqia.sdk.canon import (
        classify_title_subject_categories,
        effective_region_code,
        filter_blocked_categories,
        normalize_procurement_category,
    )
    from miaoqia.sdk.canon.taxonomy import strip_agency_about_prefix

    agency_med = "浙江五石中正工程咨询有限公司关于温岭市第一人民医院超声诊断仪采购项目招标公告"
    assert strip_agency_about_prefix(agency_med) == "温岭市第一人民医院超声诊断仪采购项目招标公告"
    assert classify_title_subject_categories(agency_med) == ["medical_equipment"]
    assert filter_blocked_categories(["consulting_design", "medical_equipment"], agency_med) == ["medical_equipment"]
    assert normalize_procurement_category(None, agency_med, ["medical_equipment"]) == "goods"

    # Agency containing '关'/'于' character must also strip cleanly (no [^关于] charclass bug)
    agency_guanyu = "韶关市工程咨询有限公司关于于都县人民医院X射线影像采集系统采购项目招标公告"
    assert classify_title_subject_categories(agency_guanyu) == ["medical_equipment"]
    assert normalize_procurement_category(None, agency_guanyu, ["medical_equipment"]) == "goods"

    # IT goods -> services polarity & missing procurement_category fill
    assert normalize_procurement_category("goods", "某高校云算力服务采购项目", ["it_software"]) == "services"
    assert normalize_procurement_category("goods", "某局信息系统集成服务项目", ["it_software"]) == "services"
    assert normalize_procurement_category("goods", "某医院超算服务器采购项目", ["it_software"]) == "goods"
    assert normalize_procurement_category(None, "某高校智慧校园建设项目", ["it_software"]) == "services"
    assert normalize_procurement_category(None, "某机关存储设备及交换机采购项目", ["it_software"]) == "goods"

    # Works/services/non-IT isolation
    assert filter_blocked_categories(["it_software", "construction_engineering"], "某高速公路EPC总承包招标公告", procurement_category="works") == ["construction_engineering"]
    assert filter_blocked_categories(["it_software", "medical_equipment"], "某三甲医院直线加速器全保维保服务采购", procurement_category="services") == []
    assert filter_blocked_categories(["it_software", "water_conservancy_agriculture"], "某区粮食烘干机采购信息化公告") == ["water_conservancy_agriculture"]

    # Intra-province self-heal, multi-source fallback & extended hints
    assert effective_region_code(
        "510100",
        rights_tags=["public:sichuan-ggzy-construction"],
        title="眉山天府新区智慧产业园市政道路建设工程",
    ) == "511400"
    assert effective_region_code(
        None,
        rights_tags=["public:guangzhou-ggzy", "public:guangdong-portal"],
        title="普通设备采购项目",
    ) == "440100"
    assert effective_region_code(
        None,
        rights_tags=["public:national-public-resources"],
        condition_locations=("交付地点：福建省晋江市经济开发区",),
        title="某园区基础设施建设项目",
    ) == "350582"
    assert effective_region_code(
        None,
        rights_tags=["public:national-public-resources"],
        project_owner_uscc="91370600MA3ABCD123",
        title="某基础设施建设项目",
    ) == "370600"

    from miaoqia.sdk.canon import has_explicit_consortium_cue
    assert has_explicit_consortium_cue("牵头人：润建股份有限公司（成员：河南华兴勘测设计有限公司）") is True
    assert has_explicit_consortium_cue("甲公司（主）乙公司（成）") is True
    assert has_explicit_consortium_cue("华为技术有限公司；联想（北京）有限公司") is False
    assert has_explicit_consortium_cue("华为技术有限公司、中兴通讯股份有限公司") is False

    # Wave 17B-2: intelligent-building works promotion when source mislabels works as goods
    assert normalize_procurement_category(
        "goods",
        "合肥体育运动学校新校区建设项目智能化工程招标公告（评定分离）",
        ["security_weak_current"],
    ) == "works"
    assert normalize_procurement_category(
        "goods",
        "某医院新建工程CT设备采购招标公告",
        ["medical_equipment"],
    ) == "goods"

    # Wave 17C-1: hospital/OEM aliases, owner_orgs mapping, phone tail, bare-region guard, and (主)/(成)
    from miaoqia.sdk.canon import brand_owner_orgs, owner_brands_for_org
    for alias, full_name in (
        ("浙大二院", "浙江大学医学院附属第二医院"),
        ("深圳迈瑞", "深圳迈瑞生物医疗电子股份有限公司"),
        ("协和", "中国医学科学院北京协和医院"),
        ("华西", "四川大学华西医院"),
        ("齐鲁", "山东大学齐鲁医院"),
        ("深信服", "深信服科技股份有限公司"),
        ("海康威视", "杭州海康威视数字技术股份有限公司"),
        ("联想", "联想(北京)有限公司"),
    ):
        assert full_name in expand_org_aliases(alias), (alias, full_name)
    assert owner_brands_for_org("上海联影医疗科技股份有限公司") == ("联影",)
    assert "华为技术有限公司" in brand_owner_orgs("华为")
    assert "深圳迈瑞生物医疗电子股份有限公司" in brand_owner_orgs("迈瑞")
    assert split_consortium_orgs("(主)甲建设有限公司、(成)乙设计研究院有限公司") == ["甲建设有限公司", "乙设计研究院有限公司"]
    assert clean_org_name("浙江省中医院（电话") == "浙江省中医院"
    assert clean_org_name("浙江省中医院（电话）") == "浙江省中医院"
    for junk in ("湖州南太湖", "杭州高新区", "浙江省"):
        assert is_junk_org(junk) is True, junk
    for valid in ("湖州南太湖新区管理委员会", "合肥一中", "深圳迈瑞"):
        assert is_junk_org(valid) is False, valid


def test_wave18b_date_timestamp_org_rejection():
    from miaoqia.sdk import canon

    for ts in ("2026-12-12 00:00:00", "2026-12-12", "2026年12月12日", "2026/12/12 09:30", "09:30:00", "23:59"):
        assert canon.is_junk_org(ts) is True, ts
        assert canon.clean_org_name(ts) == "", ts
    assert canon.clean_org_name("深圳迈瑞生物医疗电子股份有限公司") == "深圳迈瑞生物医疗电子股份有限公司"
    assert "迈瑞" in canon.owner_brands_for_org("深圳迈瑞生物医疗电子股份有限公司")


def test_wave18c_taxonomy_region_display_and_org_hygiene():
    from miaoqia.sdk import canon

    assert canon.filter_blocked_categories(["it_software"], "国家超级计算长沙中心升级建设项目二期工程总承包", procurement_category="works") == []
    assert canon.filter_blocked_categories(["it_software"], "国家超级计算长沙中心升级建设项目二期工程总承包", procurement_category="") == []
    assert canon.filter_blocked_categories(["it_software"], "某某大学学术电子期刊数据库采购项目", procurement_category="services") == []
    assert canon.filter_blocked_categories(["it_software"], "某冷却塔水处理化学药剂采购", procurement_category="goods") == []
    assert canon.filter_blocked_categories(["it_software"], "国家超级计算中心软件平台及算力调度系统采购", procurement_category="services") == ["it_software"]
    assert canon.filter_blocked_categories(["medical_equipment", "education_research"], "400MHz核磁共振波谱仪采购项目", procurement_category="goods") == ["education_research"]

    assert canon.normalize_procurement_category("works", "某某防洪块石框架采购项目") == "goods"
    assert canon.normalize_procurement_category("works", "某市零星维修工程框架采购") == "works"
    assert canon.normalize_procurement_category("works", "某医院消防维保检测安全评估项目") == "services"
    assert canon.normalize_procurement_category("works", "某某高速机电养护项目") == "services"
    assert canon.normalize_procurement_category("works", "某某网络维护服务项目") == "services"
    assert canon.normalize_procurement_category("works", "某某工程施工标段监理项目") == "services"
    # Wave 18C.1 & 18C.2: symmetric material-in-engineering inference & universal idempotence
    for title, raws, expected in (
        ("G4212合安高速公路凉亭枢纽至安庆互通段改扩建工程钢筋采购招标候选人公示", (None, "", "goods", "works"), "goods"),
        ("中国铁建24局南昌铁路工程有限公司赣龙线既有隧道病害整治工程项目（水泥）采购招标公告", (None, "", "goods", "works"), "goods"),
        ("2026年11月包钢股份三回收脱硫系统提升改造项目电仪设备招标采购候选人公示", (None, "", "goods", "works"), "goods"),
        ("四川省宜宾市屏山县2026年和美乡村建设项目——锦屏镇片区农村有机废弃物综合利用及产业配套设施（含专业技术设备）项目招标公告", (None, "", "goods", "works"), "works"),
        ("某高速公路改扩建工程施工总承包及材料采购招标公告", (None, "", "works"), "works"),
    ):
        for raw in raws:
            assert canon.normalize_procurement_category(raw, title) == expected, (raw, title)
        for raw in (None, "", "goods", "works", "services"):
            first = canon.normalize_procurement_category(raw, title)
            assert canon.normalize_procurement_category(first, title) == first, (raw, title, first)

    for subj in ((), ("consulting_design",)):
        for raw in (None, "", "goods", "works", "services"):
            first = canon.normalize_procurement_category(raw, "阳山东路北延改造工程", subj)
            assert canon.normalize_procurement_category(first, "阳山东路北延改造工程", subj) == first, (raw, subj, first)

    for code, want in (
        ("430105", "湖南省长沙市开福区"),
        ("340111", "安徽省合肥市包河区"),
        ("421123", "湖北省黄冈市罗田县"),
        ("110108", "北京市海淀区"),
        ("429004", "湖北省仙桃市"),
        ("340100", "合肥市"),
        ("420000", "湖北省"),
    ):
        assert canon.region_display_name(code) == want, (code, want)

    assert canon.clean_org_name(":瑞金市陆空口岸管理有限公司") == "瑞金市陆空口岸管理有限公司"
    assert "协和" not in canon.expand_org_aliases("北京协和医院")
    assert "中国医学科学院北京协和医院" in canon.expand_org_aliases("协和")
    # Wave 18C.3: (联合体单位) suffix & glued 联合体项目负责人:...+身份证号:... stripping
    assert canon.clean_org_name("太原市第一建筑工程集团有限公司(联合体单位)") == "太原市第一建筑工程集团有限公司"
    assert canon.clean_org_name("皓筠工程设计有限公司（联合体单位）") == "皓筠工程设计有限公司"
    assert canon.split_consortium_orgs(
        "中国电建集团重庆工程有限公司&中国电建集团江西省电力设计院有限公司联合体项目负责人:徐本财身份证号:512225196905******"
    ) == ["中国电建集团重庆工程有限公司", "中国电建集团江西省电力设计院有限公司"]
    # Wave 18C.4: 联合: prefix, (联合:/) / (联合招标人) / (主办方) suffixes, and major EPC prime aliases
    assert canon.clean_org_name("联合:中晏建设集团有限公司") == "中晏建设集团有限公司"
    assert canon.clean_org_name("四川公路桥梁建设集团有限公司(联合:/)") == "四川公路桥梁建设集团有限公司"
    assert canon.clean_org_name("平煤神马建工集团有限公司(联合招标人)") == "平煤神马建工集团有限公司"
    assert canon.clean_org_name("上海公路桥梁(集团)有限公司(主办方)") == "上海公路桥梁(集团)有限公司"
    assert "四川公路桥梁建设集团有限公司" in canon.expand_org_aliases("四川路桥")
    assert "四川路桥" in canon.expand_org_aliases("四川公路桥梁建设集团有限公司")
    assert "中铁建工集团有限公司" in canon.expand_org_aliases("中铁建工")
    assert "安徽建工集团股份有限公司" in canon.expand_org_aliases("安徽建工")

    # Standalone medical_consumables vs medical_equipment & SPD/industrial guards
    assert canon.classify_title_subject_categories("某医院一次性医用耗材及体外诊断试剂采购项目") == ["medical_consumables"]
    assert canon.is_blocked_medical_consumables_title("某医院医用耗材SPD供应链管理服务项目") is True
    assert canon.filter_blocked_categories(["medical_consumables"], "某医院医用耗材SPD供应链管理服务项目") == []
    ntc_088_title = "重庆医科大学超声医学工程国家重点实验室采购实验专用设备一批(CQS26A05416)中标（成交）结果公告"
    assert canon.classify_title_subject_categories(ntc_088_title) == []  # ntc_01M9DWBC3VFDZTM49JCH3VQW32
    assert canon.filter_blocked_categories(["medical_equipment"], ntc_088_title) == []  # ntc_01M9DWBC3VFDZTM49JCH3VQW32

    # P0 #1 glued price/score/brand-suffix hygiene + un-comma'd score retention
    assert canon.clean_org_name("合肥某医疗科技有限公司中标价格：1280000元") == "合肥某医疗科技有限公司"
    assert canon.clean_org_name("安徽某生物科技有限公司,拟中标价：880000.00元") == "安徽某生物科技有限公司"
    assert canon.clean_org_name("某某公司 综合得分：92.5") == "某某公司"
    assert canon.clean_org_name("某某公司评标得分91.2") == "某某公司"
    assert canon.clean_org_name("某某有限公司】联系人：张三") == "某某有限公司"

    # Disqualification rules & IT subcategory rules via canon SSOT
    assert canon.is_disqualification_reason_text("资格审查不通过，未提供不分包声明") is True
    assert canon.is_disqualification_reason_text("未提供不分包声明") is True
    assert canon.is_disqualification_reason_text("总承包项目经理、施工负责人不是一级注册建造师，不符合招标文件要求") is True
    assert canon.is_disqualification_reason_text(
        "（2）项目负责人资格条件: 水利水电工程二级以上（含二级）注册建造师（不含临时）；注：如未按文件要求提供电子证书，该电子证书无效，视为项目负责人的资格不符合要求"
    ) is False
    assert canon.is_disqualification_reason_text(
        "（12）信誉要求：①投标人被国家、江苏本省省级有关部门暂停招投标或市场准入资格且在公示处罚期内的；⑤企业受到有关部门行政处罚的，资格审查不予通过。"
    ) is False
    assert canon.is_disqualification_reason_text("须提供类似业绩合同，未提供者不得分") is False
    assert canon.is_disqualification_reason_text(
        "至投标截止时间前，投标人若被人民法院列为失信被执行人的，其投标将被否决。"
    ) is False
    assert canon.is_disqualification_reason_text(
        "各投标企业提供《不参加围标串标承诺书》"
    ) is False
    assert canon.is_disqualification_reason_text(
        "拟投入的上述所有人员须为本单位人员并提供查询截图，不满足上述要求的均为无效投标。"
    ) is False
    assert canon.is_disqualification_reason_text(
        "未提供审计财务报表的不属于否决条款。"
    ) is False
    assert canon.is_disqualification_reason_text("该投标人在初步评审中被否决") is True
    assert canon.is_disqualification_reason_text("未提供管理人员无挂证承诺，不符合招标文件要求") is True
    assert canon.is_disqualification_reason_text("项目经理不符合第二章投标人须知规定：社保不足6个月") is True
    assert "IT-商用成品软件" in canon.derive_it_subcategory_tags(
        "某厅2026年WPS正版软件及达梦数据库采购项目", [], ["it_software"], "goods"
    )
    # P2 #8 unidirectional umbrella org query isolation
    assert "中铁" not in canon.expand_org_aliases("中国中铁")
    assert "中国铁建股份有限公司" not in canon.expand_org_aliases("中国中铁")
    assert "中铁" not in canon.expand_org_aliases("中国中铁股份有限公司")
    assert canon.expand_org_aliases("中铁") == ["中铁"]
    # WS-R32-1: suppress ambiguous <=2-rune non-ASCII aliases across all alias groups (except 国网 / oc_034)
    hik_aliases = canon.expand_org_aliases("海康威视")
    assert "海康" not in hik_aliases and "杭州海康" in hik_aliases
    assert "杭州海康威视数字技术股份有限公司" in canon.expand_org_aliases("海康")
    assert "国网" in canon.expand_org_aliases("国家电网")

    # Systemic security_weak_current vs it_software decoupling parity
    assert canon.filter_blocked_categories(
        ["it_software", "security_weak_current"],
        "湖南移动2026年湖南省省级政务云扩容采购项目_招标公告",
        procurement_category="goods",
    ) == ["it_software"]
    assert canon.filter_blocked_categories(
        ["security_weak_current", "industrial_equipment"],
        "2026年中国电信贵州公司互联网暴露面改造WAF和分光器设备采购二次--询比公告",
        procurement_category="goods",
    ) == ["industrial_equipment"]
    assert canon.filter_blocked_categories(
        ["it_software", "security_weak_current"],
        "中电信数智科技有限公司无锡市政企客户数字化集成项目260900192标包一询比公告",
        procurement_category="services",
    ) == ["it_software"]
    assert canon.filter_blocked_categories(
        ["security_weak_current"],
        "中国电信股份有限公司镇江分公司2026年扬中市曲棍球中心综合布线和监控建设项目询比公告",
    ) == ["security_weak_current"]
    assert canon.filter_blocked_categories(
        ["it_software", "industrial_equipment"],
        "中移（杭州）信息技术有限公司2026年至2028年智能终端中试产线设备采购项目_招标公告",
        procurement_category="goods",
    ) == ["industrial_equipment"]
    # Two-pass surviving non-IT primary pruning parity
    assert canon.filter_blocked_categories(
        ["security_weak_current", "it_software"],
        "河南省开封监狱安防设施提升项目",
        procurement_category="goods",
    ) == ["security_weak_current"]
    assert canon.filter_blocked_categories(
        ["office_supplies", "it_software"],
        "关于台式整机的框架协议合同公告",
        procurement_category="goods",
    ) == ["office_supplies"]
    assert canon.filter_blocked_categories(
        ["medical_equipment", "it_software"],
        "山西省民政厅机关竞争性磋商养老护理员培训结果公告",
        procurement_category="goods",
    ) == ["it_software"]
    assert canon.filter_blocked_categories(
        ["security_weak_current", "it_software"],
        "智慧医院弱电系统集成与HIS/OA系统定制开发、等保运维服务",
        procurement_category="services",
    ) == ["security_weak_current", "it_software"]

    # Batch F3 + F6: 24-digit NDRC approval code region priority & same-province fallback refinement
    assert canon.resolve_region_from_project_code("2408-440983-04-01-123456") == "440983"
    assert canon.effective_region_code(
        "440100",
        source_id="guangzhou-ggzy",
        approval_code="2408-440983-04-01-123456",
        title="某农业基础设施综合工程施工总承包招标公告",
    ) == "440983"
    assert canon.effective_region_code(
        None,
        source_id="guangzhou-ggzy",
        approval_code="2408-440983-04-01-123456",
        title="某农业基础设施综合工程施工总承包招标公告",
    ) == "440983"
    assert canon.filter_blocked_categories(
        ["medical_equipment", "industrial_equipment"],
        "某精密制造车间超声脱脂清洗设备采购项目",
    ) == ["industrial_equipment"]
    assert canon.filter_blocked_categories(
        ["medical_equipment", "security_weak_current"],
        "某医院4K荧光腹腔镜摄像头采购项目",
    ) == ["medical_equipment"]
    assert canon.filter_blocked_categories(
        ["security_weak_current", "property_service"],
        "某单位安防保卫值守服务外包项目",
    ) == ["property_service"]
    assert canon.filter_blocked_categories(
        ["it_software", "water_conservancy_agriculture"],
        "某灌区信息化改造及渠道施工总承包项目",
    ) == ["water_conservancy_agriculture"]
    assert canon.filter_blocked_categories(["it_software"], "某高校中国知网与北大法宝数据库续订项目") == []
    assert canon.classify_title_subject_categories("某医院骨科植入类耗材及体外诊断试剂采购项目") == ["medical_consumables"]
    assert canon.classify_title_subject_categories("某医院IVD试剂采购项目") == ["medical_consumables"]
    assert canon.classify_title_subject_categories("某工程IVD2026项目") == []

    # Batch C: exact legal entity org expansion (no short-root subsidiary bleed) + EPC works & cybersecurity priority.
    full_c8, _ = canon.expand_org_query("中国建筑第八工程局有限公司")
    assert "中建八局" not in full_c8
    short_c8, _ = canon.expand_org_query("中建八局")
    assert "中国建筑第八工程局有限公司" in short_c8
    assert canon.normalize_procurement_category("services", "某供水工程EPC总承包招标公告", []) == "works"
    assert canon.normalize_procurement_category("goods", "某市场设计施工总承包招标公告", []) == "works"
    assert "it_software" in canon.classify_title_subject_categories("中国电信股份有限公司河北分公司2027年网络安全保障服务采购项目")
    assert "property_service" not in canon.classify_title_subject_categories("中国电信股份有限公司河北分公司2027年网络安全保障服务采购项目")
    assert "it_software" in canon.classify_title_subject_categories("广东电网有限责任公司2026年度系统运行服务类第七批专项招标（网安主站功能开发）")
    # Batch D: DJI owner_orgs mapping
    assert "大疆" in canon.owner_brands_exact_or_branch("深圳市大疆创新科技有限公司")

    # Batch F: symmetric conglomerate_shared_brands + derive_trading_system
    for shared in ("GE", "西门子", "飞利浦", "富士", "东芝", "佳能", "三星", "日立"):
        assert canon.is_conglomerate_shared_brand(shared) is True, shared
    for focused in ("迈瑞", "联影", "奥林巴斯", "大疆"):
        assert canon.is_conglomerate_shared_brand(focused) is False, focused

    assert canon.derive_trading_system("soe_procurement", source_id="zhejiang-government-procurement") == "soe_procurement"
    assert canon.derive_trading_system(None, source_id="zhejiang-government-procurement") == "government_procurement"
    assert canon.derive_trading_system(None, source_id="sichuan-ggzy-construction") == "construction_bidding"
    assert canon.derive_trading_system(None, source_id="china-tower-cg") == "soe_procurement"
    assert canon.derive_trading_system(None, source_id="guangxi-ggzy", project_code="GXZC2026-G1-010001-JYZX") == "government_procurement"
    assert canon.derive_trading_system(None, source_id="national-public-resources", title="某项目工程施工总承包政府采购竞争性磋商公告") == "government_procurement"
    assert canon.derive_trading_system(None, source_id="national-public-resources", procurement_category="works") == "construction_bidding"
    assert canon.derive_trading_system(None, source_id="national-public-resources", procurement_category="goods") is None
    assert canon.derive_trading_system(None, source_id="some-commercial-bank-portal", procurement_category="goods") is None
    assert canon.derive_trading_system(None, source_id="national-public-resources", buyer_name="中国移动通信集团有限公司") == "soe_procurement"
    assert canon.derive_trading_system(
        None,
        source_id="national-public-resources",
        method="single_source",
        title="中国移动某省分公司设备单一来源采购公告",
        buyer_name="中国移动通信集团有限公司",
    ) == "soe_procurement"

    # WS-R32-4 & WS-R32-5: decimal boundary, service macro-budget isolation (EPC exempt), contextual taxonomy
    from miaoqia.sdk import zh as _zh
    from miaoqia.sdk.canon.amount_policy import is_implausible_service_budget

    assert _zh.parse_money("1.8225亿元") == ("182250000", "CNY")
    assert _zh.parse_money("1.\n8225亿元") == ("182250000", "CNY")
    assert _zh.parse_money("1.82\n25亿元") == ("182250000", "CNY")
    assert is_implausible_service_budget("11962000000", "某高速公路扩容工程技术服务招标公告") is True
    assert is_implausible_service_budget("2000000000", "某高速公路设计施工总承包（EPC）招标公告") is False
    assert "it_software" not in canon.classify_title_subject_categories("某医院数字化医用X射线摄影系统(DR)采购项目")
    assert "IT-系统集成与机房" not in canon.derive_it_subcategory_tags(
        "某医院数字化医用X射线摄影系统(DR)采购项目", [], ["medical_equipment"], "goods"
    )
    assert "it_software" not in canon.classify_title_subject_categories("某公安信息化警服及被装采购项目")
    assert "it_software" not in canon.classify_title_subject_categories("某水电站边坡监测系统改造项目")
    assert "medical_consumables" not in canon.classify_title_subject_categories("某市IVD产业园建设项目")
    assert "medical_consumables" not in canon.classify_title_subject_categories("某检验检测中心液相色谱进样瓶及隔垫耗材采购项目")
    assert "water_conservancy_agriculture" not in canon.classify_title_subject_categories("某县森林防火视频监控设备采购项目")


def test_phase2_tier_a_brand_expansion_and_noise_hygiene():
    """Phase 2: +14 new high-frequency medical/IT/office Tier-A brands + 新华医疗 aliases and 详见文件/详见开标 noise blocking."""
    from miaoqia.sdk import canon

    assert canon.classify_brand("山东新华").canonical == "新华医疗"
    assert canon.classify_brand("新华", is_medical=True).canonical == "新华医疗"
    assert canon.classify_brand("新华", is_medical=False).tier == "C"
    assert "新华医疗" not in canon.extract_brands_from_text("新华路排水改造工程招标公告", is_medical=False)
    assert "新华医疗" not in canon.extract_brands_from_text("上海交通大学医学院附属新华医院CT设备采购招标公告", is_medical=True)
    assert "新华医疗" not in canon.extract_brands_from_text("河北沧州新华区医院采购公告", is_medical=True)
    assert canon.extract_brands_from_text("某某医院新华三交换机采购", is_medical=True) == ["新华三"]
    assert "翔宇医疗" not in canon.extract_brands_from_text("翔宇县人民医院医疗设备采购", is_medical=True)
    assert "山外山" not in canon.extract_brands_from_text("重庆山外山建设工程项目", is_medical=False)
    assert canon.classify_brand("山外山", is_medical=True).canonical == "山外山"
    assert canon.classify_brand("山外山", is_medical=False).canonical == "山外山"
    for raw, expected in (
        ("希沃", "希沃"),
        ("seewo", "希沃"),
        ("翔宇医疗", "翔宇医疗"),
        ("欧谱曼迪", "欧谱曼迪"),
        ("伟思医疗", "伟思医疗"),
        ("依瑞德", "依瑞德"),
        ("博睿康", "博睿康"),
        ("爱尔康", "爱尔康"),
        ("Alcon", "爱尔康"),
        ("麦科田", "麦科田"),
        ("图湃", "图湃"),
        ("格之格", "格之格"),
        ("科密", "科密"),
        ("印美佳", "印美佳"),
        ("印爽", "印爽"),
    ):
        cls = canon.classify_brand(raw)
        assert cls.tier == "A" and cls.canonical == expected, (raw, cls)
    for junk in ("详见文件", "详见开标一览表明细", "见附件", "见清单", "见报价", "详见参数"):
        assert canon.is_junk_brand(junk) is True, junk

