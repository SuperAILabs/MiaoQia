"""Regression tests for M3.1 RequirementSlotSpec filtering in TenderNoticeExtractor (guangzhou-ggzy KV noise)."""
from __future__ import annotations

from datetime import datetime, timezone

from miaoqia.contracts import models
from miaoqia.sdk import Document, ExtractionContext, html_to_document
from miaoqia.sdk.canon import is_non_eligibility_slot_text
from miaoqia.sdk.validation import validate_extraction
from miaoqia_pack_procurement.extractors.tender_notice import TenderNoticeExtractor
from miaoqia_pack_procurement.validation import validate


def test_tender_notice_kv_table_filters_schedule_url_and_submission_slots():
    html = """
    <html><body>
      <h1>广州市某医院医疗设备采购项目公开招标公告</h1>
      <p>项目编号：GZ-2026-0881</p>
      <p>采购人：广州市第一人民医院</p>
      <p>预算金额：300万元</p>
      <table>
        <tr><th>获取招标文件时间</th><td>2026-12-01 09:00至2026-12-10 17:00</td></tr>
        <tr><th>获取招标文件网址</th><td>https://ggzy.gz.gov.cn/jyyw/download.html</td></tr>
        <tr><th>投标文件递交方式</th><td>电子递交：通过广州交易集团系统线上上传</td></tr>
        <tr><th>下载资格预审/招标文件的网络地址</th><td>下载资格预审/招标文件的网络地址：广州交易集团有限公司网站（www.gzggzy.cn）</td></tr>
        <tr><th>电子投标要求</th><td>投标人应在截止时间前通过广州交易集团有限公司（广州公共资源交易中心）交易平台网站递交电子投标文件</td></tr>
        <tr><th>其他要求</th><td>其他要求：详见本项目招标公告</td></tr>
        <tr><th>供应商资格要求</th><td>1. 具有独立承担民事责任的能力。2. 投标人须具有有效的医疗器械经营许可证。</td></tr>
      </table>
    </body></html>
    """
    doc = Document(html_to_document(html, snapshot_ref="snp_01J00000000000000000000077"))
    extractor = TenderNoticeExtractor()
    assert extractor.version == "0.5.25"
    assert extractor.applies(doc, {}) is True
    ctx = ExtractionContext(doc, f"{extractor.id}@{extractor.version}")
    res = extractor.extract(doc, ctx)
    assert len(res.facts) == 1
    assert validate_extraction(doc, res.facts, ctx.evidence, semantic_validator=validate) == []
    now = datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    models.Notice.model_validate({
        "id": "ntc_01J00000000000000000000077",
        "version": 1,
        "schema_version": "1.2.0",
        "info_domain": "INF-PROC",
        "snapshot_ref": doc.snapshot_ref,
        "revision_ref": "exr_01J00000000000000000000077",
        "rights_tags": ["public:test"],
        "classification": "public",
        "observed_at": now,
        "recorded_at": now,
        **res.facts[0],
    })
    reqs = res.facts[0]["lots"][0].get("requirements") or []
    texts = [r["text"]["value"] for r in reqs]
    assert texts, "Expected genuine eligibility requirement to be preserved"
    assert all(not is_non_eligibility_slot_text(t) for t in texts)
    assert not any("https://" in t or "递交" in t or "至2026" in t for t in texts)
    assert any("医疗器械经营许可证" in t for t in texts)
