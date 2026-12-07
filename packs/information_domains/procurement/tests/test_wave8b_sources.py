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
    ChinaTenderSoe,
    ChnEnergyBidding,
    CsgBiddingSoe,
    ShijiazhuangGgzy,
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
