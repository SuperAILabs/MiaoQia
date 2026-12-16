"""Milestone 2.2 regression suite: CMSAdapterRegistry, DOMTableGridParser, candidate dedup, and 4-layer consortium folding."""
from __future__ import annotations

import json

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.corpus import load_reviewed_sample
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction as validate_integrity
from miaoqia_pack_procurement.documents import CMS_ADAPTER_REGISTRY, assemble_notice_html
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.table_grid import (
    AwardTableColumnStrategy,
    CandidateTableColumnStrategy,
    DOMTableGridParser,
    RowRole,
)
from miaoqia_pack_procurement.validation import validate


def _run_result(doc: Document):
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    out = ex.extract(doc, ctx)
    errs = validate_integrity(doc, out.facts, ctx.evidence, semantic_validator=validate)
    assert not errs, errs
    return out.facts[0], ctx.evidence


def test_cms_adapter_registry_and_assemble_stability():
    sz_payload = {
        "data": {
            "title": "深圳市某医院医疗设备采购中标结果公告",
            "releaseTime": "2026-12-01 10:00:00",
            "txt": "<table><tr><th>中标人</th><th>中标金额</th></tr><tr><td>深圳迈瑞生物医疗电子股份有限公司</td><td>1800000元</td></tr></table>",
        }
    }
    sz_html = CMS_ADAPTER_REGISTRY.render("shenzhen_ggzy_json", json.dumps(sz_payload).encode("utf-8"))
    assert "<h1>深圳市某医院医疗设备采购中标结果公告</h1>" in sz_html
    assert "深圳迈瑞生物医疗电子股份有限公司" in sz_html
    assert CMS_ADAPTER_REGISTRY.render("shenzhen_ggzy_json", json.dumps(sz_payload).encode("utf-8")) == sz_html

    zcy_payload = {
        "success": True,
        "result": {
            "data": {
                "title": "某区政府采购中心办公设备成交公告",
                "publishDateString": "2026-12-01 10:00:00",
                "projectCode": "ZCY-2026-001",
                "content": "<p>成交供应商：某科技有限公司</p><p>成交金额：120000元</p>",
            }
        },
    }
    zcy_html = CMS_ADAPTER_REGISTRY.render("zcy_json", json.dumps(zcy_payload).encode("utf-8"))
    assert "某区政府采购中心办公设备成交公告" in zcy_html
    assert "ZCY-2026-001" in zcy_html

    nat_html = CMS_ADAPTER_REGISTRY.render(
        "national_ggzy_html",
        b"<html><body><h1>\xe5\x9b\xbd\xe5\xae\xb6\xe5\xb9\xb3\xe5\x8f\xb0\xe6\xb5\x8b\xe8\xaf\x95\xe5\x85\xac\xe5\x91\x8a</h1><div class='detail'>\xe6\xad\xa3\xe6\x96\x87\xe5\x86\x85\xe5\xae\xb9</div></body></html>",
    )
    assert "国家平台测试公告" in nat_html
    assert "正文内容" in nat_html

    base_html = assemble_notice_html(
        body_html="<p>采购人：测试机构</p><p>中标金额：1800000元</p>",
        title="某采购中标结果公告",
        published_at="2026-12-01 10:00:00",
    )
    env_html = assemble_notice_html(
        body_html="<p>采购人：测试机构</p><p>中标金额：1800000元</p>",
        title="某采购中标结果公告",
        published_at="2026-12-01 10:00:00",
        envelope_rows=[("项目编号", "SZ-2026-001")],
    )
    base_blocks = html_to_document(base_html, "snp_" + "a" * 26)["blocks"]
    env_blocks = html_to_document(env_html, "snp_" + "a" * 26)["blocks"]
    assert env_blocks[: len(base_blocks)] == base_blocks
    assert env_blocks[-1]["kind"] == "table"


def test_table_grid_multilevel_header_rowspan_and_noise_filtering():
    html = """
    <h1>某医院医学影像设备中标结果公告</h1>
    <table>
      <thead>
        <tr>
          <th rowspan="2">包号</th>
          <th colspan="2">中标主体信息</th>
          <th rowspan="2">中标金额（万元）</th>
        </tr>
        <tr>
          <th>中标供应商名称</th>
          <th>统一社会信用代码</th>
        </tr>
      </thead>
      <tbody>
        <tr><td>1</td><td>甲医疗设备有限公司</td><td>914403001922038216</td><td>120</td></tr>
        <tr><td>合计</td><td>120万元</td><td>—</td><td>120</td></tr>
        <tr><td colspan="4">注：以上金额均含税并已验收。</td></tr>
      </tbody>
    </table>
    """
    doc = Document(html_to_document(html, "snp_" + "b" * 26))
    tblock = next(b for b in doc.blocks if b["kind"] == "table")
    pgrid = DOMTableGridParser.parse_block(doc, tblock["index"])
    binding = AwardTableColumnStrategy.bind(pgrid)
    assert binding is not None
    assert binding.data_start_row == 2
    assert binding.lot_col == 0
    assert binding.name_col == 1
    assert binding.uscc_col == 2
    assert binding.price_col == 3
    assert DOMTableGridParser.classify_row(pgrid.rows[3], name_col=1, expected_compact_headers=binding.compact_header) == RowRole.SUBTOTAL
    assert DOMTableGridParser.classify_row(pgrid.rows[4], name_col=1, expected_compact_headers=binding.compact_header) == RowRole.FOOTNOTE

    fact, _ = _run_result(doc)
    assert len(fact["lots"]) == 1
    brs = fact["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "甲医疗设备有限公司"
    assert brs[0]["bidder"]["uscc"] == "914403001922038216"
    assert brs[0]["price"]["value"] == "1200000"


def test_table_grid_horizontal_role_col_and_pending_attachment_stub():
    role_html2 = """
    <h1>某市政道路工程总承包中标结果公告</h1>
    <table>
      <tr><th>中标单位名称</th><th>联合体角色</th><th>中标金额（元）</th></tr>
      <tr><td>甲路桥工程有限公司</td><td>牵头人</td><td rowspan="2">56000000.00</td></tr>
      <tr><td>乙市政设计院有限公司</td><td>成员</td></tr>
    </table>
    """
    fact, _ = _run_result(Document(html_to_document(role_html2, "snp_" + "c" * 26)))
    assert len(fact["lots"]) == 1
    brs = fact["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "甲路桥工程有限公司"
    assert [m["name_raw"] for m in brs[0]["consortium_members"]] == ["乙市政设计院有限公司"]
    assert brs[0]["price"]["value"] == "56000000"

    # Generic pending-attachment "中标信息" shell with no embedded winner header does not fabricate junk winners.
    pending_stub_html = """
    <h1>某工程设计施工总承包中标信息</h1>
    <p>采购人：某建设投资集团有限公司</p>
    <table>
      <tr><th>序号</th><th>采购内容</th><th>金额</th></tr>
      <tr><td>1</td><td>详见附件</td><td>—</td></tr>
    </table>
    """
    pending_fact, _ = _run_result(Document(html_to_document(pending_stub_html, "snp_" + "d" * 26)))
    assert pending_fact["notice_type"] == "award"
    assert pending_fact["buyer"]["name_raw"] == "某建设投资集团有限公司"
    assert all(not lot.get("bid_results") for lot in pending_fact["lots"])


def test_guangzhou_composite_kv_and_embedded_horizontal_award_table():
    """Golden test for real ntc_01M9K3MTGEG626PEVP31E26PP6 composite 9-row table (KV header + embedded horizontal winner table + stop date KV)."""
    gz_composite_html = """
    <h1>广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段一）中标信息</h1>
    <table>
      <tr><td>投资项目代码</td><td colspan="3">2608-440100-04-01-767750</td></tr>
      <tr><td>投资项目名称</td><td colspan="3">广州国际商业港项目一期工程集中式商品交易2号市场</td></tr>
      <tr><td>招标项目名称</td><td colspan="3">广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段一、标段二）</td></tr>
      <tr><td>标段（包）名称</td><td colspan="3">广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段一）</td></tr>
      <tr><td>公告名称</td><td colspan="3">广州国际商业港项目一期工程集中式商品交易2号市场设计施工总承包（标段一）中标结果公告</td></tr>
      <tr><td>招标单位</td><td>广州机场建设投资集团有限公司</td><td>招标代理</td><td>广东工程建设监理有限公司</td></tr>
      <tr><td>中标单位</td><td>中标价</td><td>工期（交货期）</td><td>项目负责人</td></tr>
      <tr><td>(主)中国建筑第八工程局有限公司;(成)中建三局第二建设工程有限责任公司;(成)中国建筑第六工程局有限公司;(成)广州市城市规划勘测设计研究院有限公司</td><td>中标总价418507.848599万元</td><td>按招标文件要求</td><td>李永青</td></tr>
      <tr><td>中标日期</td><td colspan="3">2026-12-04 20:02:41</td></tr>
    </table>
    """
    fact, ev = _run_result(Document(html_to_document(gz_composite_html, "snp_" + "k" * 26)))
    assert fact["buyer"]["name_raw"] == "广州机场建设投资集团有限公司"
    assert len(fact["lots"]) == 1
    brs = fact["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "中国建筑第八工程局有限公司"
    assert [m["name_raw"] for m in brs[0]["consortium_members"]] == [
        "中建三局第二建设工程有限责任公司",
        "中国建筑第六工程局有限公司",
        "广州市城市规划勘测设计研究院有限公司",
    ]
    assert brs[0]["price"]["value"] == "4185078485.99"
    assert brs[0]["price"]["prov"]["evidence_ref"] in ev


def test_shenze_multi_uscc_consortium_cell_one_to_one_binding():
    """P1: Semicolon-delimited multi-USCC cell binds 1-to-1 to consortium lead and members."""
    html = """
    <h1>深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告</h1>
    <table>
      <tr><th>包号</th><th>中标单位名称</th><th>统一社会信用代码</th><th>中标金额（元）</th></tr>
      <tr>
        <td>1</td>
        <td>中铁二十三局集团有限公司;中建港航局集团有限公司;机械工业第六设计研究院有限公司</td>
        <td>91510100740338242L;913101151331356891;91410100170054298J</td>
        <td>2023346444.20</td>
      </tr>
    </table>
    """
    fact, ev = _run_result(Document(html_to_document(html, "snp_" + "m" * 26)))
    br = fact["lots"][0]["bid_results"][0]
    assert br["bidder"]["name_raw"] == "中铁二十三局集团有限公司"
    assert br["bidder"]["uscc"] == "91510100740338242L"
    assert br["bidder"]["uscc_prov"]["evidence_ref"] in ev
    assert [m["name_raw"] for m in br["consortium_members"]] == [
        "中建港航局集团有限公司",
        "机械工业第六设计研究院有限公司",
    ]
    assert [m["uscc"] for m in br["consortium_members"]] == [
        "913101151331356891",
        "91410100170054298J",
    ]
    assert all(m["uscc_prov"]["evidence_ref"] in ev for m in br["consortium_members"])


def test_candidate_multitable_dedup_and_shared_rowspan_price_consortium_folding():
    # ntc_01M9650GZMKB8A00FCHHZ7EV1X shape: priced main table + duplicate unpriced evaluation table
    cand_html = """
    <h1>中国铁塔山西省分公司某改造项目中标候选人公示</h1>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>投标报价（含税，元）</th></tr>
      <tr><td>第一名</td><td>山西甲通信技术有限公司</td><td>1280000.00</td></tr>
      <tr><td>第二名</td><td>山西乙网络工程有限公司</td><td>1350000.00</td></tr>
      <tr><td>第三名</td><td>山西丙信息系统有限公司</td><td>1420000.00</td></tr>
    </table>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th><th>综合得分</th></tr>
      <tr><td>第一名</td><td>山西甲通信技术有限公司</td><td>94.2</td></tr>
      <tr><td>第二名</td><td>山西乙网络工程有限公司</td><td>91.0</td></tr>
      <tr><td>第三名</td><td>山西丙信息系统有限公司</td><td>88.5</td></tr>
      <tr><td>第一名</td><td>山西甲通信技术有限公司</td><td>94.2</td></tr>
    </table>
    """
    fact, _ = _run_result(Document(html_to_document(cand_html, "snp_" + "e" * 26)))
    brs = fact["lots"][0]["bid_results"]
    assert len(brs) == 3
    assert [b["bidder"]["name_raw"] for b in brs] == [
        "山西甲通信技术有限公司",
        "山西乙网络工程有限公司",
        "山西丙信息系统有限公司",
    ]
    assert brs[0]["price"]["value"] == "1280000"

    # Shared rowspan price on same-rank candidate rows folds cleanly into consortium lead + member
    shared_price_html = """
    <h1>某园区基础设施建设项目中标候选人公示</h1>
    <table>
      <tr><th>排序</th><th>中标候选人名称</th><th>投标报价（万元）</th></tr>
      <tr><td>1</td><td>甲建设集团有限公司</td><td rowspan="2">580</td></tr>
      <tr><td>1</td><td>乙勘察设计研究院有限公司</td></tr>
      <tr><td>2</td><td>丙市政工程有限公司</td><td>610</td></tr>
    </table>
    """
    pdoc = Document(html_to_document(shared_price_html, "snp_" + "f" * 26))
    tblock = next(b for b in pdoc.blocks if b["kind"] == "table")
    assert CandidateTableColumnStrategy.bind(DOMTableGridParser.parse_block(pdoc, tblock["index"])) is not None
    sfact, _ = _run_result(pdoc)
    sbrs = sfact["lots"][0]["bid_results"]
    assert len(sbrs) == 2
    assert sbrs[0]["rank"] == 1
    assert sbrs[0]["bidder"]["name_raw"] == "甲建设集团有限公司"
    assert [m["name_raw"] for m in sbrs[0]["consortium_members"]] == ["乙勘察设计研究院有限公司"]
    assert sbrs[0]["price"]["value"] == "5800000"


def test_single_lot_epc_three_party_consortium_fold_and_negative_controls():
    # ntc_01M9H6V883SW79QY55XKN34K40 shape: single-lot EPC works notice with 3 unfolded rows & single award amount
    epc_html = """
    <h1>深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告</h1>
    <p>采购人：深泽县环盛城市建设开发有限公司</p>
    <p>中标金额：2023346444.20元</p>
    <table>
      <tr><th>中标人名称</th><th>资质等级</th></tr>
      <tr><td>中铁二十三局集团有限公司</td><td>特级</td></tr>
      <tr><td>中建港航局集团有限公司</td><td>一级</td></tr>
      <tr><td>机械工业第六设计研究院有限公司</td><td>甲级</td></tr>
    </table>
    """
    epc_fact, _ = _run_result(Document(html_to_document(epc_html, "snp_" + "g" * 26)))
    assert len(epc_fact["lots"]) == 1
    brs = epc_fact["lots"][0]["bid_results"]
    assert len(brs) == 1
    assert brs[0]["bidder"]["name_raw"] == "中铁二十三局集团有限公司"
    assert [m["name_raw"] for m in brs[0]["consortium_members"]] == [
        "中建港航局集团有限公司",
        "机械工业第六设计研究院有限公司",
    ]
    assert brs[0]["price"]["value"] == "2023346444.2"

    # Negative controls:
    # 1. Distinct prices never fold even on EPC works single lot
    distinct_html = """
    <h1>某道路施工项目工程总承包中标结果公告</h1>
    <table>
      <tr><th>中标人名称</th><th>中标金额（万元）</th></tr>
      <tr><td>甲建筑有限公司</td><td>2000</td></tr>
      <tr><td>乙市政工程有限公司</td><td>1800</td></tr>
    </table>
    """
    dfact, _ = _run_result(Document(html_to_document(distinct_html, "snp_" + "h" * 26)))
    assert len(dfact["lots"][0]["bid_results"]) == 2

    # 2. Goods procurement without consortium cue never folds
    goods_html = """
    <h1>某单位台式计算机批量集中采购中标结果公告</h1>
    <p>中标金额：500000元</p>
    <table>
      <tr><th>序号</th><th>中标供应商名称</th></tr>
      <tr><td>1</td><td>甲科技有限公司</td></tr>
      <tr><td>2</td><td>乙信息有限公司</td></tr>
    </table>
    """
    gfact, _ = _run_result(Document(html_to_document(goods_html, "snp_" + "j" * 26)))
    assert len(gfact["lots"][0]["bid_results"]) == 2


def test_m43_candidate_hygiene_explicit_rank_and_zero_orphan_secondary_table_skip():
    from miaoqia.sdk import ExtractionContext
    from miaoqia.sdk.validation import validate_extraction
    from miaoqia_pack_procurement.validation import validate

    # 1. Performance table ([序号, 电站名称]) without price/explicit rank skipped; explicit 排名 preferred over 序号;
    #    第一中标候选人 prefix stripped; non-overlapping secondary table skipped with zero orphan ev_*.
    html = """
    <h1>某水电运维项目中标候选人公示</h1>
    <table>
      <tr><th>序号</th><th>排名</th><th>中标候选人名称</th><th>投标报价（元）</th></tr>
      <tr><td>99</td><td>第一中标候选人</td><td>吉林甲水电工程有限公司</td><td>1200000</td></tr>
      <tr><td>98</td><td>第二中标候选人</td><td>吉林乙能源建设有限公司</td><td>1350000</td></tr>
    </table>
    <table>
      <tr><th>序号</th><th>电站名称</th><th>装机容量</th></tr>
      <tr><td>3</td><td>3抚松县枫林电站</td><td>12000kW</td></tr>
    </table>
    <table>
      <tr><th>名次</th><th>中标候选人名称</th></tr>
      <tr><td>1</td><td>吉林丙无关机械有限公司</td></tr>
    </table>
    """
    doc = Document(html_to_document(html, "snp_" + "k" * 26))
    ctx = ExtractionContext(doc, "proc.test@0.1.0")
    res = ResultNoticeExtractor().extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    brs = res.facts[0]["lots"][0]["bid_results"]
    assert [(b["rank"], b["bidder"]["name_raw"]) for b in brs] == [
        (1, "吉林甲水电工程有限公司"),
        (2, "吉林乙能源建设有限公司"),
    ]
