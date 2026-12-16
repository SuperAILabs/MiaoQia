"""Unit tests for GB/T 2260 region resolver and verbatim find_region_span."""
from __future__ import annotations

import re

from miaoqia.sdk import (
    Document, ExtractionContext, find_buyer_region_span, find_region_span, html_to_document, resolve_region,
)
from miaoqia.sdk.regions import CITIES, PROVINCES, REGION_CODES
from miaoqia.sdk.validation import validate_extraction, validate_field_quotes

SNP = "snp_" + "0" * 26


def test_all_region_codes_are_valid_six_digit_gbt2260():
    assert len(set(PROVINCES.values())) == 31
    assert len(CITIES) >= 120
    for name, code in REGION_CODES.items():
        assert re.fullmatch(r"[0-9]{6}", code), f"{name}: {code}"


def test_resolve_region_provinces_cities_and_composite_addresses():
    assert resolve_region("安徽省") == "340000"
    assert resolve_region("安徽") == "340000"
    assert resolve_region("新疆维吾尔自治区") == "650000"
    assert resolve_region("西藏") == "540000"
    assert resolve_region("重庆市") == "500000"
    assert resolve_region("合肥市") == "340100"
    assert resolve_region("宣城") == "341800"
    assert resolve_region("上饶市") == "361100"
    assert resolve_region("泸州市") == "510500"
    # Composite address resolves to more specific prefecture city over province.
    assert resolve_region("安徽省合肥市高新区创新大道100号") == "340100"
    assert resolve_region("江苏省苏州市工业园区") == "320500"
    # Direct-administered municipalities & districts must NOT be overridden by street names containing another city.
    assert resolve_region("上海市南京东路100号") == "310000"
    assert resolve_region("北京市西安门大街1号") == "110000"
    assert resolve_region("天津市南京路88号") == "120000"
    assert resolve_region("重庆市渝中区西安路12号") == "500103"
    assert resolve_region("合肥市庐阳区亳州路街道社区卫生服务中心") == "340103"
    assert resolve_region("庐阳区亳州路街道社区卫生服务中心") == "340103"
    assert resolve_region("亳州路街道") is None
    assert resolve_region("中国电信股份有限公司万州分公司") == "500101"
    assert resolve_region("未知地点") is None
    assert resolve_region("") is None


def test_resolve_region_cobrand_hospitals_and_sub_span_verbatim():
    assert resolve_region("北京天坛医院安徽医院") == "340000"
    assert resolve_region("首都医科大学附属北京天坛医院安徽医院医疗设备采购项目") == "340000"
    assert resolve_region("上海市第六人民医院安徽医院项目") == "340000"
    assert resolve_region("安徽医科大学第一附属医院") == "340000"
    assert resolve_region("安徽省合肥市安徽医科大学第一附属医院") == "340100"
    assert resolve_region("浙江大学医学院附属第一医院江西医院") == "360000"
    # Multi-hop National Regional Medical Centers must resolve to the trailing host region, not Beijing.
    assert resolve_region("首都医科大学附属北京儿童医院新疆医院") == "650000"
    assert resolve_region("首都医科大学附属北京儿童医院安徽医院") == "340000"
    assert resolve_region("首都医科大学附属北京中医医院内蒙古医院") == "150000"

    html_xj = "<h1>首都医科大学附属北京儿童医院新疆医院核磁共振采购公告</h1>"
    doc_xj = Document(html_to_document(html_xj, SNP))
    span_xj = find_region_span(doc_xj, allow_title_or_buyer=True)
    assert span_xj is not None and span_xj.text == "新疆" and doc_xj.quote(span_xj.locator()) == "新疆"

    html = "<h1>北京天坛医院安徽医院影像设备采购招标公告</h1><p>采购人：北京天坛医院安徽医院</p>"
    doc = Document(html_to_document(html, SNP))
    ctx = ExtractionContext(doc, "proc.test@0.1.0")
    span = find_region_span(doc, allow_title_or_buyer=True)
    assert span is not None and span.text == "安徽"
    loc = ctx.region(span)
    assert loc is not None and loc["code"] == "340000" and loc["name_raw"] == "安徽"
    assert doc.quote(span.locator()) == "安徽"
    assert not validate_extraction(doc, [{"location": loc}], ctx.evidence)


def test_find_region_span_priority_and_verbatim_provenance():
    # 1. Explicit labeled location wins over title and buyer.
    html1 = (
        "<h1>安徽省某市政管网工程招标公告</h1>"
        "<p>项目地点：安徽省芜湖市镜湖区</p>"
        "<p>招标人：合肥市水务有限公司</p>"
    )
    doc1 = Document(html_to_document(html1, SNP))
    ctx1 = ExtractionContext(doc1, "proc.test@0.1.0")
    span1 = find_region_span(doc1, buyer_span=doc1.find_labeled(["招标人"]))
    assert span1 is not None and span1.text == "镜湖区"
    loc1 = ctx1.region(span1)
    assert loc1 is not None and loc1["code"] == "340202" and loc1["name_raw"] == "镜湖区"
    assert doc1.quote(span1.locator()) == "镜湖区"
    assert not validate_extraction(doc1, [{"location": loc1}], ctx1.evidence)
    assert not validate_field_quotes(doc1, [{"location": loc1}], ctx1.evidence, {"name_raw": ("prov", None)})

    # 2. Without explicit labeled location, default returns None (never conflates portal banner / buyer name).
    html2 = "<h1>江西省上饶市排水管网改造工程中标公告</h1><p>采购人：某单位</p>"
    doc2 = Document(html_to_document(html2, SNP))
    assert find_region_span(doc2) is None
    span2 = find_region_span(doc2, allow_title_or_buyer=True)
    assert span2 is not None and span2.text == "上饶市"
    assert resolve_region(span2.text) == "361100"
    assert doc2.quote(span2.locator()) == "上饶市"

    # 3. Opt-in buyer fallback when allow_title_or_buyer=True.
    html3 = "<h1>管材采购项目招标公告</h1><p>招标人：成都市水务集团有限责任公司</p>"
    doc3 = Document(html_to_document(html3, SNP))
    assert find_region_span(doc3, buyer_span=doc3.find_labeled(["招标人"])) is None
    span3 = find_region_span(doc3, buyer_span=doc3.find_labeled(["招标人"]), allow_title_or_buyer=True)
    assert span3 is not None and span3.text == "成都市"
    assert resolve_region(span3.text) == "510100"
    assert doc3.quote(span3.locator()) == "成都市"

    # 4. No region anywhere -> returns None cleanly.
    html4 = "<h1>管材采购项目招标公告</h1><p>招标人：某工业有限公司</p>"
    doc4 = Document(html_to_document(html4, SNP))
    assert find_region_span(doc4, buyer_span=doc4.find_labeled(["招标人"]), allow_title_or_buyer=True) is None

    # 5. Slice 2D & 2E: expanded prefecture cities & counties resolve cleanly while road guard holds.
    assert resolve_region("内江市第一人民医院医疗设备采购") == "511000"
    assert resolve_region("永顺县中医院医学影像设备采购") == "433127"
    assert resolve_region("城步苗族自治县卫健局信息化项目") == "430529"
    assert resolve_region("中国电信江门分公司监控项目") == "440700"
    assert resolve_region("中山路社区卫生服务中心采购项目") is None
    assert resolve_region("呼伦贝尔电信2026年一体化应急仓采购项目") == "150700"
    assert resolve_region("赤峰电信2026年低空飞行起降站服务保障设施采购项目") == "150400"
    assert resolve_region("江苏省太仓市港区浮桥镇") == "320585"
    assert resolve_region("新疆维吾尔自治区·吐鲁番市·托克逊县") == "650422"
    assert resolve_region("北川羌族自治县卫生健康局设备采购") == "510726"
    assert resolve_region("胡杨河市基础设施建设项目") == "659010"
    assert resolve_region("昆山市第一人民医院医疗设备项目") == "320583"
    assert resolve_region("包河区智慧校园项目") == "340111"

    # 6. Wave 4A: Hubei/nationwide county expansion, 项目监管地 label, buyer fallback & central-SOE HQ guard.
    assert resolve_region("江夏区体育馆维修改造项目") == "420115"
    assert resolve_region("大冶市人民医院设备采购") == "420281"
    html_label = "<h1>设备采购招标公告</h1><p>项目监管地：大冶市</p><p>招标人：某工业有限公司</p>"
    doc_label = Document(html_to_document(html_label, SNP))
    span_label = find_region_span(doc_label, buyer_span=doc_label.find_labeled(["招标人"]))
    assert span_label is not None and span_label.text == "大冶市"
    assert resolve_region(span_label.text) == "420281"

    html_buyer = "<h1>工程建设项目招标公告</h1><p>招标人：江夏区人民医院</p>"
    doc_buyer = Document(html_to_document(html_buyer, SNP))
    buyer_sp = doc_buyer.find_labeled(["招标人"])
    assert find_region_span(doc_buyer, buyer_span=buyer_sp) is None
    fb_span = find_buyer_region_span(doc_buyer, buyer_sp)
    assert fb_span is not None and fb_span.text == "江夏区"
    assert resolve_region(fb_span.text) == "420115"
    assert doc_buyer.quote(fb_span.locator()) == "江夏区"

    html_soe = "<h1>基础设施项目招标公告</h1><p>招标人：中国建筑集团有限公司</p>"
    doc_soe = Document(html_to_document(html_soe, SNP))
    assert find_buyer_region_span(doc_soe, doc_soe.find_labeled(["招标人"])) is None

    # 7. Wave 5B: boundary disambiguation & newly added Sichuan/Jiangxi/Hunan/Jiangsu/Anhui counties.
    assert resolve_region("[永丰县]吉安市永丰县桥北中心城区排水系统提升改造工程") == "360825"
    assert resolve_region("某省海丰县市政工程项目") == "441521"
    assert resolve_region("某省兆丰县市政工程项目") is None
    assert resolve_region("江苏省徐州市丰县市政工程") == "320321"
    assert resolve_region("[丰县]某项目招标公告") == "320321"
    assert resolve_region("新邵县陈家坊镇等5个乡镇江村等25个村高标准农田建设项目") == "430522"
    assert resolve_region("某省新设乡镇江村道路硬化工程") is None
    assert resolve_region("黄山市屯溪区奕棋镇江村村和美乡村精品示范村项目EPCO") == "341002"
    assert resolve_region("江苏省镇江第一人民医院设备采购") == "321100"
    assert resolve_region("巴中市巴州区现代设施农业产业园建设项目") == "511902"
    assert resolve_region("新疆巴州政务信息化项目") == "652800"
    assert resolve_region("射洪市2026年高标准农田建设项目（金华片区）（二次）") == "510981"
    assert resolve_region("浙江省金华市义乌市设备采购") == "330782"
    assert resolve_region("达川区屏南片区老旧小区改造项目") == "511703"
    assert resolve_region("中国电信海安分公司检测设施运行维护项目") == "320685"
    # Phase 1: central ministries / central SOE HQs map to 100000 strictly below specific local regions
    assert resolve_region("财政部政府采购项目") == "100000"
    assert resolve_region("国家电网有限公司") == "100000"
    assert resolve_region("国家电网安徽省电力公司") == "340000"

    # Wave 14B: skip bidder historical performance tables & qualification sections in find_region_span
    html_perf = """
    <h1>江苏省秦淮河防洪治理工程（南京市秦淮东河一期工程）施工7标中标候选人公示</h1>
    <p>招标人：南京市城市建设投资控股（集团）有限责任公司</p>
    <table>
      <tr><td>第一名</td><td>资审业绩</td><td>合同名称</td><td>深圳抽水蓄能电站土建工程</td></tr>
      <tr><td></td><td></td><td>项目地点</td><td>深圳市东北部的盐田区和龙岗区内</td></tr>
      <tr><td></td><td></td><td>竣工时间</td><td>2020年06月15日</td></tr>
    </table>
    """
    doc_perf = Document(html_to_document(html_perf, SNP))
    assert find_region_span(doc_perf, buyer_span=doc_perf.find_labeled(["招标人"])) is None
    html_site_then_perf = """
    <h1>XX基础设施工程招标公告</h1>
    <p>建设地点：南京市</p>
    <h2>二、投标人资格要求</h2>
    <p>项目地点：深圳市</p>
    """
    doc_site = Document(html_to_document(html_site_then_perf, SNP))
    site_sp = find_region_span(doc_site)
    assert site_sp is not None and site_sp.text == "南京市"
    html_perf_then_site = """
    <h1>XX基础设施工程招标公告</h1>
    <h2>二、企业类似业绩要求</h2>
    <p>项目地点：深圳市</p>
    <h2>三、项目基本情况</h2>
    <p>建设地点：南京市</p>
    """
    doc_after = Document(html_to_document(html_perf_then_site, SNP))
    after_sp = find_region_span(doc_after)
    assert after_sp is not None and after_sp.text == "南京市"

    # Wave 17A: vague first label ("施工现场") must continue to next concrete location label
    html_multi_lbl = """
    <h1>道路改造施工招标公告</h1>
    <p>工程地点：施工现场</p>
    <p>招标人地址：山东省烟台市莱山区府后路10号</p>
    """
    doc_multi = Document(html_to_document(html_multi_lbl, SNP))
    multi_sp = find_region_span(doc_multi)
    assert multi_sp is not None and multi_sp.text == "莱山区" and doc_multi.quote(multi_sp.locator()) == "莱山区"


def test_wave20_project_code_source_key_chaoyang_and_agency_prefix_region():
    from miaoqia.sdk import find_title_region_span
    from miaoqia.sdk.canon import (
        effective_region_code,
        resolve_region_from_project_code,
        resolve_region_from_source_key,
    )

    assert resolve_region_from_project_code("E33112720260001001") == "331127"
    assert resolve_region_from_project_code("331127-2026-0001") == "331127"
    assert resolve_region_from_source_key("national-public-resources", "notice:00610123456789abcdef01") == "610000"
    assert resolve_region_from_source_key("national-public-resources", "notice:00670123456789abcdef01") is None
    assert resolve_region_from_source_key("ccgp", "notice:00610123456789abcdef01") is None

    # Agency prefix must be stripped with exact verbatim offset in find_title_region_span
    html_ag = "<h1>宁波中冠工程管理咨询有限公司关于景宁县人民医院设备采购公告</h1>"
    doc_ag = Document(html_to_document(html_ag, SNP))
    title_sp = doc_ag.block_span(0)
    sp_ag = find_title_region_span(doc_ag, title_sp)
    assert sp_ag is not None and sp_ag.text == "景宁县" and doc_ag.quote(sp_ag.locator()) == "景宁县"
    assert effective_region_code(
        "330200",
        location_raw="宁波市",
        title="宁波中冠工程管理咨询有限公司关于景宁县人民医院设备采购公告",
    ) == "331127"

    # National source_key prevents stale 140000 while refining Beijing/Jilin Chaoyang & same-province pcode
    assert effective_region_code(
        "140000",
        source_id="national-public-resources",
        source_key="notice:00610123456789abcdef01",
        project_code="E61070020260001001",
        title="某基础设施建设项目",
    ) == "610700"
    assert effective_region_code(
        "140000",
        source_id="national-public-resources",
        source_key="notice:00110123456789abcdef01",
        title="朝阳区某市政道路维修项目",
    ) == "110105"
    assert effective_region_code(
        None,
        source_id="national-public-resources",
        source_key="notice:00220123456789abcdef01",
        title="长春市某局关于朝阳区老旧小区改造项目",
    ) == "220104"


def test_m43_corridor_masking_and_direct_governed_cities():
    from miaoqia.sdk.canon import effective_region_code, find_region_match_span

    # Corridor masking preserves exact UTF-8/char offsets and skips origin/destination endpoints
    title = "广东省沈阳至海口国家高速公路湛江段改扩建工程"
    span = find_region_match_span(title)
    assert span is not None and span[0] == "440800" and title[span[1] : span[2]] == "湛江"

    # Stored corridor-contaminated region is repaired by effective_region_code
    assert effective_region_code(
        "210100",
        title="G15沈阳至海口国家高速公路湛江段改扩建工程",
        buyer_name="广东交通实业投资有限公司",
    ) == "440800"
    assert effective_region_code(
        "210100",
        title="G15沈阳至海口国家高速公路改造工程",
        buyer_name="广东交通实业投资有限公司",
    ) == "440000"
    assert effective_region_code(
        "110000",
        title="北京至上海高速江苏段养护工程",
        buyer_name="江苏交通控股有限公司",
    ) == "320000"

    # Four direct-governed cities & ambiguous 长安镇 / 横沥镇 / 三乡镇 / 文殊镇
    assert resolve_region("虎门镇片区市政道路整治工程") == "441900"
    assert resolve_region("小榄镇工业园配套设备采购项目") == "442000"
    assert resolve_region("洋浦经济开发区医院医疗设备采购项目") == "460400"
    assert resolve_region("嘉峪关市雄关街道社区卫生服务中心采购项目") == "620200"
    assert resolve_region("东莞市长安镇智慧园区信息化项目") == "441900"
    assert resolve_region("广州市横沥镇市政工程") == "440115"
    assert resolve_region("东莞市横沥镇市政工程") == "441900"
    assert resolve_region("中山市三乡镇医院采购项目") == "442000"
    assert resolve_region("景德镇片区管网改造工程") is None
