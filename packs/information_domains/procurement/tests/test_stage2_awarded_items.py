"""Stage 2 Commit 2A regression tests for spec/model filtering, MOF/table awarded items, and contract.items."""
from __future__ import annotations

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.validation import validate_extraction as validate_integrity
from miaoqia_pack_procurement.validation import validate

from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.spec_filter import is_valid_model_or_spec


def _doc(blocks: list[dict]) -> Document:
    return Document({
        "blocks": blocks,
        "media_type": "text/html",
        "pipeline_version": "doc.html@1.0.0",
        "snapshot_ref": "snp_01TEST00000000000000000001",
    })


def _validate(doc: Document, facts: list[dict], evidence: dict) -> None:
    errs = validate_integrity(doc, facts, evidence, semantic_validator=validate)
    assert not errs, errs


def test_spec_filter_rejects_stage0b_noise_and_preserves_real_skus() -> None:
    noise_samples = [
        "配套入户支管、检查井等设施，恢复混凝土路面",
        "安装路灯约213盏，配套电缆、控制器等设施设备",
        "工程设计建筑行业（建筑工程）甲级",
        "检测涉及的业务包括固网语音业务和移动网全业务（含5G）",
        "主要建设内容包括：1、建筑及室内装饰工程：新建建筑面积约3300平方米，包括客房、餐厅、会议室等功能；2、景观工程：停车场及室外景观环境打造；3、基础设施配套：生态沟渠、污水处理设施、水箱、给排水管网、电力设施配套等。",
        "具体详见工程量清单及图纸",
        "包括但不限于投资控制、施工前期、施工图设计、图纸会审、质量保修期和审计过程服务期各阶段监理。",
        "分别为新建酸胡椒湾水池约5km3、清明村盖草坪供水工程新建取水泵站1处、太和村柿子坪供水工程新建拦河堰1处",
        "国产化改造升级",
        "/",
        "无",
        "核心产品为：交换机4。",
        "承诺提供的服务符合兰溪市规定",
        "设计施工总承包",
        "货物",
        "机房UPS电池备电服务",
        "现有存储、虚拟化设备清单中光纤交换机",
        "X线球管为GE公司生产的球管（型号：2216500/D2801A）",
    ]
    for sample in noise_samples:
        assert not is_valid_model_or_spec(sample, is_model=True), f"expected model reject: {sample}"
        assert not is_valid_model_or_spec(sample, is_model=False), f"expected spec reject: {sample}"

    valid_models = [
        "CV-1500",
        "M9 Pro",
        "CardioCare H1210",
        "PSM-E",
        "G6080",
        "DN20~DN40涂塑复合管",
        "3+3厚（上部带保护层）",
        "400克",
        "全生物降解地膜",
        "10 条/盒",
        "无级变速：0-15000/min",
        "10kVA塔式在线式UPS",
        "35kV",
        "2216500/D2801A",
        "SN3000B FC Switch",
    ]
    for sample in valid_models:
        assert is_valid_model_or_spec(sample, is_model=True), f"expected model valid: {sample}"


def test_result_notice_extracts_guangxi_lot_name_table_and_header_unit() -> None:
    doc = _doc([
        {"index": 0, "kind": "paragraph", "text": "平乐县人民医院便携式彩色多普勒超声系统采购中标结果公告"},
        {"index": 1, "kind": "paragraph", "text": "采购人名称：平乐县人民医院"},
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "中标（成交）金额(元)"}, {"text": "中标供应商名称"}],
                [{"text": "1"}, {"text": "728000"}, {"text": "广西中轩科技有限公司"}],
            ],
        },
        {
            "index": 3,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "标项名称"}, {"text": "标的名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价(元)"}],
                [{"text": "1"}, {"text": "便携式彩色多普勒超声系统采购"}, {"text": "便携式彩色多普勒超声系统"}, {"text": "迈瑞"}, {"text": "M9 Pro"}, {"text": "1套"}, {"text": "728000"}],
            ],
        },
    ])
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    _validate(doc, res.facts, ctx.evidence)
    aitems = res.facts[0]["lots"][0]["bid_results"][0]["awarded_items"]
    assert len(aitems) == 1
    assert aitems[0]["brand"]["value"] == "迈瑞"
    assert aitems[0]["model"]["value"] == "M9 Pro"
    assert aitems[0]["unit_price"]["value"] == "728000"
    assert aitems[0]["unit_price_unit"]["value"] == "套"


def test_result_notice_extracts_zhejiang_total_price_and_anhui_vertical_cell() -> None:
    doc_zj = _doc([
        {"index": 0, "kind": "paragraph", "text": "杭州师范大学附属医院多导睡眠呼吸监测系统中标结果公告"},
        {"index": 1, "kind": "paragraph", "text": "采购人名称：杭州师范大学附属医院"},
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "中标（成交）金额(元)"}, {"text": "中标供应商名称"}],
                [{"text": "1"}, {"text": "150000"}, {"text": "绍兴润泽健康科技有限公司"}],
            ],
        },
        {
            "index": 3,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "标项名称"}, {"text": "标的名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "总价(元)"}],
                [{"text": "1"}, {"text": "杭州师范大学附属医院多导睡眠呼吸监测系统"}, {"text": "多导睡眠呼吸监测系统"}, {"text": "神踪"}, {"text": "PSM-E"}, {"text": "1"}, {"text": "150000"}],
            ],
        },
    ])
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc_zj, f"{ex.id}@{ex.version}")
    res = ex.extract(doc_zj, ctx)
    assert res.facts
    _validate(doc_zj, res.facts, ctx.evidence)
    ai = res.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai["brand"]["value"] == "神踪"
    assert ai["model"]["value"] == "PSM-E"
    assert ai["total_price"]["value"] == "150000"
    assert "unit_price" not in ai

    doc_ah = _doc([
        {"index": 0, "kind": "paragraph", "text": "池州市人民医院胃肠镜设备采购中标结果公告"},
        {"index": 1, "kind": "paragraph", "text": "采购人：池州市人民医院"},
        {"index": 2, "kind": "paragraph", "text": "中标供应商：合肥某医疗科技有限公司"},
        {"index": 3, "kind": "paragraph", "text": "中标金额：7596900元"},
        {"index": 4, "kind": "paragraph", "text": "四、主要标的信息"},
        {
            "index": 5,
            "kind": "table",
            "rows": [
                [{"text": "货物类"}],
                [{"text": "名称：胃肠镜主机①\n品牌：奥林巴斯等\n规格型号：CV-1500等\n数量：2套\n单价：950000元等"}],
            ],
        },
    ])
    ctx2 = ExtractionContext(doc_ah, f"{ex.id}@{ex.version}")
    res2 = ex.extract(doc_ah, ctx2)
    assert res2.facts
    _validate(doc_ah, res2.facts, ctx2.evidence)
    ai2 = res2.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai2["brand"]["value"] == "奥林巴斯"
    assert ai2["model"]["value"] == "CV-1500"
    assert ai2["quantity"]["value"] == "2"
    assert ai2["unit_price"]["value"] == "950000"
    assert ai2["unit_price_unit"]["value"] == "套"


def test_result_notice_header_unit_span() -> None:
    doc = _doc([
        {"index": 0, "kind": "paragraph", "text": "某医院医疗设备中标公告"},
        {"index": 1, "kind": "paragraph", "text": "采购人：某市人民医院"},
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额(元)"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "型号"}, {"text": "数量"}, {"text": "单价（元/台）"}],
                [{"text": "杭州某器械有限公司"}, {"text": "400000"}, {"text": "彩超"}, {"text": "迈瑞"}, {"text": "DC-80"}, {"text": "2"}, {"text": "200000"}],
            ],
        },
    ])
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    _validate(doc, res.facts, ctx.evidence)
    ai = res.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai["unit_price"]["value"] == "200000"
    assert ai["unit_price_unit"]["value"] == "台"


def test_contract_notice_extracts_items_without_fabricating_missing_unit() -> None:
    doc = _doc([
        {"index": 0, "kind": "paragraph", "text": "大连市农产品质量安全检测试剂采购合同公告"},
        {"index": 1, "kind": "paragraph", "text": "供应商名称：大连某生物科技有限公司"},
        {"index": 2, "kind": "paragraph", "text": "合同金额：120000.00元"},
        {"index": 3, "kind": "paragraph", "text": "1.主要标的信息："},
        {"index": 4, "kind": "paragraph", "text": "主要标的名称：多菌灵残留检测试剂条"},
        {"index": 5, "kind": "paragraph", "text": "单价（元）：10.00"},
        {"index": 6, "kind": "paragraph", "text": "规格型号（或服务要求）：品牌:壹拾智检"},
        {"index": 7, "kind": "paragraph", "text": "规格型号:10 条/盒"},
        {"index": 8, "kind": "paragraph", "text": "主要标的名称：动态心电图机"},
        {"index": 9, "kind": "paragraph", "text": "规格型号（或服务要求）：CardioCare H1210"},
        {"index": 10, "kind": "paragraph", "text": "主要标的数量：3.00"},
        {"index": 11, "kind": "paragraph", "text": "主要标的单价：99666.00 元"},
    ])
    ex = ContractNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    _validate(doc, res.facts, ctx.evidence)
    citems = res.facts[0]["contract"]["items"]
    assert len(citems) == 2
    assert citems[0]["brand"]["value"] == "壹拾智检"
    assert citems[0]["spec"]["value"] == "10 条/盒"
    assert citems[0]["unit_price"]["value"] == "10"
    assert citems[0]["unit_price_unit"]["value"] == "盒"
    assert citems[1]["model"]["value"] == "CardioCare H1210"
    assert citems[1]["quantity"]["value"] == "3.00"
    assert "unit_price" not in citems[1]


def test_model_code_slashes_never_become_weight_units_and_tax_regime_extracted() -> None:
    doc = _doc([
        {"index": 0, "kind": "paragraph", "text": "某医院空调及医疗设备采购中标结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额(元)"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价(含税,元)"}],
                [{"text": "上海某电器有限公司"}, {"text": "11960"}, {"text": "空调"}, {"text": "美的"}, {"text": "KFR-35GW/G3-1A"}, {"text": "2"}, {"text": "5980"}],
                [{"text": "福州某医疗有限公司"}, {"text": "306200"}, {"text": "其他医疗设备"}, {"text": "奥赛福"}, {"text": "OSF-6/T"}, {"text": "1"}, {"text": "306200"}],
            ],
        },
    ])
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    _validate(doc, res.facts, ctx.evidence)
    # Neither KFR-35GW/G3-1A nor OSF-6/T may produce bogus unit_price_unit 'G'/'T'!
    all_items = [
        ai
        for lot in res.facts[0]["lots"]
        for br in lot.get("bid_results") or []
        for ai in br.get("awarded_items") or []
    ]
    for ai in all_items:
        assert (ai.get("unit_price_unit") or {}).get("value") not in ("G", "g", "T", "t", "克", "吨")
        if "unit_price" in ai:
            assert ai.get("tax_regime") == "tax_included"

    # When table provides explicit quantity unit AND tax header, tax_regime is extracted cleanly.
    doc_tax = _doc([
        {"index": 0, "kind": "paragraph", "text": "某机构设备采购结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额(元)"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价(不含税，元/台)"}],
                [{"text": "上海某电器有限公司"}, {"text": "11960"}, {"text": "空调"}, {"text": "美的"}, {"text": "KFR-35GW/G3-1A"}, {"text": "2台"}, {"text": "5980"}],
            ],
        },
    ])
    ctx2 = ExtractionContext(doc_tax, f"{ex.id}@{ex.version}")
    res2 = ex.extract(doc_tax, ctx2)
    assert res2.facts
    _validate(doc_tax, res2.facts, ctx2.evidence)
    ai2 = res2.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai2["unit_price_unit"]["value"] == "台"
    assert ai2["tax_regime"] == "tax_excluded"
    assert ai2["tax_regime_prov"]["evidence_ref"].startswith("ev_")


def test_pre_r33_tax_regime_recall_post_agency_fee_and_delivery_title_guard() -> None:
    """Full-table scan + 2-row header + inline tax recall; post-positioned agency fee rejected; notice title rejected from delivery_scope."""
    # 1) Full-table scan + title-block delivery_scope guard
    doc_tbl = _doc([
        {"index": 0, "kind": "heading", "text": "某医院检验设备采购（含安装）项目（第一包）中标结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额（元）"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "型号"}, {"text": "数量"}, {"text": "单价（元）"}],
                [{"text": "甲器械有限公司"}, {"text": "500000"}, {"text": "生化仪"}, {"text": "贝克曼"}, {"text": "AU5800"}, {"text": "1"}, {"text": "500000"}],
                [{"text": "注"}, {"text": ""}, {"text": "以上单价均为含税价"}, {"text": ""}, {"text": ""}, {"text": ""}, {"text": ""}],
            ],
        },
        {"index": 2, "kind": "paragraph", "text": "采购人：某市中心医院"},
    ])
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc_tbl, f"{ex.id}@{ex.version}")
    res = ex.extract(doc_tbl, ctx)
    assert res.facts
    _validate(doc_tbl, res.facts, ctx.evidence)
    ai = res.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai.get("tax_regime") == "tax_included"
    assert "delivery_scope" not in ai or "公告" not in ai["delivery_scope"]["value"]

    # 2) Post-positioned agency fee: "收取¥3000.00元（含税）。代理服务费..." must NOT emit tax_included
    doc_ag = _doc([
        {"index": 0, "kind": "heading", "text": "某医院彩超采购中标结果公告"},
        {"index": 1, "kind": "paragraph", "text": "五、代理服务收费标准及金额"},
        {"index": 2, "kind": "paragraph", "text": "收取¥3000.00元（含税）。代理服务费由中标人支付。"},
        {
            "index": 3,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额（元）"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "型号"}, {"text": "单价（元）"}],
                [{"text": "乙器械有限公司"}, {"text": "300000"}, {"text": "彩超"}, {"text": "迈瑞"}, {"text": "DC-80"}, {"text": "300000"}],
            ],
        },
        {"index": 4, "kind": "paragraph", "text": "采购人：某县人民医院"},
    ])
    ctx_ag = ExtractionContext(doc_ag, f"{ex.id}@{ex.version}")
    res_ag = ex.extract(doc_ag, ctx_ag)
    assert res_ag.facts
    _validate(doc_ag, res_ag.facts, ctx_ag.evidence)
    ai_ag = res_ag.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai_ag.get("tax_regime", "unknown") == "unknown"

    # 3) 2-row header with parent "单价（含税）"
    doc_2hdr = _doc([
        {"index": 0, "kind": "heading", "text": "某医院监测仪中标结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "中标供应商"}, {"text": "中标金额（元）"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "型号"}, {"text": "单价（含税）"}],
                [{"text": "中标供应商"}, {"text": "中标金额（元）"}, {"text": "货物名称"}, {"text": "品牌"}, {"text": "型号"}, {"text": "元"}],
                [{"text": "丙医疗有限公司"}, {"text": "80000"}, {"text": "监护仪"}, {"text": "迈瑞"}, {"text": "N15"}, {"text": "80000"}],
            ],
        },
        {"index": 2, "kind": "paragraph", "text": "采购人：某市医院"},
    ])
    ctx_2h = ExtractionContext(doc_2hdr, f"{ex.id}@{ex.version}")
    res_2h = ex.extract(doc_2hdr, ctx_2h)
    assert res_2h.facts
    _validate(doc_2hdr, res_2h.facts, ctx_2h.evidence)
    ai_2h = res_2h.facts[0]["lots"][0]["bid_results"][0]["awarded_items"][0]
    assert ai_2h.get("tax_regime") == "tax_included"


def test_batch4_bare_unit_price_column_verified_from_winner_total_and_wan_guard() -> None:
    """Batch 4: infer verified '元' unit for bare '单价' header from winner total arithmetic; reject probable '万元' scale."""
    ex = ResultNoticeExtractor()

    # 1) Shanxi/ZCY positive case: bare '单价' with '总报价（含税价）：2074000（元）'
    doc_sx = _doc([
        {"index": 0, "kind": "heading", "text": "山西大学科研设备采购中标结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "供应商名称"}, {"text": "中标（成交）金额"}],
                [{"text": "1"}, {"text": "中生医疗生物科技（山西）有限公司"}, {"text": "总报价（含税价）：2074000（元）"}],
            ],
        },
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "标项名称"}, {"text": "标的名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价"}],
                [{"text": "1"}, {"text": "包1"}, {"text": "EPR电子自旋共振谱仪"}, {"text": "国仪量子"}, {"text": "EPR200-Plus"}, {"text": "1套"}, {"text": "1974000"}],
                [{"text": "2"}, {"text": "包1"}, {"text": "小动物超声治疗仪"}, {"text": "欢影"}, {"text": "UPG-100"}, {"text": "1套"}, {"text": "100000"}],
            ],
        },
        {"index": 3, "kind": "paragraph", "text": "采购人：山西大学"},
    ])
    ctx_sx = ExtractionContext(doc_sx, f"{ex.id}@{ex.version}")
    res_sx = ex.extract(doc_sx, ctx_sx)
    assert res_sx.facts
    _validate(doc_sx, res_sx.facts, ctx_sx.evidence)
    aitems = res_sx.facts[0]["lots"][0]["bid_results"][0]["awarded_items"]
    assert len(aitems) == 2
    assert [(a["unit_price"]["value"], a["unit_price_unit"]["value"], a.get("tax_regime")) for a in aitems] == [
        ("1974000", "套", "tax_included"),
        ("100000", "套", "tax_included"),
    ]

    # 2) Negative guard: bare '单价' in 万元 (197.4 + 10.0) against 2074000元 winner price must NOT be misread as 元
    doc_neg = _doc([
        {"index": 0, "kind": "heading", "text": "山西大学科研设备采购中标结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "供应商名称"}, {"text": "中标（成交）金额"}],
                [{"text": "1"}, {"text": "中生医疗生物科技（山西）有限公司"}, {"text": "总报价（含税价）：2074000（元）"}],
            ],
        },
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [{"text": "序号"}, {"text": "标项名称"}, {"text": "标的名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价"}],
                [{"text": "1"}, {"text": "包1"}, {"text": "EPR电子自旋共振谱仪"}, {"text": "国仪量子"}, {"text": "EPR200-Plus"}, {"text": "1套"}, {"text": "197.4"}],
                [{"text": "2"}, {"text": "包1"}, {"text": "小动物超声治疗仪"}, {"text": "欢影"}, {"text": "UPG-100"}, {"text": "1套"}, {"text": "10.0"}],
            ],
        },
        {"index": 3, "kind": "paragraph", "text": "采购人：山西大学"},
    ])
    ctx_neg = ExtractionContext(doc_neg, f"{ex.id}@{ex.version}")
    res_neg = ex.extract(doc_neg, ctx_neg)
    assert res_neg.facts
    _validate(doc_neg, res_neg.facts, ctx_neg.evidence)
    aitems_neg = res_neg.facts[0]["lots"][0]["bid_results"][0]["awarded_items"]
    assert aitems_neg
    assert all("unit_price" not in a for a in aitems_neg)

    # 3) Stage F5 WS6: 9-column CCGP result table prefers concrete SKU column (采购标的/报价明细内容)
    # over generic fiscal catalog umbrella ("其他信息化设备" in 品目名称)
    doc_9col = _doc([
        {"index": 0, "kind": "heading", "text": "某厅网络安全防护能力提升项目中标（成交）结果公告"},
        {
            "index": 1,
            "kind": "table",
            "rows": [
                [{"text": "供应商名称"}, {"text": "供应商地址"}, {"text": "中标（成交）金额"}],
                [{"text": "某网络安全技术有限公司"}, {"text": "北京市海淀区"}, {"text": "170,000.00元"}],
            ],
        },
        {
            "index": 2,
            "kind": "table",
            "rows": [
                [
                    {"text": "序号"}, {"text": "供应商名称"}, {"text": "品目号"}, {"text": "品目名称"},
                    {"text": "采购标的"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量（单位）"}, {"text": "单价(元)"},
                ],
                [
                    {"text": "1"}, {"text": "某网络安全技术有限公司"}, {"text": "1-1"}, {"text": "其他信息化设备"},
                    {"text": "下一代防火墙设备"}, {"text": "华为"}, {"text": "USG6635E"}, {"text": "2(台)"}, {"text": "85000.00"},
                ],
            ],
        },
        {"index": 3, "kind": "paragraph", "text": "采购人：某厅信息中心"},
    ])
    ctx_9col = ExtractionContext(doc_9col, f"{ex.id}@{ex.version}")
    res_9col = ex.extract(doc_9col, ctx_9col)
    assert res_9col.facts
    _validate(doc_9col, res_9col.facts, ctx_9col.evidence)
    aitems_9col = res_9col.facts[0]["lots"][0]["bid_results"][0]["awarded_items"]
    assert len(aitems_9col) == 1
    assert aitems_9col[0]["name"]["value"] == "下一代防火墙设备"
    assert aitems_9col[0]["brand"]["value"] == "华为"



