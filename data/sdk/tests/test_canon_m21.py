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
    assert not canon.is_epc_material_goods_title("某EPC项目钢筋采购及安装工程招标公告")
    assert not canon.is_epc_material_goods_title("某EPC工程含设备施工总承包")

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
