"""Multi-source live-template end-to-end regression suite (Wave 3).

Feeds realistic HTML/JSON fixtures representing 8 active live production portals
through documents.yaml adapters -> doc.html@1.0.0 -> all 6 procurement extractors
-> validate_extraction + contracts models.Notice.model_validate, plus tests the
upgraded ModelVerifiedNoticeExtractor fields (published_at, location, max_price,
见PDF附件).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from miaoqia.contracts import models
from miaoqia.evidence.extensions.packs import load_documents
from miaoqia.sdk import Document, ExtractionContext, html_to_document
from miaoqia.sdk.validation import validate_extraction

from miaoqia_pack_procurement.extractors.amendment_notice import AmendmentNoticeExtractor
from miaoqia_pack_procurement.extractors.contract_notice import ContractNoticeExtractor
from miaoqia_pack_procurement.extractors.intent_notice import IntentNoticeExtractor
from miaoqia_pack_procurement.extractors.llm_verified import ModelVerifiedNoticeExtractor
from miaoqia_pack_procurement.extractors.result_notice import ResultNoticeExtractor
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.extractors.termination_notice import TerminationNoticeExtractor
from miaoqia_pack_procurement.validation import validate

PACKS = Path(__file__).resolve().parents[3]
EXTRACTORS = (
    TenderNoticeExtractor(),
    ResultNoticeExtractor(),
    AmendmentNoticeExtractor(),
    TerminationNoticeExtractor(),
    ContractNoticeExtractor(),
    IntentNoticeExtractor(),
)


def _extract_single(html: str, source_id: str) -> dict:
    doc = Document(html_to_document(html, snapshot_ref="snp_01J00000000000000000000001"))
    matched = [ex for ex in EXTRACTORS if ex.applies(doc, {"source_id": source_id})]
    assert len(matched) == 1, f"{source_id}: expected 1 matching extractor, got {[e.id for e in matched]}"
    ex = matched[0]
    ctx = ExtractionContext(doc, f"{ex.id}@{ex.version}")
    res = ex.extract(doc, ctx)
    assert len(res.facts) == 1, f"{source_id} ({ex.id}): expected 1 fact, got {res.facts} warnings={res.warnings}"
    errors = validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate)
    assert errors == [], f"{source_id} ({ex.id}): {errors}"
    now = datetime(2026, 11, 24, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    full = {
        "id": "ntc_01J00000000000000000000001",
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "snapshot_ref": doc.snapshot_ref,
        "revision_ref": "exr_01J00000000000000000000001",
        "rights_tags": [f"public:{source_id}"],
        "classification": "public",
        "observed_at": now,
        "recorded_at": now,
        **res.facts[0],
    }
    models.Notice.model_validate(full)
    return res.facts[0]


def test_live_source_templates_across_eight_active_portals():
    adapters = load_documents(PACKS)

    # 1. anhui-ggzy-construction: engineering tender with trailing project code + KV award table
    ah_tender = _extract_single(
        "<html><body><p>蚌埠国家高新区皖北智慧物流基地EPC项目招标公告BB2026SQGCZ1771</p>"
        "<p>公示时间：20261119</p>"
        "<p>项目编号：BB2026SQGCZ1771</p>"
        "<p>招标人：蚌埠高新投资集团有限公司</p>"
        "<p>项目地点：蚌埠市</p>"
        "<p>预算金额：3500万元</p>"
        "<p>最高限价：3400万元</p></body></html>",
        "anhui-ggzy-construction",
    )
    assert ah_tender["notice_type"] == "tender"
    assert ah_tender["budget"]["value"] == "35000000"
    assert ah_tender["max_price"]["value"] == "34000000"
    assert ah_tender["location"]["code"] == "340300"

    ah_award = _extract_single(
        "<html><body><p>望江县老旧小区改造项目中标结果公示</p><p>公示时间：20261118</p>"
        "<table><tr><td>招标人</td><td>望江县住建局</td></tr>"
        "<tr><td>中标人</td><td>安徽博冠电力工程有限公司</td></tr>"
        "<tr><td>中标价</td><td>4453348.33元</td></tr></table></body></html>",
        "anhui-ggzy-construction",
    )
    assert ah_award["notice_type"] == "award"
    assert ah_award["lots"][0]["bid_results"][0]["bidder"]["name_raw"] == "安徽博冠电力工程有限公司"
    assert ah_award["lots"][0]["bid_results"][0]["price"]["value"] == "4453348.33"

    # 2. anhui-government-procurement-spa (JSON adapter -> CCGP tender)
    ah_ccgp_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "合肥市某医院医疗设备采购项目公开招标公告",
                "content": (
                    "<p>项目编号：2026AFWGZ001</p>"
                    "<p>预算金额：180万元</p>"
                    "<p>提交投标文件截止时间：2026年12月10日09点30分</p>"
                    "<p>一、采购人信息</p><p>名 称：合肥市第一人民医院</p>"
                    "<p>二、采购代理机构信息</p><p>名 称：安徽公共资源交易集团有限公司</p>"
                ),
            }
        },
    }).encode("utf-8")
    ah_ccgp_fact = _extract_single(adapters["anhui-government-procurement-spa"].to_html(ah_ccgp_raw), "anhui-government-procurement-spa")
    assert ah_ccgp_fact["buyer"]["name_raw"] == "合肥市第一人民医院"
    assert ah_ccgp_fact["budget"]["value"] == "1800000"

    # 3. national-public-resources: SOE 询比公告 + China Telecom 见PDF附件
    npr_xb = _extract_single(
        "<h1>中电鸿信信息科技有限公司项目（宿迁ICT）询比公告</h1>"
        "<p>发布时间：2026-11-20 18:00</p><p>采购人：中电鸿信信息科技有限公司</p>"
        "<p>项目地点：宿迁市</p>",
        "national-public-resources",
    )
    assert npr_xb["notice_type"] == "tender" and npr_xb["location"]["code"] == "321300"

    npr_pdf_pending = _extract_single(
        "<h1>中国电信江苏公司云平台软件采购项目中标候选人公示</h1>"
        "<p>发布时间：2026-11-21 19:34</p><p>见PDF附件</p>",
        "national-public-resources",
    )
    assert npr_pdf_pending["notice_type"] == "candidate" and npr_pdf_pending["result_details_pending"] is True

    # 4. hunan-government-procurement (Zcy JSON -> anhui_ccgp_html adapter)
    hn_raw = json.dumps({
        "success": True,
        "result": {
            "data": {
                "title": "长沙市智慧环保监测系统采购项目竞争性磋商公告",
                "content": "<p>项目编号：HN-2026-088</p><p>预算金额：95万元</p><p>采购人：长沙市生态环境局</p>",
            }
        },
    }).encode("utf-8")
    hn_fact = _extract_single(adapters["hunan-government-procurement"].to_html(hn_raw), "hunan-government-procurement")
    assert hn_fact["notice_type"] == "tender" and hn_fact["buyer"]["name_raw"] == "长沙市生态环境局"

    # 5. sichuan-ggzy-construction (h2 heading via primary_title)
    sc_html = (
        '<div class="detailed-box"><h2 class="detailed-title">成都市轨道交通机电安装工程招标公告</h2>'
        '<div class="detailed-content"><p>项目编号：SC-2026-12</p><p>招标人：成都轨道建设管理有限公司</p>'
        '<p>项目地点：成都市</p></div></div>'
    )
    sc_fact = _extract_single(sc_html, "sichuan-ggzy-construction")
    assert sc_fact["notice_type"] == "tender" and sc_fact["location"]["code"] == "510100"

    # 6. crccep-bidding-mat (JSON adapter)
    crccep_raw = json.dumps({
        "noticeTitle": "某石化基地防爆电气物资公开招标公告",
        "noticeContent": "<p>项目编号：CRCCEP-2026-01</p><p>招标人：中国化学工程某公司</p>",
    }).encode("utf-8")
    crccep_fact = _extract_single(adapters["crccep-bidding-mat"].to_html(crccep_raw), "crccep-bidding-mat")
    assert crccep_fact["notice_type"] == "tender" and crccep_fact["project_code"]["value"] == "CRCCEP-2026-01"

    # 7. bfjsjt-tender (normalized tender HTML)
    bf_html = (
        "<h1>北方建设集团沥青采购招标公告</h1>"
        "<p>项目编号：BF-2026-55</p><p>招标人：新疆北方建设集团有限公司</p>"
    )
    bf_fact = _extract_single(bf_html, "bfjsjt-tender")
    assert bf_fact["notice_type"] == "tender" and bf_fact["buyer"]["name_raw"] == "新疆北方建设集团有限公司"

    # 8. suzhou-ggzy-trade (h3 EWB heading via primary_title)
    sz_html = (
        "<h3>苏州市工业园区市政道路工程招标公告</h3>"
        "<p>发布时间：2026-11-22</p><p>项目编号：SZ-2026-77</p>"
        "<p>招标人：苏州工业园区城建局</p><p>项目地点：苏州市</p>"
    )
    sz_fact = _extract_single(sz_html, "suzhou-ggzy-trade")
    assert sz_fact["notice_type"] == "tender" and sz_fact["location"]["code"] == "320500"


def test_llm_verified_verifies_max_price_published_at_location_and_pdf_pending():
    from miaoqia.sdk.validation import evidence_links

    html = (
        "<h1>杭州市某医院信息化升级项目招标公告</h1>"
        "<p>发布时间：2026-11-20</p>"
        "<p>项目地点：杭州市西湖区</p>"
        "<p>采购人：杭州市第一人民医院</p>"
        "<p>预算金额：260万元</p>"
        "<p>最高限价：250万元</p>"
        "<p>无效日期文本</p>"
        "<p>未知外星区划</p>"
    )
    doc = Document(html_to_document(html, snapshot_ref="snp_01J00000000000000000000002"))
    extractor = ModelVerifiedNoticeExtractor(
        lambda _doc: {
            "notice_type": "tender",
            "title_quote": "杭州市某医院信息化升级项目招标公告",
            "buyer_quote": "杭州市第一人民医院",
            "budget_quote": "260万元",
            "max_price_quote": "250万元",
            "published_at_quote": "2026-11-20",
            "location_quote": "杭州市西湖区",
        }
    )
    ctx = ExtractionContext(doc, f"{extractor.id}@{extractor.version}")
    res = extractor.extract(doc, ctx)
    assert len(res.facts) == 1
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    f = res.facts[0]
    assert f["max_price"]["value"] == "2500000"
    assert f["published_at"]["value"] == "2026-11-19T16:00:00Z"
    assert f["location"]["code"] == "330106"

    # Unparseable published_at / unresolvable location / invalid max_price must leave ZERO orphan ev_ refs
    bad_ext = ModelVerifiedNoticeExtractor(
        lambda _doc: {
            "notice_type": "tender",
            "title_quote": "杭州市某医院信息化升级项目招标公告",
            "max_price_quote": "未知外星区划",
            "published_at_quote": "无效日期文本",
            "location_quote": "未知外星区划",
        }
    )
    ctx_bad = ExtractionContext(doc, f"{bad_ext.id}@{bad_ext.version}")
    res_bad = bad_ext.extract(doc, ctx_bad)
    assert len(res_bad.facts) == 1
    assert validate_extraction(doc, res_bad.facts, ctx_bad.evidence, semantic_validator=validate) == []
    assert set(ctx_bad.evidence) == {ref for _, ref in evidence_links(res_bad.facts)}
    assert "max_price" not in res_bad.facts[0]
    assert "published_at" not in res_bad.facts[0]
    assert "location" not in res_bad.facts[0]

    # Top-level result_details_pending_quote ("见PDF附件") verified verbatim
    pdf_doc = Document(html_to_document("<h1>某项目成交候选人公示</h1><p>见PDF附件</p>", "snp_01J00000000000000000000003"))
    pend_ext = ModelVerifiedNoticeExtractor(
        lambda _doc: {
            "notice_type": "candidate",
            "title_quote": "某项目成交候选人公示",
            "result_details_pending_quote": "见PDF附件",
        }
    )
    ctx_pend = ExtractionContext(pdf_doc, f"{pend_ext.id}@{pend_ext.version}")
    res_pend = pend_ext.extract(pdf_doc, ctx_pend)
    assert len(res_pend.facts) == 1 and res_pend.facts[0]["result_details_pending"] is True
    assert validate_extraction(pdf_doc, res_pend.facts, ctx_pend.evidence, semantic_validator=validate) == []


def test_m2_attachment_only_notice_renders_metadata_and_empty_files_still_rejected():
    import pytest

    adapters = load_documents(PACKS)
    m2 = adapters["m2-bid-list"]
    att_only_raw = json.dumps({
        "code": 200,
        "data": {
            "tenderInfoId": "25989",
            "noticeName": "浦东新区幕墙及门窗工程钢材采购招标公告",
            "tenderCode": "M2-2026-25989",
            "tenderCompanyName": "上海浦东某建设有限公司",
            "publishedAt": "2026-11-20 10:00:00",
            "address": "上海市浦东新区",
            "context": "",
            "files": [{"id": "2122640517246799873", "name": "招标文件.doc", "url": "https://example.invalid/a.doc"}],
        },
    }).encode("utf-8")
    fact = _extract_single(m2.to_html(att_only_raw), "m2-bid-list")
    assert fact["notice_type"] == "tender"
    assert fact["project_code"]["value"] == "M2-2026-25989"
    assert fact["buyer"]["name_raw"] == "上海浦东某建设有限公司"
    assert fact["location"]["code"] == "310115"

    empty_raw = json.dumps({"data": {"noticeName": "无正文无附件公告", "context": "", "files": []}}).encode("utf-8")
    with pytest.raises(ValueError, match="announcement title or body missing"):
        m2.to_html(empty_raw)


def test_m2_short_body_notice_preserves_json_envelope_metadata_and_region():
    adapters = load_documents(PACKS)
    m2 = adapters["m2-bid-list"]
    short_body_raw = json.dumps({
        "code": "200",
        "msg": "成功",
        "data": {
            "tenderInfoId": "26079",
            "noticeName": "多田套合-劳务分包工程-竞争性谈判",
            "projectName": "衢江区多田套合农用地布局优化项目",
            "tenderCode": "ZBRW-2026-000946",
            "tenderCompanyName": "浙江省铁路建工集团有限公司",
            "publishedAt": "2026-11-20 17:21:04",
            "bidDeadlineTime": "2026-11-27 17:20:00",
            "address": "浙江省衢州市衢江区",
            "context": "<p>详见招标公告</p>",
        },
    }, ensure_ascii=False).encode("utf-8")
    fact = _extract_single(m2.to_html(short_body_raw), "m2-bid-list")
    assert fact["notice_type"] == "tender"
    assert fact["title"]["value"] == "多田套合-劳务分包工程-竞争性谈判"
    assert fact["project_code"]["value"] == "ZBRW-2026-000946"
    assert fact["buyer"]["name_raw"] == "浙江省铁路建工集团有限公司"
    assert fact["location"]["code"] == "330803"
