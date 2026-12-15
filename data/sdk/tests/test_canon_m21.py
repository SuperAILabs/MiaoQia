"""Unit regression suite covering Batch B1 / M2.1 canonical helpers and expansions."""
from __future__ import annotations

from miaoqia.sdk import canon


def test_gbt2260_county_and_two_char_disambiguation():
    # Official county tree resolves without city when unambiguous.
    assert canon.resolve_region("浙江省平阳县人民医院设备采购") == "330326"
    # Two-char *区 strictly requires matching prefecture context.
    assert canon.resolve_region("攀枝花市东区基础设施项目") == "510402"
    assert canon.resolve_region("东区基础设施项目") is None
    assert canon.resolve_region("阳泉市矿区某医院设备采购") == "140303"
    assert canon.resolve_region("矿区某医院设备采购") is None


def test_catalog_code_and_epc_material_goods_helpers():
    assert canon.classify_catalog_code("A020101") == ("goods", ("it_software",))
    assert canon.classify_catalog_code("A020808") == ("goods", ("security_weak_current",))
    assert canon.classify_catalog_code("A023201") == ("goods", ("medical_equipment",))
    assert canon.classify_catalog_code("B0201") == ("works", ("construction_engineering",))
    assert canon.classify_catalog_code("C1602") == ("services", ("it_software",))
    assert canon.classify_catalog_code("GC01") == ("works", ())
    assert canon.classify_catalog_code("JL01") == ("services", ("consulting_design",))

    assert canon.is_epc_material_goods_title("某EPC工程总承包项目商品混凝土框架采购公告")
    assert canon.is_epc_material_goods_title("某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名")
    assert canon.is_epc_material_goods_title("某工业园(PC总承包)集采混凝土预制品任务 去报名")
    assert not canon.is_epc_material_goods_title("某EPC项目钢筋采购及安装工程招标公告")
    assert not canon.is_epc_material_goods_title("某EPC工程含设备施工总承包")
    for neg_title in ("某项目集采混凝土管及安装工程招标公告", "某项目集采钢筋工程施工招标"):
        assert not canon.is_epc_material_goods_title(neg_title), neg_title
        assert canon.normalize_procurement_category("works", neg_title, ["building_materials"]) == "works", neg_title

    for pos_title in (
        "某EPC工程总承包项目商品混凝土框架采购公告",
        "某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名",
        "某工业园(PC总承包)集采混凝土预制品任务 去报名",
    ):
        for raw_cat in ("works", "goods", None):
            assert canon.normalize_procurement_category(raw_cat, pos_title, ["building_materials"]) == "goods", (
                raw_cat,
                pos_title,
            )

    assert canon.filter_blocked_categories(
        ["construction_engineering", "building_materials", "office_supplies", "food_catering", "consulting_design"],
        "某高速公路EPC设计施工总承包工程招标公告",
        procurement_category="works",
    ) == ["construction_engineering"]
    assert canon.filter_blocked_categories(
        ["building_materials", "construction_engineering"],
        "某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名",
        procurement_category="goods",
    ) == ["building_materials"]

    assert canon.strip_agency_about_prefix("【人工智能辅助招投标】某某招标代理有限公司关于XX采购公告") == "XX采购公告"
    assert canon.is_pure_ancillary_title("某EPC项目（设计阶段）全过程工程咨询及监理招标公告")


def test_sme_negation_and_title_leak_precision():
    assert canon.is_sme_semantic_negated("未预留")
    assert canon.is_sme_semantic_negated("预留", pre_ctx="采购项目未")
    assert not canon.is_sme_semantic_negated("价格评审优惠")
    assert not canon.is_title_leak_sme_policy("价格评审优惠")
    assert canon.is_title_leak_sme_policy("某市医院设备采购项目招标公告")


def test_filter_oem_single_winner_brands_all_branches():
    # 1. Sole OEM winner isolates title competitor noise.
    assert canon.filter_oem_single_winner_brands(
        ["GE", "西门子", "飞利浦", "迈瑞"],
        winner_names=["飞利浦(中国)投资有限公司"],
    ) == ["飞利浦"]
    # 2. Non-OEM dealer leaves all brands untouched.
    assert canon.filter_oem_single_winner_brands(
        ["GE", "西门子"],
        winner_names=["代理商甲有限公司"],
    ) == ["GE", "西门子"]
    # 3. Multi-winner mixed OEMs leave all brands untouched.
    assert canon.filter_oem_single_winner_brands(
        ["联影", "迈瑞"],
        winner_names=["上海联影医疗科技股份有限公司", "深圳迈瑞生物医疗电子股份有限公司"],
    ) == ["联影", "迈瑞"]
    # 4. Awarded explicit item brands are retained alongside winner OEM brand; maintenance keeps only OEM brand if present.
    assert canon.filter_oem_single_winner_brands(
        ["GE", "飞利浦"],
        winner_names=["飞利浦(中国)投资有限公司"],
        awarded_item_brands=["飞利浦"],
        is_maintenance=True,
    ) == ["飞利浦"]
    assert canon.filter_oem_single_winner_brands(
        ["迈瑞"],
        winner_names=["上海联影医疗科技股份有限公司"],
        is_maintenance=True,
    ) == []


def test_orgs_expansions_qianxin_mobile_bureaus_and_hospitals():
    assert canon.clean_org_name("中国移动通信集团有限公司浙江分公司") == "中国移动通信集团浙江有限公司"
    qx_wangshen = set(canon.expand_org_aliases("奇安信网神信息技术(北京)股份有限公司"))
    assert "奇安信科技集团股份有限公司" not in qx_wangshen
    qx_query = set(canon.expand_org_query("奇安信")[0])
    assert {"奇安信科技集团股份有限公司", "奇安信网神信息技术(北京)股份有限公司"}.issubset(qx_query)
    assert "陆军军医大学第一附属医院" in canon.expand_org_aliases("西南医院")
    assert {"中交一公局", "中交一航局", "中交路建"}.issubset(set(canon.expand_org_query("中交")[0]))
    assert {"水电三局", "水电十六局"}.issubset(set(canon.expand_org_query("中国电建")[0]))
    assert "中国葛洲坝集团股份有限公司" in canon.expand_org_query("中国能建")[0]


def test_batch_e_orgs_checkbox_junk_req_and_sdr_taxonomy():
    # Region-branch stub & "和*" region prefix guard inside split_consortium_orgs
    assert canon.is_bare_region_branch_stub("湛江市分公司")
    assert canon.is_bare_region_branch_stub("本级营业部")
    assert not canon.is_bare_region_branch_stub("中国电信股份有限公司湛江分公司")

    assert canon.split_consortium_orgs("中国电信股份有限公司和田地区分公司") == [
        "中国电信股份有限公司和田地区分公司"
    ]
    assert canon.split_consortium_orgs("中国工商银行股份有限公司和县支行") == [
        "中国工商银行股份有限公司和县支行"
    ]

    # Checkbox policy cleaner & junk requirement detector
    assert canon.clean_checkbox_policy("□接受 ■不接受") == "不接受"
    assert canon.clean_checkbox_policy("□允许进口") is None
    assert canon.is_junk_requirement_text("3.2")
    assert canon.is_junk_requirement_text("本项目的特定资格要求：")
    assert not canon.is_junk_requirement_text("具有独立承担民事责任的能力")

    # 软件无线电 routes to education_research, not commercial packaged software
    tags = canon.classify_title_subject_categories("某高校软件无线电教学实验平台采购招标公告")
    assert "education_research" in tags
    assert "it_software" not in tags
    it_tags = canon.derive_it_subcategory_tags("某高校软件无线电教学实验平台采购")
    assert "IT-商用成品软件" not in it_tags
