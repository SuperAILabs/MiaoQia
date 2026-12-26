"""Wave 16A-2 offline tests for DalianGgzy, GuangxiGgzy, ShanghaiGgzy, SjtuCg, and SysuCg."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path

import pytest

from miaoqia.acquisition.api.handlers import DetailRef, FetchResponse, Window
from miaoqia.acquisition.application import sources
from miaoqia.domain_intelligence.domain.notice_projection import effective_region_code
from miaoqia.evidence.extensions.packs import load_documents
from miaoqia_pack_procurement.extractors.notice_title import classify_title_text
from miaoqia_pack_procurement.sources.jiangsu_epoint import (
    ChinaTowerCg, DalianGgzy, GuangxiGgzy, ZhejiangGgzy,
    china_tower_cg_html, dalian_ggzy_html, guangxi_ggzy_html, zhejiang_ggzy_html,
)
from miaoqia_pack_procurement.sources.wave16_portals import (
    ChinaPostCg, ShanghaiGgzy, SjtuCg, SysuCg,
    china_post_cg_html, shanghai_ggzy_html, sjtu_cg_html, sysu_cg_html,
)

REPO = Path(__file__).resolve().parents[4]
DAY = date(2026, 12, 11)
WIN = Window(DAY, DAY)


def test_wave16a2_registry_documents_and_region_fallbacks():
    packs = REPO / "packs"
    loaded = sources.load(packs)
    docs = load_documents(packs)
    expected = {
        "dalian-ggzy": "210200",
        "guangxi-ggzy": "450000",
        "shanghai-ggzy": "310000",
        "sjtu-cg": "310000",
        "china-tower-cg": "100000",
    }
    assert len(loaded) == 53  # shanxi-prec (448d4692) & sysu-cg (Stage F1, SSO-gated/0 yield) deferred to staged
    assert "sysu-cg" not in loaded
    assert "china-post-cg" in loaded
    for sid, region_code in expected.items():
        assert sid in loaded, sid
        assert sid in docs and docs[sid].live_parse is True, sid
        assert effective_region_code({"rights_tags": [f"public:{sid}"]}) == region_code


def test_dalian_ggzy_epoint_list_and_body():
    h = DalianGgzy()
    req = h.list_request("gp-contracts", WIN, 1)
    assert req.url == "https://ggzyjy.dl.gov.cn/inteligentsearch94/rest/esinteligentsearch/getFullTextDataNew"
    body_json = json.loads(req.json_body)
    assert body_json["condition"][0]["equal"] == "002002001005"
    assert body_json["time"][0]["fieldName"] == "webdate"

    uuid = "cefd8832-db66-5e1a-8666-2e5cba05f6aa"
    list_resp = FetchResponse(
        200,
        "text/html",
        json.dumps({
            "result": {
                "totalcount": 1,
                "records": [{
                    "title": "大连高新区消防装备合同公告",
                    "categorynum": "002002001005",
                    "webdate": "2026-12-11 18:02:00",
                    "linkurl": f"/jyxx/002002/002002001/002002001005/20261211/{uuid}.html",
                }],
            }
        }).encode("utf-8"),
        req.url,
    )
    page = h.parse_list("gp-contracts", list_resp).for_request(1, window=WIN)
    assert len(page.refs) == 1
    assert page.has_next is False
    ref = page.refs[0]
    assert ref.source_key == uuid
    (df,) = h.detail_fetches("gp-contracts", ref)
    assert df.request.url == f"https://ggzyjy.dl.gov.cn/jyxx/002002/002002001/002002001005/20261211/{uuid}.html"

    detail_html = """<html><body>
      <div class="article">
        <h2>大连高新区消防装备合同公告</h2>
        <div class="article-sources">信息时间：2026-12-11</div>
        <div class="article-info"><img src="data:image/png;base64,AAA"/><p>采购人：大连高新区消防救援大队</p></div>
      </div>
    </body></html>""".encode("utf-8")
    h.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    cleaned = dalian_ggzy_html(detail_html)
    assert "大连高新区消防装备合同公告" in cleaned
    assert "data:image/png" not in cleaned
    assert "信息时间：2026-12-11" in cleaned


def test_dalian_ggzy_skips_plan_notices_in_gp_tenders():
    h = DalianGgzy()
    req = h.list_request("gp-tenders", WIN, 1)
    u1 = "310a1d89-bdf7-4f80-86bc-3f54b9066d3f"
    u2 = "cefd8832-db66-5e1a-8666-2e5cba05f6aa"
    resp = FetchResponse(
        200,
        "text/html",
        json.dumps({
            "result": {
                "totalcount": 2,
                "records": [
                    {
                        "title": "国家税务总局大连市税务局餐饮服务项目计划公示",
                        "categorynum": "002002001003",
                        "webdate": "2026-12-11 10:00:00",
                        "linkurl": f"/jyxx/002002/002002001/002002001003/20261211/{u1}.html",
                    },
                    {
                        "title": "甘井子区环境卫生作业服务项目招标公告",
                        "categorynum": "002002001003",
                        "webdate": "2026-12-11 18:02:00",
                        "linkurl": f"/jyxx/002002/002002001/002002001003/20261211/{u2}.html",
                    },
                ],
            }
        }).encode("utf-8"),
        req.url,
    )
    page = h.parse_list("gp-tenders", resp).for_request(1, window=WIN)
    assert [r.source_key for r in page.refs] == [u2]
    assert classify_title_text("某单位餐饮服务项目计划公示") == "intent"


def test_zhejiang_ggzy_bracket_code_and_breadcrumb_heading():
    html = """<html><body>
      <div class="ewb-location">首页 &gt; 交易信息公开 &gt; 工程建设 &gt; 招标公告</div>
      <div class="ewb-trade-main">
        <h1>浙建银龄智慧康养中心设计-采购-施工(EPC)工程总承包[A3301050100531881001211]</h1>
        <div class="article-info"><p>信息发布时间：2026-12-11 17:10:00</p><p>招标人：浙江建投银龄公司</p></div>
      </div>
    </body></html>""".encode("utf-8")
    cleaned = zhejiang_ggzy_html(html)
    assert "<h1>浙建银龄智慧康养中心设计-采购-施工(EPC)工程总承包招标公告[A3301050100531881001211]</h1>" in cleaned
    assert classify_title_text("浙建银龄智慧康养中心设计-采购-施工(EPC)工程总承包招标公告[A3301050100531881001211]") == "tender"


def test_guangxi_ggzy_prefix_rewrite_and_body():
    h = GuangxiGgzy()
    req = h.list_request("works", WIN, 1)
    assert req.url == "http://ggzy.jgswj.gxzf.gov.cn/inteligentsearchgxes/rest/esinteligentsearch/getFullTextDataNew"
    uuid = "4ca3bdc8-0dba-4c7a-bc7b-7fc19a12111f"
    list_resp = FetchResponse(
        200,
        "text/html",
        json.dumps({
            "result": {
                "totalcount": 1,
                "records": [{
                    "title": "梧州市城市污水管网改造工程招标公告",
                    "categorynum": "001001001001",
                    "infodate": "2026-12-11 23:46:29",
                    "linkurl": f"/jyxx/001001/001001001/001001001001/20261211/{uuid}.html",
                }],
            }
        }).encode("utf-8"),
        req.url,
    )
    page = h.parse_list("works", list_resp).for_request(1, window=WIN)
    ref = page.refs[0]
    assert ref.source_url == f"http://ggzy.jgswj.gxzf.gov.cn/gxggzy/jyxx/001001/001001001/001001001001/20261211/{uuid}.html"
    (df,) = h.detail_fetches("works", ref)
    assert df.request.url == ref.source_url

    detail_html = """<html><body>
      <div class="ewb-page-main">
        <div class="ewb-details-title">梧州市城市污水管网改造工程招标公告</div>
        <div class="ewb-details-sub">信息时间：2026-12-11 23:46</div>
        <div class="ewb-details-info"><p>招标人：梧州市住房和城乡建设局</p></div>
      </div>
    </body></html>""".encode("utf-8")
    h.check_detail(FetchResponse(200, "text/html", detail_html, ref.source_url))
    cleaned = guangxi_ggzy_html(detail_html)
    assert "<h1>梧州市城市污水管网改造工程招标公告</h1>" in cleaned
    assert "信息时间：2026-12-11 23:46" in cleaned


def test_shanghai_ggzy_cext_enforcement_and_body():
    h = ShanghaiGgzy()
    req1 = h.list_request("works", WIN, 1)
    req2 = h.list_request("gp", WIN, 2)
    assert req1.url == "https://www.shggzy.com/jyxxgc"
    assert req2.url == "https://www.shggzy.com/jyxxzc?pageNo=2"

    tok = "eyJhbGciOiJIUzI1NiJ9.fixture.sig"
    list_html = f"""<html><body>
      <div id="allList"><ul>
        <li onclick="window.open('/jyxxgcgs/9215835?cExt={tok}&isIndex=')">
          <span class="cs-span2">合肥路217号保障性租赁住房项目</span><span>2026-12-11</span>
        </li>
      </ul></div>
      <script>var showCount = 25;</script>
    </body></html>""".encode("utf-8")
    page = h.parse_list("works", FetchResponse(200, "text/html", list_html, req1.url))
    assert page.has_next is True
    ref = page.refs[0]
    assert ref.source_key == "jyxxgcgs:9215835"
    assert f"cExt={tok}" in ref.source_url
    (df,) = h.detail_fetches("works", ref)
    assert df.request.url == ref.source_url

    no_tok = DetailRef("jyxxgcgs:9215835", "https://www.shggzy.com/jyxxgcgs/9215835", DAY, "x")
    with pytest.raises(ValueError, match="cExt"):
        h.detail_fetches("works", no_tok)

    detail_html = """<html><body>
      <div class="login-box"><input type="text" placeholder="单位登录"/></div>
      <div class="content-box">
        <div class="title">合肥路217号保障性租赁住房项目</div>
        <div class="article_steps">1 招标 2 中标</div>
        <div class="content"><p class="cs-detailTxtP">中标结果公示</p><p>招标项目名称：合肥路217号保障性租赁住房项目</p><p>代理机构：上海沪港建设咨询有限公司</p></div>
      </div>
    </body></html>""".encode("utf-8")
    h.check_detail(FetchResponse(200, "text/html", detail_html, ref.source_url))
    cleaned = shanghai_ggzy_html(detail_html)
    assert "<h1>合肥路217号保障性租赁住房项目中标结果公示</h1>" in cleaned
    assert "article_steps" not in cleaned
    assert classify_title_text("合肥路217号保障性租赁住房项目中标结果公示") == "award"


def test_sjtu_cg_list_detail_pdf_attachment_and_cap():
    h = SjtuCg()
    assert h.max_attachment_bytes == 15 * 1024 * 1024
    req1 = h.list_request("gg", WIN, 1)
    assert req1.url == "https://pboffice.sjtu.edu.cn/sfw_cms/e"
    assert ("ops_uuid", "ead4b3c9fdc3e9249a77d85b02335735") in req1.form
    with pytest.raises(ValueError, match="ops_uuid rotation"):
        h.parse_list(
            "gg",
            FetchResponse(
                200,
                "application/json",
                b'{"count":0,"perpage":0,"pageno":1,"start":0,"resultset":[],"totals":{},"queryId":null}',
                req1.url,
            ),
        )
    guid = "15ee9f97-4561-4ea2-b732-93a6f1021ead"
    rec_id = "4a1d7195aeb201e5e2feef68686b4211"
    list_payload = {
        "count": 2,
        "resultset": [
            {
                "id": rec_id,
                "subject": "[招设2026A00214]服务器主机中标公告",
                "tenderNo": "招设2026A00214",
                "beginTime": "2026-12-11 17:14:37",
                "baseDepName": "设备科",
                "url": f"https://ebidding.sjtu.edu.cn/ProjectMgr/GetPDFViewerJG?guid={guid}&zbdjid=8193",
            },
            {
                "id": "abcdef0123456789abcdef0123456789",
                "subject": "2027年1月采购意向",
                "beginTime": "2026-12-11 17:00:00",
                "url": None,
            },
        ],
    }
    page = h.parse_list(
        "gg",
        FetchResponse(200, "text/html", json.dumps(list_payload).encode("utf-8"), req1.url),
    ).for_request(1, window=WIN)
    assert page.has_next is False
    assert len(page.refs) == 1
    ref = page.refs[0]
    assert ref.source_key == f"{rec_id}:{guid}"
    (df,) = h.detail_fetches("gg", ref)
    assert ("keywords", ref.title) in df.request.form

    detail_bytes = json.dumps({"count": 1, "resultset": [list_payload["resultset"][0]]}).encode("utf-8")
    detail_resp = FetchResponse(200, "text/html", detail_bytes, req1.url)
    h.check_detail(detail_resp)
    rendered = sjtu_cg_html(detail_bytes)
    assert "<h1>[招设2026A00214]服务器主机中标公告</h1>" in rendered
    assert "采购人：上海交通大学" in rendered

    (att,) = h.attachment_fetches("gg", ref, detail_resp)
    assert att.kind == "attachment"
    assert att.request.url == f"https://file-ebidding.sjtu.edu.cn/api/v1/file/openfile?fileguid={guid}"


def test_china_post_cg_list_detail_iframe_pdf_and_html():
    h = ChinaPostCg()
    assert h.max_attachment_bytes == 15 * 1024 * 1024
    req1 = h.list_request("bulletins", WIN, 1)
    assert req1.url == "https://cg.11185.cn/zgyzcms/category/bulletinList.html?dates=300&categoryId=88&page=1"
    list_html = """<html><body><ul>
      <li>
        <span title="中国邮政集团有限公司山东省分公司委办运输外包项目招标公告"></span>
        <a href="https://cg.11185.cn/biddingBulletin/2026-12-11/145962.html"> </a>
      </li>
    </ul></body></html>""".encode("utf-8")
    page = h.parse_list("bulletins", FetchResponse(200, "text/html", list_html, req1.url))
    assert page.has_next is False
    ref = page.refs[0]
    assert ref.source_key == "2026-12-11:145962"
    (df,) = h.detail_fetches("bulletins", ref)
    assert df.request.url == "https://cg.11185.cn/biddingBulletin/2026-12-11/145962.html"

    file_id = "8a8462fca254e73d01a2645c374c2668"
    detail_html = f"""<html><body>
      <h2>中国邮政集团有限公司山东省分公司委办运输外包项目招标公告</h2>
      <p>发布日期：2026-12-11</p>
      <iframe id="pdfContainer" src="https://cg.11185.cn/resource/site_1/gxyz/css/pdfjs/web/viewer.html?file=https://cg.11185.cn/dzzb/cgUploadController.do?openFileById%26id%3D{file_id}&page=1"></iframe>
    </body></html>""".encode("utf-8")
    dresp = FetchResponse(200, "text/html", detail_html, ref.source_url)
    h.check_detail(dresp)
    cleaned = china_post_cg_html(detail_html)
    assert "<h1>中国邮政集团有限公司山东省分公司委办运输外包项目招标公告</h1>" in cleaned
    assert "发布时间：2026-12-11" in cleaned
    (att,) = h.attachment_fetches("bulletins", ref, dresp)
    assert att.kind == "attachment"
    assert att.request.url == f"https://cg.11185.cn/dzzb/cgUploadController.do?openFileById&id={file_id}"


def test_sysu_cg_zero_based_pagination_and_article_body():
    h = SysuCg()
    req1 = h.list_request("notice", WIN, 1)
    assert req1.url == "https://bidding.sysu.edu.cn/information/notice?page=0"
    list_html = """<html><body>
      <ul>
        <li><a href="/article/19294">中山大学附属第一医院核磁共振维保项目中标公告</a><span>2026-12-11</span></li>
        <li><a href="/article/19294">more</a></li>
      </ul>
      <div class="pager"><a href="/information/notice?page=1">下一页</a></div>
    </body></html>""".encode("utf-8")
    page = h.parse_list("notice", FetchResponse(200, "text/html", list_html, req1.url))
    assert page.has_next is True
    ref = page.refs[0]
    assert ref.source_key == "article:19294"
    (df,) = h.detail_fetches("notice", ref)
    assert df.request.url == "https://bidding.sysu.edu.cn/article/19294"

    detail_html = """<html><body><article>
      <div class="breadcrumb">首页 &gt; 采购信息</div>
      <h1>中山大学附属第一医院核磁共振维保项目中标公告</h1>
      <p>发布日期：2026-12-11</p>
      <p>中标供应商：上海联影医疗科技股份有限公司</p>
    </article></body></html>""".encode("utf-8")
    h.check_detail(FetchResponse(200, "text/html", detail_html, ref.source_url))
    cleaned = sysu_cg_html(detail_html)
    assert "breadcrumb" not in cleaned
    assert "中山大学附属第一医院核磁共振维保项目中标公告" in cleaned


def test_wave16a4_portal_adapter_fixes():
    # 1. Zhejiang viewGuid fallback (when route/breadcrumb absent) & zero duplicate h1
    zj_html = """<html><body>
      <a class="step-item" id="cate002001001"><span id="viewGuid" data-value="002001001"></span>招标公告</a>
      <div class="article-info">
        <h1>某智城EPC工程总承包[A3301050100531881001211]</h1>
        <p>信息发布时间：2026-12-11 17:10:00</p>
        <p>招标人：浙江某公司</p>
      </div>
    </body></html>""".encode("utf-8")
    zj_out = zhejiang_ggzy_html(zj_html)
    assert zj_out.count("<h1>") == 1
    assert "<h1>某智城EPC工程总承包招标公告[A3301050100531881001211]</h1>" in zj_out

    # 2. Dalian skips section h1 ("二、申请人的资格要求：") and infers tender suffix from MOF opener
    dl_html = """<html><body>
      <div class="article">
        <div class="article-top"><h2>大连市消防救援支队救生类器材采购项目</h2></div>
        <h1>二、申请人的资格要求：</h1>
        <div class="article-info"><p>大连市消防救援支队救生类器材采购项目的潜在投标人应在大连市公共资源交易平台获取招标文件。</p></div>
      </div>
    </body></html>""".encode("utf-8")
    dl_out = dalian_ggzy_html(dl_html)
    assert "<h1>大连市消防救援支队救生类器材采购项目招标公告</h1>" in dl_out

    # 3. Guangxi uses page_size=30, appends crumb stage, and preserves crumb domain text
    assert GuangxiGgzy().page_size == 30
    gx_html = """<html><body>
      <div class="ewb-location">首页 &gt; 交易信息 &gt; 工程建设 &gt; 房建市政 &gt; 招标项目计划</div>
      <div class="ewb-page-main">
        <div class="ewb-details-title">凭祥市地下管网配套设施建设工程初步设计编制服务费</div>
        <div class="ewb-details-info"><p>招标人：凭祥市住建局</p></div>
      </div>
    </body></html>""".encode("utf-8")
    gx_out = guangxi_ggzy_html(gx_html)
    assert "<h1>凭祥市地下管网配套设施建设工程初步设计编制服务费招标项目计划</h1>" in gx_out
    assert "工程建设" in gx_out

    # 4. Shanghai works replaces inner <h2> inside content-box and keeps crumbs_top domain cue
    sh_html = """<html><body>
      <div class="crumbs_top">首页 / 交易公告 / 建设工程 / 中标结果公示 / 详情信息</div>
      <div class="content-box">
        <h2>合肥路217号保障性租赁住房项目</h2>
        <div class="content">
          <p class="cs-detailTxtP">相关标段 收起</p>
          <p class="cs-detailTxtP">中标结果公示</p>
          <p>招标人：上海百联电器科技服务有限公司，中标人：上海市基础工程集团有限公司，中标价：1923.3573万元</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    sh_out = shanghai_ggzy_html(sh_html)
    assert "<h1>合肥路217号保障性租赁住房项目中标结果公示</h1>" in sh_out
    assert "<h2>合肥路217号保障性租赁住房项目</h2>" not in sh_out
    assert "建设工程" in sh_out

    sh_section_html = """<html><body>
      <div class="crumbs_top">首页 / 交易公告 / 建设工程 / 中标结果公示 / 详情信息</div>
      <div class="content-box">
        <div class="title">某保障房建设工程</div>
        <div class="content">
          <p class="cs-detailTxtP">中标结果公示</p>
          <h2>一、项目基本情况</h2>
          <p>招标人：上海某建设公司</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    sh_section_out = shanghai_ggzy_html(sh_section_html)
    assert "<h1>某保障房建设工程中标结果公示</h1>" in sh_section_out
    assert "<h2>一、项目基本情况</h2>" in sh_section_out

    # 5. SJTU emits 采购类别 from catalog code A/B/C
    sj_bytes = json.dumps({
        "count": 1,
        "resultset": [{
            "id": "5f72668aaeffcc0b58e029cd0a762396",
            "subject": "[招设2026A00201]深海潜标系统中标公告",
            "tenderNo": "招设2026A00201",
            "catalog": "A",
            "beginTime": "2026-12-11 16:54:33",
        }],
    }).encode("utf-8")
    assert "<p>采购类别：货物</p>" in sjtu_cg_html(sj_bytes)

    # 6. ChinaPost picks .topTitle heading over site-chrome banner
    cp_html = """<html><body>
      <div class="banner"><h1>中国邮政电子采购与物资供应平台</h1></div>
      <div class="topTitle"><h3>【中邮保险江苏分公司户外广告投放项目】采前公示</h3></div>
      <p>发布日期：2026-12-11</p>
    </body></html>""".encode("utf-8")
    cp_out = china_post_cg_html(cp_html)
    assert "<h1>【中邮保险江苏分公司户外广告投放项目】采前公示</h1>" in cp_out


def test_wave16a5_dalian_h3_and_china_tower_cg():
    # 1. Dalian live layout uses direct div.article/h3 for the announcement title
    dl_h3_html = """<html><body>
      <div class="article">
        <h3>甘井子区环境卫生作业服务项目招标公告</h3>
        <div class="article-sources">信息时间：2026-12-11</div>
        <div class="article-info"><p>招标人：大连市甘井子区城管局</p></div>
      </div>
    </body></html>""".encode("utf-8")
    dl_h3_out = dalian_ggzy_html(dl_h3_html)
    assert "<h1>甘井子区环境卫生作业服务项目招标公告</h1>" in dl_h3_out
    assert "<p>信息时间：2026-12-11</p>" in dl_h3_out

    # 2. ChinaTowerCg list/detail/HTML/heading adapter
    h = ChinaTowerCg()
    req = h.list_request("tenders", WIN, 1)
    assert req.url == "https://ebid.chinatowercom.cn/inteligentsearch/rest/esinteligentsearch/getFullTextDataNew"
    payload = json.loads(req.json_body)
    assert payload["cnum"] == "001"
    assert payload["condition"][0]["equal"] == "003001"
    assert payload["time"][0]["fieldName"] == "infodate"

    uuid = "ab2c1730-3653-4be3-abd1-62551ded4365"
    list_resp = FetchResponse(
        200,
        "text/html",
        json.dumps({
            "result": {
                "totalcount": 1,
                "records": [{
                    "title": "[公开比选]中国铁塔股份有限公司东方市分公司物业服务外包采购项目公开询比（比选）公告",
                    "categorynum": "003001",
                    "infodate": "2026-12-11 23:19:00",
                    "linkurl": f"/gggs/003001/20261211/{uuid}.html",
                }],
            }
        }).encode("utf-8"),
        req.url,
    )
    page = h.parse_list("tenders", list_resp).for_request(1, window=WIN)
    assert len(page.refs) == 1
    assert page.has_next is False
    ref = page.refs[0]
    assert ref.source_key == uuid
    (df,) = h.detail_fetches("tenders", ref)
    assert df.request.url == f"https://ebid.chinatowercom.cn/gggs/003001/20261211/{uuid}.html"

    detail_html = """<html><body>
      <div class="ewb-gov-wrap">
        <div class="ewb-trade-title">[公开比选]中国铁塔黑龙江省分公司维保服务项目变更公告[变更公告]</div>
        <div class="ewb-article-sources"><p>【信息时间：2026-12-11 阅读次数：】 【我要打印】</p></div>
        <div class="ewb-trade-info">
          <p>1.2 采购人：中国铁塔股份有限公司黑龙江省分公司</p>
          <p>2.2 采购预算：本项目预估不含税总金额43.215万元。</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    h.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    cleaned = china_tower_cg_html(detail_html)
    assert "<h1>[公开比选]中国铁塔黑龙江省分公司维保服务项目变更公告</h1>" in cleaned
    assert "43.215万元" in cleaned
    assert classify_title_text("[公开比选]中国铁塔黑龙江省分公司维保服务项目变更公告") == "amendment"


def test_wave16a6_shanghai_contract_stage_suffix():
    # Heading already ends in 合同 + stage_text 采购合同 -> ...合同公告
    sh_ctr_end_html = """<html><body>
      <div class="crumbs_top">首页 / 交易公告 / 政府采购 / 采购合同 / 详情信息</div>
      <div class="content-box">
        <h2>关于打印/复印纸的框架协议合同</h2>
        <div class="content">
          <p class="cs-detailTxtP">采购合同</p>
          <p>采购人名称:同济大学附属七一中学</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    out1 = shanghai_ggzy_html(sh_ctr_end_html)
    assert "<h1>关于打印/复印纸的框架协议合同公告</h1>" in out1
    assert classify_title_text("关于打印/复印纸的框架协议合同公告") == "contract"

    # Heading does not end in 合同 + stage_text 采购合同 -> ...合同公告
    sh_ctr_plain_html = """<html><body>
      <div class="crumbs_top">首页 / 交易公告 / 政府采购 / 采购合同 / 详情信息</div>
      <div class="content-box">
        <div class="title">某实验室仪器采购协议</div>
        <div class="content">
          <p class="cs-detailTxtP">采购合同</p>
          <p>采购人名称:上海某高校</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    out2 = shanghai_ggzy_html(sh_ctr_plain_html)
    assert "<h1>某实验室仪器采购协议合同公告</h1>" in out2
    assert classify_title_text("某实验室仪器采购协议合同公告") == "contract"


def test_wave17d_yantai_sanming_channels_and_qilu_hospital():
    from pathlib import Path
    from miaoqia.acquisition.application import sources
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.normalize import html_to_document
    from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.sources.jiangsu_epoint import YantaiGgzy, yantai_ggzy_html
    from miaoqia_pack_procurement.sources.soe_and_north_html import SanmingGgzy
    from miaoqia_pack_procurement.sources.wave16_portals import QiluHospital, qilu_hospital_html

    # 1. Yantai expanded works channels & stage heading normalization
    yt = YantaiGgzy()
    assert {"works-amendments", "works-candidates", "works-awards", "works-contracts"} <= set(yt.channels)
    yt_ctr_html = """<html><body>
      <a id="viewGuid" value="cms_003001012_11111111-2222-4333-8444-555555555555"></a>
      <div class="com-detail-content">
        <h2>烟台双菱消费电子新材料项目场地平整工程</h2>
        <div class="txt-content">
          <p>合同及履约</p>
          <p>项目编号：E3706002318009263</p>
          <p>采购人：烟台黄渤海新区重点项目推进中心</p>
          <p>供应商（乙方）：山东建筑安装集团有限公司</p>
          <p>合同金额：268万元</p>
        </div>
      </div>
    </body></html>""".encode("utf-8")
    yt_cleaned = yantai_ggzy_html(yt_ctr_html)
    assert "<h1>烟台双菱消费电子新材料项目场地平整工程合同公告</h1>" in yt_cleaned
    yt_doc = Document(html_to_document(yt_cleaned, "snp_01JAAAAAAAAAAAAAAAAAAAAAAA"))
    c_ext = ContractNoticeExtractor()
    assert c_ext.applies(yt_doc, {}) is True
    c_res = c_ext.extract(yt_doc, ExtractionContext(yt_doc, f"{c_ext.id}@{c_ext.version}"))
    assert c_res.facts[0]["contract"]["amount"]["value"] == "2680000"

    # 2. Sanming expanded channels
    sm = SanmingGgzy()
    assert {"gp-tenders", "gp-amendments", "gp-awards", "works-tenders", "works-candidates", "works-awards"} <= set(sm.channels)
    assert sm.list_request("works-candidates", WIN, 1).url == "https://smggzy.sm.gov.cn/smwz/jyxx/022001/022001004/"

    # 3. Qilu Hospital active registration, list/detail parsing & extraction
    packs_dir = Path(__file__).resolve().parents[3]
    catalog = sources.catalog(packs_dir)
    assert catalog["qilu-hospital"].admission == "active"
    assert catalog["cotenders-news"].admission == "staged"

    qh = QiluHospital()
    req = qh.list_request("zbcg", WIN, 1)
    assert req.url == "https://www.qiluhospital.cn/xxgkx/zbcg.htm"
    with pytest.raises(ValueError, match="unsupported page"):
        qh.list_request("zbcg", WIN, 2)

    list_html = """<html><body><ul>
      <li><a href="../info/1674/403581.htm">10 /12 2026 \n 山东大学齐鲁医院医院智能体平台成交公告</a></li>
      <li><a href="../info/1674/403501.htm">09 /12 2026 山东大学齐鲁医院医疗设备采购磋商公告</a></li>
      <li><a href="../other/ignore.htm">无关链接</a></li>
    </ul></body></html>""".encode("utf-8")
    page = qh.parse_list("zbcg", FetchResponse(200, "text/html", list_html, req.url))
    assert len(page.refs) == 2
    ref0 = page.refs[0]
    assert ref0.source_key == "403581"
    assert ref0.source_url == "https://www.qiluhospital.cn/info/1674/403581.htm"
    assert ref0.published == date(2026, 12, 10)
    assert ref0.title == "山东大学齐鲁医院医院智能体平台成交公告"
    (df,) = qh.detail_fetches("zbcg", ref0)
    assert df.request.url == ref0.source_url

    detail_html = """<html><body>
      <div class="header"><h1>山东大学齐鲁医院医院智能体平台成交公告</h1><span class="date">日期：2026-12-10</span></div>
      <div id="vsb_content">
        <script>bad()</script>
        <p>一、项目编号：HYHA2026-3362</p>
        <p>二、项目名称：山东大学齐鲁医院医院智能体平台</p>
        <p>三、中标（成交）信息</p>
        <p>供应商名称：济南鑫志友健康科技有限公司</p>
        <p>中标（成交）金额：145.6万元</p>
        <p>采购人信息：名称：山东大学齐鲁医院</p>
      </div>
    </body></html>""".encode("utf-8")
    qh.check_detail(FetchResponse(200, "text/html", detail_html, df.request.url))
    cleaned_q = qilu_hospital_html(detail_html)
    assert "<script>" not in cleaned_q
    assert "发布时间：2026-12-10" in cleaned_q
    q_doc = Document(html_to_document(cleaned_q, "snp_01JAAAAAAAAAAAAAAAAAAAAAAA"))
    r_ext = ResultNoticeExtractor()
    assert r_ext.applies(q_doc, {}) is True
    r_res = r_ext.extract(q_doc, ExtractionContext(q_doc, f"{r_ext.id}@{r_ext.version}"))
    assert len(r_res.facts) == 1
    assert r_res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "济南鑫志友健康科技有限公司"

    with pytest.raises(ValueError):
        qh.check_detail(FetchResponse(200, "text/html", detail_html, "https://www.qiluhospital.cn/xxgkx/zbcg.htm"))
    with pytest.raises(ValueError, match="content container"):
        qilu_hospital_html(b"<html><body><h1>empty</h1></body></html>")


def test_wave17e_zhejiang_pdf_buyer_and_bracketed_code_extraction():
    """Wave 17E: extract 项目法人为, adjacent (招标人)的, 需求单位, and title [A3300...] code cleanly."""
    from miaoqia.sdk import Document, ExtractionContext
    from miaoqia.sdk.testing import html_to_document
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
    from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor

    t_ext = TenderNoticeExtractor()
    html_t = """<html><body>
      <p>2026年平阳县腾蛟镇北溪村等11村高标准农田建设项目招标公告[A3300000090013589001001]</p>
      <p>发布时间：2026-12-12 13:46:08</p>
      <p>项目法人为 平阳县国有资产投资经营有限公司 ，建设资金来自自有资金。</p>
      <p>投标截止时间：2026-12-28 09:30</p>
    </body></html>"""
    doc_t = Document(html_to_document(html_t, "snp_01JAAAAAAAAAAAAAAAAAAAAAAA"))
    res_t = t_ext.extract(doc_t, ExtractionContext(doc_t, f"{t_ext.id}@{t_ext.version}"))
    assert res_t.facts[0]["buyer"]["name_raw"] == "平阳县国有资产投资经营有限公司"
    assert res_t.facts[0]["project_code"]["value"] == "A3300000090013589001001"

    html_cand = """<html><body>
      <p>浙大二院萧山院区一期室外配套工程标段二中标候选人公示[A3300000090006437002001]</p>
      <p>信息发布时间：2026-12-12 10:36:51</p>
      <p>杭州市萧山区卫生健康局（杭州市萧山区疾病预防控制局）</p>
      <p>（招标人）的 浙大二院萧山院区一期室外配套工程标段二</p>
      <p>第一中标候选人：杭州金溢建设集团有限公司 投标报价：64445122.95元</p>
    </body></html>"""
    doc_c = Document(html_to_document(html_cand, "snp_01JAAAAAAAAAAAAAAAAAAAAAAA"))
    r_ext = ResultNoticeExtractor()
    res_c = r_ext.extract(doc_c, ExtractionContext(doc_c, f"{r_ext.id}@{r_ext.version}"))
    assert res_c.facts[0]["buyer"]["name_raw"] == "杭州市萧山区卫生健康局（杭州市萧山区疾病预防控制局）"
    assert res_c.facts[0]["project_code"]["value"] == "A3300000090006437002001"

    html_bf = """<html><body>
      <p>第三师45团水利工程施工砂砾石采购任务招标公告</p>
      <p>招标编号：CGRW-2026-003648-01</p>
      <p>需求单位：中建三局喀什分公司</p>
      <p>发布时间：2026-12-12</p>
    </body></html>"""
    doc_b = Document(html_to_document(html_bf, "snp_01JAAAAAAAAAAAAAAAAAAAAAAA"))
    res_b = t_ext.extract(doc_b, ExtractionContext(doc_b, f"{t_ext.id}@{t_ext.version}"))
    assert res_b.facts[0]["buyer"]["name_raw"] == "中建三局喀什分公司"
