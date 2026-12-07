"""Offline unit tests for Wave 8B-2 Jiangsu/Changzhou Epoint and SOE/North HTML adapters."""
from datetime import date
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from miaoqia.acquisition.api.handlers import FetchResponse, SourceBlocked, Window
from miaoqia.acquisition.application import sources
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.sources.jiangsu_epoint import (
    ChangzhouGgzy,
    JiangsuGgzy,
    changzhou_ggzy_html,
    jiangsu_ggzy_html,
)
from miaoqia_pack_procurement.sources.soe_and_north_html import (
    BeijingGgzy,
    ChinaTenderSoe,
    ChnEnergyBidding,
    CsgBiddingSoe,
    ShijiazhuangGgzy,
    beijing_ggzy_html,
    china_tender_html,
    chnenergy_bidding_html,
    csg_bidding_html,
    shijiazhuang_ggzy_html,
)
from miaoqia_pack_procurement.validation import validate

PACKS = Path(__file__).resolve().parents[3]
DAY = date(2026, 12, 7)


@pytest.mark.parametrize(
    ("cls", "adapter", "channel", "linkurl", "date_key", "expected_key", "cat_num"),
    [
        (
            JiangsuGgzy,
            jiangsu_ggzy_html,
            "works",
            "/jyxx/003001/003001008/20261207/2c9e8d39a21d22d501a22b8f99f605cb.html",
            "infodatepx",
            "2c9e8d39a21d22d501a22b8f99f605cb",
            "003001008",
        ),
        (
            ChangzhouGgzy,
            changzhou_ggzy_html,
            "works",
            "/jyzx/001001/001001006/001001006001/20261207/0b90f353-0b65-4d80-85c8-d46678df7f6d.html",
            "webdate",
            "0b90f353-0b65-4d80-85c8-d46678df7f6d",
            "001001006001",
        ),
    ],
)
def test_jiangsu_epoint_list_detail_and_adapter(
    cls, adapter, channel, linkurl, date_key, expected_key, cat_num,
):
    entry = sources.catalog(PACKS)[cls.source_id]
    assert entry.admission == "active"
    handler = entry.declaration.handler
    assert isinstance(handler, cls)

    req = handler.list_request(channel, Window(DAY, DAY), 1)
    assert req.method == "POST"
    assert urlsplit(req.url).path == cls.list_path
    body_obj = json.loads(req.json_body)
    assert body_obj["pn"] == 0
    assert body_obj["rn"] == 10

    payload = {
        "result": {
            "totalcount": 15,
            "records": [
                {
                    "title": "<font color='red'>江苏</font>医院医疗设备采购招标公告",
                    "linkurl": linkurl,
                    date_key: "2026-12-07 09:00:00",
                    "categorynum": cat_num,
                }
            ] + [
                {
                    "title": f"测试工程施工招标公告 {idx}",
                    "linkurl": linkurl.replace(expected_key, f"{expected_key[:-2]}{idx:02d}"),
                    date_key: "2026-12-07 08:00:00",
                    "categorynum": cat_num,
                }
                for idx in range(9)
            ],
        }
    }
    page = handler.parse_list(
        channel,
        FetchResponse(200, "application/json", json.dumps(payload).encode("utf-8"), req.url),
    )
    assert page.offset is not None
    assert page.offset.has_more(1) is True
    ref = page.refs[0]
    assert ref.source_key == expected_key
    assert ref.published == DAY
    assert ref.title == "江苏医院医疗设备采购招标公告"

    (df,) = handler.detail_fetches(channel, ref)
    detail_html = (
        "<html><body><div class='ewb-trade-main'>"
        "<h1>江苏医院医疗设备采购招标公告</h1>"
        "<div class='ewb-trade-info'>发布时间：2026-12-07</div>"
        "<div class='ewb-trade-right'><style>.x{color:red}</style>"
        "<p>项目编号：JSGGZY-2026-001</p>"
        "<p>采购人：江苏省某医院</p>"
        "<p>预算金额：450万元</p>"
        "<p>投标截止时间：2026年12月28日 09:30</p>"
        "</div></div></body></html>"
    ).encode("utf-8")
    handler.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))

    rendered = adapter(detail_html)
    assert ".x{color:red}" not in rendered
    doc = Document(html_to_document(rendered, "snp_01JXYZ000000000000000000E1"))
    extractor = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, extractor.version)
    res = extractor.extract(doc, ctx)
    assert res.facts
    assert res.facts[0]["project_code"]["value"] == "JSGGZY-2026-001"
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []


@pytest.mark.parametrize(
    ("cls", "adapter", "channel", "list_html", "expected_key", "expected_url", "detail_html"),
    [
        (
            ChinaTenderSoe,
            china_tender_html,
            "tenders",
            (
                "<html><body><div class='List2 Top5'><ul>"
                "<li><a href='/zbfw/152725.jhtml'>通用技术医疗影像运维招标公告</a><span>发布时间：2026-12-07</span></li>"
                "</ul><a href='index_2.jhtml'>下一页</a></div></body></html>"
            ),
            "zbfw-152725",
            "https://www.china-tender.com.cn/zbfw/152725.jhtml",
            (
                "<html><body><div class='ConBox1'><h2>通用技术医疗影像运维招标公告</h2>"
                "<div class='Contnet Jknr'><p>项目编号：GT-2026-88</p><p>招标人：中国通用技术集团</p>"
                "<p>预算金额：320万元</p><p>投标截止时间：2026年12月25日 09:00</p></div></div></body></html>"
            ),
        ),
        (
            CsgBiddingSoe,
            csg_bidding_html,
            "tenders",
            (
                "<html><body>"
                "<div class='nav'><ul><li><a href='/down/1200251437.jhtml'>下载</a><span>2026-12-07</span></li></ul></div>"
                "<div class='List2'><ul>"
                "<li><a href='/zbgg/1200453198.jhtml'>南方电网变电站设备采购招标公告</a><span>2026-12-07</span></li>"
                "</ul><a href='index_2.jhtml'>下一页</a></div></body></html>"
            ),
            "zbgg-1200453198",
            "https://www.bidding.csg.cn/zbgg/1200453198.jhtml",
            (
                "<html><body><h1>南方电网变电站设备采购招标公告</h1>"
                "<div class='Content'><p>项目编号：CSG-2026-12</p><p>招标人：中国南方电网有限责任公司</p>"
                "<p>预算金额：980万元</p><p>投标截止时间：2026年12月26日 10:00</p></div></body></html>"
            ),
        ),
        (
            ShijiazhuangGgzy,
            shijiazhuang_ggzy_html,
            "construction-tenders",
            (
                "<html><body><ul class='panel-list'>"
                "<li><a href='https://www.sjzsggzyjyzx.org.cn:443/jyxxgczb/208141.jhtml'>石家庄市政管网改造招标公告</a><span>2026.12.07</span></li>"
                "</ul><a href='###' onclick=\"submitFrom('index_2.jhtml')\">下一页</a></body></html>"
            ),
            "jyxxgczb-208141",
            "https://www.sjzsggzyjyzx.org.cn/jyxxgczb/208141.jhtml",
            (
                "<html><body><div class='glo-template__article'><h1>石家庄市政管网改造招标公告</h1>"
                "<div class='content clearfix'><p>项目编号：SJZ-GC-2026-09</p><p>招标人：石家庄市住建局</p>"
                "<p>最高限价：1200万元</p><p>投标截止时间：2026年12月29日 09:30</p></div></div></body></html>"
            ),
        ),
        (
            ChnEnergyBidding,
            chnenergy_bidding_html,
            "goods-tenders",
            (
                "<html><body><ul>"
                "<li>"
                "<a href='/bidweb/001/001002/001002001/20261207/12345678-1234-1234-1234-1234567890ab.html'>[货物]</a>"
                "<a href='/bidweb/001/001002/001002001/20261207/12345678-1234-1234-1234-1234567890ab.html' title='国家能源电厂脱硫设备公开招标公告'>国家能源电厂脱硫设备公开招标公告</a>"
                "</li>"
                "</ul><a href='/bidweb/001/001002/2.html'>下一页</a></body></html>"
            ),
            "001002-12345678-1234-1234-1234-1234567890ab",
            "https://www.chnenergybidding.com.cn/bidweb/001/001002/001002001/20261207/12345678-1234-1234-1234-1234567890ab.html",
            (
                "<html><body><article><h1>国家能源电厂脱硫设备公开招标公告</h1>"
                "<div class='article-info'><p>项目编号：CEZB-2026-305</p><p>招标人：国家能源集团物资有限公司</p>"
                "<p>预算金额：760万元</p><p>投标截止时间：2026年12月30日 09:00</p></div></article></body></html>"
            ),
        ),
    ],
)
def test_soe_and_north_html_list_detail_and_adapter(
    cls, adapter, channel, list_html, expected_key, expected_url, detail_html,
):
    entry = sources.catalog(PACKS)[cls.source_id]
    assert entry.admission == "active"
    handler = entry.declaration.handler
    assert isinstance(handler, cls)

    req = handler.list_request(channel, Window(DAY, DAY), 1)
    assert req.method == "GET"

    page = handler.parse_list(
        channel,
        FetchResponse(200, "text/html", list_html.encode("utf-8"), req.url),
    )
    assert page.has_next is True
    (ref,) = page.refs
    assert ref.source_key == expected_key
    assert ref.source_url == expected_url
    assert ref.published == DAY

    (df,) = handler.detail_fetches(channel, ref)
    detail_bytes = detail_html.encode("utf-8")
    handler.check_detail(FetchResponse(200, "text/html", detail_bytes, df.request.url))

    rendered = adapter(detail_bytes)
    doc = Document(html_to_document(rendered, "snp_01JXYZ000000000000000000S1"))
    extractor = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, extractor.version)
    res = extractor.extract(doc, ctx)
    assert res.facts
    assert res.facts[0]["project_code"]
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []


def test_wave8b2_blocks_403_and_rejects_bad_routes():
    handler = JiangsuGgzy()
    with pytest.raises(SourceBlocked):
        handler.parse_list("works", FetchResponse(403, "text/html", b"Forbidden", handler.origin + handler.list_path))
    shijiazhuang = ShijiazhuangGgzy()
    assert shijiazhuang.detail_address("https://evil.example/jyxxgczb/1.jhtml") is None


def test_china_tender_changes_and_results_channels():
    handler = ChinaTenderSoe()
    res_page = handler.parse_list(
        "results",
        FetchResponse(
            200,
            "text/html",
            (
                "<html><body><div class='List2 Top5'><ul>"
                "<li><a href='/jghw/152730.jhtml'>结果公告样例</a><span>发布时间：2026-12-07</span></li>"
                "</ul></div></body></html>"
            ).encode("utf-8"),
            handler.origin + "/jggg/index.jhtml",
        ),
    )
    assert [r.source_key for r in res_page.refs] == ["jghw-152730"]
    chg_page = handler.parse_list(
        "changes",
        FetchResponse(
            200,
            "text/html",
            (
                "<html><body><div class='List2 Top5'><ul>"
                "<li><a href='/bghw/152731.jhtml'>变更公告样例</a><span>发布时间：2026-12-07</span></li>"
                "</ul></div></body></html>"
            ).encode("utf-8"),
            handler.origin + "/bggg/index.jhtml",
        ),
    )
    assert [r.source_key for r in chg_page.refs] == ["bghw-152731"]


def test_wave9a_zcy_unit_brackets_shanghai_contracts_and_soe_sjz_channels():
    """Wave 9A: bracketed money units without double-multiply, next-block contracts, narrative buyer, pub noise, SJZ spans, SOE award channels."""
    from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
    from miaoqia.sdk.validation import evidence_links

    # 1. Shanghai contract next-block amount + double-multiply guard
    ctr_ex = ContractNoticeExtractor()
    for raw_html, expected_amt in (
        (
            "<html><body><h1>关于打印/复印纸的框架协议合同公告</h1>"
            "<p>一、合同编号：11N00244938920263202</p>"
            "<p>采购人（甲方）： 上海市杨浦区人民政府殷行街道办事处</p>"
            "<p>供应商（乙方）：上海联夏贸易有限公司</p>"
            "<p>2.合同金额（元）：</p><p>470.00</p>"
            "<p>八、合同公告日期： 2026年12月07日</p></body></html>",
            "470",
        ),
        (
            "<html><body><h1>某医院设备采购合同公告</h1>"
            "<p>采购人（甲方）： 上海市某区中心医院</p>"
            "<p>供应商（乙方）：上海医疗科技股份有限公司</p>"
            "<p>合同金额（万元）： 150万元</p>"
            "<p>八、合同公告日期： 2026年12月07日</p></body></html>",
            "1500000",
        ),
    ):
        cdoc = Document(html_to_document(raw_html, "snp_01JXYZ000000000000000000C1"))
        cctx = ExtractionContext(cdoc, f"{ctr_ex.id}@{ctr_ex.version}")
        cres = ctr_ex.extract(cdoc, cctx)
        assert cres.facts and cres.facts[0]["contract"]["amount"]["value"] == expected_amt
        assert validate_extraction(cdoc, cres.facts, cctx.evidence, semantic_validator=validate) == []
        assert set(cctx.evidence) == {ref for _, ref in evidence_links(cres.facts)}

    # 2. Shanghai / Guangxi tender unit-bracketed budgets & control-price prose + no double-multiply
    tnd_ex = TenderNoticeExtractor()
    zcy_tender_html = (
        "<html><body><h1>2027年拆违及应急保障的公开招标公告</h1>"
        "<p>项目编号：310112000261029145665</p>"
        "<p>采购人名称： 上海市闵行区财政局</p>"
        "<p>预算金额（元）： 1454500元（国库资金：1454500元；自筹资金：0元）</p>"
        "<p>最高限价（元）： 包1-1454500.00</p>"
        "<p>预算总金额（万元）： 145.45万元</p>"
        "</body></html>"
    )
    tdoc = Document(html_to_document(zcy_tender_html, "snp_01JXYZ000000000000000000T1"))
    tctx = ExtractionContext(tdoc, f"{tnd_ex.id}@{tnd_ex.version}")
    tres = tnd_ex.extract(tdoc, tctx)
    assert tres.facts
    assert tres.facts[0]["budget"]["value"] == "1454500"
    assert tres.facts[0]["max_price"]["value"] == "1454500"
    assert validate_extraction(tdoc, tres.facts, tctx.evidence, semantic_validator=validate) == []

    # 3. ChnEnergy narrative buyer + 【发布时间：... 阅读次数： 】 + candidates/awards channels
    chn = ChnEnergyBidding()
    assert set(chn.channels) == {"goods-tenders", "engineering-tenders", "candidates", "awards"}
    chn_html = chnenergy_bidding_html(
        "<html><body><article><h1>国家能源集团集中采购公开招标项目招标公告</h1>"
        "<div class='article-info'><p>【发布时间：2026-12-07 13:56:29 阅读次数： 】</p>"
        "<p>本招标项目招标编号为：CEZB260110046，招标人为国能（北京）国际经贸有限公司，资金来源为自筹。</p>"
        "</div></article></body></html>".encode("utf-8")
    )
    chndoc = Document(html_to_document(chn_html, "snp_01JXYZ000000000000000000E2"))
    chnctx = ExtractionContext(chndoc, f"{tnd_ex.id}@{tnd_ex.version}")
    chnres = tnd_ex.extract(chndoc, chnctx)
    assert chnres.facts[0]["buyer"]["name_raw"] == "国能（北京）国际经贸有限公司"
    assert chnres.facts[0]["published_at"]["value"].startswith("2026-12-07T05:56:29Z")
    assert validate_extraction(chndoc, chnres.facts, chnctx.evidence, semantic_validator=validate) == []

    # 4. CSG narrative buyer + 预计采购金额 + results channel & SJZ unwrapped inline span + results channel
    csg = CsgBiddingSoe()
    assert set(csg.channels) == {"tenders", "results"}
    csg_html = csg_bidding_html(
        "<html><body><h1>深圳供电局有限公司第二批次服务框架公开招标招标公告</h1>"
        "<div class='Content'><p>招标人为深圳供电局有限公司，共分7个标的，预计采购金额共3,677.62765万元。</p>"
        "</div></body></html>".encode("utf-8")
    )
    csgdoc = Document(html_to_document(csg_html, "snp_01JXYZ000000000000000000G1"))
    csgctx = ExtractionContext(csgdoc, f"{tnd_ex.id}@{tnd_ex.version}")
    csgres = tnd_ex.extract(csgdoc, csgctx)
    assert csgres.facts[0]["buyer"]["name_raw"] == "深圳供电局有限公司"
    assert csgres.facts[0]["budget"]["value"] == "36776276.5"

    sjz = ShijiazhuangGgzy()
    assert set(sjz.channels) == {"construction-tenders", "construction-results"}
    sjz_rendered = shijiazhuang_ggzy_html(
        "<html><body><div class='glo-template__article'><h1>石家庄市政工程施工招标公告</h1>"
        "<div class='content'><p>建设资金来自<span>自筹</span>，招标人为<span class='is-underline'>\n"
        "  河北体育学院;河北省政府投资项目建设服务中心\n</span>。现进行公开招标。</p>"
        "</div></div></body></html>".encode("utf-8")
    )
    sjzdoc = Document(html_to_document(sjz_rendered, "snp_01JXYZ000000000000000000J1"))
    sjzctx = ExtractionContext(sjzdoc, f"{tnd_ex.id}@{tnd_ex.version}")
    sjzres = tnd_ex.extract(sjzdoc, sjzctx)
    assert sjzres.facts[0]["buyer"]["name_raw"] == "河北体育学院"
    assert validate_extraction(sjzdoc, sjzres.facts, sjzctx.evidence, semantic_validator=validate) == []

    # 5. Evaluator-required adversarial & new-channel coverage:
    # 5a. Trailing breakdown must NOT steal amount when outer uses header_unit; multi-lot sums cleanly; unrelated unit rate does NOT poison valid budget; unit-rate/percent rejected
    from miaoqia_pack_procurement.extractors._common import extract_narrative_buyer, find_labeled_money

    adv_html = (
        "<html><body><h1>多边界金额与负向测试招标公告</h1>"
        "<p>采购人：测试医院</p>"
        "<p>预算金额（万元）：200（国库资金：150万元；自筹资金：50万元）；其中部分单价：20元/平方米</p>"
        "<p>最高限价（元）：包1-1454500.00，包2-500000.00</p>"
        "</body></html>"
    )
    adv_doc = Document(html_to_document(adv_html, "snp_01JXYZ000000000000000000A1"))
    adv_ctx = ExtractionContext(adv_doc, f"{tnd_ex.id}@{tnd_ex.version}")
    adv_res = tnd_ex.extract(adv_doc, adv_ctx)
    assert adv_res.facts[0]["budget"]["value"] == "2000000"
    assert adv_res.facts[0]["max_price"]["value"] == "1954500"
    assert validate_extraction(adv_doc, adv_res.facts, adv_ctx.evidence, semantic_validator=validate) == []

    for neg_line in (
        "<p>最高限价（元）：包1-150元/平方米</p>",
        "<p>预算金额（万元）：150/平方米</p>",
        "<p>预算金额（万元）：150%</p>",
    ):
        ndoc = Document(html_to_document(f"<html><body><h1>负向测试招标公告</h1>{neg_line}</body></html>", "snp_01JXYZ000000000000000000N1"))
        assert find_labeled_money(ndoc, ["最高限价", "预算金额"], allow_multi_lot=True) == (None, None)

    for bad_buyer in ("<p>招标人为详见招标文件</p>", "<p>招标人为本项目</p>"):
        bdoc = Document(html_to_document(f"<html><body><h1>买方负向招标公告</h1>{bad_buyer}</body></html>", "snp_01JXYZ000000000000000000B1"))
        assert extract_narrative_buyer(bdoc) is None

    # 5b. Exercise list_request -> parse_list -> detail_fetches on ALL new channels
    for handler_obj, chan, list_markup, exp_key, exp_url in (
        (
            chn,
            "candidates",
            "<ul><li><a href='/bidweb/001/001006/001006001/20261207/12345678-1234-1234-1234-1234567890ac.html'>候选人公示</a><span>2026-12-07</span></li></ul>",
            "001006-12345678-1234-1234-1234-1234567890ac",
            "https://www.chnenergybidding.com.cn/bidweb/001/001006/001006001/20261207/12345678-1234-1234-1234-1234567890ac.html",
        ),
        (
            chn,
            "awards",
            "<ul><li><a href='/bidweb/001/001007/001007002/20261207/12345678-1234-1234-1234-1234567890ad.html'>中标结果公告</a><span>2026-12-07</span></li></ul>",
            "001007-12345678-1234-1234-1234-1234567890ad",
            "https://www.chnenergybidding.com.cn/bidweb/001/001007/001007002/20261207/12345678-1234-1234-1234-1234567890ad.html",
        ),
        (
            csg,
            "results",
            "<div class='List2'><ul><li><a href='/zbhxrgs/1200453270.jhtml'>广东电网中标公示</a><span>2026-12-07</span></li></ul></div>",
            "zbhxrgs-1200453270",
            "https://www.bidding.csg.cn/zbhxrgs/1200453270.jhtml",
        ),
        (
            sjz,
            "construction-results",
            "<ul class='panel-list'><li><a href='https://www.sjzsggzyjyzx.org.cn:443/jyxxgcgs/208206.jhtml'>石家庄中标结果</a><span>2026-12-07</span></li></ul>",
            "jyxxgcgs-208206",
            "https://www.sjzsggzyjyzx.org.cn/jyxxgcgs/208206.jhtml",
        ),
    ):
        lreq = handler_obj.list_request(chan, Window(DAY, DAY), 1)
        lpage = handler_obj.parse_list(chan, FetchResponse(200, "text/html", list_markup.encode("utf-8"), lreq.url))
        assert [r.source_key for r in lpage.refs] == [exp_key]
        (dfetch,) = handler_obj.detail_fetches(chan, lpage.refs[0])
        assert dfetch.request.url == exp_url


def test_beijing_ggzy_list_pager_and_detail_extraction():
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    entry = sources.catalog(PACKS)[BeijingGgzy.source_id]
    assert entry.admission == "active"
    bj = entry.declaration.handler
    assert isinstance(bj, BeijingGgzy)

    req1 = bj.list_request("gp-awards", Window(DAY, DAY), 1)
    assert urlsplit(req1.url).path == "/jyxxzbjggg/index.html"
    req2 = bj.list_request("gp-awards", Window(DAY, DAY), 2)
    assert urlsplit(req2.url).path == "/jyxxzbjggg/index_2.html"

    list_html = (
        "<html><body>"
        "<ul class='article-listjy2'>"
        "<li><a href='/jyxxzbjggg/20261207/5814846.html'>市级部门对外联系电话云客服系统服务中标公告</a><span>2026-12-07</span></li>"
        "</ul>"
        "<a href='###' onclick=\"location.href=encodeURI('index_2.html');\">下一页</a>"
        "</body></html>"
    ).encode("utf-8")
    page = bj.parse_list("gp-awards", FetchResponse(200, "text/html", list_html, req1.url))
    assert page.has_next is True
    assert page.reported_page == 1
    assert [(r.source_key, r.published) for r in page.refs] == [("jyxxzbjggg-5814846", DAY)]
    (df,) = bj.detail_fetches("gp-awards", page.refs[0])
    assert df.request.url == "https://ggzyfw.beijing.gov.cn/jyxxzbjggg/20261207/5814846.html"

    detail_raw = (
        "<html><body>"
        "<div class='div-title'>\n市级部门对外联系电话云客服系统服务中标公告\n"
        "<br><p>交易项目编号：S110000C005100399002</p></div>"
        "<div class='div-title2'>发布时间：2026-12-07 &nbsp;&nbsp;浏览次数：<span>0</span></div>"
        "<div class='newsCon'>"
        "<style>.lc-table th { width: 180px; }</style>"
        "<script>var x = 1;</script>"
        "<p>一、项目编号：11000026210200177136-XM001</p>"
        "<p>二、项目名称：市级部门对外联系电话云客服系统服务</p>"
        "<p>采购人信息 名称：北京市政务服务和数据管理局</p>"
        "<table><tr><th>供应商名称</th><th>中标金额</th></tr>"
        "<tr><td>中国联合网络通信有限公司北京市分公司</td><td>61万元</td></tr></table>"
        "</div></body></html>"
    ).encode("utf-8")
    bj.check_detail(FetchResponse(200, "text/html", detail_raw, df.request.url))
    rendered = beijing_ggzy_html(detail_raw)
    assert "<h1>市级部门对外联系电话云客服系统服务中标公告</h1>" in rendered
    assert "发布时间：2026-12-07" in rendered
    assert ".lc-table th" not in rendered and "var x = 1" not in rendered

    ex = ResultNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ000000000000000000B9"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "北京市政务服务和数据管理局"
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "中国联合网络通信有限公司北京市分公司"
