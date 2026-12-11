"""Parameterized Zcygov JSON portal adapters (Gateway Portal & Front Search ES)."""
from __future__ import annotations

import re
from urllib.parse import SplitResult, parse_qs, urlencode

from miaoqia.acquisition.api.handlers import (
    DetailFetch,
    DetailRef,
    FetchRequest,
    FetchResponse,
    ListPage,
    Window,
)

from . import china_date, json_body
from .anhui_ccgp import portal_data
from .ccgp_http import checked_html, official_url, publication_date, require_official, visible_text

_ALLOWED_PAGE = r"[1-9][0-9]{0,6}"


def _clean_title(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    if "<" in stripped and ">" in stripped:
        return " ".join("".join(checked_html(f"<span>{stripped}</span>").itertext()).split())
    return " ".join(stripped.split())


def _guard_json_response(origin: str, response: FetchResponse) -> SplitResult:
    final = require_official(origin, response)
    if response.body.lstrip().startswith(b"<"):
        checked_html(response.body.decode("utf-8", errors="replace"))
        raise ValueError("received HTML instead of JSON from portal API")
    if response.media_type not in ("application/json", "text/plain"):
        raise ValueError(f"unexpected media type {response.media_type} from portal API")
    return final


class _ZcyPortalBase:
    """Shared Zcygov procurement portal protocol parameterized across provinces."""

    source_id: str
    origin: str
    channels: tuple[str, ...]
    list_variant: str = "portal"  # "portal" (/portal/category) or "front_es" (/front/search/category)
    windowed = False
    page_size = 15

    def _list_path(self) -> str:
        return "/front/search/category" if self.list_variant == "front_es" else "/portal/category"

    def _detail_url(self, article_id: str) -> str:
        return f"{self.origin}/portal/detail?{urlencode({'articleId': article_id})}"

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        if channel not in self.channels or type(page) is not int or not re.fullmatch(_ALLOWED_PAGE, str(page)):
            raise ValueError(f"invalid {self.source_id} listing request")
        payload = {"categoryCode": channel, "pageNo": page, "pageSize": self.page_size}
        if self.windowed:
            payload["publishDateBegin"] = window.since.isoformat()
            payload["publishDateEnd"] = window.until.isoformat()
        return FetchRequest.post_json(self.origin + self._list_path(), payload)

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        if channel not in self.channels:
            raise ValueError(f"unknown {self.source_id} channel {channel!r}")
        final = _guard_json_response(self.origin, response)
        if final.path != self._list_path() or final.fragment:
            raise ValueError(f"response outside {self.source_id} listing route")
        if self.list_variant == "front_es":
            body = json_body(response)
            hits = (body.get("hits") or {}).get("hits") if isinstance(body.get("hits"), dict) else None
            if not isinstance(hits, list):
                raise ValueError(f"missing hits.hits in {self.source_id} front_es response")
            items = [h.get("_source") for h in hits if isinstance(h, dict) and isinstance(h.get("_source"), dict)]
        else:
            items = portal_data(response).get("data")
            if not isinstance(items, list):
                raise ValueError(f"missing result.data.data list in {self.source_id} portal response")

        refs: list[DetailRef] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"invalid list item in {self.source_id}")
            raw_id = item.get("articleId")
            if type(raw_id) is int:
                article_id = str(raw_id)
            elif isinstance(raw_id, str) and raw_id.strip():
                article_id = raw_id.strip()
            else:
                raise ValueError(f"list item lacks articleId in {self.source_id}")
            ts = item.get("publishDate")
            pub_str = item.get("publishDateString")
            if type(ts) is int:
                published = china_date(ts)
            elif isinstance(pub_str, str) and pub_str.strip():
                published = publication_date(pub_str)
            else:
                published = None
            if published is None:
                raise ValueError(f"list item lacks valid publishDate in {self.source_id}")
            title = _clean_title(item.get("title"))
            refs.append(DetailRef(article_id, self._detail_url(article_id), published, title))
        return ListPage(tuple(refs), len(items) == self.page_size, ordered_by_publication=True)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        if channel not in self.channels or not ref.source_key:
            raise ValueError(f"invalid detail reference in {self.source_id}")
        target = official_url(self.origin, self.origin, ref.source_url)
        if target is None or target.path != "/portal/detail" or target.fragment:
            raise ValueError(f"detail URL outside official route in {self.source_id}")
        articles = parse_qs(target.query, keep_blank_values=True).get("articleId", [])
        if len(articles) != 1 or articles[0] != ref.source_key:
            raise ValueError(f"mismatched articleId in {self.source_id}")
        return (DetailFetch(ref.source_key, FetchRequest("GET", self._detail_url(ref.source_key))),)

    def check_detail(self, response: FetchResponse) -> None:
        final = _guard_json_response(self.origin, response)
        if final.path != "/portal/detail" or final.fragment:
            raise ValueError(f"detail response outside official route in {self.source_id}")
        content = portal_data(response).get("content")
        if not isinstance(content, str) or not content.strip() or not visible_text(checked_html(content)):
            raise ValueError(f"detail response lacks substantive announcement content in {self.source_id}")


class ShanghaiGovernmentProcurement(_ZcyPortalBase):
    """上海市政府采购网（Gateway Portal 变体）。"""

    source_id = "shanghai-government-procurement"
    origin = "https://www.zfcg.sh.gov.cn"
    list_variant = "portal"
    windowed = True
    page_size = 50
    channels = ("ZcyAnnouncement2", "ZcyAnnouncement3", "ZcyAnnouncement4", "ZcyAnnouncement5", "ZcyAnnouncement1")


class GuangxiGovernmentProcurement(_ZcyPortalBase):
    """广西壮族自治区政府采购网（Gateway Portal 变体）。"""

    source_id = "guangxi-government-procurement"
    origin = "https://zfcg.gxzf.gov.cn"
    list_variant = "portal"
    channels = (
        "ZcyAnnouncement1",
        "ZcyAnnouncement2",
        "ZcyAnnouncement3",
        "ZcyAnnouncement4",
        "ZcyAnnouncement5",
        "ZcyAnnouncement6",
    )


class ShanxiGovernmentProcurement(_ZcyPortalBase):
    """山西省政府采购网（Front Search ES 变体）。"""

    source_id = "shanxi-government-procurement"
    origin = "http://www.ccgp-shanxi.gov.cn"
    list_variant = "front_es"
    windowed = True
    page_size = 50
    channels = ("ZcyAnnouncement1", "ZcyAnnouncement2", "ZcyAnnouncement3", "ZcyAnnouncement4", "ZcyAnnouncement5")


class GuizhouGovernmentProcurement(_ZcyPortalBase):
    """贵州省政府采购网（Front Search ES 变体）。"""

    source_id = "guizhou-government-procurement"
    origin = "http://www.ccgp-guizhou.gov.cn"
    list_variant = "front_es"
    windowed = True
    page_size = 50
    channels = ("ZcyAnnouncement3", "ZcyAnnouncement4", "ZcyAnnouncement5", "ZcyAnnouncement6", "ZcyAnnouncement3012")


class ZhejiangGovernmentProcurement(_ZcyPortalBase):
    """浙江省政府采购网（Gateway Portal 变体，使用浙江专属 categoryCode）。"""

    source_id = "zhejiang-government-procurement"
    origin = "https://zfcg.czt.zj.gov.cn"
    list_variant = "portal"
    windowed = True
    page_size = 50
    channels = ("110-188043", "110-684034", "110-511933", "110-631167", "110-220627")
