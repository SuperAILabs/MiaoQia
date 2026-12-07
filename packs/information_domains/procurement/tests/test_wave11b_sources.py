"""Offline unit tests for Wave 11B Fudan University CGGG and Nanjing GGZY adapters."""
from datetime import date
from pathlib import Path

import pytest

from miaoqia.acquisition.api.handlers import FetchResponse, SourceBlocked, Window
from miaoqia.acquisition.application import sources
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.sources.soe_and_north_html import (
    FudanCggg,
    NanjingGgzy,
    fudan_cggg_html,
    nanjing_ggzy_html,
)
from miaoqia_pack_procurement.validation import validate

PACKS = Path(__file__).resolve().parents[3]
DAY = date(2026, 12, 7)


def test_wave11b_fudan_cggg_adapter_and_extraction():
    entry = sources.catalog(PACKS)[FudanCggg.source_id]
    assert entry.admission == "active"
    fd = entry.declaration.handler
    assert isinstance(fd, FudanCggg)

    req1 = fd.list_request("goods-tenders", Window(DAY, DAY), 1)
    assert req1.url == "https://czzx.fudan.edu.cn/hwl/list.htm"
    req2 = fd.list_request("goods-tenders", Window(DAY, DAY), 2)
    assert req2.url == "https://czzx.fudan.edu.cn/hwl/list2.htm"
    assert fd.list_request("single-source", Window(DAY, DAY), 1).url == "https://czzx.fudan.edu.cn/dylyshqgs_39584/list.htm"

    list_html = (
        "<html><body><ul>"
        "<li class='news n1 clearfix'>"
        "<span class='news_title'><a href='/46/df/c39571a804575/page.htm' title='复旦大学高频外科集成电刀系统采购公告'>复旦大学高频外科集成电刀系统采购公告</a></span>"
        "<span class='news_meta'>2026-12-07</span>"
        "</li>"
        "<li class='news n2 clearfix'>"
        "<span class='news_title'><a href='/_redirect?siteId=320&columnId=39571&articleId=803886' title='外部跳转链接应跳过'>外部跳转链接应跳过</a></span>"
        "<span class='news_meta'>2026-12-06</span>"
        "</li>"
        "</ul>"
        "<ul class='wp_paging clearfix'><li class='page_nav'>"
        "<a class='next' href='/hwl/list2.htm'>下一页</a>"
        "</li></ul></body></html>"
    ).encode("utf-8")

    page = fd.parse_list("goods-tenders", FetchResponse(200, "text/html", list_html, req1.url))
    assert page.has_next is True and page.reported_page == 1
    assert [(r.source_key, r.published, r.title) for r in page.refs] == [
        ("c39571a804575", DAY, "复旦大学高频外科集成电刀系统采购公告"),
    ]
    (df,) = fd.detail_fetches("goods-tenders", page.refs[0])
    assert df.request.url == "https://czzx.fudan.edu.cn/46/df/c39571a804575/page.htm"

    detail_html = (
        "<html><body>"
        "<h1 class='arti_title'>复旦大学高频外科集成电刀系统采购公告</h1>"
        "<p class='arti_metas'><span class='arti_update'>发布时间：2026-12-07</span></p>"
        "<div class='wp_articlecontent'>"
        "<style>.x{color:red;}</style><script>var _x=1;</script>"
        "<p>1.项目编号：HW2026120701</p>"
        "<p>2.项目名称：高频外科集成电刀系统</p>"
        "<p>3.预算金额：人民币180.00万元</p>"
        "<p>4.采购人信息 名称：复旦大学</p>"
        "</div></body></html>"
    ).encode("utf-8")
    fd.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = fudan_cggg_html(detail_html)
    assert "<h1>复旦大学高频外科集成电刀系统采购公告</h1>" in rendered
    assert "发布时间：2026-12-07" in rendered
    assert "var _x=1" not in rendered and "color:red" not in rendered

    ex = TenderNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000FD1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "复旦大学"
    assert res.facts[0]["budget"]["value"] == "1800000"

    # Negative guards for fudan-cggg
    assert fd.detail_address("https://czzx.fudan.edu.cn/_redirect?siteId=320&articleId=1") is None
    assert fd.detail_address("https://evil.example/46/df/c39571a804575/page.htm") is None
    with pytest.raises(ValueError):
        fd.check_detail(FetchResponse(200, "text/html", b"<html><body><div class='wp_articlecontent'></div></body></html>", df.request.url))
    with pytest.raises(SourceBlocked):
        fd.parse_list("goods-tenders", FetchResponse(403, "text/html", b"forbidden", req1.url))


def test_wave11b_nanjing_ggzy_adapter_cdata_and_extraction():
    entry = sources.catalog(PACKS)[NanjingGgzy.source_id]
    assert entry.admission == "active"
    nj = entry.declaration.handler
    assert isinstance(nj, NanjingGgzy)

    assert nj.list_request("tenders", Window(DAY, DAY), 1).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067001/067001001/moreinfozfcg.html"
    assert nj.list_request("amendments", Window(DAY, DAY), 1).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067001/067001002/moreinfozfcg.html"
    assert nj.list_request("awards", Window(DAY, DAY), 1).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067002/067002001/moreinfozfcg2.html"
    assert nj.list_request("terminations", Window(DAY, DAY), 1).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067002/067002002/moreinfozfcg2.html"
    assert nj.list_request("contracts", Window(DAY, DAY), 1).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067007/moreinfozfcg3.html"
    assert nj.list_request("tenders", Window(DAY, DAY), 2).url == "https://njggzy.nanjing.gov.cn/njweb/zfcg/067001/067001001/2.html"

    tender_list_html = (
        "<html><body><ul>"
        "<li class='ewb-info-item2 clearfix' onclick=\"window.open('/njweb/zfcg/067001/067001001/20261207/3a24163dd57244079fb11a195d97ce3d.html');\">"
        "<div class='ewb-info-num2'><p title='JSZC-320115-JZCG-G2026-0079' class='ewb-info-top2'>JSZC-320115-JZCG-G2026-0079</p></div>"
        "<div class='ewb-info-num2' style='width:400px;'><p title='南京市江宁中医院医用CT维保服务采购公告' class='ewb-info-top2'>南京市江宁中医院医用CT维保服务采购公告</p></div>"
        "<div class='ewb-info-num2'><p title='江宁分中心' class='ewb-info-top2'>江宁分中心</p></div>"
        "<div class='ewb-info-num2'><p class='ewb-info-top2'></p></div>"
        "<div class='ewb-info-num2'><p class='ewb-info-top2'>2026-12-07</p></div>"
        "</li>"
        "</ul>"
        "<div class='ewb-page'><a onclick=\"tiaoz067001001('/njweb/zfcg/067001/067001001/2.html')\">2</a></div>"
        "</body></html>"
    ).encode("utf-8")
    p_tender = nj.parse_list("tenders", FetchResponse(200, "text/html", tender_list_html, "https://njggzy.nanjing.gov.cn/njweb/zfcg/067001/067001001/moreinfozfcg.html"))
    assert p_tender.has_next is True and p_tender.reported_page == 1
    assert [(r.source_key, r.published, r.title) for r in p_tender.refs] == [
        ("067001-067001001-3a24163dd57244079fb11a195d97ce3d", DAY, "南京市江宁中医院医用CT维保服务采购公告"),
    ]

    # Award page with unclosed <![CDATA[ inside <div class="con"> (live JSZC-synced HTML quirk)
    award_url = "https://njggzy.nanjing.gov.cn/njweb/zfcg/067002/067002001/20261207/cc475bc6b09c4052a0f9b51a385310c9.html"
    award_detail_cdata = (
        "<html><body><div class='article-info'>"
        "<h1>南京市江宁中医院医用CT维保服务中标公告</h1>"
        "<p class='info-sources'>"
        "<span>【信息发布时间：2026-12-07 16:22】</span>"
        "<span>【<a href='javascript:window.print();'>我要打印</a>】</span>"
        "<span>【来源：南京市公共资源交易中心】</span>"
        "</p>"
        "<div class='con'><![CDATA["
        "<p>一、项目编号：JSZC-320100-JZCG-G2026-0426</p>"
        "<p>二、项目名称：南京市江宁中医院医用CT维保服务</p>"
        "<p>三、中标（成交）信息</p>"
        "<p>供应商名称：南京某医疗科技有限公司</p>"
        "<p>中标（成交）金额：125.5万元</p>"
        "<p>四、凡对本次公告内容提出询问，请按以下方式联系。</p>"
        "<p>1.采购人信息</p>"
        "<p>名称：南京市江宁中医院</p>"
        "</div></div></body></html>"
    ).encode("utf-8")
    nj.check_detail(FetchResponse(200, "text/html", award_detail_cdata, award_url))
    rendered = nanjing_ggzy_html(award_detail_cdata)
    assert "南京市江宁中医院医用CT维保服务中标公告" in rendered
    assert "我要打印" not in rendered
    assert "<![CDATA[" not in rendered
    assert "南京某医疗科技有限公司" in rendered

    ex_res = ResultNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000NJ1"))
    ctx = ExtractionContext(doc, f"{ex_res.id}@{ex_res.version}")
    res = ex_res.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "南京市江宁中医院"
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "南京某医疗科技有限公司"

    # Negative guards for nanjing-ggzy (including non-zfcg JS routes)
    assert nj.detail_address("https://njggzy.nanjing.gov.cn/njweb/fjsz/068001/20261207/3a24163dd57244079fb11a195d97ce3d.html") is None
    assert nj.detail_address("https://evil.example/njweb/zfcg/067001/067001001/20261207/3a24163dd57244079fb11a195d97ce3d.html") is None
    with pytest.raises(ValueError):
        nj.check_detail(FetchResponse(200, "text/html", b"<html><body><div class='article-info'></div></body></html>", award_url))
    with pytest.raises(SourceBlocked):
        nj.check_detail(FetchResponse(403, "text/html", b"denied", award_url))
