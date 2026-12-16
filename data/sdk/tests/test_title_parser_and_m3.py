"""Unit tests for M3.1 TitleStructureParser, ActorBoundPolicySpec, RequirementSlotSpec, Orgs, and Taxonomy."""
from __future__ import annotations

from miaoqia.sdk.canon import (
    classify_title_subject_categories,
    clean_org_name,
    derive_it_subcategory_tags,
    extract_oem_auth_required,
    has_oem_auth_positive_cue,
    is_epc_material_goods_title,
    is_non_eligibility_slot_text,
)
from miaoqia.sdk.fingerprint import is_footnote_or_junk_lot_key
from miaoqia.sdk.title_parser import (
    TitleStructureParser,
    balanced_brackets,
    extract_core_subject_title,
    is_ancillary_utility_sublot_title,
    normalize_subproject_stem,
    split_top_level_subproject,
    strip_portal_echo_tail,
)


def test_title_structure_parser_balanced_and_epc_hyphen_guard():
    assert balanced_brackets("智慧医院信息系统（一期）") is True
    assert balanced_brackets("智慧医院信息系统（一期") is False

    # Echo tail stripped when prefix is already complete
    assert strip_portal_echo_tail("广州市中心城区地下综合管廊施工总承包招标公告-广州市中心城区地下综合管廊施工总承包") == "广州市中心城区地下综合管廊施工总承包招标公告"

    # EPC hyphenated delivery modes must NOT split
    epc_title = "广州市中心城区地下综合管廊设计-采购-施工总承包工程（标段一）"
    assert split_top_level_subproject(epc_title) is None

    # Legitimate project-subproject split succeeds and rejects bare notice-type tails
    split_res = split_top_level_subproject("广州市某新建工程-临时用电工程施工招标公告")
    assert split_res is not None
    assert "广州市某新建工程" in split_res[0]
    assert normalize_subproject_stem(split_res[1]) is not None
    assert normalize_subproject_stem("中标结果公告") is None
    assert normalize_subproject_stem("最高投标限价公示") is None

    # Ancillary temporary utility sublot detection & facade methods
    assert is_ancillary_utility_sublot_title("广州市中心城区地下综合管廊工程临时用电施工总承包") is True
    assert TitleStructureParser.is_ancillary_utility_sublot_title("某工程施工总承包") is False
    core = extract_core_subject_title("广州市某工程【电子标】")
    assert "【电子标】" not in core


def test_junk_section_lot_keys_rejected():
    for hdr in (
        "主要信息",
        "供货明细",
        "中标信息",
        "成交信息",
        "标的信息",
        "采购标的",
        "基本信息",
        "项目概况",
        "合同信息",
        "附件",
        "其他补充事宜",
        "中标（成交）信息",
        "中标(成交)信息",
    ):
        assert is_footnote_or_junk_lot_key(hdr) is True


def test_actor_bound_oem_auth_policy_and_branch_office_mask():
    # Branch office / parent company legal authorization must NOT be misclassified as OEM manufacturer auth
    shenzhen_branch_auth = "分支机构投标的，须提供总公司授权文件且授权书载明其民事责任由总公司承担。"
    assert has_oem_auth_positive_cue(shenzhen_branch_auth) is False
    val, _ = extract_oem_auth_required([shenzhen_branch_auth])
    assert val is False

    # Legal representative authorization alone must NOT trigger OEM auth
    assert has_oem_auth_positive_cue("提供法定代表人授权委托书及被授权人身份证复印件") is False

    # Genuine OEM manufacturer authorization triggers cleanly
    true_oem = "投标产品非投标人自主生产的，须提供制造商针对本项目的唯一授权书及售后服务承诺函。"
    assert has_oem_auth_positive_cue(true_oem) is True
    val_true, _ = extract_oem_auth_required([true_oem])
    assert val_true is True


def test_requirement_slot_spec_rejects_schedule_and_url_noise():
    assert is_non_eligibility_slot_text("https://ggzy.gz.gov.cn/jyyw/index.html") is True
    assert is_non_eligibility_slot_text("2026-12-01 09:00至2026-12-10 17:00") is True
    assert is_non_eligibility_slot_text("投标文件递交截止时间：2026年12月15日 09:30") is True
    assert is_non_eligibility_slot_text("详见招标文件（第二章）") is True
    assert is_non_eligibility_slot_text("具体内容详见本项目招标公告") is True
    assert is_non_eligibility_slot_text("具有有效的医疗器械经营许可证或生产许可证") is False


def test_org_seal_suffix_cleaning():
    assert clean_org_name("某某医院(需盖企业章及法人签字)") == "某某医院"
    assert clean_org_name("深圳市某设备有限公司（加盖公章）") == "深圳市某设备有限公司"


def test_taxonomy_m3_precision_guards_and_tags():
    # Academic databases must NOT be misclassified as it_software, while real IT DB platforms ARE
    assert "it_software" not in classify_title_subject_categories("清华大学2026年ACM及IEL外文数据库采购项目")
    assert "it_software" in classify_title_subject_categories("清华大学智慧校园大数据应用平台及软件系统开发项目")
    assert "medical_consumables" in classify_title_subject_categories("某公安局DNA实验室法医耗材及基因检测试剂采购")
    assert "medical_consumables" not in classify_title_subject_categories("某市政府办公耗材硒鼓墨盒粉盒定点采购")

    # Construction engineering vs ancillary supervision/mapping
    assert "construction_engineering" not in classify_title_subject_categories("某区农村不动产测绘及地籍确权登记服务")
    assert "construction_engineering" not in classify_title_subject_categories("某地铁线路施工监理招标公告")

    # Medical gloves vs industrial labor gloves & nursing guards
    assert "medical_consumables" not in classify_title_subject_categories("某供电局绝缘手套及劳保手套采购")
    assert "medical_consumables" in classify_title_subject_categories("某人民医院一次性医用灭菌橡胶检查手套采购")

    # Security highway tollgate / guard booth negative guard
    assert "security_weak_current" not in classify_title_subject_categories("某高速公路收费站安全防护门岗亭修缮项目")

    # IT semantic tags & EPC shield tunnel segments
    tags = derive_it_subcategory_tags("智慧园区信创云平台及国产化服务器大模型一体机采购", [], ["it_software"], "goods")
    assert any(t.startswith("IT-") for t in tags)
    assert is_epc_material_goods_title("某轨道交通工程盾构管片采购项目") is True
