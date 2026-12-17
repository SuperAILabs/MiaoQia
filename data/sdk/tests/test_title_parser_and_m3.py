"""Unit tests for M3.1 TitleStructureParser, ActorBoundPolicySpec, RequirementSlotSpec, Orgs, and Taxonomy."""
from __future__ import annotations

from miaoqia.sdk.canon import (
    classify_title_subject_categories,
    clean_checkbox_policy,
    clean_model_surface,
    clean_org_name,
    derive_it_subcategory_tags,
    extract_oem_auth_required,
    filter_blocked_categories,
    has_oem_auth_positive_cue,
    is_epc_material_goods_title,
    is_non_eligibility_slot_text,
    normalize_brand,
    normalize_procurement_category,
    strip_agency_about_prefix,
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
    assert is_non_eligibility_slot_text("2026-11-05 00:00:00") is True
    assert is_non_eligibility_slot_text("投标文件递交截止时间：2026年12月15日 09:30") is True
    assert is_non_eligibility_slot_text("下载资格预审/招标文件的网络地址：广州交易集团有限公司网站（www.gzggzy.cn）") is True
    assert is_non_eligibility_slot_text("投标人应在截止时间前通过广州交易集团有限公司（广州公共资源交易中心）交易平台网站递交电子投标文件") is True
    assert is_non_eligibility_slot_text("其他要求：详见本项目招标公告") is True
    assert is_non_eligibility_slot_text("详见招标文件（第二章）") is True
    assert is_non_eligibility_slot_text("具体内容详见本项目招标公告") is True
    assert is_non_eligibility_slot_text("未被列入信用中国网站(www.creditchina.gov.cn)失信被执行人及中国政府采购网(www.ccgp.gov.cn)严重违法失信行为记录名单") is False
    assert is_non_eligibility_slot_text("具有有效的医疗器械经营许可证或生产许可证") is False


def test_org_seal_suffix_cleaning():
    assert clean_org_name("某某医院(需盖企业章及法人签字)") == "某某医院"
    assert clean_org_name("深圳市某设备有限公司（加盖公章）") == "深圳市某设备有限公司"


def test_taxonomy_m3_precision_guards_and_tags():
    # Academic databases must NOT be misclassified as it_software, while real IT DB platforms ARE
    assert "it_software" not in classify_title_subject_categories("清华大学2026年ACM及IEL外文数据库采购项目")
    assert "it_software" in classify_title_subject_categories("清华大学智慧校园大数据应用平台及软件系统开发项目")
    # Forensic/police labs without clinical cues are excluded from clinical medical_consumables;
    # hospital IVD/clinical gene reagents remain medical_consumables.
    assert "medical_consumables" not in classify_title_subject_categories("某公安局DNA实验室法医耗材及基因检测试剂采购")
    assert "medical_consumables" in classify_title_subject_categories("某人民医院临床基因检测试剂及体外诊断耗材采购")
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

    # Commit C P1-2: host-lot material isolation & buyer prefix hygiene while preserving region extraction
    host_pipe = "广西南宁市邕北灌区工程施工Ⅰ标、Ⅱ标盾构管片采购"
    assert extract_core_subject_title(host_pipe) == "盾构管片采购"
    pipe_cats = classify_title_subject_categories(host_pipe)
    assert "water_conservancy_agriculture" not in pipe_cats and "construction_engineering" not in pipe_cats
    assert normalize_procurement_category("works", host_pipe, ["building_materials"]) == "goods"

    emall_sw = "上海市建设工程安全质量监督总站关于办公软件的网上超市采购项目成交公告"
    assert strip_agency_about_prefix(emall_sw).startswith("上海市")
    assert normalize_procurement_category("works", emall_sw, ["it_software"]) == "goods"

    med_it = "浙江国际招投标有限公司关于浙江省医疗器械检验研究院院务治理应用国产适配采购项目中标(成交)结果公告"
    assert "medical_equipment" not in classify_title_subject_categories(med_it)
    assert "medical_equipment" in classify_title_subject_categories("浙江省医疗器械检验研究院医用超声诊断仪采购项目")

    # Commit E: portal/echo stripping must NOT trigger host_isolated on works titles;
    # genuine host-lot isolation must route services and keep subcontracting as works.
    echo_works = "汇长大厦地基基础及主体结构加固工程中标信息-汇长大厦地基基础及主体结构加固工程"
    ebiao_works = "新建长沙至赣州高速铁路云贵厦联络线等工程长沙西站公寓综合楼工程施工总价承包招标公告【电子标】"
    assert normalize_procurement_category("works", echo_works, ["construction_engineering"]) == "works"
    assert normalize_procurement_category("works", ebiao_works, ["construction_engineering"]) == "works"
    assert "construction_engineering" in filter_blocked_categories(["construction_engineering"], echo_works, procurement_category="works")
    assert "construction_engineering" in filter_blocked_categories(["construction_engineering"], ebiao_works, procurement_category="works")

    host_svc = "中国安能一局老鹰岩二级水电站零星工程施工1标机械租赁服务采购项目招标公告"
    host_sub = "中国安能一局阿坝州茂县赤沙较（二期）150MW光伏发电项目施工Ⅱ标光伏场区建安工程劳务分包采购招标公告"
    host_goods_1 = "达州南站站区配套工程施工一标段项目（专业工程暂估价）电梯安装工程设备采购"
    host_goods_2 = "嘉兴至枫南市域铁路强电工程施工标段第一批物资采购招标公告"
    host_goods_3 = "中铁十六局集团地铁工程有限公司科尔沁左翼后旗 2025 年高标准农田建设项目施工第三标段项目经理部软管及农用滴灌带采购"
    assert normalize_procurement_category("works", host_svc, ["construction_engineering"]) == "services"
    assert normalize_procurement_category("works", host_sub, ["construction_engineering"]) == "works"
    assert "construction_engineering" in filter_blocked_categories(["construction_engineering"], host_sub, procurement_category="works")
    assert normalize_procurement_category("works", host_goods_1, ["construction_engineering"]) == "goods"
    assert normalize_procurement_category("works", host_goods_2, ["construction_engineering"]) == "goods"
    assert normalize_procurement_category("works", host_goods_3, ["construction_engineering"]) == "goods"

    # Commit G: taxonomy precision guards & missing procurement_category convergence
    med_sw = "上海市医疗器械检验研究院关于杀毒软件的网上超市采购项目成交公告"
    assert "medical_equipment" not in classify_title_subject_categories(med_sw)
    assert filter_blocked_categories(["medical_equipment", "it_software"], med_sw, procurement_category="goods") == ["it_software"]
    # Body-derived medical_equipment on a non-medical-agency generic title is preserved
    assert filter_blocked_categories(["medical_equipment"], "某市政府采购中心关于一批设备采购项目中标公告", procurement_category="goods") == ["medical_equipment"]

    assert "medical_equipment" not in filter_blocked_categories(["medical_equipment", "it_software"], "浙江省中医院医疗设备管理系统多院区协同升级项目", procurement_category="goods")
    assert "medical_equipment" not in filter_blocked_categories(["medical_equipment"], "2026年医疗设备采购（三十）动物专用多普勒超声成像系统公开招标公告", procurement_category="goods")
    assert "medical_equipment" not in filter_blocked_categories(["medical_equipment"], "关于安吉县人民医院基于CT肿瘤AI早筛查项目的竞争性磋商公告", procurement_category="goods")
    assert "medical_equipment" not in filter_blocked_categories(["medical_equipment", "education_research"], "滁州城市职业学院医学院教学设备购置（二次）更正公告", procurement_category="goods")
    assert "medical_equipment" not in filter_blocked_categories(["medical_equipment"], "上海中医药大学多组学超高分辨率液质联用仪采购结果公告", procurement_category="goods")
    assert "medical_equipment" in filter_blocked_categories(["medical_equipment"], "浙江省医疗器械检验研究院高分辨质谱液相色谱质谱联用仪项目中标结果公告", procurement_category="goods")

    assert "medical_consumables" not in filter_blocked_categories(["medical_consumables"], "市质检院2026年课题研究类采购项目——试剂耗材采购项目竞争性磋商公告", procurement_category="goods")
    assert "medical_consumables" not in filter_blocked_categories(["medical_consumables"], "保定市动物疫病预防控制中心2026年监测试剂耗材采购结果公告", procurement_category="goods")
    assert "medical_consumables" not in filter_blocked_categories(["medical_consumables"], "温岭市公安局毛发毒品检测-试剂耗材采购中标结果公告", procurement_category="goods")

    assert "security_weak_current" not in filter_blocked_categories(["security_weak_current"], "新邵县大新镇三级公路弱电杆线迁移工程", procurement_category="works")
    assert "security_weak_current" not in filter_blocked_categories(["security_weak_current", "environmental_protection"], "来宾市2026年大气污染防治监控平台服务采购项目比选公告", procurement_category="services")
    assert "security_weak_current" in filter_blocked_categories(["security_weak_current"], "防城港市大气污染应急管控视频监控系统建设成交公告", procurement_category="services")

    assert "it_software" not in filter_blocked_categories(["it_software"], "中国铁塔广西分公司2026年百色政企客户网络通讯工程综合布线服务采购项目比选公告", procurement_category="services")
    assert "it_software" not in filter_blocked_categories(["it_software"], "关于仙居县人工智能创新发展思路研究的竞争性磋商公告", procurement_category="services")
    assert "it_software" in filter_blocked_categories(["it_software"], "综合布线、安防设备及广播等信息化建设结果公告", procurement_category="services")

    assert normalize_procurement_category("", "大连市金州区第二人民医院诊疗服务能力提升项目-全自动生化分析仪采购中标结果公告", ["medical_equipment"]) == "goods"
    assert normalize_procurement_category("", "核酸检测试剂（TMA-化学发光法）合同公告", ["medical_consumables"]) == "goods"
    assert normalize_procurement_category("", "靖宇县疾病预防控制中心购置用电及取暖设备项目中标结果公告", []) == "goods"
    assert normalize_procurement_category("", "三亚中央商务区地块项目精装工程（二标段）终止公告", []) == "works"
    assert normalize_procurement_category("", "二矿区深部开采工程废标公示", []) == "works"
    assert normalize_procurement_category("", "北京市2026年中央财政国土绿化项目中标候选人公示", []) == "works"
    assert normalize_procurement_category("", "大连新机场空管工程塔台业务区建筑工程中标结果公示", ["construction_engineering"]) == "works"
    assert normalize_procurement_category("", "绥阳县公安局“三中心”建设项目合同公告", []) == "works"
    assert normalize_procurement_category("", "2026年第三批铁路建设项目钢轨联合采购项目招标公告", []) != "works"
    assert normalize_procurement_category("", "双甸镇镇宗线、石曙线维修工程", []) == "works"
    assert normalize_procurement_category("", "广西全州农村合作银行劳务外包项目流标公告", ["financial_legal_admin"]) == "services"
    assert normalize_procurement_category("", "安庆市社会治理一体化平台项目（五包）终止公告", ["it_software"]) == "services"
    assert normalize_procurement_category("", "南通技术中心分析实验室Sciex液质维修终止公告", []) == "services"

    # M4.5a: taxonomy precision guards & works demotion
    assert "medical_consumables" in filter_blocked_categories(
        ["medical_consumables"], "某医院检验科体外诊断试剂配送服务项目", procurement_category="services"
    )
    assert "medical_equipment" not in classify_title_subject_categories("上海市水生野生动植物保护研究中心养殖池康复诊疗升降平台的公开招标公告")
    assert "medical_equipment" not in classify_title_subject_categories("[公开]北京农业职业学院动物超声影像实训室建设项目中标公告")
    assert "medical_equipment" not in classify_title_subject_categories("江苏大学大口径核磁共振成像分析仪中标公告采购包1")
    assert "medical_equipment" not in classify_title_subject_categories("杭州市中医院6号楼7层病房装修医用气体系统项目中标(成交)结果公告")
    assert "medical_equipment" not in classify_title_subject_categories("门诊手术室、内科楼四楼乳腺中心及配套手术室装修项目(二次)结果公告")
    assert "medical_consumables" not in classify_title_subject_categories("2026年度DNA、理化实验室案件检测试剂耗材（进口）项目招标公告")
    assert "security_weak_current" not in classify_title_subject_categories("某市污染源自动监控系统建设监理项目")
    assert "municipal_infrastructure" not in classify_title_subject_categories("某市路灯节能改造能源托管服务")
    assert "it_software" not in classify_title_subject_categories("某职业学院数字化教材开发建设采购项目")

    assert normalize_procurement_category("works", "G205旌德段美丽公路建设项目（补充设计）中标结果公示", []) == "services"
    assert normalize_procurement_category("works", "厦门市湖里区2026P13地块及配套工程（设计“评定分离”）中标结果公示", []) == "services"
    assert normalize_procurement_category("works", "坪山大道综合改造工程（北段）评估服务项目招标失败公告", []) == "services"
    assert normalize_procurement_category("works", "临海市高标准农田建设工程质量和管护保险项目的公开招标公告", []) == "services"
    assert normalize_procurement_category("works", "广西南方丘陵山地带历史遗留废弃矿山生态修复工程项目-贵港子项目详细勘查竞争性磋商公告", []) == "services"
    assert normalize_procurement_category("works", "某市路灯节能改造能源托管服务", []) == "services"
    assert normalize_procurement_category("works", "东方枢纽上海东站站场区上盖开发A2-N2地块新建工程电缆材料中标结果公示", []) == "goods"
    assert normalize_procurement_category("", "某单位机电设备维保中标结果公示", []) != "goods"
    assert "medical_equipment" in filter_blocked_categories(["medical_equipment"], "某公安医院医疗设备采购项目", procurement_category="goods")
    assert "medical_consumables" in filter_blocked_categories(["medical_consumables"], "某公安医院体外诊断试剂采购项目", procurement_category="goods")
    assert "medical_equipment" in filter_blocked_categories(["medical_equipment"], "深圳市宝安区空海医院自动发药系统等设备采购项目中标（成交）结果公告", procurement_category="goods")
    assert "medical_equipment" in filter_blocked_categories(["medical_equipment"], "某医院X射线机采购项目", procurement_category="goods")

    # M4.2: template vars (${...}), trailing 等 & geo brand/model cleaning, HTML org stripping
    assert (
        clean_checkbox_policy("产品应是来自中华人民共和国${或是与中华人民共和国有正常贸易与往来的国家或地区}的成熟稳定的产品。")
        == "产品应是来自中华人民共和国或是与中华人民共和国有正常贸易与往来的国家或地区的成熟稳定的产品。"
    )
    assert clean_checkbox_policy("进口产品：${isImport}不允许") == "进口产品：不允许"
    assert normalize_brand("天津 索维等") == "索维"
    assert normalize_brand("苏州迈瑞") == "迈瑞"
    assert normalize_brand("北京同仁堂") == "北京同仁堂"
    assert normalize_brand("一等") == "一等"
    assert clean_model_surface("SW-2100等") == "SW-2100"
    assert clean_org_name('<span style="font-weight:normal">某科技有限公司</span>') == "某科技有限公司"

    # M4.3: bare facility nouns and 1-2 digit rank-glued CJK junk rejected while preserving valid digit-prefixed orgs
    from miaoqia.sdk.canon import is_junk_org
    for bad in ("3抚松县枫林电站", "抚松县枫林电站", "某220千伏变电站", "2某某工程标段"):
        assert is_junk_org(bad), bad
    for good in (
        "抚松县枫林电站有限责任公司",
        "南京市公路事业发展中心宁马收费站",
        "湖南安化抽水蓄能电站",
        "3M中国有限公司",
        "360数科科技有限公司",
        "301医院",
        "701研究所",
        "3501工厂",
        "21世纪教育集团",
        "58同城",
    ):
        assert not is_junk_org(good), good
