"""Offline unit tests for the parameterized Zcygov 4-province portal adapters."""
from datetime import date
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from miaoqia.acquisition.api.handlers import FetchResponse, SourceBlocked, Window
from miaoqia.acquisition.application import sources
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.testing import html_to_document
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.documents import anhui_ccgp_html
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.sources.zcy_portal import (
    GuangxiGovernmentProcurement,
    GuizhouGovernmentProcurement,
    ShanghaiGovernmentProcurement,
    ShanxiGovernmentProcurement,
    ZhejiangGovernmentProcurement,
)
from miaoqia_pack_procurement.validation import validate

PACKS = Path(__file__).resolve().parents[3]
DAY = date(2026, 12, 5)
PUB_MS = 1764902400000  # 2025-12-05T10:40:00+08:00


@pytest.mark.parametrize(
    ("cls", "channel", "expected_path", "sample_id"),
    [
        (ShanghaiGovernmentProcurement, "ZcyAnnouncement2", "/portal/category", "AbCd+EfG/12=="),
        (GuangxiGovernmentProcurement, "ZcyAnnouncement1", "/portal/category", "GxToken/987=="),
        (ShanxiGovernmentProcurement, "ZcyAnnouncement1", "/front/search/category", 91827364),
        (GuizhouGovernmentProcurement, "ZcyAnnouncement3", "/front/search/category", 55443322),
    ],
)
def test_zcy_portal_list_detail_and_adapter(cls, channel, expected_path, sample_id):
    entry = sources.catalog(PACKS)[cls.source_id]
    assert entry.admission == ("staged" if cls.source_id == "guangxi-government-procurement" else "active")
    handler = entry.declaration.handler
    assert isinstance(handler, cls)

    req = handler.list_request(channel, Window(DAY, DAY), 2)
    assert urlsplit(req.url).path == expected_path
    expected_body = {"categoryCode": channel, "pageNo": 2, "pageSize": handler.page_size}
    if handler.windowed:
        expected_body["publishDateBegin"] = DAY.isoformat()
        expected_body["publishDateEnd"] = DAY.isoformat()
    assert json.loads(req.json_body) == expected_body
    if cls is GuangxiGovernmentProcurement:
        assert handler.windowed is False and handler.page_size == 15
    else:
        assert handler.windowed is True and handler.page_size == 50

    row = {"articleId": sample_id, "publishDate": PUB_MS, "title": "<em>测试</em>医疗设备采购公开招标公告"}
    if cls.list_variant == "portal":
        payload = {"success": True, "result": {"data": {"data": [row]}}}
    else:
        payload = {"hits": {"hits": [{"_source": row}]}}

    page = handler.parse_list(
        channel,
        FetchResponse(200, "application/json", json.dumps(payload).encode("utf-8"), req.url),
    )
    assert page.has_next is False
    assert page.ordered_by_publication is True
    (ref,) = page.refs
    assert ref.source_key == str(sample_id)
    assert ref.title == "测试医疗设备采购公开招标公告"
    qs = parse_qs(urlsplit(ref.source_url).query)
    assert qs["articleId"] == [str(sample_id)]

    (df,) = handler.detail_fetches(channel, ref)
    assert df.artifact_key == str(sample_id)
    assert df.request.method == "GET"

    detail_json = json.dumps({
        "success": True,
        "result": {
            "data": {
                "articleId": sample_id,
                "title": "上海市某医院磁共振成像系统公开招标公告",
                "content": (
                    "<p>项目编号：ZFCG-2026-W8B1</p>"
                    "<p>采购人：上海市某三甲医院</p>"
                    "<p>预算金额：680万元</p>"
                    "<p>投标截止时间：2026年12月25日 09:30</p>"
                ),
            }
        },
    }).encode("utf-8")
    handler.check_detail(FetchResponse(200, "application/json", detail_json, df.request.url))

    html = anhui_ccgp_html(detail_json)
    doc = Document(html_to_document(html, "snp_01JXYZ000000000000000000Z1"))
    extractor = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, extractor.version)
    res = extractor.extract(doc, ctx)
    errors = validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate)
    assert errors == []
    assert res.facts[0]["buyer"]["name_raw"] == "上海市某三甲医院"


def test_zcy_portal_rejects_html_challenge_and_bad_channel():
    handler = ShanghaiGovernmentProcurement()
    with pytest.raises(ValueError):
        handler.list_request("ZcyAnnouncement999", Window(DAY, DAY), 1)
    challenge = b"<html><head><title>\xe8\xae\xbf\xe9\x97\xae\xe9\xaa\x8c\xe8\xaf\x81</title></head><body><p>verify</p></body></html>"
    with pytest.raises(SourceBlocked):
        handler.parse_list(
            "ZcyAnnouncement2",
            FetchResponse(200, "text/html", challenge, "https://www.zfcg.sh.gov.cn/portal/category"),
        )


def test_zcy_detail_injects_publish_date_when_missing_from_body():
    # 1796634773000 ms == 2026-12-07 17:12:53 +08:00
    raw_with_ts = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "广西某单位设备采购公告",
                "publishDate": 1796634773000,
                "content": "<p>采购人：广西某局</p><p>预算金额：120万元</p>",
            }
        },
    }).encode("utf-8")
    html = anhui_ccgp_html(raw_with_ts)
    doc = Document(html_to_document(html, "snp_01JXYZ000000000000000000Z2"))
    extractor = TenderNoticeExtractor()
    ctx = ExtractionContext(doc, extractor.version)
    res = extractor.extract(doc, ctx)
    assert res.facts and res.facts[0]["published_at"]["value"].startswith("2026-12-07T")
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []

    # Does not duplicate when content already contains 发布时间
    raw_has_pub = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "某单位招标公告",
                "publishDate": 1796634773000,
                "content": "<p>发布时间：2026年12月06日</p><p>采购人：某单位</p>",
            }
        },
    }).encode("utf-8")
    assert anhui_ccgp_html(raw_has_pub).count("发布时间") == 1


def test_zhejiang_zcy_portal_adapter_and_award_extract():
    from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor

    entry = sources.catalog(PACKS)[ZhejiangGovernmentProcurement.source_id]
    assert entry.admission == "active"
    handler = entry.declaration.handler
    assert isinstance(handler, ZhejiangGovernmentProcurement)

    req = handler.list_request("110-188043", Window(DAY, DAY), 1)
    assert urlsplit(req.url).path == "/portal/category"
    assert handler.windowed is True and handler.page_size == 50
    assert json.loads(req.json_body) == {
        "categoryCode": "110-188043",
        "pageNo": 1,
        "pageSize": 50,
        "publishDateBegin": DAY.isoformat(),
        "publishDateEnd": DAY.isoformat(),
    }

    aid = "38AA6aC/zKonbSpD3JmYmg=="
    page = handler.parse_list(
        "110-188043",
        FetchResponse(
            200,
            "application/json",
            json.dumps({
                "success": True,
                "result": {
                    "data": {
                        "data": [{"articleId": aid, "publishDate": PUB_MS, "title": "浙江省某医院医疗设备中标结果公告"}]
                    }
                },
            }).encode("utf-8"),
            req.url,
        ),
    )
    (ref,) = page.refs
    assert ref.source_key == aid
    assert "38AA6aC%2FzKonbSpD3JmYmg%3D%3D" in ref.source_url
    (df,) = handler.detail_fetches("110-188043", ref)
    assert df.artifact_key == aid

    detail_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "articleId": aid,
                "title": "浙江省某医院医疗设备中标结果公告",
                "publishDate": PUB_MS,
                "content": (
                    "<p>一、项目编号：ZJZC-2026-001</p>"
                    "<p>二、中标（成交）信息</p>"
                    "<table><tr><th>供应商名称</th><th>中标金额（元）</th></tr>"
                    "<tr><td>杭州精密医疗科技有限公司</td><td>2450000</td></tr></table>"
                    "<p>采购人：浙江省某医院</p>"
                ),
            }
        },
    }).encode("utf-8")
    handler.check_detail(FetchResponse(200, "application/json", detail_raw, df.request.url))
    html = anhui_ccgp_html(detail_raw)
    assert "发布时间：2025-12-05" in html
    doc = Document(html_to_document(html, "snp_01JXYZ000000000000000000Z3"))
    ex = ResultNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    assert res.facts[0]["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "杭州精密医疗科技有限公司"


def test_zcy_json_envelope_preserves_project_code_and_district_for_contract_notices():
    """Milestone E1.3: ZCY contract JSON envelopes lacking body 项目编号/地区 recover verbatim project_code & location from appended envelope table."""
    from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor

    contract_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "articleId": "pTdGFkpK/YUwmfVv/eXBZA==",
                "title": "某医院彩超设备采购项目合同公告",
                "projectCode": "331000260850010000063-ZJGYZX-2026-TZ05",
                "projectName": "某医院彩超设备采购项目",
                "districtCode": "341623",
                "author": "某招标代理有限公司",
                "publishDate": PUB_MS,
                "content": (
                    "<p>一、合同编号：HT-2026-0099</p>"
                    "<p>二、合同名称：某医院彩超设备采购合同</p>"
                    "<p>采购人（甲方）：利辛县人民医院</p>"
                    "<p>供应商（乙方）：安徽康达医疗器械有限公司</p>"
                    "<p>合同金额：1850000元</p>"
                ),
            }
        },
    }).encode("utf-8")
    html = anhui_ccgp_html(contract_raw)
    assert 'data-mq-origin-envelope="1"' in html
    # Agency author must NEVER be injected as buyer!
    assert "某招标代理有限公司" not in html
    doc = Document(html_to_document(html, "snp_01JXYZ000000000000000000Z9"))
    ex = ContractNoticeExtractor()
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    fact = res.facts[0]
    assert fact["project_code"]["value"] == "331000260850010000063-ZJGYZX-2026-TZ05"
    assert fact["buyer"]["name_raw"] == "利辛县人民医院"
    assert fact["location"]["code"] == "341623"

    # Non-USCC 18-char purchaserCode (bank account / internal code) must NOT be injected, whereas valid GB 32100 USCC IS injected
    bogus_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "某医院检验设备采购合同公告",
                "purchaserName": "利辛县人民医院",
                "purchaserCode": "990204012101002010",
                "content": "<p>采购人：利辛县人民医院</p><p>合同金额：500000元</p>",
            }
        },
    }).encode("utf-8")
    assert "990204012101002010" not in anhui_ccgp_html(bogus_raw)

    valid_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "某医院检验设备采购合同公告",
                "purchaserName": "深圳市某医院",
                "purchaserCode": "914403007084678371",
                "content": "<p>采购人：深圳市某医院</p><p>合同金额：500000元</p>",
            }
        },
    }).encode("utf-8")
    assert "914403007084678371" in anhui_ccgp_html(valid_raw)


def test_origin_envelope_junk_regex_preserves_alphanumeric_and_filters_placeholders():
    """P2-4: _JUNK_ENV_VAL_RE alternation must keep valid codes/names like A0/LEON/Anna while filtering null/N/A/暂无."""
    from miaoqia_pack_procurement.documents import extract_json_envelope_rows, render_origin_envelope_table

    # Valid alphanumeric project codes / buyer names containing N/A/0/n/o/e/l characters must survive
    for keep_val in ("A0", "LEON", "Anna", "000A", "N0A0"):
        tbl = render_origin_envelope_table([("项目编号", keep_val)])
        assert keep_val in tbl, keep_val

    for keep_code in ("A0-2026", "LEON-01", "000A-99"):
        rows = extract_json_envelope_rows({"projectCode": keep_code, "purchaserName": "Anna医院"})
        assert ("项目编号", keep_code) in rows
        assert ("采购人", "Anna医院") in rows

    # Placeholder / null strings must still be filtered cleanly
    for junk_val in ("null", "NULL", "none", "N/A", "n/a", "NA", "暂无", "无", "空", "---", "0000"):
        assert render_origin_envelope_table([("项目编号", junk_val)]) == "", junk_val
        assert extract_json_envelope_rows({"projectCode": junk_val, "purchaserName": junk_val}) == [], junk_val

