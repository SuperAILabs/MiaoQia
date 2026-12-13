"""Shenzhen Public Resources Trading Platform (www.szggzy.com) JSON list & detail adapter."""
from __future__ import annotations

from datetime import date
from html import escape
import json
import re
from urllib.parse import SplitResult, parse_qs

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, Window,
)
from miaoqia.sdk.source_html import serialize

from .ccgp_http import checked_html, official_url, require_official, visible_text
from .regional_works import _date, _json_object, _json_response, _json_rows

_DIGITS_ID = re.compile(r"^[0-9]{1,20}$")


def _render_detail_body(body: object) -> str:
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise ValueError("shenzhen-ggzy detail response missing data object")
    data = body["data"]
    content = data.get("txt") or data.get("content") or ""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("shenzhen-ggzy detail response has no content")
    title = str(data.get("title") or data.get("noticeTitle") or "").strip()
    pub_time = str(data.get("releaseTime") or data.get("publishTime") or "").strip()

    doc = checked_html(f"<div>{content}</div>")
    for unwanted in doc.xpath(".//script|.//style|.//meta|.//title"):
        parent = unwanted.getparent()
        if parent is not None:
            parent.remove(unwanted)
    body_text = visible_text(doc)
    if not body_text:
        raise ValueError("shenzhen-ggzy detail body has no visible text")

    parts: list[str] = []
    if title:
        parts.append(f"<h1>{escape(title)}</h1>")
    if pub_time and "发布时间" not in body_text:
        parts.append(f"<p>发布时间：{escape(pub_time)}</p>")
    parts.append(serialize(doc, with_tail=False))
    from ..documents import extract_json_envelope_rows, render_origin_envelope_table

    if env_tbl := render_origin_envelope_table(extract_json_envelope_rows(data)):
        parts.append(env_tbl)
    return f"<html><body>{''.join(parts)}</body></html>"


def shenzhen_ggzy_html(raw: bytes) -> str:
    """将深圳公共资源交易中心详情接口 JSON 转为语义化公告 HTML。"""
    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("shenzhen-ggzy detail response is not UTF-8 JSON") from exc
    return _render_detail_body(body)


class ShenzhenGgzy:
    """深圳公共资源交易公共服务平台（政府采购、工程建设、医用耗材 JSON 接口）。"""

    source_id = "shenzhen-ggzy"
    origin = "https://www.szggzy.com"
    contract_version = 2
    windowed = False
    ordered_by_publication = True
    page_size = 50
    list_path = "/cms/api/v1/trade/content/page"
    detail_path = "/cms/api/v1/trade/content/detail"
    channel_ids: dict[str, int] = {
        "gp": 2850,
        "works": 2851,
        "medical-consumables": 2856,
    }

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.channel_ids)

    def _channel_id(self, channel: str) -> int:
        cid = self.channel_ids.get(channel)
        if cid is None:
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        return cid

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        cid = self._channel_id(channel)
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        return FetchRequest.post_json(
            self.origin + self.list_path,
            {"page": page, "size": self.page_size, "channelId": cid, "siteCode": "szggzy"},
            headers=(("Accept", "application/json"),),
        )

    def detail_address(self, href: str) -> SplitResult | None:
        address = official_url(self.origin, self.origin, href)
        if address is None or address.fragment or address.path != self.detail_path:
            return None
        params = parse_qs(address.query, keep_blank_values=True)
        vals = params.get("contentId", [])
        if set(params) != {"contentId"} or len(vals) != 1 or not _DIGITS_ID.fullmatch(vals[0]):
            return None
        return address

    def notice_key(self, address: SplitResult) -> str | None:
        if address.path != self.detail_path:
            return None
        params = parse_qs(address.query, keep_blank_values=True)
        vals = params.get("contentId", [])
        if set(params) == {"contentId"} and len(vals) == 1 and _DIGITS_ID.fullmatch(vals[0]):
            return vals[0]
        return None

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        self._channel_id(channel)
        address = require_official(self.origin, response)
        if address.path != self.list_path or address.query or address.fragment:
            raise ValueError(f"response outside {self.source_id} listing route")
        body = _json_response(response, accept_html_label=True)
        data = _json_object(body.get("data"))
        rows = _json_rows(data.get("content"))
        refs: dict[str, DetailRef] = {}
        for row in rows:
            raw_cid = row.get("contentId") if row.get("contentId") is not None else row.get("id")
            key = str(raw_cid).strip() if raw_cid is not None else ""
            if not _DIGITS_ID.fullmatch(key):
                raise ValueError(f"invalid contentId {raw_cid!r} in {self.source_id}")
            title = str(row.get("title") or row.get("noticeTitle") or "").strip()
            pub: date | None = None
            for field in ("releaseTime", "publishTime", "updateTime"):
                pub = _date(row.get(field))
                if pub is not None:
                    break
            if not title or pub is None:
                raise ValueError(f"invalid {self.source_id} announcement row {key}")
            detail_url = f"{self.origin}{self.detail_path}?contentId={key}"
            refs.setdefault(key, DetailRef(key, detail_url, pub, title))

        last_flag = data.get("last")
        total_pages = data.get("totalPages")
        if not rows:
            has_next = False
        elif isinstance(last_flag, bool):
            has_next = not last_flag
        elif isinstance(total_pages, int) and total_pages >= 0:
            has_next = total_pages > 1
        else:
            has_next = len(rows) >= self.page_size
        return ListPage(tuple(refs.values()), has_next, ordered_by_publication=True)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        self._channel_id(channel)
        address = self.detail_address(ref.source_url)
        if address is None or self.notice_key(address) != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail reference")
        return (
            DetailFetch(
                ref.source_key,
                FetchRequest("GET", address.geturl(), headers=(("Accept", "application/json"),)),
            ),
        )

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        if self.detail_address(response.url) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        body = _json_response(response, accept_html_label=True)
        _render_detail_body(body)

    def to_html(self, raw: bytes) -> str:
        return shenzhen_ggzy_html(raw)
