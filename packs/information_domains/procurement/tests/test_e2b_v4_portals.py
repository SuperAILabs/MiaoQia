"""Targeted tests for Stage E2-B V4 portal fixes (SjtuCg ops_uuid preflight, Xuzhou attach-only, modal guard, PDF layout)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from miaoqia.acquisition.api.handlers import FetchResponse, SourceBlocked, Window
from miaoqia.sdk.normalize import parse_pdf_to_document
from miaoqia_pack_procurement.sources.ccgp_http import checked_html
from miaoqia_pack_procurement.sources.trade_html import XuzhouTrade
from miaoqia_pack_procurement.sources.wave16_portals import SjtuCg

WIN = Window(date(2026, 12, 24), date(2026, 12, 24))


def test_sjtu_cg_preflight_rotates_ops_uuid_dynamically():
    h = SjtuCg()
    now = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
    plan = h.list_plan("gg", WIN, 1, now)
    assert plan.preflight.url == "https://pboffice.sjtu.edu.cn/sfw_cms/e?page=cms.psms.gglist&categoryId=103250"
    fresh_uuid = "669eb8a221a90805eebf695c7dc38eb7"
    pref_resp = FetchResponse(
        200,
        "text/html",
        f'<script>data.ops_uuid="{fresh_uuid}";</script>'.encode("utf-8"),
        plan.preflight.url,
    )
    updated = h.check_list_preflight(pref_resp)
    assert updated is not None
    assert ("ops_uuid", fresh_uuid) in updated.form
    assert ("ops_uuid", fresh_uuid) in h.list_request("gg", WIN, 1).form


def test_xuzhou_attach_only_notice_accepted():
    raw = (
        '<a id="viewGuid" value="cms_003001011_bc51f581-4575-42ec-ae46-e05ca6e58c57"></a>'
        '<div class="article-info">'
        '<h1>徐州某幼儿园新建项目施工总承包工程</h1>'
        '<p class="info-sources">发布时间：2026-11-02</p>'
        '<div class="con"><script>function x(){}</script></div>'
        '</div>'
        '<div id="attach" class="con">附件：<a title="招标计划一览表.pdf">招标计划一览表.pdf</a></div>'
    )
    url = "https://ggzy.zwb.xz.gov.cn/jyxx/003001/003001011/20261102/bc51f581-4575-42ec-ae46-e05ca6e58c57.html"
    h = XuzhouTrade()
    h.check_detail(FetchResponse(200, "text/html", raw.encode("utf-8"), url))
    out = h.to_html(raw.encode("utf-8"))
    assert "徐州某幼儿园新建项目施工总承包工程" in out
    assert "详见附件" in out


def test_checked_html_allows_hidden_login_modal_in_full_notice_and_blocks_real_login():
    full_body = "采购项目招标公告正文内容。" * 60
    modal_html = (
        f"<html><head><title>某采购项目招标公告</title></head><body>"
        f"<div class='article-info'><p>{full_body}</p></div>"
        f"<div class='login-modal modal' style='display:none'>"
        f"<form><input type='text'/><input type='password'/></form></div>"
        f"</body></html>"
    )
    doc = checked_html(modal_html)
    assert doc is not None

    real_login_html = (
        "<html><head><title>用户</title></head><body>"
        "<form><input type='text' name='u'/><input type='password' name='p'/></form>"
        "</body></html>"
    )
    with pytest.raises(SourceBlocked, match="login_required"):
        checked_html(real_login_html)


def test_parse_pdf_to_document_prefers_layout_mode():
    fake_page = MagicMock()
    calls = []

    def _extract(**kwargs):
        calls.append(kwargs)
        if kwargs.get("extraction_mode") == "layout":
            return "标段一    预算金额：100万元    采购人：某医院"
        return "flat fallback"

    fake_page.extract_text.side_effect = _extract
    fake_reader = MagicMock()
    fake_reader.is_encrypted = False
    fake_reader.pages = [fake_page]
    with patch("pypdf.PdfReader", return_value=fake_reader):
        doc, _ = parse_pdf_to_document(b"%PDF-1.4 fake", "snp_" + "P" * 26)
    assert calls == [{"extraction_mode": "layout"}]
    assert "标段一" in doc["blocks"][0]["text"]
