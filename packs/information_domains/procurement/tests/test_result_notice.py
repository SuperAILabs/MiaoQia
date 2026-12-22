"""结果公告解析器：真实官方原件上的语义边界与反例（准确率评测见 mq-corpus check --gold reviewed）。"""
from functools import partial
from pathlib import Path

from miaoqia.sdk import ExtractionContext
from miaoqia.sdk.canon import clean_org_name
from miaoqia.sdk.corpus import load_reviewed_sample
from miaoqia.sdk.document import Document
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction as validate_integrity
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.validation import validate

ROOT = Path(__file__).resolve().parents[4]
CORPUS = ROOT / "packs/information_domains/procurement/corpus"
validate_extraction = partial(validate_integrity, semantic_validator=validate)


def _run(doc: Document):
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    result = ex.extract(doc, ctx)
    assert not validate_extraction(doc, result.facts, ctx.evidence)
    return result.facts[0], ctx.evidence


def _sample(name: str):
    doc, _, _ = load_reviewed_sample(CORPUS / f"official-{name}-20261014")
    return doc


def _results(fact):
    return [r for lot in fact["lots"] for r in lot.get("bid_results", [])]


def test_award_lots_keep_each_winner_and_void_only_the_failed_lot():
    fact, evidence = _run(_sample("award"))
    assert fact["notice_type"] == "award"
    assert [r["bidder"]["name_raw"] for r in _results(fact)] == [
        "软通计算机有限公司", "紫光计算机科技有限公司", "联硕电脑（重庆）有限公司", "华为终端有限公司"]
    assert all(r["is_winner"] and r["price_kind"] == "total" for r in _results(fact))
    voided = [lot for lot in fact["lots"] if lot.get("ending")]
    assert [lot["lot_key"] for lot in voided] == ["5"] and "bid_results" not in voided[0]
    # 每个字段都回到原文：证据引用指向的片段与取值一致
    price = _results(fact)[0]["price"]
    assert evidence[price["prov"]["evidence_ref"]]["locator"]["block"] == 22


def test_candidates_are_ranked_but_never_winners():
    fact, _ = _run(_sample("candidate"))
    assert fact["notice_type"] == "candidate"
    assert [(r["rank"], r["stage"]) for r in _results(fact)] == [(1, "candidate"), (2, "candidate"), (3, "candidate")]
    assert not any("is_winner" in r for r in _results(fact))


def test_framework_shortlist_is_not_a_contract_award_and_keeps_tied_ranks():
    fact, _ = _run(_sample("multiwinner"))
    results = _results(fact)
    assert fact["method"] == "framework"
    assert all(r["result_kind"] == "framework_shortlist" and r["is_winner"] is False for r in results)
    assert "price" not in results[0]                     # 最高入围价格不是该供应商的报价
    lot2 = [r["rank"] for r in fact["lots"][1]["bid_results"]]
    assert lot2.count(5) == 2


def test_annual_unit_sum_is_not_a_total_amount():
    fact, _ = _run(_sample("ordinary-multiwinner"))
    results = _results(fact)
    assert len(results) == 5 and fact["lots"][0]["lot_key"] == "unpartitioned"
    assert {r["price_kind"] for r in results} == {"annual_unit_sum"}
    assert fact["quality"]["warnings"][0]["code"] == "UNIT_SUM_NOT_TOTAL"


def test_winner_only_in_attachment_is_not_fabricated():
    fact, _ = _run(_sample("award-amended-original"))
    assert fact["result_details_pending"] is True
    assert _results(fact) == []
    assert fact["award_amount"]["value"] == "2848630"     # 汇总金额不分摊到标包
    assert fact["quality"]["warnings"][0]["code"] == "RESULT_DETAILS_PENDING"


def test_consortium_members_attach_to_the_named_winner():
    fact, _ = _run(_sample("consortium"))
    (result,) = _results(fact)
    assert result["bidder"]["uscc"] == "91321283MADWT8A11R"
    assert [m["name_raw"] for m in result["consortium_members"]] == ["江苏移动信息系统集成有限公司"]


def test_result_amendments_and_other_stages_are_not_parsed_as_results():
    ex = ResultNoticeExtractor()
    for name in ("amendment", "contract", "failure", "acceptance"):
        doc = _sample(name)
        assert not ex.applies(doc, {}), name


def test_supplier_lines_outside_a_result_section_do_not_create_winners():
    """合成反例：没有中标金额与包头的“供应商名称：详见附件”不产生中标人；
    金额出现在供应商之前时不把它挂到后面的供应商上。"""
    html = ("<h1>某项目中标公告（合成样本）</h1><p>供应商名称：详见附件</p><p>中标（成交）金额：12.5 万元</p>"
            "<p>第一包：</p><p>中标（成交）金额：99 万元</p><p>供应商名称：某某建材有限公司</p>")
    doc = Document(html_to_document(html, "snp_" + "0" * 26))
    fact, _ = _run(doc)
    (result,) = _results(fact)
    assert result["bidder"]["name_raw"] == "某某建材有限公司" and "price" not in result
    assert fact["award_amount"]["value"] == "125000" and fact["result_details_pending"] is True


def test_text_value_must_equal_the_quoted_original():
    """反例：文本字段取值被改写（定位与证据哈希仍有效）时，领域校验报告与原文不一致。"""
    doc = _sample("award")
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    fact = ex.extract(doc, ctx).facts[0]
    fact["title"]["value"] = "改写后的标题"
    assert any("文本字段与证据原文不一致" in e for e in validate_extraction(doc, [fact], ctx.evidence))


def test_official_building_pair_has_the_same_code_and_percentage_is_not_money():
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
    pair = {}
    for kind in ("tender", "award"):
        doc, reviewed, _ = load_reviewed_sample(CORPUS / f"official-building-{kind}-20261026")
        ex = TenderNoticeExtractor() if kind == "tender" else ResultNoticeExtractor()
        assert ex.applies(doc, {})
        ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
        result = ex.extract(doc, ctx)
        assert not validate_extraction(doc, result.facts, ctx.evidence)
        pair[kind] = result.facts[0]
        assert pair[kind]["project_code"] == {"value": "XCXCG-2025-008", "prov": pair[kind]["project_code"]["prov"]}
        assert pair[kind]["buyer"]["name_raw"] == reviewed[0]["buyer"]["name_raw"] == "江山市水务有限公司"
    award = pair["award"]
    assert award["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "新兴铸管股份有限公司"
    assert award["lots"][0]["conditions"]["contract_pricing"]["value"] == "76.5000%"
    assert "price" not in award["lots"][0]["bid_results"][0] and "award_amount" not in award


def test_anhui_engineering_award_labels_and_table_headers():
    """安徽工程类中标公告：中标人名称 + 中标价段落格式，以及中标单位/中标价表头。"""
    html = (
        "<h1>某变电站配套工程中标结果公告</h1>"
        "<p>项目编号：AH-2026-GC-001</p>"
        "<p>招标人：国网安徽省电力有限公司</p>"
        "<p>中标人名称：安徽博冠电力工程有限公司</p>"
        "<p>中标价：4453348.33元</p>"
    )
    doc = Document(html_to_document(html, "snp_" + "0" * 26))
    assert ResultNoticeExtractor().applies(doc, {})
    fact, _ = _run(doc)
    assert fact["notice_type"] == "award"
    assert fact["project_code"]["value"] == "AH-2026-GC-001"
    (result,) = _results(fact)
    assert result["stage"] == "award"
    assert result["is_winner"] is True
    assert result["bidder"]["name_raw"] == "安徽博冠电力工程有限公司"
    assert result["price"]["value"] == "4453348.33"
    assert result["price"]["currency"] == "CNY"
    assert result["price_kind"] == "total"

    # 工程类表格表头含“中标人地址”时，不把地址列错认成中标单位列；中标价（万元）正确换算。
    table_html = (
        "<h1>某市政管网工程中标公告</h1>"
        "<table>"
        "<tr><th>包号</th><th>中标人地址</th><th>中标单位</th><th>中标价（万元）</th></tr>"
        "<tr><td>1</td><td>合肥市高新区</td><td>安徽市政建设有限公司</td><td>128.5</td></tr>"
        "</table>"
    )
    table_doc = Document(html_to_document(table_html, "snp_" + "0" * 26))
    table_fact, _ = _run(table_doc)
    (t_result,) = _results(table_fact)
    assert t_result["bidder"]["name_raw"] == "安徽市政建设有限公司"
    assert t_result["bidder"]["address"]["value"] == "合肥市高新区"
    assert t_result["price"]["value"] == "1285000"
    assert t_result["price_kind"] == "total"


def test_candidate_supplier_title_and_paragraph_fallback_with_uscc_and_price():
    """全国公共资源交易平台成交候选供应商公示：归类为 candidate（非 award）且解析段落候选人、信用代码与报价。"""
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    html = (
        "<h1>2026年通讯基站配套工程-成交候选供应商公示</h1>"
        "<p>项目编号：JX-2026-088</p>"
        "<p>采购人：江西省通信产业服务有限公司</p>"
        "<p>第一成交候选供应商：江西省邮电建设工程有限公司（信用代码：91360000158262609P）。</p>"
        "<p>投标报价：1250000.50元。</p>"
        "<p>第2名中标候选人：南昌市政工程建设有限公司</p>"
        "<p>响应报价：131.2万元</p>"
    )
    doc = Document(html_to_document(html, "snp_" + "0" * 26))
    assert ResultNoticeExtractor().applies(doc, {})
    assert not TenderNoticeExtractor().applies(doc, {})

    fact, _ = _run(doc)
    assert fact["notice_type"] == "candidate"
    results = _results(fact)
    assert len(results) == 2
    assert [(r["stage"], r["rank"], r["bidder"]["name_raw"]) for r in results] == [
        ("candidate", 1, "江西省邮电建设工程有限公司"),
        ("candidate", 2, "南昌市政工程建设有限公司"),
    ]
    assert results[0]["bidder"]["uscc"] == "91360000158262609P"
    assert results[0]["bidder"]["uscc_prov"]["evidence_ref"].startswith("ev_")
    assert results[0]["price"]["value"] == "1250000.5"
    assert results[1]["price"]["value"] == "1312000"
    assert all("is_winner" not in r for r in results)


def test_untitled_tender_and_result_omit_schema_invalid_facts_with_warning():
    """缺少必需标题的公告不输出违背 Schema 的事实，不泄漏孤立证据，同时保留 MISSING_KEY_FIELD 警告。"""
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # Tender: only standalone marker block followed immediately by labeled line -> _title returns None.
    tender_html = "<p>招标公告</p><p>招标人：某某有限公司</p><p>项目编号：CODE-001</p>"
    tender_doc = Document(html_to_document(tender_html, "snp_" + "0" * 26))
    tex = TenderNoticeExtractor()
    assert tex.applies(tender_doc, {})
    tctx = ExtractionContext(tender_doc, f"{tex.id}@{tex.version}")
    tres = tex.extract(tender_doc, tctx)
    assert tres.facts == []
    assert tctx.evidence == {}
    assert any(w["code"] == "MISSING_KEY_FIELD" for w in tres.warnings)

    # Result: table-only / empty first blocks -> _title returns None.
    result_doc = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "doc.html-dev@0.1.0",
        "blocks": [{"index": 0, "kind": "paragraph", "text": "   "}],
    })
    rex = ResultNoticeExtractor()
    rctx = ExtractionContext(result_doc, f"{rex.id}@{rex.version}")
    rres = rex.extract(result_doc, rctx)
    assert rres.facts == []
    assert rctx.evidence == {}
    assert any(w["code"] == "MISSING_KEY_FIELD" for w in rres.warnings)


def test_tender_notice_guards_oversized_or_multiline_project_code():
    """招标公告中超长或跨行的脏项目编号不被写入 project_code / notice_code。"""
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    dirty_code = "X" * 200
    html = (
        "<h1>某给排水工程招标公告</h1>"
        f"<p>项目编号：{dirty_code}</p>"
        "<p>招标人：某某水务有限公司</p>"
    )
    doc = Document(html_to_document(html, "snp_" + "0" * 26))
    tex = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"{tex.id}@{tex.version}")
    res = tex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    assert len(res.facts) == 1
    assert "project_code" not in res.facts[0]
    assert "notice_code" not in res.facts[0]


def test_candidate_rank_zero_falls_back_to_positive_and_announcement_suffix_is_candidate():
    """第0名候选人必须回退为 >=1 的合法名次；“候选供应商公告”归类为 candidate 而非 award。"""
    from miaoqia.contracts import models
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    html = (
        "<h1>某工程成交候选供应商公告</h1>"
        "<p>第0名中标候选人：某某建筑工程有限公司</p>"
    )
    doc = Document(html_to_document(html, "snp_" + "0" * 26))
    assert ResultNoticeExtractor().applies(doc, {})
    assert not TenderNoticeExtractor().applies(doc, {})

    fact, _ = _run(doc)
    assert fact["notice_type"] == "candidate"
    (result,) = _results(fact)
    assert result["stage"] == "candidate"
    assert result["rank"] >= 1 and result["rank"] == 1
    assert "is_winner" not in result

    # Also validate against full contracts Notice model (enforces rank minimum: 1).
    now_iso = "2026-11-23T00:00:00Z"
    models.Notice.model_validate({
        **fact,
        "id": "ntc_" + "0" * 26,
        "schema_version": "1.2.0",
        "version": 1,
        "info_domain": "INF-PROC",
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "rights_tags": ["public:test"],
        "classification": "public",
        "observed_at": now_iso,
        "recorded_at": now_iso,
    })

    # Table rank "0" also falls back to positive rank >= 1.
    table_html = (
        "<h1>某工程中标候选人公示</h1>"
        "<table>"
        "<tr><td>名次</td><td>第0名</td></tr>"
        "<tr><td>中标候选人名称</td><td>某某表格候选有限公司</td></tr>"
        "</table>"
    )
    table_doc = Document(html_to_document(table_html, "snp_" + "0" * 26))
    t_fact, _ = _run(table_doc)
    (t_result,) = _results(t_fact)
    assert t_result["rank"] == 1


def test_primary_title_accepts_h1_h2_h3_at_block_zero():
    """block 0 为 h1/h2/h3 时均触发 primary_title()；h4 不触发。"""
    from miaoqia_pack_procurement.extractors.notice_title import primary_title
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    for level in (1, 2, 3):
        award_doc = Document(html_to_document(f"<h{level}>某市政管网工程中标公告</h{level}><p>中标人：甲公司</p>", "snp_" + "0" * 26))
        pt = primary_title(award_doc)
        assert pt is not None and pt.kind == "award" and pt.span.text == "某市政管网工程中标公告"
        assert ResultNoticeExtractor().applies(award_doc, {})

        tender_doc = Document(html_to_document(f"<h{level}>某市政管网工程招标公告</h{level}><p>招标人：乙单位</p>", "snp_" + "0" * 26))
        pt2 = primary_title(tender_doc)
        assert pt2 is not None and pt2.kind == "tender" and pt2.span.text == "某市政管网工程招标公告"
        assert TenderNoticeExtractor().applies(tender_doc, {})

    h4_doc = Document(html_to_document("<h4>某市政管网工程中标公告</h4>", "snp_" + "0" * 26))
    assert primary_title(h4_doc) is None


def test_percentage_award_table_single_agreeing_and_conflicting_rates():
    """百分比下浮/折扣率中标表：单中标人或全部中标人一致时记录 contract_pricing；费率冲突或混杂金额时省略，绝不伪造金额。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html_to_document

    # 1. Single-winner percentage table
    single_html = (
        "<h1>某管材采购中标结果公告</h1>"
        "<table>"
        "<tr><th>中标供应商名称</th><th>中标（成交）金额</th></tr>"
        "<tr><td>新兴铸管股份有限公司</td><td>76.5000%</td></tr>"
        "</table>"
    )
    single_fact, _ = _run(Document(prod_html_to_document(single_html, "snp_" + "0" * 26)))
    assert single_fact["lots"][0]["conditions"]["contract_pricing"]["value"] == "76.5000%"
    assert "price" not in single_fact["lots"][0]["bid_results"][0]

    # 2. Agreeing multi-winner percentage table
    agree_html = (
        "<h1>某工程施工中标结果公告</h1>"
        "<table>"
        "<tr><th>中标供应商名称</th><th>中标（成交）金额</th></tr>"
        "<tr><td>甲工程有限公司</td><td>82.5%</td></tr>"
        "<tr><td>乙工程有限公司</td><td>82.5%</td></tr>"
        "</table>"
    )
    agree_fact, _ = _run(Document(prod_html_to_document(agree_html, "snp_" + "0" * 26)))
    assert len(agree_fact["lots"][0]["bid_results"]) == 2
    assert agree_fact["lots"][0]["conditions"]["contract_pricing"]["value"] == "82.5%"
    assert all("price" not in r for r in agree_fact["lots"][0]["bid_results"])

    # 3. Conflicting multi-winner percentage table -> omit contract_pricing, zero orphan evidence
    conflict_html = (
        "<h1>某工程施工中标结果公告</h1>"
        "<table>"
        "<tr><th>中标供应商名称</th><th>中标（成交）金额</th></tr>"
        "<tr><td>甲工程有限公司</td><td>82.5%</td></tr>"
        "<tr><td>乙工程有限公司</td><td>79.0%</td></tr>"
        "</table>"
    )
    conflict_doc = Document(prod_html_to_document(conflict_html, "snp_" + "0" * 26))
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(conflict_doc, f"{ex.id}@{ex.version}")
    res = ex.extract(conflict_doc, ctx)
    assert not validate_extraction(conflict_doc, res.facts, ctx.evidence)
    conflict_fact = res.facts[0]
    assert len(conflict_fact["lots"][0]["bid_results"]) == 2
    assert "conditions" not in conflict_fact["lots"][0]
    assert all("price" not in r for r in conflict_fact["lots"][0]["bid_results"])
    # Ensure no orphan evidence_ref was registered for the omitted conflicting rates.
    from miaoqia.sdk.validation import evidence_links
    used_refs = {ref for _, ref in evidence_links(res.facts)}
    assert set(ctx.evidence) == used_refs

    # 4. Mixed money + percentage in same lot -> keep money on winner 1, omit lot-level contract_pricing
    mixed_html = (
        "<h1>某混合采购中标结果公告</h1>"
        "<table>"
        "<tr><th>中标供应商名称</th><th>中标（成交）金额</th></tr>"
        "<tr><td>甲工程有限公司</td><td>100万元</td></tr>"
        "<tr><td>乙工程有限公司</td><td>80%</td></tr>"
        "</table>"
    )
    mixed_fact, _ = _run(Document(prod_html_to_document(mixed_html, "snp_" + "0" * 26)))
    assert mixed_fact["lots"][0]["bid_results"][0]["price"]["value"] == "1000000"
    assert "price" not in mixed_fact["lots"][0]["bid_results"][1]
    assert "conditions" not in mixed_fact["lots"][0]


def _validate_notice_model(fact: dict) -> None:
    from miaoqia.contracts import models
    now_iso = "2026-11-23T00:00:00Z"
    models.Notice.model_validate({
        **fact,
        "id": "ntc_" + "0" * 26,
        "schema_version": "1.2.0",
        "version": 1,
        "info_domain": "INF-PROC",
        "snapshot_ref": "snp_" + "0" * 26,
        "revision_ref": "exr_" + "0" * 26,
        "rights_tags": ["public:test"],
        "classification": "public",
        "observed_at": now_iso,
        "recorded_at": now_iso,
    })


def test_wave1b_title_classification_and_non_destructive_exclusions():
    """询比公告、尾随项目编号标题，以及项目名含“合同/验收”的公告不被误杀；真正合同/验收/更正公告仍拒绝。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    tex, rex = TenderNoticeExtractor(), ResultNoticeExtractor()
    for tender_title in (
        "2026年通讯光缆物资询比公告",
        "某市政道路改造工程招标公告BB2026SQGCZ1771",
        "技术服务合同项目询比公告",
        "某工程竣工验收服务公开招标公告",
    ):
        d = Document(prod_html(f"<h2>{tender_title}</h2><p>招标人：合肥市城投公司</p>", "snp_" + "0" * 26))
        assert tex.applies(d, {}), tender_title
        assert not rex.applies(d, {}), tender_title

    award_d = Document(prod_html("<h2>竣工验收技术鉴定服务（二次）中标结果公示</h2><p>中标人：甲公司</p>", "snp_" + "0" * 26))
    assert rex.applies(award_d, {})
    assert not tex.applies(award_d, {})

    for other_title in (
        "某市政管网项目合同公告",
        "某市政管网项目履约验收结果公告",
        "某市政管网项目中标结果更正公告",
        "某市政管网项目采购意向公开",
        "某市政工程更正公开招标公告",
        "某市政工程变更竞争性磋商公告",
        "某市政工程终止公开招标公告",
        "某市政工程废标公开招标公告",
    ):
        d = Document(prod_html(f"<h1>{other_title}</h1>", "snp_" + "0" * 26))
        assert not tex.applies(d, {}), other_title
        assert not rex.applies(d, {}), other_title


def test_wave1b_tender_budget_max_price_ccgp_buyer_location_and_deadlines():
    """招标公告：budget、max_price、CCGP 采购人/代理机构小节、published_at、location 与 CCGP 截止时间。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    html = (
        "<h2>安徽省蚌埠市智慧水务管网改造工程招标公告BB2026SQGCZ1771</h2>"
        "<p>发布时间：2026-11-20 09:30</p>"
        "<p>项目地点：安徽省蚌埠市蚌山区</p>"
        "<p>项目编号：BB2026SQGCZ1771</p>"
        "<p>预算金额：350.5万元</p>"
        "<p>最高限价：320（万元）</p>"
        "<p>提交投标文件截止时间：2026年12月05日 10时00分</p>"
        "<p>开启时间：2026年12月05日 10时00分</p>"
        "<p>1.采购人信息</p>"
        "<p>名 称：蚌埠市水务集团有限公司</p>"
        "<p>2.采购代理机构信息</p>"
        "<p>名 称：安徽中技工程咨询有限公司</p>"
    )
    doc = Document(prod_html(html, "snp_" + "0" * 26))
    tex = TenderNoticeExtractor()
    assert tex.applies(doc, {})
    ctx = ExtractionContext(doc, f"{tex.id}@{tex.version}")
    res = tex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    _validate_notice_model(fact)
    assert fact["budget"]["value"] == "3505000"
    assert fact["max_price"]["value"] == "3200000"
    assert fact["buyer"]["name_raw"] == "蚌埠市水务集团有限公司"
    assert fact["agency"]["name_raw"] == "安徽中技工程咨询有限公司"
    assert fact["location"]["code"] == "340303" and fact["location"]["name_raw"] == "蚌山区"
    assert fact["published_at"]["value"] == "2026-11-20T01:30:00Z"
    assert {d["type"] for d in fact["lots"][0]["deadlines"]} == {"bid_submission", "bid_opening"}


def test_wave1b_result_published_at_location_pending_pdf_and_wrapper_candidate():
    """结果公告：8位紧凑日期、location、独立“见PDF附件”标记待补采，以及包装标题中标公示+正文候选人重分类。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html

    # 1. Compact YYYYMMDD + standalone 见PDF附件 -> result_details_pending=True (schema-valid!)
    pdf_html = (
        "<h1>安徽省芜湖市给排水工程中标结果公告</h1>"
        "<p>公示时间：20261119</p>"
        "<p>建设地点：安徽省芜湖市镜湖区</p>"
        "<p>招标人：芜湖市水务有限公司</p>"
        "<p>见PDF附件</p>"
    )
    fact1, _ = _run(Document(prod_html(pdf_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact1)
    assert fact1["published_at"]["value"] == "2026-11-18T16:00:00Z"
    assert fact1["published_at"]["precision"] == "day"
    assert fact1["location"]["code"] == "340202"
    assert fact1["result_details_pending"] is True
    assert any(w["code"] == "RESULT_DETAILS_PENDING" for w in fact1["quality"]["warnings"])

    # 2. Wrapper heading “中标公示” + body “现将中标候选人公示如下” -> reclassify to candidate!
    wrapper_html = (
        "<h1>广东省广州市配网改造工程中标公示</h1>"
        "<p>发布时间：2026-11-20 19:02</p>"
        "<p>项目地点：广东省广州市天河区</p>"
        "<p>现将中标候选人公示如下：</p>"
        "<p>第一中标候选人：广州电力工程有限公司</p>"
        "<p>投标报价：218万元</p>"
    )
    fact2, _ = _run(Document(prod_html(wrapper_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact2)
    assert fact2["notice_type"] == "candidate"
    assert fact2["published_at"]["value"] == "2026-11-20T11:02:00Z"
    assert fact2["location"]["code"] == "440106"
    (cand,) = _results(fact2)
    assert cand["stage"] == "candidate" and cand["rank"] == 1
    assert cand["bidder"]["name_raw"] == "广州电力工程有限公司"
    assert cand["price"]["value"] == "2180000"
    assert "is_winner" not in cand


def test_wave1b_kv_award_table_and_row_and_kv_candidate_tables():
    """2列/4列 KV 中标表单、标准行表头候选人表、KV 候选人表单全部正确解析并通过 Notice Schema 校验。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html

    # 1. 4-column KV award form table
    kv_award_html = (
        "<h1>安徽省合肥市管网建设工程中标结果公告</h1>"
        "<table>"
        "<tr><td>项目编号</td><td>HF-2026-100</td><td>招标人</td><td>合肥市建设投资有限公司</td></tr>"
        "<tr><td>项目地点</td><td>安徽省合肥市高新区</td><td></td><td></td></tr>"
        "<tr><td>中标人名称</td><td>中铁四局集团有限公司</td><td>中标价（万元）</td><td>865.4</td></tr>"
        "</table>"
    )
    fact_kv, _ = _run(Document(prod_html(kv_award_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_kv)
    assert fact_kv["buyer"]["name_raw"] == "合肥市建设投资有限公司"
    assert fact_kv["location"]["code"] == "340100"
    (w_res,) = _results(fact_kv)
    assert w_res["stage"] == "award" and w_res["is_winner"] is True
    assert w_res["bidder"]["name_raw"] == "中铁四局集团有限公司"
    assert w_res["price"]["value"] == "8654000" and w_res["price_kind"] == "total"

    # 2. Standard row-header candidate table
    row_cand_html = (
        "<h1>江苏省苏州市市政工程中标候选人公示</h1>"
        "<p>行政区划：江苏省苏州市</p>"
        "<table>"
        "<tr><th>名次</th><th>中标候选人名称</th><th>统一社会信用代码</th><th>投标报价（万元）</th></tr>"
        "<tr><td>第一名</td><td>苏州建设集团有限公司</td><td>91320500137701234X</td><td>420.5</td></tr>"
        "<tr><td>第二名</td><td>江苏市政工程有限公司</td><td></td><td>435.0</td></tr>"
        "</table>"
    )
    fact_rc, _ = _run(Document(prod_html(row_cand_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_rc)
    assert fact_rc["notice_type"] == "candidate"
    assert fact_rc["location"]["code"] == "320500"
    rc_list = _results(fact_rc)
    assert [(r["stage"], r["rank"], r["bidder"]["name_raw"], r["price"]["value"]) for r in rc_list] == [
        ("candidate", 1, "苏州建设集团有限公司", "4205000"),
        ("candidate", 2, "江苏市政工程有限公司", "4350000"),
    ]
    assert rc_list[0]["bidder"]["uscc"] == "91320500137701234X"
    assert all("is_winner" not in r for r in rc_list)

    # 3. Key-value candidate form table
    kv_cand_html = (
        "<h1>四川省成都市供水工程中标候选人公示</h1>"
        "<p>所在地区：四川省成都市</p>"
        "<table>"
        "<tr><td>第一中标候选人</td><td>成都水务工程有限公司</td></tr>"
        "<tr><td>投标报价（万元）</td><td>188.2</td></tr>"
        "<tr><td>中标候选人（第2名）</td><td>四川建工集团有限公司</td></tr>"
        "<tr><td>投标报价（万元）</td><td>195.0</td></tr>"
        "</table>"
    )
    fact_kvc, _ = _run(Document(prod_html(kv_cand_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_kvc)
    assert fact_kvc["notice_type"] == "candidate"
    assert fact_kvc["location"]["code"] == "510100"
    kvc_list = _results(fact_kvc)
    assert [(r["stage"], r["rank"], r["bidder"]["name_raw"], r["price"]["value"]) for r in kvc_list] == [
        ("candidate", 1, "成都水务工程有限公司", "1882000"),
        ("candidate", 2, "四川建工集团有限公司", "1950000"),
    ]
    assert all("is_winner" not in r for r in kvc_list)


def test_wave1b_kv_row0_rowspan_no_duplicates_no_orphan_evidence_and_tender_org_filter():
    """Row-0 4列KV表不被 _award_tables 误劫持；rowspan 不重复产出；未使用价格行不泄漏孤立证据；招标人占位符过滤。"""
    from miaoqia.sdk.normalize import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # 1. Row-0 4-column KV table (中标人 | 甲公司 | 中标价 | 100万元) + Row 1 non-winner metadata
    kv_row0_html = (
        "<h1>某市政工程中标公告</h1>"
        "<table>"
        "<tr><td>中标人</td><td>甲建筑工程有限公司</td><td>中标价</td><td>100万元</td></tr>"
        "<tr><td>项目经理</td><td>张三</td><td>工期</td><td>90天</td></tr>"
        "</table>"
    )
    fact_r0, _ = _run(Document(prod_html(kv_row0_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_r0)
    (w_r0,) = _results(fact_r0)
    assert w_r0["bidder"]["name_raw"] == "甲建筑工程有限公司"
    assert w_r0["price"]["value"] == "1000000" and w_r0["price_kind"] == "total"

    # 2. rowspan in KV award table & price preceding winner + duplicate price -> no duplicate winner, zero orphan ev_!
    kv_orphan_html = (
        "<h1>某管材采购中标公告</h1>"
        "<table>"
        "<tr><td>中标价</td><td>50万元</td></tr>"
        "<tr><td rowspan='2'>中标人</td><td rowspan='2'>乙管道有限公司</td></tr>"
        "<tr></tr>"
        "<tr><td>中标价</td><td>80万元</td></tr>"
        "<tr><td>中标价</td><td>90万元</td></tr>"
        "</table>"
    )
    doc_ko = Document(prod_html(kv_orphan_html, "snp_" + "0" * 26))
    rex = ResultNoticeExtractor()
    ctx_ko = ExtractionContext(doc_ko, f"{rex.id}@{rex.version}")
    res_ko = rex.extract(doc_ko, ctx_ko)
    assert not validate_extraction(doc_ko, res_ko.facts, ctx_ko.evidence)
    _validate_notice_model(res_ko.facts[0])
    (w_ko,) = _results(res_ko.facts[0])
    assert w_ko["bidder"]["name_raw"] == "乙管道有限公司"
    assert w_ko["price"]["value"] == "800000"
    used_refs = {ref for _, ref in evidence_links(res_ko.facts)}
    assert set(ctx_ko.evidence) == used_refs

    # 3. rowspan in row-header candidate table and KV candidate table -> no duplicate candidates!
    row_span_cand_html = (
        "<h1>某工程中标候选人公示</h1>"
        "<table>"
        "<tr><th>名次</th><th>中标候选人名称</th><th>投标报价（万元）</th><th>资质</th></tr>"
        "<tr><td rowspan='2'>1</td><td rowspan='2'>丙施工有限公司</td><td rowspan='2'>300</td><td>一级</td></tr>"
        "<tr><td>市政</td></tr>"
        "</table>"
    )
    fact_rsc, _ = _run(Document(prod_html(row_span_cand_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_rsc)
    (c_rsc,) = _results(fact_rsc)
    assert c_rsc["stage"] == "candidate" and c_rsc["rank"] == 1 and c_rsc["bidder"]["name_raw"] == "丙施工有限公司"

    kv_span_cand_html = (
        "<h1>某工程中标候选人公示</h1>"
        "<table>"
        "<tr><td rowspan='2'>第一中标候选人</td><td rowspan='2'>丁工程有限公司</td></tr>"
        "<tr></tr>"
        "<tr><td>投标报价</td><td>210万元</td></tr>"
        "</table>"
    )
    fact_ksc, _ = _run(Document(prod_html(kv_span_cand_html, "snp_" + "0" * 26)))
    _validate_notice_model(fact_ksc)
    (c_ksc,) = _results(fact_ksc)
    assert c_ksc["stage"] == "candidate" and c_ksc["rank"] == 1 and c_ksc["bidder"]["name_raw"] == "丁工程有限公司"
    assert c_ksc["price"]["value"] == "2100000"

    # 4. TenderNoticeExtractor filters placeholder / pending buyer & agency values.
    placeholder_tender_html = (
        "<h1>某水务工程招标公告</h1>"
        "<p>招标人：详见附件</p>"
        "<p>代理机构：无</p>"
    )
    tdoc = Document(prod_html(placeholder_tender_html, "snp_" + "0" * 26))
    tex = TenderNoticeExtractor()
    tctx = ExtractionContext(tdoc, f"{tex.id}@{tex.version}")
    tres = tex.extract(tdoc, tctx)
    assert not validate_extraction(tdoc, tres.facts, tctx.evidence)
    assert "buyer" not in tres.facts[0]
    assert "agency" not in tres.facts[0]


def test_oversized_org_names_are_omitted_by_tender_and_result_extractors():
    from miaoqia.sdk.normalize import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    blob = "超长采购段落正文" * 160  # >3800 UTF-8 bytes
    assert len(blob.encode("utf-8")) > 3400

    # 1. TenderNoticeExtractor omits >1024B buyer/agency blobs without orphan evidence.
    tender_html = (
        "<h1>某水务工程招标公告</h1>"
        f"<p>招标人：{blob}</p>"
        f"<p>代理机构：{blob}</p>"
    )
    tdoc = Document(prod_html(tender_html, "snp_" + "0" * 26))
    tex = TenderNoticeExtractor()
    tctx = ExtractionContext(tdoc, f"{tex.id}@{tex.version}")
    tres = tex.extract(tdoc, tctx)
    assert not validate_extraction(tdoc, tres.facts, tctx.evidence)
    assert "buyer" not in tres.facts[0]
    assert "agency" not in tres.facts[0]
    assert set(tctx.evidence) == {ref for _, ref in evidence_links(tres.facts)}

    # 2. ResultNoticeExtractor omits >1024B buyer and bidder blobs without orphan evidence.
    result_html = (
        "<h1>某工程中标结果公告</h1>"
        f"<table><tr><td>采购人</td><td>{blob}</td></tr></table>"
        f"<p>中标供应商名称：{blob}</p>"
        "<p>中标供应商名称：正常科技股份有限公司</p>"
        "<p>中标金额：120万元</p>"
    )
    rdoc = Document(prod_html(result_html, "snp_" + "0" * 26))
    rex = ResultNoticeExtractor()
    rctx = ExtractionContext(rdoc, f"{rex.id}@{rex.version}")
    rres = rex.extract(rdoc, rctx)
    assert not validate_extraction(rdoc, rres.facts, rctx.evidence)
    fact = rres.facts[0]
    assert "buyer" not in fact
    assert [r["bidder"]["name_raw"] for r in _results(fact)] == ["正常科技股份有限公司"]
    assert set(rctx.evidence) == {ref for _, ref in evidence_links(rres.facts)}


def test_wave7a_henan_unit_column_pct_guard_and_continuation_tables():
    """Wave 7A: extract Henan 7-col tables with separate 单位 col, reject % unit as CNY, and parse headerless lot continuations across 6-col item tables."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    html = """
    <h1>河南省某医疗设备多包采购中标结果公告</h1>
    <p>项目编号：HN-2026-007</p>
    <p>采购人：河南省人民医院</p>
    <table>
      <tr><th>包号</th><th>采购内容</th><th>供应商名称</th><th>地 址</th><th>中标金额</th><th>单位</th><th>备注信息</th></tr>
      <tr><td>1</td><td>设备A</td><td>郑州第一医疗有限公司</td><td>郑州市金水区</td><td>125000.50</td><td>元</td><td>/</td></tr>
    </table>
    <table>
      <tr><th>序号</th><th>货物名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价(元)</th></tr>
      <tr><td>1</td><td>监护仪</td><td>迈瑞</td><td>M1</td><td>2</td><td>62500.25</td></tr>
    </table>
    <table>
      <tr><td>2</td><td>设备B</td><td>洛阳第二科技股份有限公司</td><td>洛阳市涧西区</td><td>88.50</td><td>万元</td><td>/</td></tr>
      <tr><td>3</td><td>维保折扣标</td><td>新乡第三工程有限公司</td><td>新乡市红旗区</td><td>92.5</td><td>%</td><td>折扣</td></tr>
    </table>
    <p>五、评审专家名单：张三、李四</p>
    <table>
      <tr><td>4</td><td>非续表干扰</td><td>开封干扰公司</td><td>开封市</td><td>500</td><td>万元</td><td>/</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "0" * 26))
    ex = ResultNoticeExtractor()
    assert ex.version == "0.2.35"
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    by_lot = {lot["lot_key"]: lot["bid_results"][0] for lot in fact["lots"]}
    assert set(by_lot) == {"1", "2", "3"}
    assert by_lot["1"]["bidder"]["name_raw"] == "郑州第一医疗有限公司"
    assert by_lot["1"]["price"]["value"] == "125000.5"
    assert by_lot["2"]["bidder"]["name_raw"] == "洛阳第二科技股份有限公司"
    assert by_lot["2"]["price"]["value"] == "885000"
    assert by_lot["3"]["bidder"]["name_raw"] == "新乡第三工程有限公司"
    assert "price" not in by_lot["3"]  # % unit must NEVER be parsed as CNY money
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}


def test_wave7a_henan_titleless_body_result_matching_and_negative_guards():
    """Wave 7A: match title-less Henan GP H600102 result bodies, skip UI banners for title, and reject tenders/contracts."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    h600102_html = """
    <p>中小微企业融资申请</p>
    <p>一、项目基本情况</p>
    <p>1、采购项目编号：豫财招标采购-2026-1491</p>
    <p>2、采购项目名称：河南省直第三人民医院移动式C形臂X射线机（三维）采购项目</p>
    <p>3、采购方式：公开招标</p>
    <p>二、采购项目用途、数量、简要技术要求、合同履行日期：</p>
    <p>三、中标情况</p>
    <table>
      <tr><th>包号</th><th>采购内容</th><th>供应商名称</th><th>地 址</th><th>中标金额</th><th>单位</th><th>备注信息</th></tr>
      <tr><td>豫政采(2)20261961-1</td><td>移动式C形臂X射线机</td><td>河南禾栗商贸有限公司</td><td>郑州市</td><td>1,710,000.00</td><td>元</td><td>96.5分</td></tr>
    </table>
    <p>七、凡对本次公告内容提出询问，请按以下方式联系</p>
    <p>1.采购人信息</p>
    <p>名 称：河南省直第三人民医院</p>
    """
    doc = Document(prod_html(h600102_html, "snp_" + "0" * 26))
    ex = ResultNoticeExtractor()
    assert ex.version == "0.2.35"
    assert ex.applies(doc, {"source_id": "henan-government-procurement-home"}) is True
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    assert fact["title"]["value"] == "河南省直第三人民医院移动式C形臂X射线机（三维）采购项目"
    assert fact["buyer"]["name_raw"] == "河南省直第三人民医院"
    assert fact["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "河南禾栗商贸有限公司"
    assert fact["lots"][0]["bid_results"][0]["price"]["value"] == "1710000"
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}

    # Negative 1: Henan H600101 tender notice starting with the same UI banner must NOT match
    h600101_html = """
    <p>中小微企业融资申请</p>
    <p>一、项目基本情况</p>
    <p>1、项目编号：豫财招标采购-2026-1500</p>
    <p>2、项目名称：某医院设备采购项目</p>
    <p>三、获取招标文件</p>
    """
    assert ex.applies(Document(prod_html(h600101_html, "snp_" + "1" * 26)), {}) is False

    # Negative 2: Henan H601401 contract notice must NOT match even if text mentions 中标情况
    h601401_html = """
    <p>一、合同编号：豫财招标采购-2026-1353-2</p>
    <p>二、合同名称：某设备采购合同</p>
    <p>三、中标情况</p>
    """
    assert ex.applies(Document(prod_html(h601401_html, "snp_" + "2" * 26)), {}) is False


def test_wave9a_jiangsu_chrome_generic_title_and_3col_kv_candidates():
    """Wave 9A: strip navbar/info chrome & <title>Document</title>, replace bare generic heading with 项目名称, and parse 3-col KV candidate cards."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.sources.jiangsu_epoint import jiangsu_ggzy_html

    award_raw = """
    <html><body>
      <div class='header'><h1>江苏省公共资源交易网导航栏</h1></div>
      <div class='ewb-trade-info'>信息发布时间：2026-12-07 11:12:01 来源：盐城公共资源交易平台 【我要打印】 【关闭】</div>
      <div class='ewb-trade-main'>
        <div class='ewb-trade-right'>
          <title>Document</title>
          <h2>中标结果公告</h2>
          <table>
            <tr><th>项目编号</th><td>E3209220002000415001</td></tr>
            <tr><th>项目名称</th><td>滨淮镇临淮村富民强村建设项目</td></tr>
            <tr><th>建设单位名称</th><td>江苏省盐城市滨海县滨淮镇临淮村村民委员会</td></tr>
            <tr><th>中标人名称</th><td>江苏宏图建设工程有限公司</td></tr>
            <tr><th>中标价</th><td>4651884.47元</td></tr>
          </table>
        </div>
      </div>
    </body></html>
    """.encode("utf-8")
    rendered = jiangsu_ggzy_html(award_raw)
    assert "江苏省公共资源交易网导航栏" not in rendered
    assert "<title>Document</title>" not in rendered
    assert "我要打印" not in rendered
    doc = Document(prod_html(rendered, "snp_" + "a" * 26))
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    assert fact["notice_type"] == "award"
    assert fact["title"]["value"] == "滨淮镇临淮村富民强村建设项目"
    assert fact["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "江苏宏图建设工程有限公司"
    assert fact["lots"][0]["bid_results"][0]["price"]["value"] == "4651884.47"
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}

    cand_raw = """
    <html><body>
      <h1>高新区高级中学配套道路工程</h1>
      <p>江苏省工程建设项目中标候选人公示</p>
      <p>1、中标候选人情况</p>
      <table>
        <tr><td>第一中标候选人</td><td>单位名称</td><td>山东卓越建设发展有限公司</td><td>投标报价</td><td>4753877.97元</td></tr>
        <tr><td></td><td>单位资质</td><td>输变电工程专业承包二级</td><td></td><td></td></tr>
        <tr><td></td><td>项目负责人</td><td>刘红雷</td><td></td><td></td></tr>
      </table>
      <table>
        <tr><td>第二中标候选人</td><td>单位名称</td><td>荣星建设集团有限公司</td><td>投标报价</td><td>4759579.00元</td></tr>
        <tr><td></td><td>单位资质</td><td>输变电工程专业承包二级</td><td></td><td></td></tr>
      </table>
    </body></html>
    """
    cdoc = Document(prod_html(cand_raw, "snp_" + "b" * 26))
    cctx = ExtractionContext(cdoc, f"{ex.id}@{ex.version}")
    cres = ex.extract(cdoc, cctx)
    assert not validate_extraction(cdoc, cres.facts, cctx.evidence)
    brs = cres.facts[0]["lots"][0]["bid_results"]
    assert [(b["rank"], b["bidder"]["name_raw"], b["price"]["value"]) for b in brs] == [
        (1, "山东卓越建设发展有限公司", "4753877.97"),
        (2, "荣星建设集团有限公司", "4759579"),
    ]
    assert set(cctx.evidence) == {ref for _, ref in evidence_links(cres.facts)}

    # Guard against transposed vs normal row-0 column-header table containing "候选人名称"
    row_hdr_html = """
    <html><body>
      <h1>某市政道路施工中标候选人公示</h1>
      <p>招标人：南京市建设发展中心</p>
      <table>
        <tr><th>排名</th><th>候选人名称</th><th>投标报价（万元）</th><th>项目负责人</th></tr>
        <tr><td>1</td><td>中建三局集团有限公司</td><td>3250.5</td><td>张工</td></tr>
        <tr><td>2</td><td>江苏省建集团有限公司</td><td>3280.0</td><td>李工</td></tr>
      </table>
    </body></html>
    """
    rdoc = Document(prod_html(row_hdr_html, "snp_" + "c" * 26))
    rctx = ExtractionContext(rdoc, f"{ex.id}@{ex.version}")
    rres = ex.extract(rdoc, rctx)
    assert not validate_extraction(rdoc, rres.facts, rctx.evidence)
    assert [(b["bidder"]["name_raw"], b["price"]["value"]) for b in rres.facts[0]["lots"][0]["bid_results"]] == [
        ("中建三局集团有限公司", "32505000"),
        ("江苏省建集团有限公司", "32800000"),
    ]


def test_award_banner_header_noise_guard_and_no_price_tables():
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    ex = ResultNoticeExtractor()

    # 1. Shijiazhuang banner-row table: row0="中标单位" (colspan), row1 has real headers, must NOT leak "中标价格"
    sjz_html = """
    <html><body>
      <h1>石家庄市灵寿县2026年治超非现场检测点项目 中标结果公告</h1>
      <p>招标人：灵寿县交通运输局</p>
      <table>
        <tr><th colspan="7">中标单位</th></tr>
        <tr><td>排名</td><td>统一社会信用代码</td><td>中标单位名称</td><td>中标价格</td><td>大写中标价格</td><td>质量标准</td><td>工期/交货期</td></tr>
        <tr><td>1</td><td>91430100616804250D</td><td>湖南华鑫美好公路环境建设有限公司</td><td>8662700.84（元）</td><td>捌佰陆拾陆万贰仟柒佰元捌角肆分</td><td>合格</td><td>60日历天</td></tr>
      </table>
    </body></html>
    """
    sdoc = Document(prod_html(sjz_html, "snp_" + "d" * 26))
    sctx = ExtractionContext(sdoc, f"{ex.id}@{ex.version}")
    sres = ex.extract(sdoc, sctx)
    assert not validate_extraction(sdoc, sres.facts, sctx.evidence)
    sbrs = sres.facts[0]["lots"][0]["bid_results"]
    assert [(b["bidder"]["name_raw"], b["bidder"].get("uscc"), b["price"]["value"]) for b in sbrs] == [
        ("湖南华鑫美好公路环境建设有限公司", "91430100616804250D", "8662700.84"),
    ]
    assert set(sctx.evidence) == {ref for _, ref in evidence_links(sres.facts)}

    # 2. Horizontal award table with empty 项目经理 cell must NOT leak "项目经理" via _award_kv_tables
    sc_html = """
    <html><body>
      <h1>某铁路物资招标01中标公示</h1>
      <p>招标人：中国铁路成都局集团有限公司贵阳电务段</p>
      <table>
        <tr><td>标段（包）编号</td><td>标段（包）名称</td><td>中标单位</td><td>项目经理</td><td>中标价格</td><td>工期（天）</td></tr>
        <tr><td>SPP20260917TL0001001001</td><td>01（电力电缆等）</td><td>津东电缆有限公司</td><td></td><td>3295450.01元</td><td>120</td></tr>
      </table>
    </body></html>
    """
    scdoc = Document(prod_html(sc_html, "snp_" + "e" * 26))
    scctx = ExtractionContext(scdoc, f"{ex.id}@{ex.version}")
    scres = ex.extract(scdoc, scctx)
    assert not validate_extraction(scdoc, scres.facts, scctx.evidence)
    scbrs = scres.facts[0]["lots"][0]["bid_results"]
    assert [(b["bidder"]["name_raw"], b["price"]["value"]) for b in scbrs] == [
        ("津东电缆有限公司", "3295450.01"),
    ]

    # 3. ChnEnergy & CSG winner tables without price column
    chn_html = """
    <html><body>
      <h1>乌海能源某服务公开招标中标结果公告</h1>
      <p>国能（乌海）能源有限公司受委托</p>
      <table>
        <tr><td>包号</td><td>包名称</td><td>中标人</td></tr>
        <tr><td>CEZB260409319001</td><td>补充勘探及储量核实报告编制</td><td>陕西省一九四煤田地质有限公司</td></tr>
      </table>
    </body></html>
    """
    cdoc = Document(prod_html(chn_html, "snp_" + "f" * 26))
    cctx = ExtractionContext(cdoc, f"{ex.id}@{ex.version}")
    cres = ex.extract(cdoc, cctx)
    assert not validate_extraction(cdoc, cres.facts, cctx.evidence)
    assert [b["bidder"]["name_raw"] for lot in cres.facts[0]["lots"] for b in lot["bid_results"]] == [
        "陕西省一九四煤田地质有限公司",
    ]
    assert not any(w.get("code") == "NO_RESULT" for w in cres.warnings)

    csg_html = """
    <html><body>
      <h1>云南电网某框架采购成交结果公告</h1>
      <table>
        <tr><td>序号</td><td>标的</td><td>标包</td><td>成交人</td></tr>
        <tr><td>1</td><td>标1：饮用水配送服务</td><td>包1：饮用水配送服务</td><td>云南山泉饮品有限公司</td></tr>
      </table>
    </body></html>
    """
    gdoc = Document(prod_html(csg_html, "snp_" + "g" * 26))
    gctx = ExtractionContext(gdoc, f"{ex.id}@{ex.version}")
    gres = ex.extract(gdoc, gctx)
    assert not validate_extraction(gdoc, gres.facts, gctx.evidence)
    assert [b["bidder"]["name_raw"] for lot in gres.facts[0]["lots"] for b in lot["bid_results"]] == [
        "云南山泉饮品有限公司",
    ]
    assert not any(w.get("code") == "NO_RESULT" for w in gres.warnings)


def test_wave10a_transposed_candidate_guard_eseal_and_category_exclusions():
    """Wave 10A: parse real transposed candidates, reject un-extractable transposed labels, strip &&& seal / <> wrappers, and exclude non-medical meters / training works."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors._common import classify_title_subject_categories, clean_org_span
    from miaoqia.sdk.document import Span

    # 1. Real transposed candidate table with column-1/column-2 candidate names + row labels below
    ex = ResultNoticeExtractor()
    hubei_transposed = """
    <html><body>
      <h1>宜城经济开发区精细化工产业园污水处理厂建设项目EPC总承包中标候选人公示</h1>
      <p>招标人：&amp;&amp;&amp;招标人盖章位置2&amp;&amp;&amp;宜城经济开发区管委会</p>
      <table>
        <tr><td>中标候选人名称</td><td>武汉建工集团股份有限公司</td><td>中建三局集团有限公司</td></tr>
        <tr><td>投标报价（元）</td><td>265000000.00</td><td>268000000.00</td></tr>
        <tr><td>质量目标</td><td>合格</td><td>合格</td></tr>
        <tr><td>工期</td><td>730日历天</td><td>730日历天</td></tr>
        <tr><td>安全员</td><td>王五</td><td>赵六</td></tr>
      </table>
    </body></html>
    """
    doc = Document(prod_html(hubei_transposed, "snp_" + "h" * 26))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    assert fact["buyer"]["name_raw"] == "宜城经济开发区管委会"
    assert [(b["rank"], b["bidder"]["name_raw"], b["price"]["value"]) for b in fact["lots"][0]["bid_results"]] == [
        (1, "武汉建工集团股份有限公司", "265000000"),
        (2, "中建三局集团有限公司", "268000000"),
    ]
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}

    # 2. Pure transposed label column without right-side values must NOT turn "投标报价（元）" / "质量目标" into candidates
    hunan_empty_transposed = """
    <html><body>
      <h1>湖南省邵阳市高标准农田建设第2标段中标候选人公示</h1>
      <p>招标人：&lt;新宁县农业农村局&gt;</p>
      <table>
        <tr><td>中标候选人名称</td></tr>
        <tr><td>投标报价（元）</td></tr>
        <tr><td>质量目标</td></tr>
        <tr><td>环保目标（如有）</td></tr>
        <tr><td>安全员</td></tr>
      </table>
    </body></html>
    """
    doc2 = Document(prod_html(hunan_empty_transposed, "snp_" + "i" * 26))
    ctx2 = ExtractionContext(doc2, f"{ex.id}@{ex.version}")
    res2 = ex.extract(doc2, ctx2)
    assert res2.facts[0]["buyer"]["name_raw"] == "新宁县农业农村局"
    assert not res2.facts[0]["lots"][0].get("bid_results")

    # 3. Direct span offset preservation for nested <> and &&& stripping
    s = Span(text="&&&招标人盖章位置2&&&南京百子城市建设有限公司", block=0, char_start=4, char_end=31)
    cleaned = clean_org_span(s)
    assert cleaned is not None and cleaned.text == "南京百子城市建设有限公司"
    assert s.text[cleaned.char_start - 4 : cleaned.char_end - 4] == "南京百子城市建设有限公司"

    nested = Span(text="<&&&招标人盖章位置2&&&南京百子城市建设有限公司>", block=0, char_start=10, char_end=39)
    cleaned_nested = clean_org_span(nested)
    assert cleaned_nested is not None and cleaned_nested.text == "南京百子城市建设有限公司"
    assert nested.text[cleaned_nested.char_start - 10 : cleaned_nested.char_end - 10] == "南京百子城市建设有限公司"

    # 4. Non-medical ultrasonic water meters / animal hospitals excluded from medical_equipment
    assert "medical_equipment" not in classify_title_subject_categories("某水务集团智能超声波水表及超声波液位计采购")
    assert "medical_equipment" not in classify_title_subject_categories("某农业大学动物医院超声影像及检验设备采购")
    assert "medical_equipment" in classify_title_subject_categories("某人民医院1.5T磁共振及彩超采购")


def test_wave11a1_candidate_eval_table_guard_and_shenzhen_banner_awards():
    """Wave 11A-1: skip eval/expert transposed & review tables, parse Shenzhen bannered award tables & 建设单位, and keep 0 orphan ev_."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.extractors._common import classify_title_subject_categories, normalize_procurement_category

    ex = ResultNoticeExtractor()

    # 1. SC_header-style Sichuan candidate notice with block 3 real candidates + block 4 expert scores + block 7 other bidders eval table
    sc_html = """
    <html><body>
      <h1>花水湾镇电力保障工程土建部分项目施工标段中标候选人公示</h1>
      <p>招标人：大邑县花水湾镇人民政府</p>
      <table>
        <tr><td>中标候选人及排序</td><td>中标候选人名称</td><td>投标报价（元）</td><td>综合评标得分</td></tr>
        <tr><td>1</td><td>四川宏业电力集团有限公司</td><td>6099983.22</td><td>96.83</td></tr>
        <tr><td>2</td><td>中成能源集团有限公司</td><td>6285176.97</td><td>90.09</td></tr>
        <tr><td>3</td><td>四川兴电能源有限公司</td><td>6120879.30</td><td>93.64</td></tr>
      </table>
      <table>
        <tr><td colspan="4">其他投标人（除中标候选人之外的）评审情况</td></tr>
        <tr><td>投标人名称</td><td>投标报价（元）或否决投标依据条款</td><td>经评审的投标价（元）或否决投标理由</td><td>综合评估得分或备注</td></tr>
        <tr><td>四川泽坤源建设工程有限公司</td><td>6097270.65</td><td>不一致</td><td>/</td></tr>
      </table>
    </body></html>
    """
    sc_doc = Document(prod_html(sc_html, "snp_" + "j" * 26))
    sc_ctx = ExtractionContext(sc_doc, f"{ex.id}@{ex.version}")
    sc_res = ex.extract(sc_doc, sc_ctx)
    assert not validate_extraction(sc_doc, sc_res.facts, sc_ctx.evidence)
    cands = [b["bidder"]["name_raw"] for b in sc_res.facts[0]["lots"][0]["bid_results"]]
    assert cands == ["四川宏业电力集团有限公司", "中成能源集团有限公司", "四川兴电能源有限公司"]
    assert set(sc_ctx.evidence) == {ref for _, ref in evidence_links(sc_res.facts)}

    # 2. Only block 7 other-bidders eval table -> must extract ZERO candidates (never emit 综合评估得分或备注 / 经评审的投标价...)
    sc_only_eval = """
    <html><body>
      <h1>某测试工程施工标段中标候选人公示</h1>
      <p>招标人：某市建设局</p>
      <table>
        <tr><td colspan="4">其他投标人（除中标候选人之外的）评审情况</td></tr>
        <tr><td>投标人名称</td><td>投标报价（元）或否决投标依据条款</td><td>经评审的投标价（元）或否决投标理由</td><td>综合评估得分或备注</td></tr>
        <tr><td>测试建筑工程有限公司</td><td>5000000</td><td>合格</td><td>88.5</td></tr>
      </table>
    </body></html>
    """
    sc2_doc = Document(prod_html(sc_only_eval, "snp_" + "k" * 26))
    sc2_ctx = ExtractionContext(sc2_doc, f"{ex.id}@{ex.version}")
    sc2_res = ex.extract(sc2_doc, sc2_ctx)
    assert not sc2_res.facts[0]["lots"][0].get("bid_results")

    # 3. NAT_expert-style transposed table with "中标候选人名称及评分项" and 专家1..专家5 -> ZERO candidates
    nat_expert_html = """
    <html><body>
      <h1>某高速公路项目施工中标候选人公示</h1>
      <p>招标人：某交通投资集团有限责任公司</p>
      <table>
        <tr><td>中标候选人名称及评分项</td><td></td><td>专家1</td><td>专家2</td><td>专家3</td></tr>
        <tr><td>某建筑工程有限公司</td><td>商务得分</td><td>20</td><td>19.5</td><td>19.8</td></tr>
      </table>
    </body></html>
    """
    nat_doc = Document(prod_html(nat_expert_html, "snp_" + "l" * 26))
    nat_ctx = ExtractionContext(nat_doc, f"{ex.id}@{ex.version}")
    nat_res = ex.extract(nat_doc, nat_ctx)
    assert not nat_res.facts[0]["lots"][0].get("bid_results")

    # 3b. Transposed personnel-attribute header rows ("职务", "职称") must never leak as candidate names
    duty_html = """
    <html><body>
      <h1>某智能化项目施工中标候选人公示</h1>
      <p>招标人：某建设投资有限公司</p>
      <table>
        <tr><td>候选人信息</td><td>第一中标候选人</td><td>第二中标候选人</td><td>第三中标候选人</td></tr>
        <tr><td>中标候选人名称</td><td>甲建工集团有限公司</td><td>乙市政工程有限公司</td><td>专业医疗科技有限公司</td></tr>
        <tr><td>项目负责人</td><td>王五</td><td>赵六</td><td>孙七</td></tr>
        <tr><td>职务</td><td>高级工程师</td><td>一级建造师</td><td>工程师</td></tr>
        <tr><td>职务（如有）</td><td>总工</td><td>项目经理</td><td>技术负责</td></tr>
        <tr><td>职称</td><td>正高级</td><td>高级</td><td>中级</td></tr>
      </table>
    </body></html>
    """
    duty_doc = Document(prod_html(duty_html, "snp_" + "p" * 26))
    duty_ctx = ExtractionContext(duty_doc, f"{ex.id}@{ex.version}")
    duty_res = ex.extract(duty_doc, duty_ctx)
    cands = [r["bidder"]["name_raw"] for r in duty_res.facts[0]["lots"][0].get("bid_results", [])]
    assert "职务" not in cands and "职务（如有）" not in cands and "职称" not in cands
    assert cands == ["甲建工集团有限公司", "乙市政工程有限公司", "专业医疗科技有限公司"]

    # 4. Shenzhen works notice: 建设单位 buyer + B4 TABLE banner "中标单位信息" + header "单位名称" + "中标价（万元）"
    sz_works_html = """
    <html><body>
      <h1>布吉街道某老旧小区改造工程中标结果公示</h1>
      <table>
        <tr><td>工程名称</td><td>布吉街道某老旧小区改造工程</td><td>工程类型</td><td>施工</td></tr>
        <tr><td>建设单位</td><td>深圳市龙岗区吉华街道办事处</td><td>建设地点</td><td>深圳市龙岗区</td></tr>
      </table>
      <table>
        <tr><td colspan="5">中标单位信息</td></tr>
        <tr><td>序号</td><td>单位名称</td><td>项目经理</td><td>中标价（万元）</td><td>工期</td></tr>
        <tr><td>1</td><td>深圳市隆金达实业有限公司</td><td>张三</td><td>2748.695814</td><td>180</td></tr>
      </table>
      <table>
        <tr><td colspan="3">投标单位情况</td></tr>
        <tr><td>序号</td><td>单位名称</td><td>得分</td></tr>
        <tr><td>2</td><td>陪跑建筑有限公司</td><td>75.0</td></tr>
      </table>
    </body></html>
    """
    sz_doc = Document(prod_html(sz_works_html, "snp_" + "m" * 26))
    sz_ctx = ExtractionContext(sz_doc, f"{ex.id}@{ex.version}")
    sz_res = ex.extract(sz_doc, sz_ctx)
    assert not validate_extraction(sz_doc, sz_res.facts, sz_ctx.evidence)
    sz_fact = sz_res.facts[0]
    assert sz_fact["buyer"]["name_raw"] == "深圳市龙岗区吉华街道办事处"
    winners = sz_fact["lots"][0]["bid_results"]
    assert len(winners) == 1
    assert winners[0]["bidder"]["name_raw"] == "深圳市隆金达实业有限公司"
    assert winners[0]["price"]["value"] == "27486958.14"
    assert set(sz_ctx.evidence) == {ref for _, ref in evidence_links(sz_res.facts)}

    # 5. Medical device recall & shielding engineering exclusion
    for med_title in (
        "深圳市宝安区空海医院、深圳市宝安区儿童医院耳鼻喉科设备一批",
        "中国医学科学院肿瘤医院深圳医院改扩建二期开办费病房基础设备一批",
        "某医院荧光定量PCR仪采购项目中标公告",
    ):
        cats = classify_title_subject_categories(med_title)
        assert "medical_equipment" in cats
        assert normalize_procurement_category(None, med_title, cats) == "goods"
    assert "medical_equipment" not in classify_title_subject_categories("某医院CT室机房屏蔽及射线防护改造工程")


def test_phase1_candidate_price_kind_and_discount_guard():
    """Phase 1: candidate prices carry price_kind='total' and reject %/discount rates."""
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    html = """
    <h1>某医院医学影像设备采购中标候选人公示</h1>
    <p>采购人：某市第一人民医院</p>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（万元）</th></tr>
      <tr><td>第一名</td><td>甲医疗设备有限公司</td><td>320.5</td></tr>
      <tr><td>第二名</td><td>乙健康科技有限公司</td><td>335.0</td></tr>
      <tr><td>第三名</td><td>丙折扣服务有限公司</td><td>92.5%</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "c" * 26))
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    bids = res.facts[0]["lots"][0]["bid_results"]
    assert len(bids) == 3
    assert bids[0]["rank"] == 1 and bids[0]["price_kind"] == "total" and bids[0]["price"]["value"] == "3205000"
    assert bids[1]["rank"] == 2 and bids[1]["price_kind"] == "total" and bids[1]["price"]["value"] == "3350000"
    assert bids[2]["rank"] == 3 and "price" not in bids[2] and "price_kind" not in bids[2]
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}

    # Unit rate header/value marks price_kind='unit', never 'total'
    html_unit = """
    <h1>某物业服务项目中标候选人公示</h1>
    <p>第一中标候选人：甲物业服务有限公司</p>
    <p>投标单价：120元</p>
    """
    html_unit_tbl = """
    <h1>某物业服务项目中标候选人公示</h1>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（单价：元/㎡）</th></tr>
      <tr><td>1</td><td>甲物业服务有限公司</td><td>120</td></tr>
    </table>
    """
    doc_u = Document(prod_html(html_unit_tbl, "snp_" + "u" * 26))
    ctx_u = ExtractionContext(doc_u, f"{ex.id}@{ex.version}")
    res_u = ex.extract(doc_u, ctx_u)
    assert not validate_extraction(doc_u, res_u.facts, ctx_u.evidence)
    ubid = res_u.facts[0]["lots"][0]["bid_results"][0]
    assert ubid["price_kind"] == "unit"


def test_commit3a_extractor_project_code_and_buyer_symmetry():
    """Commit 3A: tender & result extractors extract dotted KV project_code, 招标人信息, and narrative buyer symmetrically."""
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    t_html = (
        "<h1>合肥市某医院信息系统建设公开招标公告</h1>"
        "<table><tr><th>采购项目编号</th><td>AH-2026.088-01</td></tr></table>"
        "<p>采购人名称：合肥市第一人民医院</p>"
    )
    t_doc = Document(prod_html(t_html, "snp_" + "t" * 26))
    tex = TenderNoticeExtractor()
    t_ctx = ExtractionContext(t_doc, f"{tex.id}@{tex.version}")
    t_res = tex.extract(t_doc, t_ctx)
    assert not validate_extraction(t_doc, t_res.facts, t_ctx.evidence)
    assert t_res.facts[0]["project_code"]["value"] == "AH-2026.088-01"

    r_html = (
        "<h1>合肥市某医院信息系统建设中标结果公告</h1>"
        "<table><tr><th>采购项目编号</th><td>AH-2026.088-01</td></tr></table>"
        "<p>二、招标人信息</p>"
        "<p>单位名称：合肥市第一人民医院</p>"
        "<p>中标供应商：甲软件股份公司</p>"
        "<p>中标金额：120万元</p>"
    )
    r_doc = Document(prod_html(r_html, "snp_" + "r" * 26))
    rex = ResultNoticeExtractor()
    r_ctx = ExtractionContext(r_doc, f"{rex.id}@{rex.version}")
    r_res = rex.extract(r_doc, r_ctx)
    assert not validate_extraction(r_doc, r_res.facts, r_ctx.evidence)
    assert r_res.facts[0]["project_code"]["value"] == "AH-2026.088-01"
    assert r_res.facts[0]["buyer"]["name_raw"] == "合肥市第一人民医院"
    assert set(r_ctx.evidence) == {ref for _, ref in evidence_links(r_res.facts)}

    narr_html = (
        "<h1>某工程施工中标结果公告</h1>"
        "<p>项目编号：GC-2026.09</p>"
        "<p>本项目的招标人为安徽某交通投资集团有限公司，现将中标结果公示如下：</p>"
        "<p>中标单位：乙建设有限公司</p>"
        "<p>中标价：500万元</p>"
    )
    n_doc = Document(prod_html(narr_html, "snp_" + "n" * 26))
    n_ctx = ExtractionContext(n_doc, f"{rex.id}@{rex.version}")
    n_res = rex.extract(n_doc, n_ctx)
    assert not validate_extraction(n_doc, n_res.facts, n_ctx.evidence)
    assert n_res.facts[0]["project_code"]["value"] == "GC-2026.09"
    assert n_res.facts[0]["buyer"]["name_raw"] == "安徽某交通投资集团有限公司"


def test_wave13b_consortium_cell_header_noise_vertical_kv_and_personnel_skip():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    rex = ResultNoticeExtractor()

    # 1. Multi-line consortium Rank-1 cell (霍邱至金寨 shape): splits into verbatim Spans without orphan ev_
    hq_html = (
        "<h1>S245霍邱至金寨（界岭）公路工程中标候选人公示</h1>"
        "<p>招标人：六安市交通运输局</p>"
        "<table>"
        "<tr><th>名次</th><th>第一名</th><th>第二名</th></tr>"
        "<tr><th>中标候选人名称</th>"
        "<td>联合体牵头人：中铁四局集团有限公司\n联合体成员单位一：安徽省公路桥梁工程有限公司</td>"
        "<td>中交第二航务工程局有限公司</td></tr>"
        "<tr><th>投标报价（元）</th><td>7980000000.00</td><td>8010000000.00</td></tr>"
        "</table>"
    )
    hq_doc = Document(prod_html(hq_html, "snp_" + "a" * 26))
    hq_ctx = ExtractionContext(hq_doc, f"{rex.id}@{rex.version}")
    hq_res = rex.extract(hq_doc, hq_ctx)
    assert not validate_extraction(hq_doc, hq_res.facts, hq_ctx.evidence)
    assert set(hq_ctx.evidence) == {ref for _, ref in evidence_links(hq_res.facts)}
    brs = hq_res.facts[0]["lots"][0]["bid_results"]
    rank1 = [b for b in brs if b["rank"] == 1]
    assert len(rank1) == 1
    assert rank1[0]["bidder"]["name_raw"] == "中铁四局集团有限公司"
    assert [m["name_raw"] for m in rank1[0]["consortium_members"]] == ["安徽省公路桥梁工程有限公司"]
    assert "price" in rank1[0]

    # 2. Horizontal performance table header | 招标人 | 合同签订时间 | skipped so real T64 buyer wins (封丘县 shape)
    fq_html = (
        "<h1>封丘县城西污水处理厂项目中标候选人公示</h1>"
        "<table>"
        "<tr><th>序号</th><th>项目名称</th><th>招标人</th><th>合同签订时间</th><th>合同金额</th></tr>"
        "<tr><td>1</td><td>类似工程</td><td>示例单位A</td><td>2024-01-01</td><td>1000万元</td></tr>"
        "</table>"
        "<table><tr><th>招标人</th><td>封丘县住房建设和城市管理局（异议受理单位）</td></tr></table>"
        "<table>"
        "<tr><th>中标候选人名称</th><th>投标报价（万元）</th></tr>"
        "<tr><td>河南某建工集团有限公司</td><td>5200.00</td></tr>"
        "</table>"
    )
    fq_doc = Document(prod_html(fq_html, "snp_" + "b" * 26))
    fq_ctx = ExtractionContext(fq_doc, f"{rex.id}@{rex.version}")
    fq_res = rex.extract(fq_doc, fq_ctx)
    assert not validate_extraction(fq_doc, fq_res.facts, fq_ctx.evidence)
    assert fq_res.facts[0]["buyer"]["name_raw"].startswith("封丘县住房建设和城市管理局")

    # 3. Anhui vertical-merged col0="中标候选人" with sub-labels in col1 (郑蒲港 shape)
    zpg_html = (
        "<h1>郑蒲港新区污水处理厂二期工程中标候选人公示</h1>"
        "<p>招标人：马鞍山郑蒲港新区建设投资有限公司</p>"
        "<table>"
        "<tr><td rowspan='3'>中标候选人</td><td>名称</td><td>安徽水安建设集团股份有限公司</td><td>中铁十局集团有限公司</td></tr>"
        "<tr><td>投标价（元）/费率（%）</td><td>123456789.00</td><td>125000000.00</td></tr>"
        "<tr><td>企业业绩</td><td>某污水处理厂业绩</td><td>某市政业绩</td></tr>"
        "</table>"
    )
    zpg_doc = Document(prod_html(zpg_html, "snp_" + "c" * 26))
    zpg_ctx = ExtractionContext(zpg_doc, f"{rex.id}@{rex.version}")
    zpg_res = rex.extract(zpg_doc, zpg_ctx)
    assert not validate_extraction(zpg_doc, zpg_res.facts, zpg_ctx.evidence)
    zpg_brs = zpg_res.facts[0]["lots"][0]["bid_results"]
    assert [b["bidder"]["name_raw"] for b in zpg_brs] == [
        "安徽水安建设集团股份有限公司",
        "中铁十局集团有限公司",
    ]
    assert zpg_brs[0]["price"]["value"] == "123456789"

    # 4. Henan personnel table | 中标候选人名称 | 人员类别 | 姓名 | 职务 | must NOT preempt real candidates (宁陵县 shape)
    nl_html = (
        "<h1>宁陵县高标准农田建设项目中标候选人公示</h1>"
        "<p>招标人：宁陵县农业农村局</p>"
        "<table>"
        "<tr><th>中标候选人名称</th><th>人员类别</th><th>姓名</th><th>职务</th></tr>"
        "<tr><td>河南甲建设有限公司</td><td>项目经理</td><td>张三</td><td>工程师</td></tr>"
        "</table>"
        "<table>"
        "<tr><th>名次</th><th>中标候选人名称</th><th>投标报价（元）</th></tr>"
        "<tr><td>第一名</td><td>河南甲建设有限公司</td><td>45000000</td></tr>"
        "<tr><td>第二名</td><td>河南乙建设有限公司</td><td>45200000</td></tr>"
        "</table>"
    )
    nl_doc = Document(prod_html(nl_html, "snp_" + "d" * 26))
    nl_ctx = ExtractionContext(nl_doc, f"{rex.id}@{rex.version}")
    nl_res = rex.extract(nl_doc, nl_ctx)
    assert not validate_extraction(nl_doc, nl_res.facts, nl_ctx.evidence)
    assert [b["bidder"]["name_raw"] for b in nl_res.facts[0]["lots"][0]["bid_results"]] == [
        "河南甲建设有限公司",
        "河南乙建设有限公司",
    ]
    assert nl_res.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "45000000"


def test_wave14a_wrapped_headers_midtoken_org_semicolon_consortium_and_manufacturer():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.canon import clean_org_name
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    rex = ResultNoticeExtractor()

    # 1. Wrapped unit cell (投标报价\n(万元)), ZYCGR code rejected as buyer, mid-token wrapped org preserved verbatim,
    #    【...】 stripped, 牵头供应商: stripped, semicolon consortium unified into lead + consortium_members.
    cand_html = (
        "<h1>某安全防护系统中标候选人公示</h1>"
        "<p>采购人：ZYCGR22011901</p>"
        "<table>"
        "<tr><th>名次</th><th>中标候选人名称</th><th>投标报价\n（万元）</th></tr>"
        "<tr><td>第1名</td><td>北京蓝波今朝科技\n有限公司</td><td>339.6</td></tr>"
        "<tr><td>第2名</td><td>【华为技术服务有限公司】；中移系统集成有限公司</td><td>345.1</td></tr>"
        "<tr><td>第3名</td><td>牵头供应商:中移建设有限公司浙江分公司\n北京歌华有线电视网络股份有限公司组成的</td><td>350.0</td></tr>"
        "<tr><td>-</td><td>(万元)</td><td>141.8</td></tr>"
        "</table>"
    )
    cand_doc = Document(prod_html(cand_html, "snp_" + "e" * 26))
    cand_ctx = ExtractionContext(cand_doc, f"{rex.id}@{rex.version}")
    cand_res = rex.extract(cand_doc, cand_ctx)
    assert not validate_extraction(cand_doc, cand_res.facts, cand_ctx.evidence, semantic_validator=procurement_validate)
    assert set(cand_ctx.evidence) == {ref for _, ref in evidence_links(cand_res.facts)}
    cfact = cand_res.facts[0]
    assert "buyer" not in cfact  # ZYCGR22011901 must NOT be extracted as buyer
    cbrs = cfact["lots"][0]["bid_results"]
    assert len(cbrs) == 3  # (万元) rejected
    assert clean_org_name(cbrs[0]["bidder"]["name_raw"]) == "北京蓝波今朝科技有限公司"
    assert cbrs[1]["bidder"]["name_raw"] == "华为技术服务有限公司"
    assert [m["name_raw"] for m in cbrs[1]["consortium_members"]] == ["中移系统集成有限公司"]
    assert cbrs[2]["bidder"]["name_raw"] == "中移建设有限公司浙江分公司"
    assert [m["name_raw"] for m in cbrs[2]["consortium_members"]] == ["北京歌华有线电视网络股份有限公司"]

    # 2. Verbatim legal manufacturer extracted onto awarded_items (never bare brand name like "迈瑞")
    mfr_html = (
        "<h1>某医院彩超采购中标结果公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<table>"
        "<tr><th>中标供应商</th><th>采购内容</th><th>制造商</th><th>中标金额（元）</th></tr>"
        "<tr><td>安徽某医疗器械有限公司</td><td>便携式彩色多普勒超声系统</td><td>深圳迈瑞生物医疗电子股份有限公司</td><td>1800000</td></tr>"
        "</table>"
    )
    mfr_doc = Document(prod_html(mfr_html, "snp_" + "f" * 26))
    mfr_ctx = ExtractionContext(mfr_doc, f"{rex.id}@{rex.version}")
    mfr_res = rex.extract(mfr_doc, mfr_ctx)
    assert not validate_extraction(mfr_doc, mfr_res.facts, mfr_ctx.evidence, semantic_validator=procurement_validate)
    win = mfr_res.facts[0]["lots"][0]["bid_results"][0]
    assert win["awarded_items"][0]["name"]["value"] == "便携式彩色多普勒超声系统"
    assert win["awarded_items"][0]["manufacturer"]["name_raw"] == "深圳迈瑞生物医疗电子股份有限公司"


def test_wave15c_spaced_decimal_shared_rowspan_and_multilot():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia.sdk.zh import parse_money
    from miaoqia_pack_procurement.extractors._common import extract_lot_key_from_title
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    # 1. Spaced decimal amount + 一包/二包 title lot extraction
    assert parse_money("925047800 .00元")[0] == "925047800"
    assert extract_lot_key_from_title("某医院医疗设备采购一包更正公告") == "1"
    assert extract_lot_key_from_title("某医院医疗设备采购二包更正公告") == "2"

    rex = ResultNoticeExtractor()

    # 2. 5-lot rowspan shared total (2,106,000元) + distinct-lot winner rowspan:
    #    must emit award_amount="2106000" once and NEVER stamp 2,106,000 onto each lot winner.
    shared_html = (
        "<h1>某医院五包检验试剂采购中标结果公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<table>"
        "<tr><th>标段</th><th>中标供应商名称</th><th>中标金额（元）</th></tr>"
        "<tr><td>一包</td><td rowspan='2'>安徽甲医药有限公司</td><td rowspan='5'>2106000</td></tr>"
        "<tr><td>二包</td></tr>"
        "<tr><td>包3</td><td>安徽乙医药有限公司</td></tr>"
        "<tr><td>第4标段</td><td>安徽丙医药有限公司</td></tr>"
        "<tr><td>分包5</td><td>安徽丁医药有限公司</td></tr>"
        "</table>"
    )
    shared_doc = Document(prod_html(shared_html, "snp_" + "a" * 26))
    shared_ctx = ExtractionContext(shared_doc, f"{rex.id}@{rex.version}")
    shared_res = rex.extract(shared_doc, shared_ctx)
    assert not validate_extraction(shared_doc, shared_res.facts, shared_ctx.evidence, semantic_validator=procurement_validate)
    assert set(shared_ctx.evidence) == {ref for _, ref in evidence_links(shared_res.facts)}
    sfact = shared_res.facts[0]
    assert [l["lot_key"] for l in sfact["lots"]] == ["1", "2", "3", "4", "5"]
    assert sfact["award_amount"]["value"] == "2106000"
    for lot in sfact["lots"]:
        assert len(lot["bid_results"]) == 1
        assert "price" not in lot["bid_results"][0]

    # 3. Multi-lot headings ("一包"/"包2") and KV lot row ("包号 | 二包") with spaced decimal
    para_html = (
        "<h1>某单位双包采购中标公告</h1>"
        "<p>一包：</p>"
        "<p>中标供应商：北京甲科技有限公司</p>"
        "<p>中标金额：925047800 .00元</p>"
        "<p>包2：</p>"
        "<p>中标供应商：上海乙科技有限公司</p>"
        "<p>中标金额：120 .50万元</p>"
    )
    para_doc = Document(prod_html(para_html, "snp_" + "b" * 26))
    para_ctx = ExtractionContext(para_doc, f"{rex.id}@{rex.version}")
    para_res = rex.extract(para_doc, para_ctx)
    assert not validate_extraction(para_doc, para_res.facts, para_ctx.evidence, semantic_validator=procurement_validate)
    assert [l["lot_key"] for l in para_res.facts[0]["lots"]] == ["1", "2"]
    assert para_res.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "925047800"
    assert para_res.facts[0]["lots"][1]["bid_results"][0]["price"]["value"] == "1205000"

    kv_html = (
        "<h1>某工程两标段中标结果公告</h1>"
        "<table>"
        "<tr><td>包号</td><td>二包</td></tr>"
        "<tr><td>中标人</td><td>成都丙建设有限公司</td></tr>"
        "<tr><td>中标金额</td><td>3500000元</td></tr>"
        "</table>"
    )
    kv_doc = Document(prod_html(kv_html, "snp_" + "c" * 26))
    kv_ctx = ExtractionContext(kv_doc, f"{rex.id}@{rex.version}")
    kv_res = rex.extract(kv_doc, kv_ctx)
    assert not validate_extraction(kv_doc, kv_res.facts, kv_ctx.evidence, semantic_validator=procurement_validate)
    assert [l["lot_key"] for l in kv_res.facts[0]["lots"]] == ["2"]


def test_wave15d_polish_tongren_7lot_items_and_titled_single_lot_scoping():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    rex = ResultNoticeExtractor()

    # 1. 7-lot winner table keyed by 标项名称 + item breakdown table keyed by 包名称/品牌/规格型号
    tongren_html = (
        "<h1>某医院超声诊断及眼科等系列医疗设备公开招标项目的中标（成交）结果公告</h1>"
        "<p>采购人：上海市同仁医院</p>"
        "<table>"
        "<tr><th>序号</th><th>标项名称</th><th>中标供应商名称</th><th>中标（成交金额）</th></tr>"
        "<tr><td>1</td><td>彩色多普勒超声诊断仪1</td><td>上海甲医疗科技有限公司</td><td>1498900.00元</td></tr>"
        "<tr><td>2</td><td>彩色多普勒超声诊断仪2</td><td>上海乙医疗科技有限公司</td><td>2898800.00元</td></tr>"
        "<tr><td>3</td><td>彩色多普勒超声诊断仪3</td><td>上海丙医疗科技有限公司</td><td>1794800.00元</td></tr>"
        "<tr><td>4</td><td>彩色多普勒超声诊断仪4</td><td>上海乙医疗科技有限公司</td><td>1199000.00元</td></tr>"
        "<tr><td>5</td><td>彩色多普勒超声诊断仪5</td><td>上海丁医疗科技有限公司</td><td>2799500.00元</td></tr>"
        "<tr><td>7</td><td>彩色多普勒超声诊断仪6</td><td>上海丁医疗科技有限公司</td><td>1495700.00元</td></tr>"
        "<tr><td>9</td><td>腔镜设备（乳腺手术）</td><td>上海戊医疗设备有限公司</td><td>950000.00元</td></tr>"
        "</table>"
        "<table>"
        "<tr><th>序号</th><th>包名称</th><th>标的名称</th><th>品牌</th><th>规格型号</th></tr>"
        "<tr><td>1</td><td>彩色多普勒超声诊断仪1</td><td>彩色多普勒超声诊断系统</td><td>东软</td><td>N8000</td></tr>"
        "<tr><td>2</td><td>彩色多普勒超声诊断仪2</td><td>彩色多普勒超声系统</td><td>迈瑞</td><td>Resona A20 Exp</td></tr>"
        "<tr><td>3</td><td>彩色多普勒超声诊断仪3</td><td>全数字化高端彩色多普勒超声诊断仪</td><td>开立</td><td>S80 Plus</td></tr>"
        "<tr><td>4</td><td>彩色多普勒超声诊断仪4</td><td>全数字化高端彩色多普勒超声诊断仪</td><td>迈瑞</td><td>Nuewa I8 Exp</td></tr>"
        "<tr><td>5</td><td>彩色多普勒超声诊断仪5</td><td>妇产专用彩色超声诊断系统</td><td>飞利浦</td><td>EPIQ Elite W</td></tr>"
        "<tr><td>7</td><td>彩色多普勒超声诊断仪6</td><td>彩色多普勒超声诊断系统</td><td>飞利浦</td><td>EPIQ 5</td></tr>"
        "<tr><td>9</td><td>腔镜设备（乳腺手术）</td><td>内窥镜荧光摄像系统</td><td>迪普</td><td>DPM-ENDOCAM-03</td></tr>"
        "</table>"
    )
    tdoc = Document(prod_html(tongren_html, "snp_" + "t" * 26))
    tctx = ExtractionContext(tdoc, f"{rex.id}@{rex.version}")
    tres = rex.extract(tdoc, tctx)
    assert not validate_extraction(tdoc, tres.facts, tctx.evidence, semantic_validator=procurement_validate)
    assert set(tctx.evidence) == {ref for _, ref in evidence_links(tres.facts)}
    tlots = tres.facts[0]["lots"]
    assert len(tlots) == 7
    assert tlots[1]["name"]["value"] == "彩色多普勒超声诊断仪2"
    ai1 = tlots[1]["bid_results"][0]["awarded_items"][0]
    assert ai1["brand"]["value"] == "迈瑞" and ai1["model"]["value"] == "Resona A20 Exp"
    ai6 = tlots[6]["bid_results"][0]["awarded_items"][0]
    assert ai6["name"]["value"] == "内窥镜荧光摄像系统" and ai6["brand"]["value"] == "迪普"

    # 2. Titled single-lot notice ("...1标段") with 5-lot shared body narrows cleanly to lot "1" with 0 orphan ev_
    scoped_html = (
        "<h1>某医院医疗设备采购项目中标结果公告1标段</h1>"
        "<p>采购人：武汉市肺科医院</p>"
        "<p>包1:</p><p>供应商名称：湖北甲医疗科技有限公司</p><p>中标（成交）金额：56.90万元</p>"
        "<p>包3:</p><p>供应商名称：武汉乙科技有限公司</p><p>中标（成交）金额：44万元</p>"
        "<p>包4:</p><p>供应商名称：江苏丙科技有限公司</p><p>中标（成交）金额：29.8万元</p>"
    )
    sdoc = Document(prod_html(scoped_html, "snp_" + "w" * 26))
    sctx = ExtractionContext(sdoc, f"{rex.id}@{rex.version}")
    sres = rex.extract(sdoc, sctx)
    assert not validate_extraction(sdoc, sres.facts, sctx.evidence, semantic_validator=procurement_validate)
    assert set(sctx.evidence) == {ref for _, ref in evidence_links(sres.facts)}
    assert [l["lot_key"] for l in sres.facts[0]["lots"]] == ["1"]
    assert len(sres.facts[0]["lots"][0]["bid_results"]) == 1
    assert sres.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "569000"

    # 3. Multi-lot range/list titles ("第1标段、第2标段", "包1、包2") MUST preserve all winning lots
    for multi_title in (
        "某医院医疗设备采购项目第1标段、第2标段中标结果公告",
        "某医院医疗设备采购项目包1、包2中标结果公告",
    ):
        multi_html = (
            f"<h1>{multi_title}</h1>"
            "<p>采购人：合肥市第一人民医院</p>"
            "<p>包1:</p><p>供应商名称：安徽甲医疗科技有限公司</p><p>中标（成交）金额：56万元</p>"
            "<p>包2:</p><p>供应商名称：安徽乙医疗科技有限公司</p><p>中标（成交）金额：44万元</p>"
        )
        mdoc = Document(prod_html(multi_html, "snp_" + "m" * 26))
        mctx = ExtractionContext(mdoc, f"{rex.id}@{rex.version}")
        mres = rex.extract(mdoc, mctx)
        assert not validate_extraction(mdoc, mres.facts, mctx.evidence, semantic_validator=procurement_validate)
        assert set(mctx.evidence) == {ref for _, ref in evidence_links(mres.facts)}
        assert [l["lot_key"] for l in mres.facts[0]["lots"]] == ["1", "2"]


def test_wave16b_award_kv_sublabel_consortium_fold_and_junk_brand_filter():
    """Wave 16B: skip 名称 sub-label in 中标单位 KV table, fold same-rank candidate consortium, scrub 详见报价明细表."""
    from miaoqia.sdk.validation import evidence_links
    kv_html = (
        "<h1>某高速公路特许经营项目中标结果公告</h1>"
        "<p>招标人：某省交通运输厅</p>"
        "<table>"
        "<tr><td>中标单位</td><td>名称</td><td>联合体牵头人：安徽省交通控股集团有限公司\n联合体成员单位一：安徽交控建设工程集团有限公司</td></tr>"
        "<tr><td>中标金额</td><td>费率</td><td>98.5%</td></tr>"
        "</table>"
    )
    kv_doc = Document(html_to_document(kv_html, "snp_" + "a" * 26))
    kv_fact, kv_ev = _run(kv_doc)
    assert set(kv_ev) == {ref for _, ref in evidence_links([kv_fact])}
    kv_winners = kv_fact["lots"][0]["bid_results"]
    assert len(kv_winners) == 1
    assert kv_winners[0]["bidder"]["name_raw"] == "安徽省交通控股集团有限公司"
    assert [m["name_raw"] for m in kv_winners[0]["consortium_members"]] == ["安徽交控建设工程集团有限公司"]
    assert "price" not in kv_winners[0]

    cand_html = (
        "<h1>某高速公路施工总承包中标候选人公示</h1>"
        "<p>招标人：某高速建设管理处</p>"
        "<table>"
        "<tr><th>名次</th><th>中标候选人名称</th><th>投标报价（万元）</th></tr>"
        "<tr><td>第一名</td><td>安徽省交通控股集团有限公司</td><td></td></tr>"
        "<tr><td>第一名</td><td>安徽交控建设工程集团有限公司</td><td></td></tr>"
        "<tr><td>第二名</td><td>乙路桥集团有限公司</td><td>12500</td></tr>"
        "</table>"
    )
    cdoc = Document(html_to_document(cand_html, "snp_" + "b" * 26))
    cfact, cev = _run(cdoc)
    assert set(cev) == {ref for _, ref in evidence_links([cfact])}
    cands = cfact["lots"][0]["bid_results"]
    assert len(cands) == 2
    assert cands[0]["rank"] == 1 and cands[0]["bidder"]["name_raw"] == "安徽省交通控股集团有限公司"
    assert [m["name_raw"] for m in cands[0]["consortium_members"]] == ["安徽交控建设工程集团有限公司"]

    junk_brand_html = (
        "<h1>某医院诊疗设备采购中标结果公告</h1>"
        "<p>采购人：合肥市第一人民医院</p>"
        "<table>"
        "<tr><th>包号</th><th>中标供应商名称</th><th>中标（成交金额）</th></tr>"
        "<tr><td>1</td><td>甲医疗科技有限公司</td><td>2400000元</td></tr>"
        "</table>"
        "<table>"
        "<tr><th>包号</th><th>标的名称</th><th>品牌</th><th>规格型号</th></tr>"
        "<tr><td>1</td><td>超声诊断仪</td><td>详见报价明细表</td><td>详见报价明细表</td></tr>"
        "<tr><td>1</td><td>监护仪</td><td>迈瑞</td><td>BeneVision N15</td></tr>"
        "</table>"
    )
    jdoc = Document(html_to_document(junk_brand_html, "snp_" + "j" * 26))
    jfact, jev = _run(jdoc)
    assert set(jev) == {ref for _, ref in evidence_links([jfact])}
    aitems = jfact["lots"][0]["bid_results"][0]["awarded_items"]
    assert len(aitems) == 1
    assert aitems[0]["name"]["value"] == "监护仪" and aitems[0]["brand"]["value"] == "迈瑞"


def test_wave16a5_shanghai_inline_awards_candidates_and_china_tower_blocks():
    """Wave 16A-5: Shanghai inline awards/candidates, China Tower multi-line candidates + tax-rate tail."""
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    # (a) Shanghai jyxxgcgs inline solo winner + price + block-pair USCC
    sh_solo_html = (
        "<h1>中国电信临港信息园区二期项目（2.2期）中标结果公告</h1>"
        "<p>公示内容:\n报建编号：25LGPD0012，标段号：F02，招标方式：公开招标，招标类型：监理招标，"
        "招标项目名称：中国电信临港信息园区二期项目（2.2期），招标人：临港算力（上海）科技有限公司，"
        "招标代理机构：上海信产管理咨询有限公司，中标人：中邮通建设咨询有限公司，中标价：570.5704万元，"
        "中标日期：2026年12月11日。</p>"
        "<p>中标人名称:</p><p>中邮通建设咨询有限公司</p>"
        "<p>中标人代码:</p><p>91320111135368160F</p>"
    )
    doc_a = Document(html_to_document(sh_solo_html, "snp_" + "c" * 26))
    fact_a, ev_a = _run(doc_a)
    assert set(ev_a) == {ref for _, ref in evidence_links([fact_a])}
    assert fact_a["procurement_category"] == "services"
    assert fact_a["buyer"]["name_raw"] == "临港算力（上海）科技有限公司"
    br_a = fact_a["lots"][0]["bid_results"]
    assert len(br_a) == 1
    assert br_a[0]["bidder"]["name_raw"] == "中邮通建设咨询有限公司"
    assert br_a[0]["bidder"]["uscc"] == "91320111135368160F"
    assert br_a[0]["price"]["value"] == "5705704"

    # (b) Shanghai jyxxgcgs inline comma-separated consortium + multi-USCC list must NOT be mis-zipped
    sh_cons_html = (
        "<h1>合肥路217号保障性租赁住房项目中标结果公告</h1>"
        "<p>公示内容:\n招标项目名称：合肥路217号保障性租赁住房项目，招标人：上海百联电器科技服务有限公司，"
        "中标人：上海市基础工程集团有限公司,上海建筑设计研究院有限公司，中标价：1923.3573万元。</p>"
        "<p>中标人名称:</p><p>上海市基础工程集团有限公司;上海建筑设计研究院有限公司</p>"
        "<p>中标人代码:</p><p>913101066315603621;91310000132414600T</p>"
    )
    doc_b = Document(html_to_document(sh_cons_html, "snp_" + "d" * 26))
    fact_b, ev_b = _run(doc_b)
    assert set(ev_b) == {ref for _, ref in evidence_links([fact_b])}
    br_b = fact_b["lots"][0]["bid_results"]
    assert len(br_b) == 1
    assert br_b[0]["bidder"]["name_raw"] == "上海市基础工程集团有限公司"
    assert [m["name_raw"] for m in br_b[0]["consortium_members"]] == ["上海建筑设计研究院有限公司"]
    assert "uscc" not in br_b[0]["bidder"]
    assert br_b[0]["price"]["value"] == "19233573"

    # (c) Shanghai jyxxgchx inline candidates: same-rank folding + never hallucinate unitless price
    sh_cand_html = (
        "<h1>南站市政设施更新及交通改善工程中标候选人公示</h1>"
        "<p>公示内容:第一中标候选人：上海徐汇市政养护工程有限公司，投标价格：1385.0000，得分/投票：合格；"
        "第一中标候选人：上海市政交通设计研究院有限公司，投标价格：1385.0000，得分/投票：合格；"
        "第二中标候选人：上海静安市政工程有限公司，投标价格：1389.8036万元，得分/投票：合格；</p>"
    )
    doc_c = Document(html_to_document(sh_cand_html, "snp_" + "e" * 26))
    fact_c, ev_c = _run(doc_c)
    assert set(ev_c) == {ref for _, ref in evidence_links([fact_c])}
    br_c = fact_c["lots"][0]["bid_results"]
    assert len(br_c) == 2
    assert br_c[0]["rank"] == 1
    assert br_c[0]["bidder"]["name_raw"] == "上海徐汇市政养护工程有限公司"
    assert [m["name_raw"] for m in br_c[0]["consortium_members"]] == ["上海市政交通设计研究院有限公司"]
    assert "price" not in br_c[0]  # unitless 1385.0000 must NOT be guessed
    assert br_c[1]["rank"] == 2
    assert br_c[1]["bidder"]["name_raw"] == "上海静安市政工程有限公司"
    assert br_c[1]["price"]["value"] == "13898036"

    # (d) China Tower 003003 multi-line candidate blocks with USCC + tax-rate tail
    ct_cand_html = (
        "<h1>中国铁塔通辽等3个分公司车辆采购项目成交候选供应商公示</h1>"
        "<p>华信咨询设计研究院有限公司受中国铁塔股份有限公司内蒙古自治区分公司委托，对评审结果进行公示。</p>"
        "<p>（二）成交候选供应商情况</p>"
        "<p>1.第一成交候选供应商</p>"
        "<p>（1）单位名称：宁夏宁北汽车贸易集团有限公司阿拉善左旗分公司（统一社会信用代码：91152921070112227X）;</p>"
        "<p>（2）响应报价：不含税总价报价169026.55元，税率13%；</p>"
        "<p>2.第二成交候选供应商</p>"
        "<p>（1）单位名称：内蒙古世通瑞宇汽车销售服务有限公司（统一社会信用代码：91152921MABYKGL20J）;</p>"
        "<p>（2）响应报价：不含税总价报价176106.19元，税率13%；</p>"
    )
    doc_d = Document(html_to_document(ct_cand_html, "snp_" + "f" * 26))
    rex = ResultNoticeExtractor()
    ctx_d = ExtractionContext(doc_d, f"{rex.id}@{rex.version}")
    res_d = rex.extract(doc_d, ctx_d)
    assert not validate_extraction(doc_d, res_d.facts, ctx_d.evidence, semantic_validator=procurement_validate)
    assert set(ctx_d.evidence) == {ref for _, ref in evidence_links(res_d.facts)}
    fd = res_d.facts[0]
    assert fd["buyer"]["name_raw"] == "中国铁塔股份有限公司内蒙古自治区分公司"
    br_d = fd["lots"][0]["bid_results"]
    assert len(br_d) == 2
    assert br_d[0]["rank"] == 1
    assert br_d[0]["bidder"]["name_raw"] == "宁夏宁北汽车贸易集团有限公司阿拉善左旗分公司"
    assert br_d[0]["bidder"]["uscc"] == "91152921070112227X"
    assert br_d[0]["price"]["value"] == "169026.55"
    assert br_d[1]["rank"] == 2
    assert br_d[1]["price"]["value"] == "176106.19"

    # (e) Inline candidate unit-rate quote must be marked price_kind="unit", NEVER "total"
    unit_cand_html = (
        "<h1>某园区物业保洁服务中标候选人公示</h1>"
        "<p>第一中标候选人：某某物业服务有限公司，投标价格：150元/平方米，得分：92；"
        "第二中标候选人：乙物业有限公司，投标价格：160元/年，得分：89；</p>"
    )
    doc_e = Document(html_to_document(unit_cand_html, "snp_" + "g" * 26))
    fact_e, ev_e = _run(doc_e)
    assert set(ev_e) == {ref for _, ref in evidence_links([fact_e])}
    br_e = fact_e["lots"][0]["bid_results"]
    assert len(br_e) == 2
    assert br_e[0]["price"]["value"] == "150" and br_e[0]["price_kind"] == "unit"
    assert br_e[1]["price"]["value"] == "160" and br_e[1]["price_kind"] == "unit"


def test_wave16e_multi_winner_zcy_awarded_items_brand_model_matching():
    """Wave 16E: ZCY multi-winner single-lot goods tables attach each brand/model strictly to its matching winner."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    html = """
    <h1>广西壮族自治区公共资源交易中心关于2025-2026年度广西大型医用设备（X射线计算机体层摄影设备）集中采购（GXZC2026-G1-001002-JYZX）中标结果公告</h1>
    <p>一、项目编号：GXZC2026-G1-001002-JYZX</p>
    <p>二、项目名称：2025-2026年度广西大型医用设备（X射线计算机体层摄影设备）集中采购</p>
    <p>三、中标（成交）信息</p>
    <table>
      <tr><th>序号</th><th>中标（成交）金额(元)</th><th>中标供应商名称</th><th>中标供应商地址</th></tr>
      <tr><td>1</td><td>单价：24700000（元），总价：98800000（元）</td><td>上海联影医疗科技股份有限公司</td><td>上海市嘉定区</td></tr>
      <tr><td>2</td><td>单价：22300000（元），总价：66900000（元）</td><td>东软医疗系统股份有限公司</td><td>沈阳市浑南区</td></tr>
      <tr><td>3</td><td>单价：16950000（元），总价：67800000（元）</td><td>通用电气医疗系统贸易发展(上海)有限公司</td><td>上海市浦东新区</td></tr>
      <tr><td>4</td><td>单价：16980000（元），总价：33960000（元）</td><td>飞利浦(中国)投资有限公司</td><td>上海市静安区</td></tr>
      <tr><td>5</td><td>单价：15775000（元），总价：31550000（元）</td><td>西门子医疗系统有限公司</td><td>上海市浦东新区</td></tr>
    </table>
    <p>四、主要标的信息</p>
    <table>
      <tr><th>序号</th><th>标项名称</th><th>标的名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价(元)</th></tr>
      <tr><td>1</td><td>X射线计算机体层摄影设备（分标1）</td><td>X射线计算机体层摄影设备</td><td>联影</td><td>uCT SiriuX</td><td>4</td><td>24700000</td></tr>
      <tr><td>2</td><td>X射线计算机体层摄影设备（分标2）</td><td>X射线计算机体层摄影设备</td><td>东软医疗</td><td>NeuViz 1024</td><td>3</td><td>22300000</td></tr>
      <tr><td>3</td><td>X射线计算机体层摄影设备（分标3）</td><td>X射线计算机体层摄影设备</td><td>GE医疗</td><td>Revolution Apex Expert</td><td>4</td><td>16950000</td></tr>
      <tr><td>4</td><td>X射线计算机体层摄影设备（分标4）</td><td>X射线计算机体层摄影设备</td><td>飞利浦（PHILIPS）</td><td>Spectral CT Plus</td><td>2</td><td>16980000</td></tr>
      <tr><td>5</td><td>X射线计算机体层摄影设备（分标5）</td><td>X射线计算机体层摄影设备</td><td>西门子</td><td>SOMATOM Force</td><td>2</td><td>15775000</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "h" * 26))
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    brs = res.facts[0]["lots"][0]["bid_results"]
    assert len(brs) == 5
    got = {
        b["bidder"]["name_raw"]: (b["awarded_items"][0]["brand"]["value"], b["awarded_items"][0]["model"]["value"])
        for b in brs
    }
    assert got == {
        "上海联影医疗科技股份有限公司": ("联影", "uCT SiriuX"),
        "东软医疗系统股份有限公司": ("东软医疗", "NeuViz 1024"),
        "通用电气医疗系统贸易发展(上海)有限公司": ("GE医疗", "Revolution Apex Expert"),
        "飞利浦(中国)投资有限公司": ("飞利浦（PHILIPS）", "Spectral CT Plus"),
        "西门子医疗系统有限公司": ("西门子", "SOMATOM Force"),
    }


def test_wave17b1_rowspan_kv_framework_nonconsortium_lot_codes_and_buyer_labels():
    """Wave 17B-1: rowspan KV winner table, inline role split, non-consortium multi-winner separation, DCS-TJ-SG01 lot key, and buyer aliases."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    # 1. Vertically-merged rowspan KV winner table (中标单位 rowspan=2 with 名称 & 联合体成员 rows) + single-line 、联合体成员： split
    rowspan_html = """
    <h1>某高速公路S01合同段施工DCS-TJ-SG01标段中标结果公告</h1>
    <p>项目业主：安徽省交通投资集团有限责任公司</p>
    <table>
      <tr><td rowspan="2">中标单位</td><td>名称</td><td>安徽省交通控股集团有限公司</td></tr>
      <tr><td>联合体成员</td><td>联合体成员：安徽交控建设工程集团有限公司、联合体成员：中铁四局集团有限公司</td></tr>
      <tr><td>中标金额</td><td>万元</td><td>12500.5</td></tr>
    </table>
    """
    rdoc = Document(prod_html(rowspan_html, "snp_" + "r" * 26))
    rfact, rev = _run(rdoc)
    assert set(rev) == {ref for _, ref in evidence_links([rfact])}
    assert rfact["buyer"]["name_raw"] == "安徽省交通投资集团有限责任公司"
    assert rfact["lots"][0]["lot_key"] == "DCS-TJ-SG01"
    w0 = rfact["lots"][0]["bid_results"][0]
    assert w0["bidder"]["name_raw"] == "安徽省交通控股集团有限公司"
    assert [m["name_raw"] for m in w0["consortium_members"]] == [
        "安徽交控建设工程集团有限公司",
        "中铁四局集团有限公司",
    ]
    assert w0["price"]["value"] == "125005000"

    # 2. Southern Grid multi-winner inline award without consortium wording -> separate independent winners (NOT consortium)
    sg_html = """
    <h1>中国南方电网有限责任公司2026年服务器框架招标项目中标结果公告</h1>
    <p>招标人：中国南方电网有限责任公司</p>
    <p>中标人：华为技术有限公司；联想（北京）有限公司</p>
    <p>中标金额：2000万元</p>
    """
    sg_doc = Document(prod_html(sg_html, "snp_" + "s" * 26))
    ex = ResultNoticeExtractor()
    sg_ctx = ExtractionContext(sg_doc, f"{ex.id}@{ex.version}")
    sg_res = ex.extract(sg_doc, sg_ctx)
    assert not validate_extraction(sg_doc, sg_res.facts, sg_ctx.evidence, semantic_validator=procurement_validate)
    assert set(sg_ctx.evidence) == {ref for _, ref in evidence_links(sg_res.facts)}
    sg_brs = sg_res.facts[0]["lots"][0]["bid_results"]
    assert [b["bidder"]["name_raw"] for b in sg_brs] == ["华为技术有限公司", "联想（北京）有限公司"]
    assert all(b.get("is_winner") is True and "consortium_members" not in b and "price" not in b for b in sg_brs)
    assert sg_res.facts[0]["award_amount"]["value"] == "20000000"

    # 3. 招标人信息 section buyer extraction
    sec_buyer_html = """
    <h1>某市政工程DCS-TJ-SG02标段中标结果公告</h1>
    <p>招标人信息</p>
    <p>名称：合肥市城乡建设发展集团有限公司</p>
    <table><tr><td>中标人</td><td>合肥建工集团有限公司</td></tr></table>
    """
    sb_doc = Document(prod_html(sec_buyer_html, "snp_" + "t" * 26))
    sb_fact, sb_ev = _run(sb_doc)
    assert set(sb_ev) == {ref for _, ref in evidence_links([sb_fact])}
    assert sb_fact["buyer"]["name_raw"] == "合肥市城乡建设发展集团有限公司"
    assert sb_fact["lots"][0]["lot_key"] == "DCS-TJ-SG02"

    # 4. Non-consortium multi-winner in KV table & horizontal table routes shared total to award_amount, never to created[0].price
    kv_mw_html = """
    <h1>某通信框架采购中标结果公告</h1>
    <p>招标人：某通信运营集团</p>
    <table>
      <tr><td>中标人</td><td>华为技术有限公司；联想（北京）有限公司</td></tr>
      <tr><td>中标金额</td><td>2000万元</td></tr>
    </table>
    """
    kmw_fact, kmw_ev = _run(Document(prod_html(kv_mw_html, "snp_" + "u" * 26)))
    assert set(kmw_ev) == {ref for _, ref in evidence_links([kmw_fact])}
    kmw_brs = kmw_fact["lots"][0]["bid_results"]
    assert [b["bidder"]["name_raw"] for b in kmw_brs] == ["华为技术有限公司", "联想（北京）有限公司"]
    assert all("consortium_members" not in b and "price" not in b for b in kmw_brs)
    assert kmw_fact["award_amount"]["value"] == "20000000"

    ht_mw_html = """
    <h1>某服务器框架采购结果公告</h1>
    <p>招标人：某数据中心</p>
    <table>
      <tr><th>包号</th><th>中标供应商名称</th><th>中标金额（万元）</th></tr>
      <tr><td>1</td><td>华为技术有限公司；中兴通讯股份有限公司</td><td>1500</td></tr>
    </table>
    """
    hmw_fact, hmw_ev = _run(Document(prod_html(ht_mw_html, "snp_" + "v" * 26)))
    assert set(hmw_ev) == {ref for _, ref in evidence_links([hmw_fact])}
    hmw_brs = hmw_fact["lots"][0]["bid_results"]
    assert [b["bidder"]["name_raw"] for b in hmw_brs] == ["华为技术有限公司", "中兴通讯股份有限公司"]
    assert all("consortium_members" not in b and "price" not in b for b in hmw_brs)
    assert hmw_fact["award_amount"]["value"] == "15000000"


def test_wave17c1_buyer_phone_tail_wrapped_region_and_short_consortium_prefixes():
    """Wave 17C-1: clean '（电话' tail, unwrap '湖州南太湖\\n新区管理委员会', reject bare '湖州南太湖' fallback, and split (主)/(成)."""
    from miaoqia.sdk.canon import clean_org_name
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    # 1. Glued phone paren tail on buyer must produce clean buyer.name_raw and valid verbatim provenance
    phone_html = """
    <h1>浙江省中医院医用内窥镜采购结果公告</h1>
    <p>采购人：浙江省中医院（电话：0571-87071234）</p>
    <p>中标人：杭州某医疗器械有限公司</p>
    """
    p_fact, p_ev = _run(Document(prod_html(phone_html, "snp_" + "w" * 26)))
    assert set(p_ev) == {ref for _, ref in evidence_links([p_fact])}
    assert p_fact["buyer"]["name_raw"] == "浙江省中医院"

    # 2. Inline-space buyer ('湖州南太湖 新区管理委员会') must not truncate at first whitespace
    space_html = """
    <h1>南太湖新区智慧园区建设工程中标结果公告</h1>
    <p>招标人：湖州南太湖 新区管理委员会</p>
    <p>中标人：甲建筑集团有限公司</p>
    """
    s_fact, s_ev = _run(Document(prod_html(space_html, "snp_" + "z" * 26)))
    assert set(s_ev) == {ref for _, ref in evidence_links([s_fact])}
    assert clean_org_name(s_fact["buyer"]["name_raw"]) == "湖州南太湖新区管理委员会"

    # 3. Single-block wrapped newline buyer ('湖州南太湖\\n新区管理委员会') & (主)/(成) consortium split
    raw_nl = prod_html(
        "<h1>南太湖新区智慧园区建设工程中标结果公告</h1>"
        "<p>PLACEHOLDER</p>"
        "<p>中标人：(主)中建三局集团有限公司、(成)某设计研究院有限公司</p>",
        "snp_" + "x" * 26,
    )
    raw_nl["blocks"][1]["text"] = "招标人：湖州南太湖\n新区管理委员会"
    w_fact, w_ev = _run(Document(raw_nl))
    assert set(w_ev) == {ref for _, ref in evidence_links([w_fact])}
    assert clean_org_name(w_fact["buyer"]["name_raw"]) == "湖州南太湖新区管理委员会"
    w_brs = w_fact["lots"][0]["bid_results"]
    assert w_brs[0]["bidder"]["name_raw"] == "中建三局集团有限公司"
    assert [m["name_raw"] for m in w_brs[0]["consortium_members"]] == ["某设计研究院有限公司"]

    # 4. Truncated bare header '湖州南太湖' must be skipped in favor of complete section buyer name
    fallback_html = """
    <h1>南太湖新区道路改造结果公告</h1>
    <p>采购人：湖州南太湖</p>
    <p>采购人信息</p>
    <p>名称：湖州南太湖新区管理委员会</p>
    <p>中标人：湖州某市政建设有限公司</p>
    """
    f_fact, f_ev = _run(Document(prod_html(fallback_html, "snp_" + "y" * 26)))
    assert set(f_ev) == {ref for _, ref in evidence_links([f_fact])}
    assert f_fact["buyer"]["name_raw"] == "湖州南太湖新区管理委员会"


def test_wave18b_candidate_footer_boundary_and_multi_package_awarded_items():
    """Wave 18B: stop candidate table parsing at footer/timestamp banners and extract multi-lot awarded_items."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    cand_html = """
    <h1>某医院设备采购中标候选人公示</h1>
    <p>采购人：某市第一人民医院</p>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（元）</th></tr>
      <tr><td>第一中标候选人</td><td>杭州甲医疗有限公司</td><td>1280000</td></tr>
      <tr><td>第二中标候选人</td><td>杭州乙医疗有限公司</td><td>1320000</td></tr>
      <tr><td colspan="3">评审专家：张某某、李某某</td></tr>
      <tr><td>公示时间</td><td>2026-12-12 00:00:00</td><td>2026-12-15 00:00:00</td></tr>
    </table>
    """
    c_fact, c_ev = _run(Document(prod_html(cand_html, "snp_" + "m" * 26)))
    assert set(c_ev) == {ref for _, ref in evidence_links([c_fact])}
    c_names = [b["bidder"]["name_raw"] for b in c_fact["lots"][0]["bid_results"]]
    assert c_names == ["杭州甲医疗有限公司", "杭州乙医疗有限公司"]

    multi_html = """
    <h1>某大学实验仪器分包中标公告</h1>
    <p>采购人：某理工大学</p>
    <table>
      <tr><th>包号</th><th>包名称</th><th>标的名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>中标单价</th><th>中标供应商</th><th>中标金额（元）</th></tr>
      <tr><td>包1</td><td>分析仪包</td><td>全自动生化分析仪</td><td>迈瑞</td><td>BS-800M</td><td>2台</td><td>240000元/台</td><td>杭州测控有限公司</td><td>480000</td></tr>
      <tr><td>包2</td><td>影像仪包</td><td>激光共聚焦显微镜</td><td>蔡司</td><td>LSM900</td><td>1套</td><td>950000元/套</td><td>南京光学有限公司</td><td>950000</td></tr>
    </table>
    """
    m_fact, m_ev = _run(Document(prod_html(multi_html, "snp_" + "n" * 26)))
    assert set(m_ev) == {ref for _, ref in evidence_links([m_fact])}
    assert len(m_fact["lots"]) == 2
    lot1, lot2 = m_fact["lots"][0], m_fact["lots"][1]
    assert lot1["bid_results"][0]["bidder"]["name_raw"] == "杭州测控有限公司"
    assert lot2["bid_results"][0]["bidder"]["name_raw"] == "南京光学有限公司"
    assert lot1["bid_results"][0]["awarded_items"][0]["brand"]["value"] == "迈瑞"
    assert (lot1["bid_results"][0]["awarded_items"][0].get("model") or lot1["bid_results"][0]["awarded_items"][0].get("spec"))["value"] == "BS-800M"
    for lt in m_fact["lots"]:
        for br in lt.get("bid_results") or ():
            for ai in br.get("awarded_items") or ():
                if "unit_price" in ai:
                    assert "unit_price_unit" in ai


def test_e1_tender_colspan_summary_no_crash_and_item_budget_reconciliation():
    """Milestone E1: colspan '合计'/'总计'/'小计' rows must never crash float() or create fake lots, and item budgets sum cleanly."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    html = """
    <h1>某医院医疗设备公开招标公告</h1>
    <p>项目编号：HOSP-2026-88</p>
    <p>采购人：某市中心医院</p>
    <table>
      <tr><th>包号</th><th>设备名称</th><th>数量</th><th>预算金额（万元）</th></tr>
      <tr><td>1</td><td>彩色多普勒超声系统</td><td>2台</td><td>150</td></tr>
      <tr><td>1</td><td>便携式超声诊断仪</td><td>1台</td><td>50</td></tr>
      <tr><td colspan="3">小计</td><td>200</td></tr>
      <tr><td colspan="3">合 计</td><td>200</td></tr>
      <tr><td colspan="3">总计</td><td>200</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "s" * 26))
    ex = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    assert [lt["lot_key"] for lt in fact["lots"]] == ["1"]
    assert len(fact["lots"][0]["items"]) == 2
    assert fact["lots"][0]["budget"]["value"] == "2000000"
    assert fact["budget"]["value"] == "2000000"
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}


def test_e1_candidate_uscc_brackets_split_blocks_and_bank_account_guard():
    """Milestone E1.1: extract USCC from 【org】（信用代码：...）, numbered blocks, 候选人代码 cols, split blocks, and reject 99... bank accounts."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links, validate_extraction
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    # 1) Bracketed candidate + numbered block candidate (China Tower / National GGZY live patterns)
    cand_html = """
    <h1>某通信工程成交候选人公示</h1>
    <p>采购人：中国铁塔股份有限公司江苏省分公司</p>
    <p>统一社会信用代码</p>
    <p>91320000313855013J</p>
    <p>1、第一成交候选供应商：</p>
    <p>（1）南京模幻天空航空科技有限公司（信用代码：91320192558870822J）</p>
    <p>投标报价：580000元</p>
    <p>第二成交候选供应商：【南京欣网通信科技股份有限公司】（信 用 代 码：91320191790421052D）</p>
    """
    c_doc = Document(prod_html(cand_html, "snp_" + "u" * 26))
    ex = ResultNoticeExtractor()
    c_ctx = ExtractionContext(c_doc, f"{ex.id}@{ex.version}")
    c_res = ex.extract(c_doc, c_ctx)
    assert not validate_extraction(c_doc, c_res.facts, c_ctx.evidence)
    c_fact = c_res.facts[0]
    assert c_fact["buyer"]["uscc"] == "91320000313855013J"
    bidders = c_fact["lots"][0]["bid_results"]
    assert len(bidders) == 2
    assert bidders[0]["bidder"]["name_raw"] == "南京模幻天空航空科技有限公司"
    assert bidders[0]["bidder"]["uscc"] == "91320192558870822J"
    assert bidders[1]["bidder"]["name_raw"] == "南京欣网通信科技股份有限公司"
    assert bidders[1]["bidder"]["uscc"] == "91320191790421052D"
    assert set(c_ctx.evidence) == {ref for _, ref in evidence_links(c_res.facts)}

    # 2) Candidate table with '候选人代码' header (Guangzhou GGZY pattern)
    tbl_html = """
    <h1>某工程中标候选人公示</h1>
    <table>
      <tr><th>序号</th><th>中标候选人名称</th><th>候选人代码</th><th>排名</th><th>投标报价（万元）</th></tr>
      <tr><td>1</td><td>湖南璟泰信息系统有限公司</td><td>91430000675589247D</td><td>1</td><td>320</td></tr>
    </table>
    """
    t_doc = Document(prod_html(tbl_html, "snp_" + "v" * 26))
    t_ctx = ExtractionContext(t_doc, f"{ex.id}@{ex.version}")
    t_res = ex.extract(t_doc, t_ctx)
    assert not validate_extraction(t_doc, t_res.facts, t_ctx.evidence)
    assert t_res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["uscc"] == "91430000675589247D"

    # 3) Negative guard: 18-digit Telecom bank account starting with '99' (990204012101002010) must NEVER be attached as USCC
    bank_html = """
    <h1>某分公司通信服务招标公告</h1>
    <table>
      <tr><td>招 标 人:</td><td>中国电信股份有限公司绍兴分公司</td><td>招标代理机构:</td><td>北京诚公管理咨询有限公司</td></tr>
      <tr><td>银行账号：</td><td>990204012101002010</td><td>信 用 代 码：</td><td>911101087481059966</td></tr>
    </table>
    """
    b_doc = Document(prod_html(bank_html, "snp_" + "w" * 26))
    tex = TenderNoticeExtractor()
    b_ctx = ExtractionContext(b_doc, f"{tex.id}@{tex.version}")
    b_res = tex.extract(b_doc, b_ctx)
    assert not validate_extraction(b_doc, b_res.facts, b_ctx.evidence)
    assert "uscc" not in b_res.facts[0]["buyer"]
    assert b_res.facts[0]["agency"]["uscc"] == "911101087481059966"

    # 4) 4-column horizontal cross-role boundary guard: right-hand buyer at col=3 must NOT steal agency USCC when agency role starts at col=0 on next row
    cross_4col_html = """
    <h1>某医院设备采购招标公告</h1>
    <table>
      <tr><td>项目名称</td><td>XX检验设备采购项目</td><td>采购人</td><td>某市人民医院</td></tr>
      <tr><td>招标代理机构</td><td>某招标代理有限公司</td><td>统一社会信用代码</td><td>911101087481059966</td></tr>
    </table>
    """
    c4_doc = Document(prod_html(cross_4col_html, "snp_" + "x" * 26))
    c4_ctx = ExtractionContext(c4_doc, f"{tex.id}@{tex.version}")
    c4_res = tex.extract(c4_doc, c4_ctx)
    assert not validate_extraction(c4_doc, c4_res.facts, c4_ctx.evidence)
    assert "uscc" not in c4_res.facts[0]["buyer"]
    assert c4_res.facts[0]["agency"]["uscc"] == "911101087481059966"
    assert set(c4_ctx.evidence) == {ref for _, ref in evidence_links(c4_res.facts)}


def test_e2_1_candidate_table_boundary_hardening():
    """E2.1: guard merged banners, KV cards, transposed matrices, scoring tables, disq tables, and voting tables."""
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links
    from miaoqia_pack_procurement.validation import validate as procurement_validate

    ex = ResultNoticeExtractor()

    def _run_cand(html: str, snap_suffix: str) -> dict:
        doc = Document(prod_html(html, "snp_" + snap_suffix * 26))
        ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
        res = ex.extract(doc, ctx)
        assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
        assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
        return res.facts[0]

    # 1. Rowspan col0 '不排序中标候选人' + col1 '单位名称' + '资质等级'/'质量标准' (ntc_01M9D6P8SHMKEZ86EDCF6987NA)
    f1 = _run_cand("""
    <h1>明月风和二期建设工程施工项目（二次）中标候选人公示</h1>
    <p>六、中标候选人投标情况：</p>
    <table>
      <tr><th>不排序中标候选人</th><th>单位名称</th><th>资质等级</th><th>质量 标准</th><th>工期</th><th>投标报价（元）</th></tr>
      <tr><td rowspan="3">不排序中标候选人</td><td>山东地鑫实业集团建筑工程有限公司</td><td>建筑工程施工总承包壹级</td><td>合格</td><td>17个月</td><td>45904301.23</td></tr>
      <tr><td>山东强瑞建筑工程有限公司</td><td>建筑工程施工总承包贰级</td><td>合格</td><td>17个月</td><td>45535605.56</td></tr>
      <tr><td>山东省乐建建筑工程有限公司</td><td>建筑工程施工总承包壹级</td><td>合格</td><td>17个月</td><td>45600222.26</td></tr>
    </table>
    """, "a")
    assert [(b["bidder"]["name_raw"], b["price"]["value"]) for b in f1["lots"][0]["bid_results"]] == [
        ("山东地鑫实业集团建筑工程有限公司", "45904301.23"),
        ("山东强瑞建筑工程有限公司", "45535605.56"),
        ("山东省乐建建筑工程有限公司", "45600222.26"),
    ]

    # 2. Jiangsu GGZY 3 KV card tables + scoring tables (ntc_01M9FPNKKQCNXYMPRJ43KTKAV7)
    f2 = _run_cand("""
    <h1>胡庄初中西侧地块开发项目中标候选人公示</h1>
    <p>1、中标候选人情况</p>
    <table>
      <tr><td rowspan="2">第一中标候选人</td><td>单位名称</td><td>中科华创国际工程设计顾问集团有限公司</td><td>投标报价</td><td>268900.00元</td></tr>
      <tr><td>项目负责人</td><td>魏孟秋</td><td>证书编号</td><td>20235102962</td></tr>
    </table>
    <table>
      <tr><td rowspan="2">第二中标候选人</td><td>单位名称</td><td>悉地（苏州）勘察设计顾问有限公司</td><td>投标报价</td><td>318600.00元</td></tr>
      <tr><td>项目负责人</td><td>胡艳伟</td><td>证书编号</td><td>20133202184</td></tr>
    </table>
    <table>
      <tr><td rowspan="2">第三中标候选人</td><td>单位名称</td><td>典筑设计集团有限公司</td><td>投标报价</td><td>339700.00元</td></tr>
      <tr><td>暂估价</td><td>工程</td><td>材料</td><td>0</td></tr>
    </table>
    <table>
      <tr><th>序号</th><th>单位名称</th><th>评委A</th><th>评委B</th><th>评委C</th></tr>
      <tr><td>1</td><td>中科华创国际工程设计顾问集团有限公司</td><td>60.0</td><td>67.5</td><td>56.5</td></tr>
    </table>
    """, "b")
    assert [(b["rank"], b["bidder"]["name_raw"], b["price"]["value"]) for b in f2["lots"][0]["bid_results"]] == [
        (1, "中科华创国际工程设计顾问集团有限公司", "268900"),
        (2, "悉地（苏州）勘察设计顾问有限公司", "318600"),
        (3, "典筑设计集团有限公司", "339700"),
    ]

    # 3. Guangzhou GGZY transposed matrix (ntc_01M9K3K1Q91A1BJ2XXJPB85XDW)
    f3 = _run_cand("""
    <h1>2026年车辆扶杆拉手等备件采购项目中标候选人公示</h1>
    <table>
      <tr><td>中标候选人</td><td>第一候选人</td><td>第二候选人</td><td>第三候选人</td></tr>
      <tr><td>单位名称</td><td>广州迈拓机车车辆配件有限公司</td><td>常州长青科技股份有限公司</td><td>广东优铁轨道交通装备有限公司</td></tr>
      <tr><td>评标总价（万元）</td><td>431.932104</td><td>466.69009</td><td>477.03506</td></tr>
    </table>
    """, "c")
    assert [(b["rank"], b["bidder"]["name_raw"], b["price"]["value"]) for b in f3["lots"][0]["bid_results"]] == [
        (1, "广州迈拓机车车辆配件有限公司", "4319321.04"),
        (2, "常州长青科技股份有限公司", "4666900.9"),
        (3, "广东优铁轨道交通装备有限公司", "4770350.6"),
    ]

    # 4. Paragraph consortiums + scoring matrix with 评委1..评委5 (ntc_01M9GE9MHCPY4MN0FVVV8XHGEC)
    f4 = _run_cand("""
    <h1>洛宁县永宁河湾及悦城水岸建设项目(EPC+O)工程总承包中标候选人公示</h1>
    <p>第一中标候选人：中国建筑第五工程局有限公司（联合体牵头人）</p>
    <p>投标总报价：875584025.02元</p>
    <p>第二中标候选人：中诚投建工集团有限公司</p>
    <p>投标总报价：875525800.71元</p>
    <p>第三中标候选人：中成永峰建设集团有限公司</p>
    <p>投标总报价：875021117.83元</p>
    <p>2、评标委员会对中标候选人的评审打分情况：</p>
    <table>
      <tr><th></th><th></th><th>评委1</th><th>评委2</th><th>评委3</th></tr>
      <tr><td>第一中标候选人</td><td>技术标</td><td>40.8</td><td>40.2</td><td>38.25</td></tr>
      <tr><td>第二中标候选人</td><td>技术标</td><td>37.4</td><td>39.6</td><td>36.2</td></tr>
    </table>
    """, "d")
    assert [clean_org_name(b["bidder"]["name_raw"]) for b in f4["lots"][0]["bid_results"]] == [
        "中国建筑第五工程局有限公司",
        "中诚投建工集团有限公司",
        "中成永峰建设集团有限公司",
    ]

    # 5. Disqualification banner/table + explicit single-candidate line (ntc_01M9N8WH7E50CWSC3VV4JH4V6N)
    f5 = _run_cand("""
    <h1>2026年高标准农田建设示范项目中标候选人公示</h1>
    <p>六、被确定为废标投标单位及原因：</p>
    <table>
      <tr><th>投标人名称</th><th>评审结果</th><th>原因</th><th>备注</th></tr>
      <tr><td colspan="4">福建六鑫建设有限公司：拟派出的施工现场管理人员不满足要求，资格文件不合格</td></tr>
    </table>
    <p>七、中标候选人：福建玖大建设工程有限公司 ，资质为：市政二级；投标报价：5415348元；工期：365日历天</p>
    """, "e")
    assert [(b["bidder"]["name_raw"], b["price"]["value"]) for b in f5["lots"][0]["bid_results"]] == [
        ("福建玖大建设工程有限公司", "5415348"),
    ]

    # 6. Multi-row candidate table with failed lot cell spanning name + price columns (ntc_01M8TYK2VTG5NX9FJMM2N91G01)
    f6 = _run_cand("""
    <h1>广东电网公司物资专项招标中标候选人公示</h1>
    <table>
      <tr><th>序号</th><th>标的</th><th>标包</th><th>中标候选人排序</th><th>中标候选人名称</th><th>投标报价（万元）</th><th>质量</th></tr>
      <tr><td>1</td><td>航空警示灯</td><td>标包1</td><td>1</td><td>湖南辰东科技有限公司</td><td>600.0102</td><td>满足要求</td></tr>
      <tr><td>2</td><td>综合监测系统</td><td>标包1</td><td>1</td><td>南方电网电力科技股份有限公司</td><td>489.6</td><td>满足要求</td></tr>
      <tr><td>3</td><td>海缆保护区航标</td><td>标包1</td><td>1</td><td colspan="3">通过初评的投标人数量不足，招标失败</td></tr>
    </table>
    """, "f")
    assert [b["bidder"]["name_raw"] for b in f6["lots"][0]["bid_results"]] == [
        "湖南辰东科技有限公司",
        "南方电网电力科技股份有限公司",
    ]

    # 7. Voting table with '得票数' and '第1轮' must be skipped (ntc_01M9N9DE1FHB7ER320DWW1J1Z2)
    f7 = _run_cand("""
    <h1>珠海大桥维修加固工程施工中标候选人公示</h1>
    <table>
      <tr><th>投标人</th><th>得票数</th></tr>
      <tr><td colspan="2">第1轮</td></tr>
      <tr><td>保利长大工程有限公司</td><td>7</td></tr>
    </table>
    <table>
      <tr><th>序号</th><th>投标人名称</th><th>投标报价(元)</th></tr>
      <tr><td>1</td><td>保利长大工程有限公司</td><td>113686765.89</td></tr>
      <tr><td>2</td><td>中交路桥建设有限公司</td><td>114194217.30</td></tr>
    </table>
    """, "g")
    assert [b["bidder"]["name_raw"] for b in f7["lots"][0]["bid_results"]] == [
        "保利长大工程有限公司",
        "中交路桥建设有限公司",
    ]


def test_result_notice_never_emits_empty_awarded_items_array():
    """Secondary item tables without brand/model/qty/price must NOT leave awarded_items=[] (violates Notice min_length=1)."""
    from miaoqia.contracts.models import Notice
    from miaoqia.sdk.testing import html_to_document as prod_html

    html = """
    <h1>资阳市人民医院常用医用耗材一批采购项目中标（成交）结果公告</h1>
    <p>五、主要标的信息</p>
    <table>
      <tr><th>供应商名称</th><th>中标（成交）金额</th><th>地址</th></tr>
      <tr><td>上药控股四川有限公司</td><td>2,750,176.18元</td><td>成都市金牛区金科南路38号</td></tr>
    </table>
    <p>六、标的明细</p>
    <table>
      <tr><th>包号</th><th>标的名称</th><th>供应商名称</th></tr>
      <tr><td>1</td><td>常用医用耗材一批</td><td>上药控股四川有限公司</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "W" * 26))
    fact, _ev = _run(doc)
    br = fact["lots"][0]["bid_results"][0]
    assert "awarded_items" not in br
    Notice.model_validate({
        **fact,
        "id": "ntc_" + "0" * 26,
        "version": 1,
        "info_domain": "INF-PROC",
        "observed_at": "2026-12-14T00:00:00Z",
        "recorded_at": "2026-12-14T00:00:00Z",
        "revision_ref": "exr_" + "0" * 26,
        "snapshot_ref": doc.snapshot_ref,
        "schema_version": "1.3.0",
        "classification": "public",
        "rights_tags": ["public-official-review"],
    })


def test_w19_ws2_dedup_header_code_total_price_and_sanitize_lot_name():
    from miaoqia.sdk.testing import html_to_document as prod_html

    # 1. Duplicate same-lot winner across tables without item_col + horizontal header 项目名称 rejection + total price precedence + checkbox lot_name
    html = """
    <h1>某医院医学影像设备采购项目中标结果公告</h1>
    <table>
      <tr><th>项目编号</th><th>项目名称</th><th>采购人</th></tr>
      <tr><td>CG-2026-009</td><td>某医院医学影像设备采购项目</td><td>某市第一人民医院</td></tr>
    </table>
    <table>
      <tr><th>包号</th><th>包名称</th><th>中标人名称</th><th>中标金额</th></tr>
      <tr><td>1</td><td>□允许进口产品参与</td><td>甲医疗科技有限公司</td><td>单价：120000（元），总价：25100000（元）</td></tr>
    </table>
    <table>
      <tr><th>包号</th><th>中标供应商</th><th>中标金额(元)</th></tr>
      <tr><td>1</td><td>甲医疗科技有限公司</td><td>25100000</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "X" * 26))
    fact, _ = _run(doc)
    assert "project_code" not in fact or fact["project_code"]["value"] != "项目名称"
    assert len(fact["lots"]) == 1
    assert "name" not in fact["lots"][0]
    brs = fact["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["price_kind"] == "total"
    assert brs[0]["price"]["value"] == "25100000"

    # 2. Horizontal header table where 项目编号 is immediately left of 项目名称
    html_hdr = """
    <h1>关于某设备采购项目中标公告</h1>
    <table>
      <tr><th>项目编号</th><th>项目名称</th><th>中标金额</th></tr>
      <tr><td>HT-2026-101</td><td>设备一批</td><td>500000元</td></tr>
    </table>
    <p>中标供应商名称：乙医疗科技有限公司</p>
    """
    fact_hdr, _ = _run(Document(prod_html(html_hdr, "snp_" + "Y" * 26)))
    assert fact_hdr.get("project_code", {}).get("value") != "项目名称"


def test_wave20_zcb_lot_keys_multi_lot_candidates_and_distinct_price_no_fold():
    from miaoqia.sdk.testing import html_to_document as prod_html

    # 1. Alphanumeric ZCB lot keys + distinct lot partitioning across candidate tables (never fold across lots or distinct prices!)
    html = """
    <h1>某高铁站房施工总承包中标候选人公示</h1>
    <p>一、第ZCB1标段：站前广场总承包</p>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（万元）</th></tr>
      <tr><td>第一名</td><td>中铁七局集团有限公司</td><td>12000</td></tr>
      <tr><td>第二名</td><td>中铁十二局集团有限公司</td><td>12500</td></tr>
    </table>
    <p>二、第ZCB2标段：配套管网总承包</p>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（万元）</th></tr>
      <tr><td>第一名</td><td>中建三局集团有限公司</td><td>8000</td></tr>
      <tr><td>第二名</td><td>中建八局集团有限公司</td><td>8300</td></tr>
    </table>
    """
    fact, _ = _run(Document(prod_html(html, "snp_" + "Z" * 26)))
    assert [l["lot_key"] for l in fact["lots"]] == ["ZCB1", "ZCB2"]
    assert [br["bidder"]["name_raw"] for br in fact["lots"][0]["bid_results"]] == [
        "中铁七局集团有限公司",
        "中铁十二局集团有限公司",
    ]
    assert [br["bidder"]["name_raw"] for br in fact["lots"][1]["bid_results"]] == [
        "中建三局集团有限公司",
        "中建八局集团有限公司",
    ]

    # 2. Same rank with distinct non-null prices in the same lot must NOT fold even if consortium_members present
    ex = ResultNoticeExtractor()
    folded = ex._fold_same_rank_candidate_consortiums([
        {
            "stage": "candidate",
            "rank": 1,
            "bidder": {"name_raw": "甲公司"},
            "consortium_members": [{"name_raw": "乙公司"}],
            "price": {"value": "1000", "currency": "CNY"},
        },
        {
            "stage": "candidate",
            "rank": 1,
            "bidder": {"name_raw": "丙公司"},
            "price": {"value": "1200", "currency": "CNY"},
        },
    ])
    assert len(folded) == 2


def test_batch_e_fix_standalone_preceding_lot_headings_and_awarded_items():
    from miaoqia.sdk.testing import html_to_document as prod_html

    html = """
    <h1>福建省某医疗器械集中采购结果公告</h1>
    <p>采购人：福建省某医院</p>
    <p>四、中标（成交）信息</p>
    <p>采购包1:</p>
    <table>
      <tr><th>供应商名称</th><th>供应商地址</th><th>中标金额（元）</th></tr>
      <tr><td>福州甲医疗有限公司</td><td>福州市</td><td>1200000</td></tr>
    </table>
    <p>合同包1:</p>
    <table>
      <tr><th>品目名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价（元）</th></tr>
      <tr><td>全自动生化分析仪</td><td>迈瑞</td><td>BS-800M</td><td>2台</td><td>600000</td></tr>
    </table>
    <p>采购包3:</p>
    <table>
      <tr><th>供应商名称</th><th>供应商地址</th><th>中标金额（元）</th></tr>
      <tr><td>厦门乙生物有限公司</td><td>厦门市</td><td>850000</td></tr>
    </table>
    <p>合同包3:</p>
    <table>
      <tr><th>品目名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价（元）</th></tr>
      <tr><td>彩色多普勒超声</td><td>GE</td><td>Logiq E9</td><td>1台</td><td>850000</td></tr>
    </table>
    """
    fact, _ = _run(Document(prod_html(html, "snp_" + "F" * 26)))
    by_lot = {lot["lot_key"]: lot for lot in fact["lots"]}
    assert set(by_lot) == {"1", "3"}
    w1 = by_lot["1"]["bid_results"][0]
    w3 = by_lot["3"]["bid_results"][0]
    assert w1["bidder"]["name_raw"] == "福州甲医疗有限公司"
    assert w3["bidder"]["name_raw"] == "厦门乙生物有限公司"
    assert [it["name"]["value"] for it in w1.get("awarded_items", [])] == ["全自动生化分析仪"]
    assert [it["name"]["value"] for it in w3.get("awarded_items", [])] == ["彩色多普勒超声"]


def test_p0_4b_prefix_multi_lot_title_pinmu_hao_and_inline_awarded_items():
    from miaoqia.sdk.testing import html_to_document as prod_html
    from miaoqia.sdk.validation import evidence_links

    ex = ResultNoticeExtractor()

    # 1. Fujian CT: prefix multi-lot title （采购包1、3） must NOT prune lot 3,
    #    and 品目号 1-1 / 3-1 item rows must fall back to current_heading_lot / parent lot.
    fj_html = """
    <h1>福建省2025-2026年度CT医用设备集采结果公告（采购包1、3）</h1>
    <p>采购人：福建省财政厅</p>
    <p>四、中标（成交）信息</p>
    <p>采购包1:</p>
    <table>
      <tr><th>供应商名称</th><th>供应商地址</th><th>中标金额（元）</th></tr>
      <tr><td>深圳安科高技术股份有限公司</td><td>深圳市</td><td>41118000</td></tr>
    </table>
    <p>采购包3:</p>
    <table>
      <tr><th>供应商名称</th><th>供应商地址</th><th>中标金额（元）</th></tr>
      <tr><td>国药控股福建有限公司</td><td>福州市</td><td>161400000</td></tr>
    </table>
    <p>五、主要标的信息</p>
    <p>合同包1:</p>
    <table>
      <tr><th>品目号</th><th>品目名称</th><th>采购标的</th><th>报价明细内容</th><th>品牌</th><th>规格型号</th><th>数量（单位）</th><th>单价(元)</th><th>总价(元)</th></tr>
      <tr><td>1-1</td><td>X射线计算机断层摄影设备(CT)</td><td>CT</td><td>核心设备</td><td>安科</td><td>ANATOM P428</td><td>21(台)</td><td>1958000</td><td>41118000</td></tr>
    </table>
    <p>合同包3:</p>
    <table>
      <tr><th>品目号</th><th>品目名称</th><th>采购标的</th><th>报价明细内容</th><th>品牌</th><th>规格型号</th><th>数量（单位）</th><th>单价(元)</th><th>总价(元)</th></tr>
      <tr><td>3-1</td><td>256排X射线计算机断层摄影设备(CT)</td><td>CT</td><td>核心设备</td><td>GE 医疗</td><td>Revolution Apex Essential</td><td>20(台)</td><td>8070000</td><td>161400000</td></tr>
    </table>
    """
    fj_doc = Document(prod_html(fj_html, "snp_" + "G" * 26))
    fj_ctx = ExtractionContext(fj_doc, f"{ex.id}@{ex.version}")
    fj_res = ex.extract(fj_doc, fj_ctx)
    assert not validate_extraction(fj_doc, fj_res.facts, fj_ctx.evidence)
    fj_fact = fj_res.facts[0]
    by_lot = {lot["lot_key"]: lot["bid_results"][0] for lot in fj_fact["lots"]}
    assert set(by_lot) == {"1", "3"}
    assert by_lot["1"]["awarded_items"][0]["brand"]["value"] == "安科"
    assert by_lot["1"]["awarded_items"][0]["model"]["value"] == "ANATOM P428"
    assert by_lot["3"]["awarded_items"][0]["brand"]["value"] == "GE 医疗"
    assert by_lot["3"]["awarded_items"][0]["model"]["value"] == "Revolution Apex Essential"
    assert set(fj_ctx.evidence) == {ref for _, ref in evidence_links(fj_res.facts)}

    # 2. Jiangsu Suqian single-lot pruned title + single-column inline 主要标的信息 table:
    #    only lot 1 survives with 联影 / uCT 860 and zero orphan ev_* from pruned lots.
    sq_html = """
    <h1>宿迁市某医院大型医用设备采购中标公告采购包1</h1>
    <p>采购人：宿迁市某医院</p>
    <p>四、中标（成交）信息</p>
    <p>采购包1:</p>
    <table>
      <tr><th>供应商名称</th><th>中标金额（元）</th></tr>
      <tr><td>上海合汇心怡医疗科技有限公司</td><td>6770000</td></tr>
    </table>
    <p>采购包2:</p>
    <table>
      <tr><th>供应商名称</th><th>中标金额（元）</th></tr>
      <tr><td>南京乙医疗有限公司</td><td>14480000</td></tr>
    </table>
    <p>五、主要标的信息</p>
    <table>
      <tr><th>货物类</th></tr>
      <tr><td>采购包1： 名称：CT01 品牌：联影/中国 规格型号：uCT 860 数量：1套 单价：6770000元 采购包2： 名称：CT02 品牌：西门子/中国 规格型号：SOMATOM Force 数量：1套 单价：14480000元</td></tr>
    </table>
    """
    sq_doc = Document(prod_html(sq_html, "snp_" + "H" * 26))
    sq_ctx = ExtractionContext(sq_doc, f"{ex.id}@{ex.version}")
    sq_res = ex.extract(sq_doc, sq_ctx)
    assert not validate_extraction(sq_doc, sq_res.facts, sq_ctx.evidence)
    sq_fact = sq_res.facts[0]
    assert [l["lot_key"] for l in sq_fact["lots"]] == ["1"]
    sq_items = sq_fact["lots"][0]["bid_results"][0]["awarded_items"]
    assert [(it["name"]["value"], it["brand"]["value"], it["model"]["value"]) for it in sq_items] == [
        ("CT01", "联影", "uCT 860"),
    ]
    assert set(sq_ctx.evidence) == {ref for _, ref in evidence_links(sq_res.facts)}

    # 3. Multi-lot Jiangsu inline table when both lots survive: each lot binds its own inline brand.
    sq_multi_html = sq_html.replace("中标公告采购包1", "中标公告（采购包1、2）")
    sqm_doc = Document(prod_html(sq_multi_html, "snp_" + "I" * 26))
    sqm_ctx = ExtractionContext(sqm_doc, f"{ex.id}@{ex.version}")
    sqm_res = ex.extract(sqm_doc, sqm_ctx)
    assert not validate_extraction(sqm_doc, sqm_res.facts, sqm_ctx.evidence)
    sqm_by_lot = {lot["lot_key"]: lot["bid_results"][0] for lot in sqm_res.facts[0]["lots"]}
    assert set(sqm_by_lot) == {"1", "2"}
    assert sqm_by_lot["1"]["awarded_items"][0]["brand"]["value"] == "联影"
    assert sqm_by_lot["2"]["awarded_items"][0]["brand"]["value"] == "西门子"
    assert sqm_by_lot["2"]["awarded_items"][0]["model"]["value"] == "SOMATOM Force"
    assert set(sqm_ctx.evidence) == {ref for _, ref in evidence_links(sqm_res.facts)}


def test_batch_f2_f5_hebei_cross_block_objection_dept_unit_rate_sum_and_emall():
    ex = ResultNoticeExtractor()

    # 1. hebei-ccgp style cross-block section 名 称： + blank block + corporate 异议受理部门 fallback
    heb_doc = Document({
        "snapshot_ref": "snp_" + "1" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "河北医科大学第二医院眼科设备采购中标公告"},
            {"index": 1, "kind": "paragraph", "text": "一、项目基本情况"},
            {"index": 2, "kind": "paragraph", "text": "项目编号："},
            {"index": 3, "kind": "paragraph", "text": " "},
            {"index": 4, "kind": "paragraph", "text": "HBCT-2026-088"},
            {"index": 5, "kind": "paragraph", "text": "七、其他补充事宜"},
            {"index": 6, "kind": "paragraph", "text": "八、凡对本次公告内容提出询问，请按以下方式联系"},
            {"index": 7, "kind": "paragraph", "text": "1.采购人信息"},
            {"index": 8, "kind": "paragraph", "text": "名    称："},
            {"index": 9, "kind": "paragraph", "text": "\u3000"},
            {"index": 10, "kind": "paragraph", "text": "河北医科大学第二医院\n地 址：石家庄市"},
            {"index": 11, "kind": "paragraph", "text": "2.中标（成交）信息"},
            {"index": 12, "kind": "paragraph", "text": "中标供应商名称：某医疗器械有限公司"},
            {"index": 13, "kind": "paragraph", "text": "中标（成交）金额：投标单价合计报价：20720（元）"},
        ],
    })
    heb_ctx = ExtractionContext(heb_doc, f"{ex.id}@{ex.version}")
    heb_res = ex.extract(heb_doc, heb_ctx)
    assert not validate_extraction(heb_doc, heb_res.facts, heb_ctx.evidence)
    hf = heb_res.facts[0]
    assert hf["project_code"]["value"] == "HBCT-2026-088"
    assert hf["buyer"]["name_raw"] == "河北医科大学第二医院"
    b_ev = heb_ctx.evidence[hf["buyer"]["prov"]["evidence_ref"]]
    assert "block_end" not in b_ev["locator"]
    assert heb_doc.quote(b_ev["locator"]) == "河北医科大学第二医院"
    assert "award_amount" not in hf
    assert hf["lots"][0]["bid_results"][0]["price_kind"] == "unit"

    # 2. Corporate 异议受理部门 buyer fallback with internal dept trimmed & supervisory/trading-center/agency rejected
    obj_doc = Document({
        "snapshot_ref": "snp_" + "2" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某道路排水工程中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "中标人：中建某局有限公司；中标金额：3600万元"},
            {"index": 2, "kind": "paragraph", "text": "招标代理机构：广东省机电设备招标中心有限公司"},
            {"index": 3, "kind": "paragraph", "text": "监管部门：广州市白云区住房建设和交通局"},
            {"index": 4, "kind": "paragraph", "text": "异议受理部门：广州白云高新区投资集团有限公司基建管理部"},
        ],
    })
    obj_ctx = ExtractionContext(obj_doc, f"{ex.id}@{ex.version}")
    obj_res = ex.extract(obj_doc, obj_ctx)
    assert not validate_extraction(obj_doc, obj_res.facts, obj_ctx.evidence)
    of = obj_res.facts[0]
    assert of["buyer"]["name_raw"] == "广州白云高新区投资集团有限公司"
    o_ev = obj_ctx.evidence[of["buyer"]["prov"]["evidence_ref"]]
    assert obj_doc.quote(o_ev["locator"]) == "广州白云高新区投资集团有限公司"

    gov_only_doc = Document({
        "snapshot_ref": "snp_" + "3" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某机关大楼网上超市采购成交结果公告"},
            {"index": 1, "kind": "paragraph", "text": "中标人：某某办公设备有限公司；中标金额：18500元"},
            {"index": 2, "kind": "paragraph", "text": "招标代理机构：广东省机电设备招标中心有限公司"},
            {"index": 3, "kind": "paragraph", "text": "异议受理部门：深圳市公共资源交易中心有限公司"},
        ],
    })
    gov_ctx = ExtractionContext(gov_only_doc, f"{ex.id}@{ex.version}")
    gov_res = ex.extract(gov_only_doc, gov_ctx)
    assert "buyer" not in gov_res.facts[0]
    assert gov_res.facts[0]["method"] == "e_mall"

    agency_obj_doc = Document({
        "snapshot_ref": "snp_" + "4" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某项目电子卖场成交结果公告"},
            {"index": 1, "kind": "paragraph", "text": "中标人：某科技有限公司；中标金额：9800元"},
            {"index": 2, "kind": "paragraph", "text": "代理机构：某工程咨询有限公司"},
            {"index": 3, "kind": "paragraph", "text": "异议受理部门：某工程咨询有限公司招标一部"},
        ],
    })
    ag_ctx = ExtractionContext(agency_obj_doc, f"{ex.id}@{ex.version}")
    ag_res = ex.extract(agency_obj_doc, ag_ctx)
    assert "buyer" not in ag_res.facts[0]
    assert ag_res.facts[0]["method"] == "e_mall"


def test_batch_f3_approval_code_region_priority_over_source_area():
    ex = ResultNoticeExtractor()
    doc = Document({
        "snapshot_ref": "snp_" + "5" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "media_type": "text_html",
        "blocks": [
            {"index": 0, "kind": "heading", "level": 1, "text": "某农林综合开发项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "信息来源地区：广州市"},
            {"index": 2, "kind": "paragraph", "text": "投资项目代码：2408-440983-04-01-123456"},
            {"index": 3, "kind": "paragraph", "text": "招标人：某某建设开发有限公司"},
            {"index": 4, "kind": "paragraph", "text": "中标供应商：某某工程有限公司；中标金额：1200万元"},
        ],
    })
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence)
    fact = res.facts[0]
    assert fact["location"]["code"] == "440983"
    loc_ev = ctx.evidence[fact["location"]["prov"]["evidence_ref"]]
    assert doc.quote(loc_ev["locator"]) == "2408-440983-04-01-123456"

    from miaoqia_pack_procurement.extractors._common import is_unit_rate_price
    assert is_unit_rate_price("200元", block_prefix="单价 总价：") is True


def test_pre_r32_candidate_amendment_and_tax_delivery_guards():
    from miaoqia_pack_procurement.extractors.amendment_notice import AmendmentNoticeExtractor
    from miaoqia_pack_procurement.extractors.awarded_items import _attach_delivery_scope, _attach_tax_regime

    doc_am = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某技改工程项目中标候选人更正公告"},
            {"index": 1, "kind": "paragraph", "text": "经核实，原第二中标候选人广西柳地建设有限公司项目经理：廖春莉存在在建项目，依招标文件规定取消其第二中标候选人资格。"},
            {"index": 2, "kind": "paragraph", "text": "第二中标候选人资格取消后，本项目中标候选人依次为：第一中标候选人广西建港建设集团有限公司，第二中标候选人广西瑞宏建设集团有限公司，第三中标候选人广西市政工程集团有限公司。"},
            {"index": 3, "kind": "paragraph", "text": "2026年12月16日"},
            {
                "index": 4,
                "kind": "table",
                "rows": [
                    [{"text": "第三中标\n候选人"}, {"text": "单位名称"}, {"text": "广西市政工程集团有限公司"}],
                    [{"text": ""}, {"text": "投标总价"}, {"text": "11199172.22元"}],
                ],
            },
        ],
    })
    am_ex = AmendmentNoticeExtractor()
    am_ctx = ExtractionContext(doc_am, f"{am_ex.id}@{am_ex.version}")
    am_res = am_ex.extract(doc_am, am_ctx)
    assert am_res.facts
    assert not validate_extraction(doc_am, am_res.facts, am_ctx.evidence)
    am_fact = am_res.facts[0]
    brs = am_fact["lots"][0]["bid_results"]
    assert all("is_disqualified" not in b and "is_winner" not in b for b in brs)
    assert all(b["id"].startswith("bdr_") and b["stage"] == "candidate" for b in brs)
    kept = [(b.get("rank"), b["bidder"]["name_raw"]) for b in brs]
    assert (1, "广西建港建设集团有限公司") in kept
    assert (2, "广西瑞宏建设集团有限公司") in kept
    assert (3, "广西市政工程集团有限公司") in kept
    mun = next(b for b in brs if b["bidder"]["name_raw"] == "广西市政工程集团有限公司")
    assert (mun.get("price") or {}).get("value") == "11199172.22"
    assert mun.get("price_kind") == "total"
    assert isinstance(mun.get("price_kind_prov"), dict)
    disq_changes = [
        ch for ch in am_fact["amendment"]["changes"]
        if ch.get("field_path") == "/lots/0/bid_results"
        and isinstance(ch.get("before"), dict)
        and ch["before"].get("status") == "disqualified"
    ]
    assert [ch["before"]["bidder"]["name_raw"] for ch in disq_changes] == ["广西柳地建设有限公司"]
    disq_ev = am_ctx.evidence[disq_changes[0]["before"]["bidder"]["prov"]["evidence_ref"]]
    assert doc_am.quote(disq_ev["locator"]) == "广西柳地建设有限公司"

    # Agency fee tax mention must NOT pollute SKU tax_regime
    doc_ag = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "代理服务费按收费标准（含税，不含评审专家劳务报酬）收取。"},
            {"index": 1, "kind": "paragraph", "text": "交货期：六个月 质保期：一年"},
        ],
    })
    ctx_ag = ExtractionContext(doc_ag, "test@1")
    e_ag: dict = {}
    _attach_tax_regime(ctx_ag, e_ag, [], doc=doc_ag)
    _attach_delivery_scope(ctx_ag, e_ag, [], doc=doc_ag)
    assert "tax_regime" not in e_ag
    assert "交货期" in (e_ag.get("delivery_scope", {}).get("value") or "")

    # Real tax-included price wording & header tax-excluded wording MUST be extracted
    doc_tx = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "paragraph", "text": "数据库金额(含税价）：人民币219780.00元"},
        ],
    })
    ctx_tx = ExtractionContext(doc_tx, "test@1")
    e_tx: dict = {}
    _attach_tax_regime(ctx_tx, e_tx, [], doc=doc_tx)
    assert e_tx.get("tax_regime") == "tax_included"

    doc_ex = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某医疗监护仪采购项目中标结果公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市人民医院"},
            {"index": 2, "kind": "paragraph", "text": "中标供应商名称：甲医疗器械有限公司\n中标金额：100000元"},
            {"index": 3, "kind": "paragraph", "text": "四、主要标的信息"},
            {
                "index": 4,
                "kind": "table",
                "rows": [
                    [{"text": "名称"}, {"text": "品牌"}, {"text": "规格型号"}, {"text": "数量"}, {"text": "单价（不含税）"}, {"text": "备注"}],
                    [{"text": "多参数监护仪"}, {"text": "迈瑞"}, {"text": "ePM 12"}, {"text": "5台"}, {"text": "20000元"}, {"text": "含安装调试及一年免费质保"}],
                ],
            },
        ],
    })
    rn_ex = ResultNoticeExtractor()
    rn_ctx = ExtractionContext(doc_ex, f"{rn_ex.id}@{rn_ex.version}")
    rn_res = rn_ex.extract(doc_ex, rn_ctx)
    assert rn_res.facts
    assert not validate_extraction(doc_ex, rn_res.facts, rn_ctx.evidence)
    aitems = rn_res.facts[0]["lots"][0]["bid_results"][0].get("awarded_items") or []
    assert aitems and aitems[0].get("tax_regime") == "tax_excluded"
    assert isinstance(aitems[0].get("tax_regime_prov"), dict)
    assert "安装调试" in ((aitems[0].get("delivery_scope") or {}).get("value") or "")

    # Multi-line consortium cell inside candidate amendment KV table emits clean lead org only
    doc_cons = Document({
        "snapshot_ref": "snp_" + "0" * 26,
        "pipeline_version": "test@1.0.0",
        "media_type": "text/html",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某工程项目中标候选人更正公告"},
            {
                "index": 1,
                "kind": "table",
                "rows": [
                    [{"text": "第一中标候选人"}, {"text": "单位名称"}, {"text": "济南市市政工程设计研究院(集团)有限责任公司;\n联合体成员一：安徽卓曼生态环境科技有限公司"}],
                    [{"text": ""}, {"text": "投标总价"}, {"text": "5000000元"}],
                ],
            },
        ],
    })
    cons_ctx = ExtractionContext(doc_cons, f"{am_ex.id}@{am_ex.version}")
    cons_res = am_ex.extract(doc_cons, cons_ctx)
    assert cons_res.facts and not validate_extraction(doc_cons, cons_res.facts, cons_ctx.evidence)
    c_brs = cons_res.facts[0]["lots"][0]["bid_results"]
    assert len(c_brs) == 1
    assert c_brs[0]["bidder"]["name_raw"] == "济南市市政工程设计研究院(集团)有限责任公司"


def test_pre_r33_trading_center_routing_prior_perf_and_tiered_published_at():
    """Trading centers route to agency (unless self-procurement); prior-perf 项目业主 ignored; Tier-1 信息时间 beats 公示时间 range."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    ex = ResultNoticeExtractor()

    # 1) Agency-about trading center title -> agency, NOT buyer
    tc_html = """
    <h1>广西壮族自治区公共资源交易中心关于2025-2026年度广西大型医用设备集中采购中标结果公告</h1>
    <p>集中采购机构信息</p>
    <p>名称：广西壮族自治区公共资源交易中心</p>
    <p>采购单位：广西壮族自治区公共资源交易中心</p>
    <p>公示时间：自2026年12月22日至2026年12月24日</p>
    <p>【信息时间：2026-12-21】</p>
    <table>
      <tr><th>中标供应商</th><th>中标金额（万元）</th></tr>
      <tr><td>甲医疗有限公司</td><td>100</td></tr>
    </table>
    """
    tc_doc = Document(prod_html(tc_html, "snp_" + "c" * 26))
    tc_ctx = ExtractionContext(tc_doc, f"{ex.id}@{ex.version}")
    tc_res = ex.extract(tc_doc, tc_ctx)
    assert tc_res.facts and not validate_extraction(tc_doc, tc_res.facts, tc_ctx.evidence)
    tc_fact = tc_res.facts[0]
    assert "buyer" not in tc_fact
    assert tc_fact["agency"]["name_raw"] == "广西壮族自治区公共资源交易中心"
    assert tc_fact["published_at"]["value"] == "2026-12-20T16:00:00Z"  # 2026-12-21 00:00+08:00

    # 2) Genuine self-procurement keeps center as buyer
    self_html = """
    <h1>某区政府采购中心办公设备成交公告</h1>
    <p>采购人：某区政府采购中心</p>
    <p>公示时间：20261119</p>
    <table>
      <tr><th>成交供应商</th><th>成交金额（元）</th></tr>
      <tr><td>乙办公有限公司</td><td>50000</td></tr>
    </table>
    """
    self_doc = Document(prod_html(self_html, "snp_" + "d" * 26))
    self_ctx = ExtractionContext(self_doc, f"{ex.id}@{ex.version}")
    self_res = ex.extract(self_doc, self_ctx)
    assert self_res.facts and not validate_extraction(self_doc, self_res.facts, self_ctx.evidence)
    assert self_res.facts[0]["buyer"]["name_raw"] == "某区政府采购中心"
    assert self_res.facts[0]["published_at"]["value"] == "2026-11-18T16:00:00Z"  # 2026-11-19 00:00+08:00

    # 3) Prior-performance 项目业主 skipped in result notice
    pp_html = """
    <h1>某高速公路监控改造中标结果公告</h1>
    <p>类似业绩：项目业主：旧高速有限公司</p>
    <p>中标供应商：丙工程有限公司，中标金额：200万元</p>
    <p>采购人信息</p>
    <p>名称：真实高速集团有限公司</p>
    """
    pp_doc = Document(prod_html(pp_html, "snp_" + "e" * 26))
    pp_ctx = ExtractionContext(pp_doc, f"{ex.id}@{ex.version}")
    pp_res = ex.extract(pp_doc, pp_ctx)
    assert pp_res.facts and not validate_extraction(pp_doc, pp_res.facts, pp_ctx.evidence)
    assert pp_res.facts[0]["buyer"]["name_raw"] == "真实高速集团有限公司"


def test_batch4_intracell_prior_perf_buyer_guards_and_kv_org_card_unwrap():
    """Batch 4: unwrap Zhejiang KV org card ('名称:X\\n地址:...') and reject intra-cell 打分业绩 / >60-char 项目负责人业绩."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    ex = ResultNoticeExtractor()

    # 1) Zhejiang GGZY KV card + intra-table 打分业绩 & 投标人资格门槛业绩
    zj_html = """
    <h1>浙江省立同德医院医疗综合楼改扩建工程医技专项工程(含配套工程）中标候选人公示[A3300000090007622001001]</h1>
    <table>
      <tr><td>项目名称:</td><td colspan="2">浙江省立同德医院医疗综合楼改扩建工程</td><td>项目代码:</td><td>2210-330000-04-01-495543</td></tr>
      <tr><td>招标人:</td><td colspan="2">名称:浙江省立同德医院（浙江省精神卫生研究院）;中国建筑第五工程局有限公司<br>地址:浙江省/杭州市/西湖区古翠路234号<br>联系人:项科</td><td>代理机构:</td><td>名称:浙江省成套工程有限公司<br>地址:浙江省/杭州市/西湖区古墩路701号</td></tr>
      <tr><td>中标候选人排序</td><td>投标人</td><td>投标报价</td><td>工期</td><td>质量承诺</td></tr>
      <tr><td>1</td><td>深圳市华剑建设集团股份有限公司</td><td>29,173,328.00元</td><td>300天</td><td>合格</td></tr>
      <tr><td>其他招标文件约定应公示的内容:</td><td colspan="4">一、深圳市华剑建设集团股份有限公司：（1）投标人资格门槛业绩：宿迁市市民活动中心，项目业主：宿迁市城市建设投资(集团)有限公司。（4）投标人拟派项目负责人王刚玉打分业绩：龙华区综合医院项目，项目业主：华润(深圳)有限公司、深圳市龙华区建筑工务署</td></tr>
    </table>
    """
    zj_doc = Document(prod_html(zj_html, "snp_" + "f" * 26))
    zj_ctx = ExtractionContext(zj_doc, f"{ex.id}@{ex.version}")
    zj_res = ex.extract(zj_doc, zj_ctx)
    assert zj_res.facts and not validate_extraction(zj_doc, zj_res.facts, zj_ctx.evidence)
    zj_fact = zj_res.facts[0]
    assert zj_fact["buyer"]["name_raw"] == "浙江省立同德医院（浙江省精神卫生研究院）;中国建筑第五工程局有限公司"
    assert zj_fact["agency"]["name_raw"] == "浙江省成套工程有限公司"

    # 2) Qidong hospital merged KV row + 82+ char 项目负责人业绩 inside table column
    qd_html = """
    <h1>启东市人民医院改扩建项目中标候选人公示</h1>
    <table>
      <tr><td colspan="5">一、项目概况</td></tr>
      <tr><td>招标人名称</td><td colspan="2">启东市人民医院,江苏大雅置业有限公司</td><td>招标方式</td><td>公开招标</td></tr>
      <tr><td>序号</td><td>投标人名称</td><td>投标报价</td><td>工期（天）</td><td>企业及项目负责人\n基本概况及业绩荣誉等</td></tr>
      <tr><td>1</td><td>南通四建集团有限公司</td><td>387341698元</td><td>1200</td><td>项目负责人业绩：文景路北地块学校DK20190081地块（1#小学部及食堂体育馆，2#综合楼，3#中学教学楼，4#活动中心，5#门卫及开闭所，6#地库）含人防施工总承包工程，招标人：苏州工业园区教育局，合同价：327529363.97元</td></tr>
    </table>
    """
    qd_doc = Document(prod_html(qd_html, "snp_" + "g" * 26))
    qd_ctx = ExtractionContext(qd_doc, f"{ex.id}@{ex.version}")
    qd_res = ex.extract(qd_doc, qd_ctx)
    assert qd_res.facts and not validate_extraction(qd_doc, qd_res.facts, qd_ctx.evidence)
    assert qd_res.facts[0]["buyer"]["name_raw"] == "启东市人民医院,江苏大雅置业有限公司"


def test_w42_item_col_lot_promotion_for_bao_rows():
    """W4-2: When lot_col is absent and item_col contains pure atomic lot labels (包1/包2/包3), promote item_col to lot_col."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    ex = ResultNoticeExtractor()
    html = """
    <h1>某医院设备采购项目中标（成交）结果公告</h1>
    <table>
      <tr><th>供应商名称</th><th>采购内容</th><th>中标金额（元）</th></tr>
      <tr><td>甲贸易有限公司</td><td>包1</td><td>1108000</td></tr>
      <tr><td>乙医疗有限公司</td><td>包2</td><td>956000</td></tr>
      <tr><td>丙器械有限公司</td><td>包3</td><td>771000</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "w" * 26))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    lots = {l["lot_key"]: l for l in res.facts[0]["lots"]}
    assert {"1", "2", "3"} <= set(lots)
    assert lots["1"]["bid_results"][0]["price"]["value"] == "1108000"
    assert lots["2"]["bid_results"][0]["price"]["value"] == "956000"
    assert lots["3"]["bid_results"][0]["price"]["value"] == "771000"


def test_w42_hunan_ccgp_lot_heading_and_amount_paren():
    """Hunan CCGP uses '包名称：N' headings and '中标（成交金额）：X 元' (closing paren after 金额)."""
    from miaoqia.sdk.testing import html_to_document as prod_html

    ex = ResultNoticeExtractor()
    html = """
    <h1>衡阳市中心医院心电监护仪等一批设备采购项目中标结果公告</h1>
    <p>四、中标（成交）供应商及主要标的信息</p>
    <p>包名称：1</p>
    <p>中标供应商名称：湖南安尔特贸易有限公司</p>
    <p>中标（成交金额）：1,089,300 元</p>
    <table>
      <tr><th>名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价</th></tr>
      <tr><td>包1</td><td>深圳迈瑞等</td><td>BeneVision N15等</td><td>1.00</td><td>1,089,300</td></tr>
    </table>
    <p>包名称：2</p>
    <p>中标供应商名称：衡阳晶旭贸易有限责任公司</p>
    <p>中标（成交金额）：598,900 元</p>
    <table>
      <tr><th>名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价</th></tr>
      <tr><td>包2</td><td>上海光电等</td><td>EEG-1260等</td><td>1.00</td><td>598,900</td></tr>
    </table>
    <p>包名称：3</p>
    <p>中标供应商名称：衡阳市欣亿医疗器械有限公司</p>
    <p>中标（成交金额）：1,106,000 元</p>
    <table>
      <tr><th>名称</th><th>品牌</th><th>规格型号</th><th>数量</th><th>单价</th></tr>
      <tr><td>包3</td><td>东丽医疗等</td><td>TQS-88等</td><td>1.00</td><td>1,106,000</td></tr>
    </table>
    """
    doc = Document(prod_html(html, "snp_" + "h" * 26))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert res.facts
    lots = {l["lot_key"]: l for l in res.facts[0]["lots"]}
    assert set(lots) == {"1", "2", "3"}
    assert lots["1"]["bid_results"][0]["bidder"]["name_raw"] == "湖南安尔特贸易有限公司"
    assert lots["1"]["bid_results"][0]["price"]["value"] == "1089300"
    assert lots["2"]["bid_results"][0]["bidder"]["name_raw"] == "衡阳晶旭贸易有限责任公司"
    assert lots["2"]["bid_results"][0]["price"]["value"] == "598900"
    assert lots["3"]["bid_results"][0]["bidder"]["name_raw"] == "衡阳市欣亿医疗器械有限公司"
    assert lots["3"]["bid_results"][0]["price"]["value"] == "1106000"






