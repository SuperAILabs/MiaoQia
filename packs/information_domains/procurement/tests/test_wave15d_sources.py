"""Wave 15D tests for HebeiCcgp source handler, dual detail templates, region fallback, and backfill depth."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from miaoqia.acquisition.api.handlers import FetchResponse, Window
from miaoqia.domain_intelligence.domain.notice_projection import effective_region_code
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document as prod_html
from miaoqia.sdk.validation import evidence_links, validate_extraction
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.sources.soe_and_north_html import HebeiCcgp, hebei_ccgp_html
from miaoqia_pack_procurement.validation import validate as procurement_validate

REPO = Path(__file__).resolve().parents[4]
TODAY = Window(date(2026, 12, 10), date(2026, 12, 10))


def test_hebei_ccgp_list_pagination_and_relative_links():
    h = HebeiCcgp()
    assert h.channels == ("tenders", "awards", "amendments", "terminations", "contracts")
    req1 = h.list_request("tenders", TODAY, 1)
    req3 = h.list_request("awards", TODAY, 3)
    assert req1.url == "https://www.ccgp-hebei.gov.cn/province/cggg/zbgg/index.html"
    assert req3.url == "https://www.ccgp-hebei.gov.cn/province/cggg/zhbgg/index_2.html"

    list_html = """
    <html><body>
      <div class="list-item">
        <div class="singleLine"><a href="./202612/t20261210_2466314.html" title="河北省儿童医院信息基础架构运维服务项目公告">河北省儿童医院信息基础架构运维服务项目公告</a></div>
        <div class="list-item-meta-content"><span class="list-item-meta">2026-12-10</span></div>
      </div>
      <div class="list-item">
        <div class="singleLine"><a href="../../../sjz/sjz_xls/cggg/zhbggAAAA/202612/t20261210_2466316.html" title="石家庄某运维项目竞争性磋商中标公告">石家庄某运维项目竞争性磋商中标公告</a></div>
        <div class="list-item-meta-content"><span class="list-item-meta">2026-12-10</span></div>
      </div>
      <script>const paginationHtml = createPageHTML(10, 0, "index", "html");</script>
    </body></html>
    """
    p1 = h.parse_list(
        "tenders",
        FetchResponse(200, "text/html", list_html.encode("utf-8"), req1.url),
    )
    assert p1.has_next is True
    assert p1.reported_page == 1
    assert len(p1.refs) == 2
    assert p1.refs[0].source_key == "t20261210_2466314"
    assert p1.refs[0].source_url == "https://www.ccgp-hebei.gov.cn/province/cggg/zbgg/202612/t20261210_2466314.html"
    assert p1.refs[1].source_key == "t20261210_2466316"
    assert p1.refs[1].source_url == "https://www.ccgp-hebei.gov.cn/sjz/sjz_xls/cggg/zhbggAAAA/202612/t20261210_2466316.html"

    (dfetch,) = h.detail_fetches("tenders", p1.refs[0])
    assert dfetch.artifact_key == "t20261210_2466314"
    assert dfetch.request.url == p1.refs[0].source_url

    last_html = list_html.replace("createPageHTML(10, 0", "createPageHTML(10, 9")
    p10 = h.parse_list(
        "tenders",
        FetchResponse(200, "text/html", last_html.encode("utf-8"), "https://www.ccgp-hebei.gov.cn/province/cggg/zbgg/index_9.html"),
    )
    assert p10.has_next is False
    assert p10.reported_page == 10


def test_hebei_ccgp_txt7_tender_detail_and_extractor():
    h = HebeiCcgp()
    raw = """
    <html>
    <head>
      <meta name="ArticleTitle" content="河北省儿童医院信息基础架构运维服务项目公开招标公告">
      <meta name="PubDate" content="2026-12-10">
    </head>
    <body>
      <table>
        <tr><td align="center" class="txt7">发布时间：<span>2026-12-10</span></td></tr>
        <tr><td><span class="txt7">
          采购项目编号：<span>Z130000263393</span><br />
          采购人名称：<span>河北省儿童医院</span><br />
          采购人地址：<span>石家庄市建华南大街133号</span><br />
          采购人联系方式：<span>柴秀花 0311-85911497</span><br />
          采购代理机构名称：<span>河北省公共资源交易中心</span><br />
          采购方式：公开招标<br />
          预算金额：<span>1500000</span>元<br />
          采购需求：信息基础架构运维服务一项。<br />
          投标截止时间：2026年12月31日09点00分（北京时间）。<br />
        </span></td></tr>
      </table>
    </body>
    </html>
    """.encode("utf-8")
    url = "https://www.ccgp-hebei.gov.cn/province/cggg/zbgg/202612/t20261210_2466314.html"
    h.check_detail(FetchResponse(200, "text/html", raw, url))
    cleaned_html = hebei_ccgp_html(raw)
    doc = Document(prod_html(cleaned_html, "snp_" + "h" * 26))
    tex = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, f"{tex.id}@{tex.version}")
    res = tex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    fact = res.facts[0]
    assert fact["buyer"]["name_raw"] == "河北省儿童医院"
    assert fact["project_code"]["value"] == "Z130000263393"
    assert fact["budget"]["value"] == "1500000"


def test_hebei_ccgp_v2020_announcement_data_award_detail_and_extractor():
    h = HebeiCcgp()
    raw = """
    <html>
    <head>
      <meta name="ArticleTitle" content="河北省数据和政务服务局本级信息化平台运维项目2包中标结果公告">
      <meta name="PubDate" content="2026-12-10">
    </head>
    <body>
      <div id="dynamic-content"></div>
      <script>
      const announcementData = {
        type: "中标公告",
        baseInfo: {
          docTitle: `河北省数据和政务服务局本级信息化平台运维项目2包中标结果公告`,
          projectCode: "HB2026118120010001",
          projectName: `信息化平台运维项目`,
          docRelTime: "2026-12-10"
        },
        bidWinningAnnouncement: {
          ANNCVERSION: `V2020`,
          PURCHASEWAY: `公开招标`,
          AGENCYFULLNAME: `河北省公共资源交易中心`,
          PROCUREMENTCODE: `Z130000263192`,
          PurchaserName: `河北省数据和政务服务局本级`,
          PurchaserAddr: `石家庄市石清路9号`,
          PurchaseContactTel: `0311-66635595`,
          AgencyContactTel: `0311-66635087`,
          DOCTITLE: `河北省数据和政务服务局本级信息化平台运维项目2包中标结果公告`,
          ANNCTIME: `2026-12-10`,
          PurchaserName2020: `河北省数据和政务服务局本级`
        },
        content: `详见招标文件#detail#C#_@_@B#_@_@91130104556097960F#_@_@河北赛克普泰计算机咨询服务有限公司#_@_@石家庄桥西区友谊南大街46号#_@_@信息化平台运维服务#_@_@null#_@_@#_@_@#_@_@null#_@_@1279500#_@_@null#_@_@符合要求#_@_@null#_@_@null#_@_@null#_@_@null#_@_@null#_@_@null#_@_@null#_@_@1年#_@_@河北省数据和政务服务局#_@_@合格#_@_@null#_@_@null#_@_@0#_@_@95.217#_@_@信息化平台运维项目-2包#_@_@62285#_@_@#filename#abc#_#pdf#_#123@_@`
      };
      </script>
    </body>
    </html>
    """.encode("utf-8")
    url = "https://www.ccgp-hebei.gov.cn/province/cggg/zhbgg/202612/t20261210_2466318.html"
    h.check_detail(FetchResponse(200, "text/html", raw, url))
    cleaned_html = hebei_ccgp_html(raw)
    doc = Document(prod_html(cleaned_html, "snp_" + "a" * 26))
    rex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{rex.id}@{rex.version}")
    res = rex.extract(doc, ctx)
    assert not validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=procurement_validate)
    assert set(ctx.evidence) == {ref for _, ref in evidence_links(res.facts)}
    fact = res.facts[0]
    assert fact["buyer"]["name_raw"] == "河北省数据和政务服务局本级"
    win = fact["lots"][0]["bid_results"][0]
    assert win["bidder"]["name_raw"] == "河北赛克普泰计算机咨询服务有限公司"
    assert win["bidder"]["uscc"] == "91130104556097960F"
    assert win["price"]["value"] == "1279500"


def test_hebei_ccgp_fails_closed_on_empty_or_stub_html():
    h = HebeiCcgp()
    url = "https://www.ccgp-hebei.gov.cn/province/cggg/zbgg/202612/t20261210_2466314.html"
    stub = b"<html><body><div id='dynamic-content'></div><span class='txt7'>short</span></body></html>"
    with pytest.raises(ValueError, match="missing hebei-ccgp"):
        h.check_detail(FetchResponse(200, "text/html", stub, url))
    with pytest.raises(ValueError, match="missing hebei-ccgp"):
        hebei_ccgp_html(stub)


def test_wave15d_region_fallback_and_thin_province_backfill_config():
    assert effective_region_code({"rights_tags": ["public:hebei-ccgp"]}) == "130000"

    raw_sources = yaml.safe_load((REPO / "packs/information_domains/procurement/sources.yaml").read_text(encoding="utf-8"))
    by_id = {s["source_id"]: s for s in raw_sources["sources"]}
    assert by_id["hebei-ccgp"]["admission"] == "active"
    assert by_id["hebei-ccgp"]["schedule"]["backfill_max_pages"] == 10
    assert by_id["zhejiang-ggzy"]["admission"] == "active"
    assert by_id["zhejiang-ggzy"]["schedule"]["backfill_max_pages"] == 20
    for sid, min_backfill in (
        ("guangzhou-ggzy", 30),
        ("shenzhen-ggzy", 20),
        ("yantai-ggzy", 30),
        ("zhangzhou-ggzy", 25),
        ("sanming-ggzy", 25),
        ("zhejiang-government-procurement", 40),
        ("shanghai-government-procurement", 40),
        ("fudan-cggg", 15),
        ("shijiazhuang-ggzy-construction", 15),
        ("beijing-ggzy", 35),
        ("beijing-ccgp", 35),
        ("wuhan-ggzy", 10),
        ("jiangsu-ggzy-construction", 25),
        ("nanjing-ggzy", 30),
        ("sichuan-ggzy-construction", 25),
        ("hunan-government-procurement", 15),
        ("shanxi-government-procurement", 20),
        ("guizhou-government-procurement", 20),
    ):
        assert by_id[sid]["schedule"]["backfill_max_pages"] == min_backfill
