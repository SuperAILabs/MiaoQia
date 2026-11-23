"""结果公告解析器：真实官方原件上的语义边界与反例（准确率评测见 mq-corpus check --gold reviewed）。"""
from functools import partial
from pathlib import Path

from miaoqia.sdk import ExtractionContext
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
