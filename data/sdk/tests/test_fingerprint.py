"""Tests for miaoqia.sdk.fingerprint pure content fingerprinting and project identity normalization."""
from __future__ import annotations

from miaoqia.sdk.fingerprint import (
    body_fingerprint_from_document,
    body_fingerprint_from_notice,
    classify_project_scope,
    dice_3gram,
    extract_explicit_lot_key,
    extract_subproject_or_lot_token,
    is_junk_core_title,
    is_junk_project_code,
    normalize_buyer_equiv_name,
    normalize_core_title,
    normalize_project_code,
    region_compatible,
    simhash_bands,
    simhash_hamming,
)


def test_body_fingerprint_ignores_source_url_and_volatile_ui_chrome():
    doc_a = {
        "snapshot_ref": "snp_" + "1" * 26,
        "source_url": "https://czggzy.example.gov/contract/11111111",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "常州市某道路工程合同公告"},
            {"index": 1, "kind": "paragraph", "text": "阅读次数：123"},
            {"index": 2, "kind": "paragraph", "text": "合同编号：CZ-2026-001 合同金额：3500000元"},
            {"index": 3, "kind": "paragraph", "text": "打印"},
        ],
    }
    doc_b = {
        "snapshot_ref": "snp_" + "2" * 26,
        "source_url": "https://czggzy.example.gov/contract/99999999?t=999",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "常州市某道路工程合同公告"},
            {"index": 1, "kind": "paragraph", "text": "阅读次数：8842"},
            {"index": 2, "kind": "paragraph", "text": "合同编号：CZ-2026-001　合同金额：3500000元"},
            {"index": 3, "kind": "paragraph", "text": "关闭"},
        ],
    }
    h_a, sim_a, bands_a = body_fingerprint_from_document(doc_a)
    h_b, sim_b, bands_b = body_fingerprint_from_document(doc_b)
    assert h_a == h_b
    assert sim_a == sim_b
    assert bands_a == bands_b
    assert simhash_hamming(sim_a, sim_b) == 0


def test_notice_body_fingerprint_and_simhash_pigeonhole_property():
    base_fact = {
        "id": "ntc_" + "A" * 26,
        "version": 1,
        "notice_type": "award",
        "title": {"value": "安徽省立医院麻醉机等医疗设备采购中标结果公告"},
        "project_code": {"value": "AHSL-2026-0881"},
        "buyer": {"name_raw": "安徽省立医院"},
        "award_amount": {"value": "2480000", "currency": "CNY"},
        "lots": [{"lot_key": "1", "bid_results": [{"stage": "award", "bidder": {"name_raw": "安徽某医疗科技有限公司"}, "price": {"value": "2480000", "currency": "CNY"}}]}],
    }
    mirror_fact = {
        **base_fact,
        "id": "ntc_" + "B" * 26,
        "observed_at": "2026-12-09T01:00:00Z",
        "rights_tags": ["public:national-public-resources"],
    }
    unrelated = {
        **base_fact,
        "id": "ntc_" + "C" * 26,
        "notice_type": "tender",
        "title": {"value": "四川省成都市某高速公路路面大修施工总承包招标公告"},
        "project_code": {"value": "SCJT-2026-9901"},
        "buyer": {"name_raw": "四川省交通运输厅公路局"},
        "award_amount": None,
        "budget": {"value": "98000000", "currency": "CNY"},
        "lots": [],
    }
    h1, s1, b1 = body_fingerprint_from_notice(base_fact)
    h2, s2, b2 = body_fingerprint_from_notice(mirror_fact)
    h3, s3, _ = body_fingerprint_from_notice(unrelated)
    assert h1 == h2 and s1 == s2 and b1 == b2
    assert h1 != h3
    assert simhash_hamming(s1, s3) > 3
    assert any(x == y for x, y in zip(simhash_bands(s1), simhash_bands(s2)))


def test_scope_classification_isolates_ancillary_from_main_works():
    assert classify_project_scope("怀远经开区汽车零部件产业园建设一期施工总承包招标公告") == "main"
    assert classify_project_scope("怀远经开区汽车零部件产业园建设一期项目EPC监理中标结果公告") == "ancillary:supervision"
    assert classify_project_scope("某医院门诊楼工程造价咨询及跟踪审计招标公告") == "ancillary:cost_audit"
    assert classify_project_scope("某园区勘察设计服务采购公告") == "ancillary:design"
    assert classify_project_scope("某高速公路机电工程施工及监理招标公告") == "main"
    assert classify_project_scope("中国化学国际工程智能装备制造基地项目西泽塘地块（一期）地基处理专项设计及施工工程采购招标公告") == "main"
    assert classify_project_scope("某项目初步设计及施工图设计招标公告") == "ancillary:design"
    assert classify_project_scope("某项目设计及施工图审查服务") == "ancillary:design"
    assert classify_project_scope("某市政施工工程监理招标公告") == "ancillary:supervision"
    assert classify_project_scope("浙江求是招标代理有限公司关于浙江工业大学合成生物人工智能算力平台中标(成交)结果公告") == "main"
    assert classify_project_scope("嘉兴市建新工程造价咨询事务所有限公司关于2027年创新人才培养计划中标(成交)结果公告") == "main"
    assert classify_project_scope("常州检验检测标准认证研究院计量检验检测设备更新项目中标公告") == "main"
    assert classify_project_scope("北京市海淀区妇幼保健院医疗设备采购项目标包3：无创血液动力检测系统") == "main"
    assert classify_project_scope("XX项目施工监理服务招标公告") == "ancillary:supervision"
    assert classify_project_scope("XX项目招标代理机构比选公告") == "ancillary:agency"
    assert classify_project_scope("XX大桥解危维修工程业主外委质量检测项目") == "ancillary:testing"
    assert classify_project_scope("广西拓万工程咨询有限公司 关于广西北流经济技术开发区控制性详细规划编制服务的更正公告") == "main"
    assert classify_project_scope("广西盛元华工程咨询有限公司马山县文物修缮保护工程项目") == "main"
    assert classify_project_scope("烟台幼儿师范高等专科学校高水平专业群人才培养质量检测系统项目中标公告") == "main"


def test_is_ancillary_engineering_split_title_strips_agency_prefix_and_keeps_hardware():
    from miaoqia.sdk.canon import is_ancillary_engineering_split_title

    assert is_ancillary_engineering_split_title("宁波国咨工程造价咨询有限公司关于高新区数字消防服务平台（二期）中标(成交)结果公告") is False
    assert is_ancillary_engineering_split_title("浙江省工程咨询有限公司关于2026年绍兴鲁迅纪念馆智慧旅游信息化平台运维项目（第二次）的公开招标公告") is False
    assert is_ancillary_engineering_split_title("浙江凌鼎工程咨询有限公司关于2026年青田县贵岙乡高标准农田建设项目（二次）中标(成交)结果公告") is False
    assert is_ancillary_engineering_split_title("北京市海淀区妇幼保健院医疗设备采购项目标包3：无创血液动力检测系统") is False
    assert is_ancillary_engineering_split_title("某医院门诊楼工程造价咨询及跟踪审计招标公告") is True
    assert is_ancillary_engineering_split_title("某园区建设项目可研编制服务招标公告") is True
    assert is_ancillary_engineering_split_title("某产业园可行性研究报告编制项目") is True


def test_project_code_normalization_preserves_subprojects_and_strips_lots():
    assert is_junk_project_code("/") is True
    assert is_junk_project_code("无编号") is True
    assert is_junk_project_code("XM-2026-001") is False

    c1, b1, s1, he1 = normalize_project_code("11000026210200166233-XM007")
    c2, b2, s2, he2 = normalize_project_code("11000026210200166233-XM008")
    assert c1 == "11000026210200166233-XM007"
    assert b1 == c1 and s1 == "XM007" and he1 is True
    assert c2 == "11000026210200166233-XM008"
    assert b2 == c2 and s2 == "XM008" and he2 is True
    assert b1 != b2  # Subprojects NEVER collide!

    lc, lb, ls, lhe = normalize_project_code("JSGGZY－2026－1001－01")
    assert lc == "JSGGZY-2026-1001-01"
    assert lb == "JSGGZY-2026-1001"
    assert ls is None and lhe is True


def test_core_title_buyer_token_dice_and_region_compatibility():
    t1 = "【公开】关于南京市建邺区政务云扩容采购项目（第二次）招标公告"
    t2 = "[竞争性磋商]南京市建邺区政务云扩容采购项目成交结果公告"
    assert normalize_core_title(t1) == normalize_core_title(t2) == "南京市建邺区政务云扩容采购项目"
    assert dice_3gram(normalize_core_title(t1), normalize_core_title(t2)) == 1.0
    assert extract_subproject_or_lot_token(None, "某项目一标段招标公告") == "seg:1"
    assert extract_subproject_or_lot_token(None, "某项目二标段中标公告") == "seg:2"
    assert normalize_buyer_equiv_name("安徽省交通运输厅（本级）") == "安徽省交通运输厅"
    assert normalize_buyer_equiv_name("保证投标人的资格条件满足招标文件的有关要求") is None
    assert normalize_buyer_equiv_name("详见招标文件") is None
    assert normalize_buyer_equiv_name("详见附件") is None
    assert region_compatible("320100", "320000") is True
    assert region_compatible("320100", "440100") is False
    assert region_compatible("100000", "320100", allow_central_cross_province=False) is False
    assert region_compatible("100000", "320100", allow_central_cross_province=True) is True

    # Wave 14B: junk boilerplate section headings return empty core title
    for junk_title in ("一、项目概况与询价范围", "2. 采购需求", "项目基本情况", "中标公告"):
        assert is_junk_core_title(junk_title) is True, junk_title
        assert normalize_core_title(junk_title) == "", junk_title


def test_wave17b_alphanum_engineering_lot_codes_and_guards():
    assert extract_subproject_or_lot_token("2026ABC001", "XX高速公路DCS-TJ-SG01标段施工招标公告") == "code:DCS-TJ-SG01"
    assert extract_subproject_or_lot_token("2026ABC001", "XX高速公路DCS-TJ-SG02标段施工招标公告") == "code:DCS-TJ-SG02"
    assert extract_subproject_or_lot_token("TLGC20260231", "铜陵某工程(TLGC20260231)招标公告") is None
    assert extract_subproject_or_lot_token("2026BFFAZ51573", "某项目(2026BFFAZ51573)采购公告") is None
    lc, lb, _, _ = normalize_project_code("AHJT-2026-SG01")
    assert lc == "AHJT-2026-SG01" and lb == "AHJT-2026"

    c_rem, b_rem, _, he_rem = normalize_project_code("WH100GL26SG0792 （ 任务书编号：FS34022120260439号）")
    assert c_rem == "WH100GL26SG0792" and b_rem == "WH100GL26SG0792" and he_rem is True
    assert normalize_project_code("11000026210200166233-XM007")[0] == "11000026210200166233-XM007"


def test_e1_3digit_ggzy_lot_suffix_and_compound_parent_title_normalization():
    from miaoqia.sdk.canon import is_plausible_uscc, is_valid_gb32100_checksum
    from miaoqia.sdk.fingerprint import normalize_core_title

    # Bare 3-digit serials and year/date-stemmed 1-2 digit serials MUST NOT strip into false shared bases
    for serial_code in (
        "JG2026-14741-001",
        "E3408000010012345-001",
        "CSSC-01-261022-018",
        "CSSC-01-261022-18",
        "CZFYGC202610-002",
        "CZLACG202611-16",
        "TTGZ-QNCG-2026-27",
        "ZWK20261104-1",
        "XCXCG-2025-008",
        "GZ-2026-03-001",
        "2608-440100-04-01-592772",
    ):
        assert normalize_project_code(serial_code)[:2] == (serial_code, serial_code), serial_code

    # Explicit lot markers and non-date-stem 2-digit lot suffixes still normalize cleanly
    assert normalize_project_code("JSGGZY-2026-1001-01")[:2] == ("JSGGZY-2026-1001-01", "JSGGZY-2026-1001")
    assert normalize_project_code("310105000260812128414-05374517-01")[:2] == (
        "310105000260812128414-05374517-01",
        "310105000260812128414-05374517",
    )
    assert normalize_project_code("AHJT-2026-SG01")[:2] == ("AHJT-2026-SG01", "AHJT-2026")

    # Generic template amendment/result titles without project subject map to empty core title
    for generic_tpl in (
        "（询比采购）【河南骏化合成氨10月-雾化喷头两套/7272-PS202610150174】采购变更公告（第5号）",
        "采购变更公告（第6号）",
        "公开招标更正公告",
    ):
        assert normalize_core_title(generic_tpl) == "", generic_tpl
    assert is_junk_core_title("询比采购采购变更公告第6号") is True

    # Compound aggregator `<subproject><stage>-<repeated_parent_prefix>` collapses identically to bare subproject title
    assert normalize_core_title(
        "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC中标结果公告-广州市中心城区东部水环境治理优化布局一期工程"
    ) == normalize_core_title("广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC")

    # GB 32100 authority prefix + MOD-31 check digit validation
    assert is_plausible_uscc("914403007084678371", require_checksum=True) is True
    assert is_valid_gb32100_checksum("914403007084678371") is True
    assert is_plausible_uscc("990204012101002010") is False

    # Explicit lot marker suffix (e.g. DCS-TJ-SG01标段) exempts lot code from own-project-code suppression
    assert extract_explicit_lot_key("苏州北站综合交通枢纽工程DCS-TJ-SG01标段中标公告", "DCS-TJ-SG01") == "code:DCS-TJ-SG01"
    assert extract_subproject_or_lot_token("DCS-TJ-SG01", "苏州北站综合交通枢纽工程DCS-TJ-SG01标段中标公告") == "code:DCS-TJ-SG01"


def test_ws3b_inline_batch_code_subject_coherence():
    from miaoqia.sdk.fingerprint import ProjectCodeEntropyAndCoherencePolicy, strip_subject_title

    buyer = "青海发投碱业有限公司"
    code = "CGXM-SD10070250-2026120132"
    t_hoist = "青海发投碱业有限公司-关于中盐青碱QJCSZ20261209012手板葫芦采购项目-采购公告"
    t_rubber = "青海发投碱业有限公司-关于中盐青碱QJCSZ20261209012胶皮采购项目-采购公告"
    t_poe = "青海发投碱业有限公司-关于中盐青碱QJCSZ20261209012POE交换机采购项目-采购公告"
    t_hoist_awd = "青海发投碱业有限公司-关于中盐青碱QJCSZ20261209012手板葫芦采购项目-中选结果公告"

    assert strip_subject_title(t_hoist, buyer=buyer, code=code) == "手板葫芦"
    assert strip_subject_title(t_rubber, buyer=buyer, code=code) == "胶皮"
    assert strip_subject_title(t_poe, buyer=buyer, code=code) == "poe交换机"

    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        t_hoist, t_rubber, buyer_a=buyer, buyer_b=buyer, code_a=code, code_b=code
    ) is False
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        t_hoist, t_poe, buyer_a=buyer, buyer_b=buyer, code_a=code, code_b=code
    ) is False
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        t_rubber, t_poe, buyer_a=buyer, buyer_b=buyer, code_a=code, code_b=code
    ) is False
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        t_hoist, t_hoist_awd, buyer_a=buyer, buyer_b=buyer, code_a=code, code_b=code
    ) is True

    # Positive preservation: multi-lot EPC & VBP titles remain coherent
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "霍邱至金寨高速公路项目特许经营者招标公告",
        "霍邱至金寨高速公路项目特许经营者中标结果公告",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC",
        "广州市中心城区东部水环境治理优化布局一期工程——配套转输系统东圃化龙区间EPC",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "马鞍山市雨山区湖西片区城市更新EPCO项目监理服务",
        "马鞍山市雨山区湖西片区城市更新EPCO项目",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "关于2025-2026年度广西大型医用设备X射线计算机体层摄影设备集中采购公告",
        "关于2025-2026年度广西大型医用设备X射线计算机体层摄影设备集中采购结果公告",
    ) is True

    # Method-stub vs termination pairs sharing identical PS code MUST remain coherent (no false split).
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "（询比采购）【胶合板/7295-PS202611120274】采购公告",
        "【询比采购】胶合板/7295-PS202611120274终止公告",
        code_a="7295-PS202611120274",
        code_b="7295-PS202611120274",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "（询比采购）【2026年中种集团新疆种业有限公司加工厂包装耗材采购项目/3600-PS202611150043】采购公告",
        "【询比采购】2026年中种集团新疆种业有限公司加工厂包装耗材采购项目/3600-PS202611150043终止公告",
        code_a="3600-PS202611150043",
        code_b="3600-PS202611150043",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "（询比采购）【氨酸复合肥辅料采购（DA-7）/2416-PS202611180967】采购公告",
        "【询比采购】氨酸复合肥辅料采购（DA-7）/2416-PS202611180967终止公告",
        code_a="2416-PS202611180967",
        code_b="2416-PS202611180967",
    ) is True

    # 4 real same-project multi-stage splits caught in Wave B audit MUST remain coherent.
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "【直接采购】湖北基地---杭州碱泵配件/7030-PS202611201180直接采购事前公告",
        "（直接采购）【湖北基地---杭州碱泵配件/7030-PS202611201180】采购变更公告（第1号）",
        buyer_a="安道麦股份有限公司", buyer_b="安道麦股份有限公司",
        code_a="7030-PS202611201180", code_b="7030-PS202611201180",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "（谈判采购）【JC2026-162(JZ)制造二部高效节能电机推广应用/7043-PS202611231249】采购变更公告（第1号）",
        "【谈判采购】JC2026-162(JZ)制造二部高效节能电机推广应用/7043-PS202611231249终止公告",
        buyer_a="风神轮胎股份有限公司", buyer_b="风神轮胎股份有限公司",
        code_a="7043-PS202611231249", code_b="7043-PS202611231249",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "【直接采购】ZHY-CGSQ00001418/5501-PS202611200413直接采购事前公告",
        "（直接采购）【ZHY-CGSQ00001418/5501-PS202611200413】采购变更公告（第1号）",
        buyer_a="浙江省化工研究院有限公司", buyer_b="浙江省化工研究院有限公司",
        code_a="ZHY-CGSQ00001418", code_b="ZHY-CGSQ00001418",
    ) is True
    assert ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        "如东县栟茶镇江安村26组水产养殖池塘尾水治理改造提升项目招标公告",
        "江苏省工程建设项目中标候选人公示(二次公告)",
        buyer_a="如东县栟茶镇人民政府", buyer_b="如东县栟茶镇人民政府",
        code_a="BCZ2026(招)-095", code_b="BCZ2026(招)-095",
    ) is True




