"""Milestone C1 regression suite (M1.2 & M1.3a): VerificationRule chain, TableRowLocalityRule, and DecisionBriefGroundingRule."""
from __future__ import annotations

from miaoqia.sdk import Document, ExtractionContext, verify_quote_span
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import evidence_links, validate_extraction
from miaoqia_pack_procurement.extractors.llm_merge_policy import ProtectedRuleMergePolicy
from miaoqia_pack_procurement.extractors.llm_verified import (
    DecisionBriefGroundingRule,
    TableRowLocalityRule,
    VerificationChain,
    synthesize_verified_decision_brief,
    verify_model_extraction,
)
from miaoqia_pack_procurement.validation import validate as procurement_validate


def test_table_row_locality_rule_blocks_cross_row_swap_and_reanchors_duplicates():
    # 1. Cross-row swap inside the same table: row 2 bidder bound to row 1 price/USCC/awarded_item -> intercepted!
    html = """
    <h1>某医院多标包医疗设备中标结果公告</h1>
    <table>
      <tr><th>包号</th><th>中标供应商名称</th><th>统一社会信用代码</th><th>中标金额（万元）</th><th>核心产品</th></tr>
      <tr><td>01</td><td>甲医疗有限公司</td><td>914403001922038216</td><td>120</td><td>便携式彩超</td></tr>
      <tr><td>02</td><td>乙器械有限公司</td><td>913101151331356891</td><td>85</td><td>监护仪</td></tr>
    </table>
    """
    doc = Document(html_to_document(html, "snp_" + "r" * 26))
    ctx = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    cand = {
        "is_procurement_notice": True,
        "notice_type": "award",
        "title_quote": "某医院多标包医疗设备中标结果公告",
        "lots": [{
            "lot_key": "02",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder_quote": "乙器械有限公司",
                # Hallucinated cross-row fields stolen from row 1 (01包):
                "bidder_uscc_quote": "914403001922038216",
                "price_quote": "120",
                "price_kind": "total",
                "awarded_items": [{"name_quote": "便携式彩超"}],
            }],
        }],
    }
    res = verify_model_extraction(doc, ctx, cand)
    assert len(res.facts) == 1
    br = res.facts[0]["lots"][0]["bid_results"][0]
    assert br["bidder"]["name_raw"] == "乙器械有限公司"
    assert "uscc" not in br["bidder"]
    assert "price" not in br
    assert "awarded_items" not in br
    locality_warns = [w for w in res.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]
    assert len(locality_warns) == 3
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)

    # 2. Duplicate literal across rows ("100" in both row 1 and row 2): verify_quote_span hits row 1,
    #    TableRowLocalityRule re-anchors onto row 2 without dropping!
    dup_html = """
    <h1>某医院同价分包中标结果公告</h1>
    <table>
      <tr><th>包号</th><th>中标供应商名称</th><th>中标金额（万元）</th></tr>
      <tr><td>01</td><td>丙科技股份有限公司</td><td>100</td></tr>
      <tr><td>02</td><td>丁医疗设备有限公司</td><td>100</td></tr>
    </table>
    """
    ddoc = Document(html_to_document(dup_html, "snp_" + "d" * 26))
    dctx = ExtractionContext(ddoc, "proc.llm-cleaner@0.8.0")
    dres = verify_model_extraction(
        ddoc,
        dctx,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某医院同价分包中标结果公告",
            "lots": [{
                "lot_key": "02",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "丁医疗设备有限公司",
                    "price_quote": "100",
                    "price_kind": "total",
                }],
            }],
        },
    )
    dbr = dres.facts[0]["lots"][0]["bid_results"][0]
    assert dbr["price"]["value"] == "1000000"
    price_loc = dctx.evidence[dbr["price"]["prov"]["evidence_ref"]]["locator"]
    bidder_loc = dctx.evidence[dbr["bidder"]["prov"]["evidence_ref"]]["locator"]
    assert price_loc["row"] == bidder_loc["row"] == 2
    assert not [w for w in dres.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]


def test_table_row_locality_preserves_rowspan_and_blocks_cross_lot_paragraphs():
    # Vertical KV rowspan group + horizontal rowspan member must be preserved cleanly.
    rowspan_html = """
    <h1>某园区基础设施工程中标候选人公示</h1>
    <table>
      <tr><td rowspan="2">第一中标候选人</td><td>单位名称</td><td>中冶建设集团有限公司</td></tr>
      <tr><td>投标报价</td><td>5800000元</td></tr>
      <tr><td rowspan="2">第二中标候选人</td><td>单位名称</td><td>中建市政有限公司</td></tr>
      <tr><td>投标报价</td><td>6100000元</td></tr>
    </table>
    """
    rdoc = Document(html_to_document(rowspan_html, "snp_" + "s" * 26))
    rctx = ExtractionContext(rdoc, "proc.llm-cleaner@0.8.0")
    rres = verify_model_extraction(
        rdoc,
        rctx,
        {
            "is_procurement_notice": True,
            "notice_type": "candidate",
            "title_quote": "某园区基础设施工程中标候选人公示",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "candidate",
                    "rank": 1,
                    "bidder_quote": "中冶建设集团有限公司",
                    "price_quote": "5800000元",
                    "price_kind": "total",
                }],
            }],
        },
    )
    assert rres.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "5800000"
    assert not [w for w in rres.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]

    # Paragraph mode: intervening explicit lot heading between bidder and price -> intercepted!
    para_html = """
    <h1>某医院分包采购中标结果公告</h1>
    <p>第一包：超声诊断仪</p>
    <p>中标供应商：甲公司</p>
    <p>中标金额：200万元</p>
    <p>第二包：心电监护仪</p>
    <p>中标供应商：乙公司</p>
    """
    pdoc = Document(html_to_document(para_html, "snp_" + "p" * 26))
    pctx = ExtractionContext(pdoc, "proc.llm-cleaner@0.8.0")
    pres = verify_model_extraction(
        pdoc,
        pctx,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某医院分包采购中标结果公告",
            "lots": [{
                "lot_key": "2",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "乙公司",
                    "price_quote": "200万元",
                    "price_kind": "total",
                }],
            }],
        },
    )
    assert "price" not in pres.facts[0]["lots"][0]["bid_results"][0]
    assert any(w["code"] == "TABLE_ROW_LOCALITY_CONFLICT" for w in pres.warnings)
    assert isinstance(TableRowLocalityRule(), object) and isinstance(DecisionBriefGroundingRule(), object)
    assert len(VerificationChain.default()._rules) == 5


def test_decision_brief_abolishes_title_fallback_and_synthesizes_from_verified_facts():
    doc = Document(html_to_document(
        "<h1>某市政道路维修改造工程招标公告</h1><p>采购人：某市市政工程局</p><p>预算金额：450万元</p>",
        "snp_" + "b" * 26,
    ))
    base_ctx = ExtractionContext(doc, "proc.tender-notice@0.5.17")
    t_sp = verify_quote_span(doc, "某市政道路维修改造工程招标公告")
    b_sp = verify_quote_span(doc, "某市市政工程局")
    m_sp = verify_quote_span(doc, "450万元")
    assert t_sp and b_sp and m_sp
    base_fact = {
        "notice_type": "tender",
        "title": base_ctx.text(t_sp, method="rule"),
        "buyer": base_ctx.org(b_sp, method="rule"),
        "budget": base_ctx.money(m_sp, method="rule"),
        "lots": [{"lot_key": "1"}],
    }

    # 1. Missing evidence_quote even with valid base_fact title must NOT fall back to title anchoring.
    c1 = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    r1 = verify_model_extraction(
        doc,
        c1,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {"summary": "某市政道路工程招标，预算450万元。"},
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" not in r1.facts[0]
    assert any(w["code"] == "UNVERIFIED_MODEL_DECISION_BRIEF" for w in r1.warnings)
    assert set(c1.evidence) == {ref for _, ref in evidence_links(r1.facts)}

    # 2. Fabricated qualification/certification/SME claim anchored onto the title -> REJECTED!
    c2 = ExtractionContext(doc, "proc.llm-cleaner@0.8.0")
    r2 = verify_model_extraction(
        doc,
        c2,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市政道路维修改造工程，预算450万元，要求施工总承包一级资质且专门面向中小企业。",
                "evidence_quote": "某市政道路维修改造工程招标公告",
            },
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" not in r2.facts[0]
    assert any(w["code"] == "UNVERIFIED_MODEL_DECISION_BRIEF" for w in r2.warnings)

    # 3. Deterministic brief synthesis from already-verified structured fields.
    syn = synthesize_verified_decision_brief(base_fact)
    assert syn is not None
    assert "某市市政工程局" in syn["summary"]
    assert "450万元" in syn["summary"]
    assert syn["prov"]["method"] == "rule"
    assert isinstance(ProtectedRuleMergePolicy.is_complete(base_fact), bool)


def test_table_row_locality_allows_vertical_kv_card_and_blocks_cross_card_theft():
    # 1. Single vertical 2-column KV card without rowspan (the exact /btw reproduction case):
    #    both USCC and price MUST be preserved with zero TABLE_ROW_LOCALITY_CONFLICT!
    kv_single_html = """
    <h1>某医院医疗设备中标结果公告</h1>
    <table>
      <tr><td>供应商名称</td><td>深圳迈瑞生物医疗电子股份有限公司</td></tr>
      <tr><td>供应商地址</td><td>深圳市南山区高新技术产业园区</td></tr>
      <tr><td>统一社会信用代码</td><td>914403001922038216</td></tr>
      <tr><td>中标（成交）金额</td><td>1800000元</td></tr>
    </table>
    """
    doc1 = Document(html_to_document(kv_single_html, "snp_" + "k" * 26))
    ctx1 = ExtractionContext(doc1, "proc.llm-cleaner@0.8.0")
    res1 = verify_model_extraction(
        doc1,
        ctx1,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某医院医疗设备中标结果公告",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "深圳迈瑞生物医疗电子股份有限公司",
                    "bidder_uscc_quote": "914403001922038216",
                    "price_quote": "1800000元",
                    "price_kind": "total",
                }],
            }],
        },
    )
    br1 = res1.facts[0]["lots"][0]["bid_results"][0]
    assert br1["bidder"]["name_raw"] == "深圳迈瑞生物医疗电子股份有限公司"
    assert br1["bidder"]["uscc"] == "914403001922038216"
    assert br1["price"]["value"] == "1800000"
    assert not [w for w in res1.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]
    assert set(ctx1.evidence) == {ref for _, ref in evidence_links(res1.facts)}

    # 2. Multi-lot stacked vertical KV table: cross-card price stealing in BOTH directions is blocked!
    kv_multi_lot_html = """
    <h1>某医院双标包采购中标结果公告</h1>
    <table>
      <tr><td>包号</td><td>1</td></tr>
      <tr><td>中标供应商名称</td><td>甲公司</td></tr>
      <tr><td>中标金额</td><td>100万元</td></tr>
      <tr><td>包号</td><td>2</td></tr>
      <tr><td>中标供应商名称</td><td>乙公司</td></tr>
      <tr><td>中标金额</td><td>200万元</td></tr>
    </table>
    """
    doc2 = Document(html_to_document(kv_multi_lot_html, "snp_" + "l" * 26))
    ctx2 = ExtractionContext(doc2, "proc.llm-cleaner@0.8.0")
    res2 = verify_model_extraction(
        doc2,
        ctx2,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某医院双标包采购中标结果公告",
            "lots": [
                {
                    "lot_key": "1",
                    "bid_results": [{
                        "stage": "award",
                        "is_winner": True,
                        "bidder_quote": "甲公司",
                        "price_quote": "200万元",
                        "price_kind": "total",
                    }],
                },
                {
                    "lot_key": "2",
                    "bid_results": [{
                        "stage": "award",
                        "is_winner": True,
                        "bidder_quote": "乙公司",
                        "price_quote": "100万元",
                        "price_kind": "total",
                    }],
                },
            ],
        },
    )
    assert "price" not in res2.facts[0]["lots"][0]["bid_results"][0]
    assert "price" not in res2.facts[0]["lots"][1]["bid_results"][0]
    assert len([w for w in res2.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]) == 2
    assert set(ctx2.evidence) == {ref for _, ref in evidence_links(res2.facts)}

    # 3. Adjacent stacked 2-winner KV table WITHOUT 包号 separator: row 2 乙公司 stealing row 1 100万元 is blocked!
    kv_no_lot_html = """
    <h1>某学院实验室设备中标公告</h1>
    <table>
      <tr><td>中标供应商名称</td><td>甲公司</td></tr>
      <tr><td>中标金额</td><td>100万元</td></tr>
      <tr><td>中标供应商名称</td><td>乙公司</td></tr>
      <tr><td>中标金额</td><td>200万元</td></tr>
    </table>
    """
    doc3 = Document(html_to_document(kv_no_lot_html, "snp_" + "n" * 26))
    ctx3 = ExtractionContext(doc3, "proc.llm-cleaner@0.8.0")
    res3 = verify_model_extraction(
        doc3,
        ctx3,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某学院实验室设备中标公告",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "乙公司",
                    "price_quote": "100万元",
                    "price_kind": "total",
                }],
            }],
        },
    )
    assert "price" not in res3.facts[0]["lots"][0]["bid_results"][0]
    assert any(w["code"] == "TABLE_ROW_LOCALITY_CONFLICT" for w in res3.warnings)

    # 4. Multi-candidate stacked vertical KV table: Candidate 1 cannot steal Candidate 2's price, Candidate 2 keeps its own.
    kv_cand_html = """
    <h1>某中心信息系统集成中标候选人公示</h1>
    <table>
      <tr><td>第一中标候选人</td><td>星辰科技有限责任公司</td></tr>
      <tr><td>投标报价</td><td>320万元</td></tr>
      <tr><td>第二中标候选人</td><td>晨曦软件股份有限公司</td></tr>
      <tr><td>投标报价</td><td>350万元</td></tr>
    </table>
    """
    doc4 = Document(html_to_document(kv_cand_html, "snp_" + "c" * 26))
    ctx4 = ExtractionContext(doc4, "proc.llm-cleaner@0.8.0")
    res4 = verify_model_extraction(
        doc4,
        ctx4,
        {
            "is_procurement_notice": True,
            "notice_type": "candidate",
            "title_quote": "某中心信息系统集成中标候选人公示",
            "lots": [{
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "candidate",
                        "rank": 1,
                        "bidder_quote": "星辰科技有限责任公司",
                        "price_quote": "350万元",
                        "price_kind": "total",
                    },
                    {
                        "stage": "candidate",
                        "rank": 2,
                        "bidder_quote": "晨曦软件股份有限公司",
                        "price_quote": "350万元",
                        "price_kind": "total",
                    },
                ],
            }],
        },
    )
    br_c1, br_c2 = res4.facts[0]["lots"][0]["bid_results"]
    assert "price" not in br_c1
    assert br_c2["price"]["value"] == "3500000"
    assert len([w for w in res4.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]) == 1
    assert set(ctx4.evidence) == {ref for _, ref in evidence_links(res4.facts)}


def test_table_row_locality_4col_double_pair_kv_card():
    # 1. Positive: 4-col double-pair KV table with lot + winner on row 0 (price_col is None on row 0)
    #    must be treated as a vertical KV card, preserving BOTH USCC and price with 0 conflicts!
    html_pos = """
    <h1>某高铁站房施工总价中标结果公告</h1>
    <table>
      <tr><td>标段名称</td><td>第一标段</td><td>中标人名称</td><td>中铁四局集团有限公司</td></tr>
      <tr><td>统一社会信用代码</td><td>91340000148943025W</td><td>中标价</td><td>56800000元</td></tr>
    </table>
    """
    doc1 = Document(html_to_document(html_pos, "snp_" + "q" * 26))
    ctx1 = ExtractionContext(doc1, "proc.llm-cleaner@0.8.0")
    res1 = verify_model_extraction(
        doc1,
        ctx1,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某高铁站房施工总价中标结果公告",
            "lots": [{
                "lot_key": "1",
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder_quote": "中铁四局集团有限公司",
                    "bidder_uscc_quote": "91340000148943025W",
                    "price_quote": "56800000元",
                    "price_kind": "total",
                }],
            }],
        },
    )
    br1 = res1.facts[0]["lots"][0]["bid_results"][0]
    assert br1["bidder"]["name_raw"] == "中铁四局集团有限公司"
    assert br1["bidder"]["uscc"] == "91340000148943025W"
    assert br1["price"]["value"] == "56800000"
    assert not [w for w in res1.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]
    assert set(ctx1.evidence) == {ref for _, ref in evidence_links(res1.facts)}

    # 2. Negative: 4-col 2-lot stacked KV table blocks cross-lot USCC/price theft while keeping lot's own values.
    html_neg = """
    <h1>某双标段铁路配套工程中标结果公告</h1>
    <table>
      <tr><td>标段名称</td><td>一标段</td><td>中标人名称</td><td>中铁四局集团有限公司</td></tr>
      <tr><td>统一社会信用代码</td><td>91340000148943025W</td><td>中标价</td><td>56800000元</td></tr>
      <tr><td>标段名称</td><td>二标段</td><td>中标人名称</td><td>中交一公局集团有限公司</td></tr>
      <tr><td>统一社会信用代码</td><td>911100007109288318</td><td>中标价</td><td>42000000元</td></tr>
    </table>
    """
    doc2 = Document(html_to_document(html_neg, "snp_" + "w" * 26))
    ctx2 = ExtractionContext(doc2, "proc.llm-cleaner@0.8.0")
    res2 = verify_model_extraction(
        doc2,
        ctx2,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某双标段铁路配套工程中标结果公告",
            "lots": [
                {
                    "lot_key": "1",
                    "bid_results": [{
                        "stage": "award",
                        "is_winner": True,
                        "bidder_quote": "中铁四局集团有限公司",
                        "bidder_uscc_quote": "911100007109288318",
                        "price_quote": "42000000元",
                        "price_kind": "total",
                    }],
                },
                {
                    "lot_key": "2",
                    "bid_results": [{
                        "stage": "award",
                        "is_winner": True,
                        "bidder_quote": "中交一公局集团有限公司",
                        "bidder_uscc_quote": "911100007109288318",
                        "price_quote": "42000000元",
                        "price_kind": "total",
                    }],
                },
            ],
        },
    )
    br_lot1 = res2.facts[0]["lots"][0]["bid_results"][0]
    br_lot2 = res2.facts[0]["lots"][1]["bid_results"][0]
    assert "uscc" not in br_lot1["bidder"]
    assert "price" not in br_lot1
    assert br_lot2["bidder"]["uscc"] == "911100007109288318"
    assert br_lot2["price"]["value"] == "42000000"
    assert len([w for w in res2.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]) == 2
    assert set(ctx2.evidence) == {ref for _, ref in evidence_links(res2.facts)}


def test_p0_1_structured_decision_brief_citations_and_hospital_license_guard():
    """P0-1: structured (block_index, row_index, evidence_quote) citations + expanded qual claim guard."""
    from miaoqia_pack_procurement.extractors.llm_schemas import ProcurementExtractionCandidate
    from miaoqia.evidence.infrastructure.llm_proposer import (
        _format_block,
        _truncate_table_block,
        resolve_strict_pydantic_model,
    )
    from openai.lib._pydantic import to_strict_json_schema

    schema = to_strict_json_schema(resolve_strict_pydantic_model(ProcurementExtractionCandidate))
    assert schema["additionalProperties"] is False
    db_schema = schema["$defs"]["DecisionBriefCandidate"]
    cit_schema = schema["$defs"]["DecisionBriefCitationCandidate"]
    assert db_schema["required"] == ["summary", "citations"]
    assert cit_schema["required"] == ["claim", "block_index", "row_index", "evidence_quote"]

    doc = Document({
        "doc_id": "doc_p0_1",
        "snapshot_ref": "snp_" + "h" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市人民医院3.0T超导磁共振设备采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市人民医院；预算金额：1800万元。"},
            {
                "index": 2,
                "kind": "table",
                "rows": [
                    [{"text": "包号"}, {"text": "核心产品"}, {"text": "预算"}],
                    [{"text": "01"}, {"text": "3.0T超导磁共振"}, {"text": "1800万元"}],
                ],
            },
        ],
    })
    assert "[row 1] 01 | 3.0T超导磁共振 | 1800万元" in _format_block(doc.blocks[2])
    trunc_txt, _ = _truncate_table_block(doc.blocks[2])
    assert "[row 0] 包号 | 核心产品 | 预算" in trunc_txt

    base_ctx = ExtractionContext(doc, "proc.tender-notice@0.5.20")
    t_sp = verify_quote_span(doc, "某市人民医院3.0T超导磁共振设备采购招标公告")
    base_fact = {"notice_type": "tender", "title": base_ctx.text(t_sp, method="rule"), "lots": [{"lot_key": "1"}]}

    # 1. Hallucinated 医疗器械经营许可证 in summary -> REJECTED even with valid body citations.
    c1 = ExtractionContext(doc, "proc.llm-cleaner@0.9.0")
    r1 = verify_model_extraction(
        doc,
        c1,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购3.0T超导磁共振，预算1800万元，投标人须具备医疗器械经营许可证。",
                "citations": [{"claim": "预算1800万元", "block_index": 1, "row_index": None, "evidence_quote": "预算金额：1800万元"}],
            },
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" not in r1.facts[0]
    assert any(w["code"] == "UNVERIFIED_MODEL_DECISION_BRIEF" for w in r1.warnings)
    assert set(c1.evidence) == {ref for _, ref in evidence_links(r1.facts)}

    # 2. Citation pointing to wrong row_index -> REJECTED (no cross-row fallback).
    c2 = ExtractionContext(doc, "proc.llm-cleaner@0.9.0")
    r2 = verify_model_extraction(
        doc,
        c2,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购3.0T超导磁共振，预算1800万元。",
                "citations": [{"claim": "核心产品", "block_index": 2, "row_index": 0, "evidence_quote": "3.0T超导磁共振"}],
            },
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" not in r2.facts[0]

    # 3. Title-only citation on multi-block doc -> REJECTED.
    c3 = ExtractionContext(doc, "proc.llm-cleaner@0.9.0")
    r3 = verify_model_extraction(
        doc,
        c3,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购3.0T超导磁共振设备。",
                "citations": [{"claim": "项目名称", "block_index": 0, "row_index": None, "evidence_quote": "某市人民医院3.0T超导磁共振设备采购招标公告"}],
            },
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" not in r3.facts[0]

    # 4. Valid structured multi-citation on body + table row -> ACCEPTED and anchored onto body block.
    c4 = ExtractionContext(doc, "proc.llm-cleaner@0.9.0")
    r4 = verify_model_extraction(
        doc,
        c4,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购3.0T超导磁共振，预算1800万元。",
                "citations": [
                    {"claim": "预算", "block_index": 1, "row_index": None, "evidence_quote": "预算金额：1800万元"},
                    {"claim": "核心产品", "block_index": 2, "row_index": 1, "evidence_quote": "3.0T超导磁共振"},
                ],
            },
        },
        base_fact=base_fact,
        base_evidence=base_ctx.evidence,
    )
    assert "decision_brief" in r4.facts[0]
    ev_ref = r4.facts[0]["decision_brief"]["prov"]["evidence_ref"]
    assert c4.evidence[ev_ref]["locator"]["block"] == 1
    assert set(c4.evidence) == {ref for _, ref in evidence_links(r4.facts)}

    # 5. Title-only citation when base_evidence is omitted (None) -> still resolved & REJECTED!
    c5 = ExtractionContext(doc, "proc.llm-cleaner@0.9.0")
    r5 = verify_model_extraction(
        doc,
        c5,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购3.0T超导磁共振设备。",
                "citations": [{"claim": "项目名称", "block_index": 0, "row_index": None, "evidence_quote": "某市人民医院3.0T超导磁共振设备采购招标公告"}],
            },
        },
        base_fact=base_fact,
        base_evidence=None,
    )
    assert "decision_brief" not in r5.facts[0]

    # 6. Citation claim mismatching its cited block OR summary laundering qualification from an uncited boilerplate block -> REJECTED!
    doc_boiler = Document({
        "doc_id": "doc_p0_1_boiler",
        "snapshot_ref": "snp_" + "j" * 26,
        "pipeline_version": "doc.html@1.0.0",
        "blocks": [
            {"index": 0, "kind": "heading", "text": "某市人民医院设备采购招标公告"},
            {"index": 1, "kind": "paragraph", "text": "采购人：某市人民医院；预算金额：500万元。"},
            {"index": 2, "kind": "paragraph", "text": "友情提示：其他工程类项目曾因未提供安全生产许可证被退回，本项目为货物采购不适用。"},
        ],
    })
    cb_ctx = ExtractionContext(doc_boiler, "proc.tender-notice@0.5.20")
    tb_sp = verify_quote_span(doc_boiler, "某市人民医院设备采购招标公告")
    base_boiler = {"notice_type": "tender", "title": cb_ctx.text(tb_sp, method="rule"), "lots": [{"lot_key": "1"}]}

    # 6a: Uncited block 2 mentions 安全生产许可证, summary claims it while only citing block 1 -> REJECTED!
    c6a = ExtractionContext(doc_boiler, "proc.llm-cleaner@0.9.0")
    r6a = verify_model_extraction(
        doc_boiler,
        c6a,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购设备，预算500万元，投标人须具备安全生产许可证。",
                "citations": [{"claim": "预算500万元", "block_index": 1, "row_index": None, "evidence_quote": "预算金额：500万元"}],
            },
        },
        base_fact=base_boiler,
        base_evidence=cb_ctx.evidence,
    )
    assert "decision_brief" not in r6a.facts[0]

    # 6b: Citation claim itself asserts 安全生产许可证 against block 1 -> REJECTED!
    c6b = ExtractionContext(doc_boiler, "proc.llm-cleaner@0.9.0")
    r6b = verify_model_extraction(
        doc_boiler,
        c6b,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "decision_brief": {
                "summary": "某市人民医院采购设备，预算500万元。",
                "citations": [{"claim": "须具备安全生产许可证", "block_index": 1, "row_index": None, "evidence_quote": "预算金额：500万元"}],
            },
        },
        base_fact=base_boiler,
        base_evidence=cb_ctx.evidence,
    )
    assert "decision_brief" not in r6b.facts[0]


def test_p0_2_cross_lot_bid_result_and_lot_budget_item_locality():
    """P0-2: TableRowLocalityRule blocks cross-lot bid_results, lot budget theft, and cross-row item attributes."""
    # 1. Row 1 (lot_col='01', bidder+price coherent in Row 1) misassigned to lot_key='02' -> blocked.
    award_html = """
    <h1>某医院设备分包采购中标公告</h1>
    <table>
      <tr><th>包号</th><th>中标供应商</th><th>中标金额</th></tr>
      <tr><td>01</td><td>甲医疗有限公司</td><td>100万元</td></tr>
      <tr><td>02</td><td>乙医疗有限公司</td><td>200万元</td></tr>
    </table>
    """
    doc1 = Document(html_to_document(award_html, "snp_" + "q" * 26))
    ctx1 = ExtractionContext(doc1, "proc.llm-cleaner@0.9.0")
    res1 = verify_model_extraction(
        doc1,
        ctx1,
        {
            "is_procurement_notice": True,
            "notice_type": "award",
            "title_quote": "某医院设备分包采购中标公告",
            "lots": [
                {
                    "lot_key": "01",
                    "bid_results": [{
                        "stage": "award", "is_winner": True,
                        "bidder_quote": "甲医疗有限公司", "price_quote": "100万元", "price_kind": "total",
                    }],
                },
                {
                    "lot_key": "02",
                    "bid_results": [{
                        "stage": "award", "is_winner": True,
                        "bidder_quote": "甲医疗有限公司", "price_quote": "100万元", "price_kind": "total",
                    }],
                },
            ],
        },
    )
    assert len(res1.facts[0]["lots"][0]["bid_results"]) == 1
    assert "bid_results" not in res1.facts[0]["lots"][1]
    assert any(w["code"] == "TABLE_ROW_LOCALITY_CONFLICT" for w in res1.warnings)
    assert set(ctx1.evidence) == {ref for _, ref in evidence_links(res1.facts)}

    # 2. Tender budget table: lot_key='02' steals budget_quote='120万元' from Row 1 ('01') -> stripped;
    #    meanwhile duplicate '150万元' across Row 1 and Row 2 re-anchors cleanly onto Row 2!
    tender_html = """
    <h1>某医院双包设备采购招标公告</h1>
    <table>
      <tr><th>包号</th><th>标包名称</th><th>预算金额</th><th>品目名称</th><th>数量</th></tr>
      <tr><td>01</td><td>包1超声</td><td>120万元</td><td>彩超A</td><td>2台</td></tr>
      <tr><td>02</td><td>包2监护</td><td>180万元</td><td>监护仪B</td><td>5台</td></tr>
    </table>
    """
    doc2 = Document(html_to_document(tender_html, "snp_" + "r" * 26))
    ctx2 = ExtractionContext(doc2, "proc.llm-cleaner@0.9.0")
    res2 = verify_model_extraction(
        doc2,
        ctx2,
        {
            "is_procurement_notice": True,
            "notice_type": "tender",
            "title_quote": "某医院双包设备采购招标公告",
            "lots": [
                {
                    "lot_key": "01",
                    "name_quote": "包1超声",
                    "budget_quote": "120万元",
                    "items": [{"name_quote": "彩超A", "quantity_quote": "2台"}],
                },
                {
                    "lot_key": "02",
                    "name_quote": "包2监护",
                    "budget_quote": "120万元",
                    "items": [{"name_quote": "彩超A", "quantity_quote": "5台"}],
                },
            ],
        },
    )
    assert res2.facts[0]["lots"][0]["budget"]["value"] == "1200000"
    assert len(res2.facts[0]["lots"][0]["items"]) == 1
    assert "budget" not in res2.facts[0]["lots"][1]
    assert "items" not in res2.facts[0]["lots"][1]
    assert len([w for w in res2.warnings if w["code"] == "TABLE_ROW_LOCALITY_CONFLICT"]) >= 2
    assert set(ctx2.evidence) == {ref for _, ref in evidence_links(res2.facts)}


def test_cross_lot_anti_cloning_prefers_non_voided_lot():
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia_pack_procurement.extractors.llm_verification_rules import (
        TableRowLocalityRule,
        VerificationState,
    )

    doc = Document(html_to_document("<p>分包1废标。分包2中标供应商：甲公司，中标金额：50万元。</p>", "snp_" + "z" * 26))
    ev_prov = {"locator": {"block": 0, "char_start": 20, "char_end": 24}}
    fact = {
        "notice_type": "award",
        "lots": [
            {
                "lot_key": "1",
                "ending": {"ending_type": "voided", "lot_keys": ["1"]},
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "甲公司"},
                        "price": {"value": "500000", "raw": "50万元", "prov": ev_prov},
                    }
                ],
            },
            {
                "lot_key": "2",
                "bid_results": [
                    {
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "甲公司"},
                        "price": {"value": "500000", "raw": "50万元", "prov": ev_prov},
                    }
                ],
            },
        ],
    }
    state = VerificationState(
        doc=doc,
        ctx=ExtractionContext(doc, "test"),
        fact=fact,
        warnings=[],
        base_fact=None,
    )
    TableRowLocalityRule().apply(state)
    assert "bid_results" not in state.fact["lots"][0]
    assert len(state.fact["lots"][1]["bid_results"]) == 1
    assert any(w["code"] == "TABLE_ROW_LOCALITY_CONFLICT" for w in state.warnings)

