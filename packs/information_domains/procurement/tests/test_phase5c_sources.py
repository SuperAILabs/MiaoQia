"""Offline unit tests for Phase 5C municipal procurement adapters (Guangzhou, Yantai, Zhangzhou, Sanming, Wuhan)."""
from datetime import date
import json
from pathlib import Path

import pytest

from miaoqia.acquisition.api.handlers import FetchResponse, SourceBlocked, Window
from miaoqia.acquisition.application import sources
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.sources.jiangsu_epoint import (
    GuangzhouGgzy,
    YantaiGgzy,
    ZhangzhouGgzy,
    guangzhou_ggzy_html,
    yantai_ggzy_html,
    zhangzhou_ggzy_html,
)
from miaoqia_pack_procurement.sources.soe_and_north_html import (
    SanmingGgzy,
    WuhanGgzy,
    sanming_ggzy_html,
    wuhan_ggzy_html,
)
from miaoqia_pack_procurement.validation import validate

PACKS = Path(__file__).resolve().parents[3]
DAY = date(2026, 12, 9)


def test_phase5c_guangzhou_ggzy_adapter_and_extraction():
    entry = sources.catalog(PACKS)[GuangzhouGgzy.source_id]
    assert entry.admission == "active"
    gz = entry.declaration.handler
    assert isinstance(gz, GuangzhouGgzy)

    req_tender = gz.list_request("works-tenders", Window(DAY, DAY), 1)
    body_tender = json.loads(req_tender.json_body)
    assert body_tender["cnum"] == "002"
    assert {"fieldName": "jsgcggfl", "equal": "01"} in [
        {"fieldName": c["fieldName"], "equal": c["equal"]} for c in body_tender["condition"]
    ]

    req_gp = gz.list_request("gov-procurement", Window(DAY, DAY), 1)
    wrapped = {
        "code": 200,
        "content": json.dumps({
            "result": {
                "totalcount": 1,
                "records": [{
                    "title": "广州市高快速路监测项目中标结果公告",
                    "categorynum": "002002001003",
                    "webdate": "2026-12-09 10:00:00",
                    "linkurl": "/jyfw/002002/002002001/002002001003/20261209/66bea6bf-6724-4142-a159-95eb62220ff8.html",
                }],
            }
        }),
    }
    page = gz.parse_list("gov-procurement", FetchResponse(200, "application/json", json.dumps(wrapped).encode("utf-8"), req_gp.url))
    assert page.has_next is False
    assert [(r.source_key, r.published, r.title) for r in page.refs] == [
        ("66bea6bf-6724-4142-a159-95eb62220ff8", DAY, "广州市高快速路监测项目中标结果公告"),
    ]
    (df,) = gz.detail_fetches("gov-procurement", page.refs[0])
    assert df.request.url == "https://ywtb.gzggzy.cn/jyfw/002002/002002001/002002001003/20261209/66bea6bf-6724-4142-a159-95eb62220ff8.html"

    detail_html = (
        "<html><body>"
        "<div class='progress'><h3 class='progress-head-title'>忽略头部</h3></div>"
        "<h3 class='article-title'>广州市高快速路监测项目【电子标】结果公告</h3>"
        "<div class='article-sources'><p>发布时间：<span>2026-12-09 10:00</span></p></div>"
        "<div class='article-info' id='article-info'>"
        "<div class='article-file'>相关附件：</div>"
        "<p>一、项目编号：GZ2026120901</p>"
        "<p>二、项目名称：广州市高快速路监测项目</p>"
        "<p>三、中标（成交）信息</p>"
        "<p>供应商名称：广州市交通数智科技有限公司</p>"
        "<p>中标（成交）金额：679000.00元</p>"
        "<p>四、采购人信息</p>"
        "<p>名称：广州市交通运输局</p>"
        "</div></body></html>"
    ).encode("utf-8")
    gz.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = guangzhou_ggzy_html(detail_html)
    assert "<h1>广州市高快速路监测项目【电子标】结果公告</h1>" in rendered
    assert "发布时间：2026-12-09 10:00" in rendered
    assert "相关附件" not in rendered

    ex = ResultNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000GZ1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "广州市交通运输局"
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "广州市交通数智科技有限公司"

    assert gz.detail_address("https://evil.example/jyfw/002002/002002001/20261209/66bea6bf-6724-4142-a159-95eb62220ff8.html") is None
    with pytest.raises(ValueError):
        gz.check_detail(FetchResponse(200, "text/html", b"<html><body><div class='article-info'></div></body></html>", df.request.url))
    with pytest.raises(SourceBlocked):
        gz.parse_list("gov-procurement", FetchResponse(403, "text/html", b"denied", req_gp.url))


def test_phase5c_yantai_ggzy_adapter_and_extraction():
    entry = sources.catalog(PACKS)[YantaiGgzy.source_id]
    assert entry.admission == "active"
    yt = entry.declaration.handler
    assert isinstance(yt, YantaiGgzy)

    req = yt.list_request("gp-awards", Window(DAY, DAY), 1)
    payload = json.loads(req.json_body)
    assert payload["cnum"] == "001" and payload["condition"][0]["equal"] == "003002004"

    wrapped = {
        "code": 200,
        "content": json.dumps({
            "result": {
                "totalcount": 1,
                "records": [{
                    "title": "栖霞市林业局灭火设备成交公告",
                    "categorynum": "003002004",
                    "webdate": "2026-12-09 11:03:53",
                    "linkurl": "/jyxx/003002/003002004/20261209/1fc0b61a-3e2b-41e8-842c-2044705ac967.html",
                }],
            }
        }),
    }
    page = yt.parse_list("gp-awards", FetchResponse(200, "application/json", json.dumps(wrapped).encode("utf-8"), req.url))
    assert page.refs[0].source_key == "1fc0b61a-3e2b-41e8-842c-2044705ac967"
    (df,) = yt.detail_fetches("gp-awards", page.refs[0])

    detail_html = (
        "<html><body><div class='com-detail-content'>"
        "<h2 class='title-txt'>栖霞市林业局灭火设备采购项目（预采购）成交公告</h2>"
        "<div class='sub-title'><p>发布时间：2026-12-09</p></div>"
        "<div class='stage'>已完成 未完成 选中环节</div>"
        "<div class='txt-content'>"
        "<h2>公开招标公告（预采购）</h2>"
        "<p>项目概况</p>"
        "<p>一、项目编号：SDGP370686000202602000050</p>"
        "<p>二、项目名称：栖霞市林业局灭火设备采购项目</p>"
        "<p>三、成交信息</p>"
        "<p>供应商名称：烟台金弘设备有限公司</p>"
        "<p>中标（成交）金额：88.5万元</p>"
        "<p>四、采购人信息 名称：栖霞市林业局</p>"
        "</div></div></body></html>"
    ).encode("utf-8")
    yt.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = yantai_ggzy_html(detail_html)
    assert "选中环节" not in rendered
    assert "发布时间：2026-12-09" in rendered
    assert "<body><h1>栖霞市林业局灭火设备采购项目（预采购）成交公告</h1>" in rendered

    ex = ResultNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000YT1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "栖霞市林业局"
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "烟台金弘设备有限公司"

    with pytest.raises(SourceBlocked):
        yt.check_detail(FetchResponse(403, "text/html", b"denied", df.request.url))


def test_phase5c_zhangzhou_ggzy_adapter_and_extraction():
    entry = sources.catalog(PACKS)[ZhangzhouGgzy.source_id]
    assert entry.admission == "active"
    zz = entry.declaration.handler
    assert isinstance(zz, ZhangzhouGgzy)

    req = zz.list_request("works-tenders", Window(DAY, DAY), 1)
    raw = {
        "result": {
            "totalcount": 1,
            "records": [{
                "title": "漳州市长泰区排水防涝工程招标公告",
                "categorynum": "001001001",
                "webdate": "2026-12-09 10:00:00",
                "linkurl": "/gcxx/001001/001001001/20261209/e1180afc-30c8-4cc5-893c-4eab7c3f97e1.html",
            }],
        }
    }
    page = zz.parse_list("works-tenders", FetchResponse(200, "application/json", json.dumps(raw).encode("utf-8"), req.url))
    (df,) = zz.detail_fetches("works-tenders", page.refs[0])

    detail_html = (
        "<html><body>"
        "<div class='meta'><p>信息来源：发布时间：2026-12-09</p></div>"
        "<div class='content-main clearfix' id='infoContentM'>"
        "<div class='link'><div class='link-info'>招标公告 招标答疑</div></div>"
        "<div class='chain'><h3>区块链已存证</h3></div>"
        "<h3 class='title'>漳州市长泰区排水防涝工程</h3>"
        "<h2>漳州市长泰区排水防涝工程招标公告</h2>"
        "<p>1. 项目编号：E3506250601100101001</p>"
        "<p>2. 概算总投资为4733.41万元，招标人为福建富达城市发展集团有限公司，招标代理单位为某代理公司。</p>"
        "<p>3. 控制价（即最高投标限价，下同）：同预算审核价 56428154.00 元（含暂列金 2680000.00 元）</p>"
        "</div></body></html>"
    ).encode("utf-8")
    zz.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = zhangzhou_ggzy_html(detail_html)
    assert "区块链已存证" not in rendered and "招标答疑" not in rendered
    assert "发布时间：2026-12-09" in rendered

    ex = TenderNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000ZZ1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "福建富达城市发展集团有限公司"
    assert res.facts[0]["max_price"]["value"] == "56428154"


def test_phase5c_sanming_ggzy_adapter_and_extraction():
    entry = sources.catalog(PACKS)[SanmingGgzy.source_id]
    assert entry.admission == "active"
    sm = entry.declaration.handler
    assert isinstance(sm, SanmingGgzy)

    assert sm.list_request("gp-tenders", Window(DAY, DAY), 1).url == "https://smggzy.sm.gov.cn/smwz/jyxx/022002/022002001/"
    assert sm.list_request("gp-tenders", Window(DAY, DAY), 2).url == "https://smggzy.sm.gov.cn/smwz/jyxx/022002/022002001/?Paging=2"

    list_html = (
        "<html><body><ul class='ewb-notice-items'>"
        "<li class='clearfix'>"
        "<a href='/smwz/InfoDetail/?InfoID=cfb3c64a-5d51-4c1e-a2c1-463f99ab9454&CategoryNum=022002001' class='l'>"
        "三明市直公务车辆维保采购招标公告</a>"
        "<span class='r ewb-ndate'>2026-12-09</span>"
        "</li>"
        "</ul>"
        "<ul class='ewb-page-items'><li class='ewb-page-li page'>"
        "<a onclick=\"ShowAjaxNewPage(window.location.pathname,'categorypagingcontent',2)\">2</a>"
        "</li></ul></body></html>"
    ).encode("utf-8")
    page = sm.parse_list("gp-tenders", FetchResponse(200, "text/html", list_html, "https://smggzy.sm.gov.cn/smwz/jyxx/022002/022002001/"))
    assert page.has_next is True and page.reported_page == 1
    assert page.refs[0].source_key == "cfb3c64a-5d51-4c1e-a2c1-463f99ab9454"
    (df,) = sm.detail_fetches("gp-tenders", page.refs[0])
    assert df.request.url == "https://smggzy.sm.gov.cn/smwz/InfoDetail/?InfoID=cfb3c64a-5d51-4c1e-a2c1-463f99ab9454&CategoryNum=022002001"

    detail_html = (
        "<html><body><div class='ewb-show-info'>"
        "<div class='ewb-show-title'>三明市直公务车辆维保采购征集公告【发布时间：2026-12-09 10:00:00】</div>"
        "<iframe src='/smwz/showinfo/cqcj.aspx?infoid=1'></iframe>"
        "<div class='ewb-show-sub'>【信息时间：2026-12-09】</div>"
        "<div class='ewb-show-con' id='mainContent'>"
        "<h2>招标公告</h2>"
        "<p>项目编号：[350401]SMCG[GK]2026001</p>"
        "<p>预算金额：240.00万元</p>"
        "<p>采购人信息 名称：三明市机关事务管理局</p>"
        "</div></div></body></html>"
    ).encode("utf-8")
    sm.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = sanming_ggzy_html(detail_html)
    assert rendered.startswith("<html><body><h1>三明市直公务车辆维保采购征集公告</h1>")
    assert "发布时间：2026-12-09" in rendered

    ex = TenderNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000SM1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["title"]["value"] == "三明市直公务车辆维保采购征集公告"
    assert res.facts[0]["buyer"]["name_raw"] == "三明市机关事务管理局"
    assert res.facts[0]["budget"]["value"] == "2400000"

    assert sm.detail_address("https://smggzy.sm.gov.cn/smwz/InfoDetail/?InfoID=bad&CategoryNum=999") is None
    with pytest.raises(SourceBlocked):
        sm.check_detail(FetchResponse(403, "text/html", b"denied", df.request.url))


def test_phase5c_wuhan_ggzy_adapter_and_extraction():
    entry = sources.catalog(PACKS)[WuhanGgzy.source_id]
    assert entry.admission == "active"
    wh = entry.declaration.handler
    assert isinstance(wh, WuhanGgzy)

    assert wh.list_request("gp-awards", Window(DAY, DAY), 1).url == "https://ggzyfw.wuhan.gov.cn/whggzy/jygkzbgg/index.jhtml"
    assert wh.list_request("gp-awards", Window(DAY, DAY), 2).url == "https://ggzyfw.wuhan.gov.cn/whggzy/jygkzbgg/index_2.jhtml"

    list_html = (
        "<html><body><ul>"
        "<li onclick=\"window.location='http://ggzyfw.wuhan.gov.cn:80/whggzy/jygkzbgg/1049255.jhtml'\">"
        "<p class='name'><span></span>武<span>汉</span>市中心医院医疗信息化项目中标结果公告</p>"
        "<div class='detail'><p><span>发布时间：</span><span>2026-12-09</span></p></div>"
        "</li></ul>"
        "<ul class='pages-list'><li><a onclick=\"location.href='index_2.jhtml'\">下一页</a></li></ul>"
        "</body></html>"
    ).encode("utf-8")
    page = wh.parse_list("gp-awards", FetchResponse(200, "text/html", list_html, "https://ggzyfw.wuhan.gov.cn/whggzy/jygkzbgg/index.jhtml"))
    assert page.has_next is True and page.reported_page == 1
    assert [(r.source_key, r.published, r.title) for r in page.refs] == [
        ("jygkzbgg-1049255", DAY, "武汉市中心医院医疗信息化项目中标结果公告"),
    ]
    (df,) = wh.detail_fetches("gp-awards", page.refs[0])
    assert df.request.url == "https://ggzyfw.wuhan.gov.cn/whggzy/jygkzbgg/1049255.jhtml"

    detail_html = (
        "<html><body><div class='report-text'>"
        "<div class='title'>"
        "<p class='main'>武汉市中心医院医疗信息化项目中标（成交）结果公告1标段</p>"
        "<p class='details1'><span>发布时间：2026-12-09 15:01:56</span></p>"
        "</div>"
        "<div class='body' id='body'>"
        "<div class='div-title2'><span>首次公告时间：2026-12-09</span><a href='https://www.whzfcgxt.cn/'>原文链接地址</a></div>"
        "<div class='div-article2'><table class='gycq-table'><tr><td>"
        "一、项目编号：HBT-2026-1049255 三、项目名称：医疗信息化建设项目 "
        "四、中标（成交）信息 包1: 供应商名称：武汉卫宁数字医疗有限公司 "
        "中标（成交）金额：¥328.00万元 "
        "十一、凡对本次公告内容提出询问，请按以下方式联系 1、采购人信息 名\xa0称：武汉市中心医院 地\xa0址：武汉市"
        "上一篇：某某公告 下一篇：某某公告"
        "</td></tr></table></div></div></div></body></html>"
    ).encode("utf-8")
    wh.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    rendered = wuhan_ggzy_html(detail_html)
    assert "<h1>武汉市中心医院医疗信息化项目中标（成交）结果公告1标段</h1>" in rendered
    assert "发布时间：2026-12-09 15:01:56" in rendered
    assert "原文链接地址" not in rendered

    ex = ResultNoticeExtractor()
    doc = Document(html_to_document(rendered, "snp_01JXYZ00000000000000000WH1"))
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["buyer"]["name_raw"] == "武汉市中心医院"
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "武汉卫宁数字医疗有限公司"
    assert res.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "3280000"

    # Glued live-style Wuhan flat <td> prose for both tender and award
    glued_tender_html = (
        "<html><body><div class='report-text'>"
        "<div class='title'><p class='main'>武汉市招生考试办公室技术支持服务项目公开招标公告</p>"
        "<p class='details1'><span>发布时间：2026-12-08 21:15:46</span></p></div>"
        "<div class='body' id='body'><div class='div-article2'><table class='gycq-table'><tr><td>"
        "一、项目基本情况 1. 项目编号：HBT-204126005-2682882. 采购计划备案号：420100-2026-05433"
        "3. 项目名称：技术支持服务项目 4. 采购方式：公开招标 5. 预算金额（万元）：115"
        "6. 最高限价（万元）：1157. 采购需求：详见附件。七、对本次招标提出询问，请按以下方式联系"
        "1. 采购人信息名称：武汉市招生考试办公室 地址：江岸区高雄路153号 联系方式：027-85658962"
        "</td></tr></table></div></div></div></body></html>"
    ).encode("utf-8")
    wh_t_rendered = wuhan_ggzy_html(glued_tender_html)
    ex_t = TenderNoticeExtractor()
    doc_t = Document(html_to_document(wh_t_rendered, "snp_01JXYZ00000000000000000WH2"))
    ctx_t = ExtractionContext(doc_t, f"{ex_t.id}@{ex_t.version}")
    res_t = ex_t.extract(doc_t, ctx_t)
    assert validate_extraction(doc_t, res_t.facts, ctx_t.evidence, semantic_validator=validate) == []
    assert res_t.facts[0]["buyer"]["name_raw"] == "武汉市招生考试办公室"
    assert res_t.facts[0]["budget"]["value"] == "1150000"
    assert res_t.facts[0]["max_price"]["value"] == "1150000"

    glued_award_html = (
        "<html><body><div class='report-text'>"
        "<div class='title'><p class='main'>2027年儿童食品采购中标（成交）结果公告1标段</p>"
        "<p class='details1'><span>发布时间：2026-12-08 20:25:27</span></p></div>"
        "<div class='body' id='body'><div class='div-article2'><table class='gycq-table'><tr><td>"
        "一、项目编号SZZC-2026-0474三、项目名称2027年儿童食品采购"
        "四、中标（成交）信息包1:供应商名称：好来客食品集团有限公司供应商地址：佛山市"
        "中标（成交）金额：¥328.00万元综合评分法:96.62分"
        "十一、凡对本次公告内容提出询问，请按以下方式联系"
        "1、采购人信息名\xa0\xa0\xa0称：武汉市儿童福利院 地\xa0\xa0\xa0址：武昌区 联系方式：027-88878200"
        "</td></tr></table></div></div></div></body></html>"
    ).encode("utf-8")
    wh_a_rendered = wuhan_ggzy_html(glued_award_html)
    doc_a = Document(html_to_document(wh_a_rendered, "snp_01JXYZ00000000000000000WH3"))
    ctx_a = ExtractionContext(doc_a, f"{ex.id}@{ex.version}")
    res_a = ex.extract(doc_a, ctx_a)
    assert validate_extraction(doc_a, res_a.facts, ctx_a.evidence, semantic_validator=validate) == []
    assert res_a.facts[0]["buyer"]["name_raw"] == "武汉市儿童福利院"
    assert res_a.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "好来客食品集团有限公司"
    assert res_a.facts[0]["lots"][0]["bid_results"][0]["price"]["value"] == "3280000"

    assert wh.detail_address("https://evil.example/whggzy/jygkzbgg/1049255.jhtml") is None
    with pytest.raises(SourceBlocked):
        wh.parse_list("gp-awards", FetchResponse(403, "text/html", b"denied", "https://ggzyfw.wuhan.gov.cn/whggzy/jygkzbgg/index.jhtml"))


def test_phase5c_title_and_untyped_heading_fallbacks():
    from miaoqia_pack_procurement.extractors.notice_title import classify_title_text

    assert classify_title_text("关于某生态示范带项目施工总承包项目延期开标公告") == "amendment"
    assert classify_title_text("某市政工程施工答疑纪要（2）") == "amendment"
    assert classify_title_text("某办公大楼升级改造工程补充公告（二）") == "amendment"
    assert classify_title_text("瑞梅铁路甲供物资招标（1包件 工程汽车等 WZ-2026-87）公告【电子标】") == "tender"
    assert classify_title_text("烟台市蓬莱区大数据服务中心电子政务云平台服务单一来源采购公示") == "tender"
    assert classify_title_text("烟台文化旅游职业学院大学生宿舍管理服务外包项目公开招标公告（预采购项目）") == "tender"
    assert classify_title_text("施工招标公告") == "tender_marker"

    # Untitled heading + body TENDER_MARK after block 0 (`mark > 0` fallback in TenderNoticeExtractor)
    zz_untyped = (
        "<html><body><div class='content'>"
        "<h2>6. 发布公告的媒介</h2>"
        "<h3 class='title'>漳浦县和美乡村建设项目勘察设计</h3>"
        "<div class='content-main'><h2>施工招标公告</h2><p>1.招标条件</p>"
        "<p>招标人为漳浦县某建设发展有限公司。</p></div></div></body></html>"
    ).encode("utf-8")
    zz_doc = Document(html_to_document(zhangzhou_ggzy_html(zz_untyped), "snp_01JXYZ0000000000000000ZZ9"))
    ex = TenderNoticeExtractor()
    assert ex.applies(zz_doc, {}) is True
    res = ex.extract(zz_doc, ExtractionContext(zz_doc, f"{ex.id}@{ex.version}"))
    assert res.facts[0]["title"]["value"] == "漳浦县和美乡村建设项目勘察设计"
    assert res.facts[0]["buyer"]["name_raw"] == "漳浦县某建设发展有限公司"

    sm_untyped = (
        "<html><body><div class='ewb-show-info'>"
        "<div class='ewb-show-title'>三明市农用地土壤重金属污染溯源项目</div>"
        "<div class='ewb-show-sub'>发布时间：2026-12-03</div>"
        "<div class='ewb-show-con' id='mainContent'><p>项目概况</p>"
        "<p>受三明市生态环境局委托，对某项目组织公开招标，潜在投标人应获取招标文件。</p>"
        "<p>预算金额：120万元</p></div></div></body></html>"
    ).encode("utf-8")
    sm_doc = Document(html_to_document(sanming_ggzy_html(sm_untyped), "snp_01JXYZ0000000000000000SM9"))
    assert ex.applies(sm_doc, {}) is True
    res_sm = ex.extract(sm_doc, ExtractionContext(sm_doc, f"{ex.id}@{ex.version}"))
    assert res_sm.facts[0]["title"]["value"] == "三明市农用地土壤重金属污染溯源项目"
    assert res_sm.facts[0]["buyer"]["name_raw"] == "三明市生态环境局"

    # Evaluator P1 regression 1: Sanming untyped title + body already containing "发布时间" (no synthetic <p>发布时间</p> between h2 and 项目概况)
    sm_inner_pub = (
        "<html><body><div class='ewb-show-info'>"
        "<div class='ewb-show-title'>三明市农用地土壤重金属污染溯源项目</div>"
        "<div class='ewb-show-con' id='mainContent'><p>项目概况</p>"
        "<p>受三明市生态环境局委托，对某项目组织公开招标，潜在投标人应获取招标文件。</p>"
        "<p>预算金额：120万元</p><p>发布时间：2026-12-03</p></div></div></body></html>"
    ).encode("utf-8")
    sm_inner_doc = Document(html_to_document(sanming_ggzy_html(sm_inner_pub), "snp_01JXYZ0000000000000SM10"))
    res_sm_inner = ex.extract(sm_inner_doc, ExtractionContext(sm_inner_doc, f"{ex.id}@{ex.version}"))
    assert res_sm_inner.facts[0]["title"]["value"] == "三明市农用地土壤重金属污染溯源项目"

    # Evaluator P1 regression 2: Zhangzhou untyped title + Chinese-numeral section "一、招标条件"
    zz_cn_sec = (
        "<html><body><div class='content'>"
        "<h3 class='title'>漳浦县和美乡村建设项目勘察设计</h3>"
        "<div class='content-main'><h2>施工招标公告</h2><p>一、招标条件</p>"
        "<p>招标人为漳浦县某建设发展有限公司。</p></div></div></body></html>"
    ).encode("utf-8")
    zz_cn_doc = Document(html_to_document(zhangzhou_ggzy_html(zz_cn_sec), "snp_01JXYZ0000000000000ZZ10"))
    res_zz_cn = ex.extract(zz_cn_doc, ExtractionContext(zz_cn_doc, f"{ex.id}@{ex.version}"))
    assert res_zz_cn.facts[0]["title"]["value"] == "漳浦县和美乡村建设项目勘察设计"

    # Evaluator P2 regression: Wuhan prose splitting must NOT split a title containing "采购需求" without field separator
    assert WuhanGgzy._split_prose_lines("3. 项目名称：某局政务云采购需求论证项目 4. 采购方式：公开招标") == [
        "3. 项目名称：某局政务云采购需求论证项目",
        "4. 采购方式：公开招标",
    ]


def test_wave16a_epoint_lifecycle_expansion_and_contract_titles():
    from miaoqia_pack_procurement.extractors.notice_title import classify_title_text

    gz = GuangzhouGgzy()
    expected_fl = {
        "works-tenders": "01",
        "works-candidates": "03",
        "works-awards": "05",
        "works-award-notices": "06",
        "works-contracts": "07",
    }
    for ch, fl in expected_fl.items():
        body = json.loads(gz.list_request(ch, Window(DAY, DAY), 1).json_body)
        assert {"fieldName": "jsgcggfl", "equal": fl} in [
            {"fieldName": c["fieldName"], "equal": c["equal"]} for c in body["condition"]
        ]
    assert set(gz.channels) >= set(expected_fl) | {"gov-procurement"}

    yt = YantaiGgzy()
    for ch, code in (
        ("gp-contracts", "003002006"),
        ("gp-amendments", "003002003"),
        ("gp-terminations", "003002005"),
        ("works-tenders", "003001003"),
    ):
        body = json.loads(yt.list_request(ch, Window(DAY, DAY), 1).json_body)
        assert body["condition"][0]["equal"] == code

    zz = ZhangzhouGgzy()
    for ch, code in (
        ("works-amendments", "001001002"),
        ("works-candidates", "001001005"),
        ("works-awards", "001001006"),
        ("works-contracts", "001001007"),
    ):
        body = json.loads(zz.list_request(ch, Window(DAY, DAY), 1).json_body)
        assert body["condition"][0]["equal"] == code

    for title in (
        "广州市花都区合进美创园项目-监理及项目管理合同公开信息",
        "漳浦县中医院住院部一楼改造工程合同备案",
        "嘉兴大学平湖校区扩容提质工程合同订立信息",
    ):
        assert classify_title_text(title) == "contract"
