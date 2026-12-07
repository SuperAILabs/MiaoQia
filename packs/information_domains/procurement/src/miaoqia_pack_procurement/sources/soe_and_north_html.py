"""Paginated static HTML adapters for central SOE portals and Shijiazhuang GGZY."""
from __future__ import annotations

from datetime import date
from html import escape
import re
from urllib.parse import SplitResult

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, Window,
)
from miaoqia.sdk.source_html import HtmlElement, serialize

from . import html_text
from .ccgp_http import (
    checked_html, official_url, publication_date, require_official, response_html, visible_text,
)

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_PATH_DAY = re.compile(r"/(20\d{2})(\d{2})(\d{2})/")


def _strip_default_port(address: SplitResult) -> SplitResult:
    if (address.scheme == "https" and address.netloc.endswith(":443")) or (
        address.scheme == "http" and address.netloc.endswith(":80")
    ):
        host, _, _ = address.netloc.rpartition(":")
        return address._replace(netloc=host)
    return address


def _has_class_expr(tokens: tuple[str, ...]) -> str:
    return " or ".join(
        f"contains(concat(' ', normalize-space(@class), ' '), ' {token} ')"
        for token in tokens
    )


class _PaginatedHtmlBoard:
    """Shared base for paginated static HTML procurement notice boards."""

    contract_version = 2
    windowed = False
    ordered_by_publication = False
    row_xpath = "//ul/li|//table//tr"
    heading_xpaths: tuple[str, ...] = ("//h1", "//h2", "//h3")
    body_class_tokens: tuple[str, ...] = ("Content",)
    body_xpaths: tuple[str, ...] = ()
    strip_xpaths: tuple[str, ...] = ()
    unwrap_inline_tags: tuple[str, ...] = ()
    channel_bases: dict[str, str] = {}
    detail_path_pattern: re.Pattern[str]

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.channel_bases)

    def _channel_base(self, channel: str) -> str:
        base = self.channel_bases.get(channel)
        if base is None:
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        return base

    def _page_filename(self, page: int) -> str:
        return "index.jhtml" if page == 1 else f"index_{page}.jhtml"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        if re.fullmatch(rf"{base}/index\.jhtml", path):
            return 1
        match = re.fullmatch(rf"{base}/index_([1-9][0-9]{{0,5}})\.jhtml", path)
        return int(match.group(1)) if match is not None else None

    def _page_url(self, channel: str, page: int) -> str:
        return f"{self.origin}{self._channel_base(channel)}/{self._page_filename(page)}"

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        self._channel_base(channel)
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        return FetchRequest("GET", self._page_url(channel, page))

    def detail_address(self, href: str) -> SplitResult | None:
        address = official_url(self.origin, self.origin, href)
        if address is None or address.query or address.fragment:
            return None
        normalized = _strip_default_port(address)
        return normalized if self.detail_path_pattern.fullmatch(normalized.path) else None

    def notice_key(self, address: SplitResult) -> str | None:
        match = self.detail_path_pattern.fullmatch(address.path)
        if match is None:
            return None
        groupdict = match.groupdict()
        if "category" in groupdict and groupdict["category"]:
            return f"{groupdict['category']}-{groupdict['notice_id']}"
        return groupdict["notice_id"]

    def _pick_row_match(self, row: HtmlElement) -> tuple[SplitResult, str, str] | None:
        best: tuple[SplitResult, str, str, int] | None = None
        for link in row.xpath(".//a[@href]"):
            if link.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            detail = self.detail_address(link.get("href", ""))
            if detail is None:
                continue
            key = self.notice_key(detail)
            if not key:
                continue
            title = (link.get("title") or visible_text(link)).strip()
            if not title:
                continue
            score = len(title) + (1000 if link.get("title") else 0)
            if best is None or score > best[3]:
                best = (detail, key, title, score)
        return None if best is None else best[:3]

    def _row_date(self, row: HtmlElement, detail: SplitResult) -> date | None:
        row_text = " ".join(row.xpath(".//text()"))
        parsed = publication_date(row_text)
        if parsed is not None:
            return parsed
        match = _PATH_DAY.search(detail.path)
        if match is not None:
            try:
                return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                return None
        return None

    def _has_next_page(self, doc: HtmlElement, current: int) -> bool:
        next_name = self._page_filename(current + 1)
        pattern = re.compile(rf"(?:^|/|['\"\(]){re.escape(next_name)}(?:$|['\"\)])")
        for node in doc.xpath("//a[@href or @onclick]"):
            for attr in ("href", "onclick"):
                val = node.get(attr)
                if val and pattern.search(val):
                    return True
        return False

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        address = require_official(self.origin, response)
        if address.query or address.fragment:
            raise ValueError(f"unexpected query/fragment in {self.source_id} listing route")
        current = self._page_from_path(channel, _strip_default_port(address).path)
        if current is None:
            raise ValueError(f"response outside {self.source_id} listing route")
        doc = checked_html(html_text(response))
        refs: dict[str, DetailRef] = {}
        for row in doc.xpath(self.row_xpath):
            if row.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            matched = self._pick_row_match(row)
            if matched is None:
                continue
            detail, key, title = matched
            published = self._row_date(row, detail)
            if published is None:
                continue
            refs.setdefault(key, DetailRef(key, detail.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id} page {current}")
        has_next = self._has_next_page(doc, current)
        return ListPage(
            tuple(refs.values()),
            has_next,
            ordered_by_publication=self.ordered_by_publication,
            reported_page=current,
        )

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        self._channel_base(channel)
        address = self.detail_address(ref.source_url)
        if address is None or self.notice_key(address) != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail reference")
        return (DetailFetch(ref.source_key, FetchRequest("GET", address.geturl())),)

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        body: HtmlElement | None = None
        for xpath in cls.body_xpaths:
            nodes = doc.xpath(xpath)
            body = next((node for node in nodes if visible_text(node)), None)
            if body is not None:
                break
        if body is None and cls.body_class_tokens:
            nodes = doc.xpath(f"//*[{_has_class_expr(cls.body_class_tokens)}]")
            body = next((node for node in nodes if visible_text(node)), None)
        if body is None:
            raise ValueError(f"missing {cls.source_id} notice body container")
        for strip_xp in cls.strip_xpaths:
            for unwanted in body.xpath(strip_xp):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
        if not visible_text(body):
            raise ValueError(f"empty {cls.source_id} notice body container")
        if cls.unwrap_inline_tags:
            tag_xpath = "|".join(f".//{tag}" for tag in cls.unwrap_inline_tags)
            for inline_el in list(body.xpath(tag_xpath)):
                inline_el.drop_tag()
            for container in body.xpath(".//p|.//li|.//td|.//th"):
                if container.text and "\n" in container.text:
                    container.text = re.sub(r"[ \t\r\n]+", " ", container.text)
                for child in container:
                    if child.tail and "\n" in child.tail:
                        child.tail = re.sub(r"[ \t\r\n]+", " ", child.tail)

        prefix_parts = cls._body_prefix_parts(doc, body)
        return f"<html><body>{''.join(prefix_parts)}{serialize(body, with_tail=False)}</body></html>"

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        prefix_parts: list[str] = []
        if not body.xpath(".//h1|.//h2|.//h3"):
            for xp in cls.heading_xpaths:
                nodes = doc.xpath(xp)
                heading = next((visible_text(n).strip() for n in nodes if visible_text(n).strip()), "")
                if heading:
                    prefix_parts.append(f"<h1>{escape(heading)}</h1>")
                    break
        return prefix_parts

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        if self.detail_address(response.url) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


class ChinaTenderSoe(_PaginatedHtmlBoard):
    source_id = "china-tender-soe"
    origin = "https://www.china-tender.com.cn"
    page_size = 12
    channel_bases = {
        "tenders": "/zbgg",
        "changes": "/bggg",
        "results": "/jggg",
    }
    row_xpath = "//div[contains(concat(' ', normalize-space(@class), ' '), ' List2 ')]//ul/li"
    detail_path_pattern = re.compile(
        r"/(?P<category>(?:zb|bg|jg|zg)(?:hw|gc|fw|gg|ys))/(?P<notice_id>[0-9]{1,20})\.jhtml"
    )
    body_class_tokens = ("Contnet", "Jknr", "ConBox1", "Content")
    heading_xpaths = (
        "//h1",
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' ConBox1 ')]//*[self::h2 or self::h3 or contains(@class,'title') or contains(@class,'Title')]",
        "//h2",
    )


class CsgBiddingSoe(_PaginatedHtmlBoard):
    source_id = "csg-bidding"
    origin = "https://www.bidding.csg.cn"
    page_size = 10
    channel_bases = {
        "tenders": "/zbgg",
        "results": "/zbhxrgs",
    }
    row_xpath = "//div[contains(concat(' ', normalize-space(@class), ' '), ' List2 ')]//ul/li"
    detail_path_pattern = re.compile(
        r"/(?P<category>zbgg|zbcg|lxcggg|zbhxrgs|zbjggg|bggg|gsgg)/(?P<notice_id>[0-9]{1,20})\.jhtml"
    )
    body_class_tokens = ("Content", "content")


class ShijiazhuangGgzy(_PaginatedHtmlBoard):
    source_id = "shijiazhuang-ggzy-construction"
    origin = "https://www.sjzsggzyjyzx.org.cn"
    page_size = 10
    channel_bases = {
        "construction-tenders": "/jyxxgczb",
        "construction-results": "/jyxxgcgs",
    }
    row_xpath = "//ul[contains(concat(' ', normalize-space(@class), ' '), ' panel-list ')]/li"
    detail_path_pattern = re.compile(r"/(?P<category>jyxx[a-z0-9]+)/(?P<notice_id>[0-9]{1,20})\.jhtml")
    body_class_tokens = ("glo-template__article", "content")
    unwrap_inline_tags = ("span", "font", "u", "b", "strong", "em", "i")


class ChnEnergyBidding(_PaginatedHtmlBoard):
    source_id = "chnenergy-bidding"
    origin = "https://www.chnenergybidding.com.cn"
    page_size = 15
    channel_bases = {
        "goods-tenders": "/bidweb/001/001002",
        "engineering-tenders": "/bidweb/001/001003",
        "candidates": "/bidweb/001/001006",
        "awards": "/bidweb/001/001007",
    }
    row_xpath = "//ul/li"
    detail_path_pattern = re.compile(
        rf"/bidweb/001/(?P<category>00100[1-9])/[0-9]+/20\d{{6}}/(?P<notice_id>{_UUID})\.html"
    )
    body_class_tokens = ("article-info",)
    body_xpaths = ("//article",)
    heading_xpaths = ("//article//h1", "//article//h2", "//h1", "//h2")

    def _page_filename(self, page: int) -> str:
        return "moreinfo.html" if page == 1 else f"{page}.html"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        if re.fullmatch(rf"{base}/moreinfo\.html", path):
            return 1
        match = re.fullmatch(rf"{base}/([1-9][0-9]{{0,5}})\.html", path)
        return int(match.group(1)) if match is not None else None


class BeijingGgzy(_PaginatedHtmlBoard):
    """北京市公共资源交易服务平台（政府采购+工程建设静态HTML列表与正文）。"""

    source_id = "beijing-ggzy"
    origin = "https://ggzyfw.beijing.gov.cn"
    page_size = 10
    channel_bases = {
        "gp-awards": "/jyxxzbjggg",
        "construction-awards": "/jyxxzbgg",
        "construction-candidates": "/jyxxzbhxrgs",
        "gp-tenders": "/jyxxcggg",
        "construction-tenders": "/jyxxggjtbyqs",
        "gp-amendments": "/jyxxgzsx",
        "construction-amendments": "/jyxxgcjsgzgg",
    }
    row_xpath = "//ul[contains(concat(' ', normalize-space(@class), ' '), ' article-listjy2 ')]/li"
    detail_path_pattern = re.compile(r"/(?P<category>jyxx[a-z0-9]+)/20\d{6}/(?P<notice_id>[0-9]{1,20})\.html")
    body_class_tokens = ("newsCon",)
    strip_xpaths = (".//style", ".//script")

    def _page_filename(self, page: int) -> str:
        return "index.html" if page == 1 else f"index_{page}.html"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        if re.fullmatch(rf"{base}/index\.html", path):
            return 1
        match = re.fullmatch(rf"{base}/index_([1-9][0-9]{{0,5}})\.html", path)
        return int(match.group(1)) if match is not None else None

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        parts: list[str] = []
        title = ""
        for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' div-title ')]"):
            direct = " ".join((node.text or "").split())
            if direct:
                title = direct
                break
            lines = [ln.strip() for ln in visible_text(node).splitlines() if ln.strip()]
            for ln in lines:
                cleaned = re.sub(r"交易项目编号[：:].*$", "", ln).strip()
                if cleaned:
                    title = cleaned
                    break
            if title:
                break
        if title and not body.xpath(".//h1"):
            parts.append(f"<h1>{escape(title)}</h1>")

        if "发布时间" not in visible_text(body):
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' div-title2 ')]"):
                meta_text = " ".join(visible_text(node).split())
                if (m := re.search(r"发布时间[：:]\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", meta_text)):
                    parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    break
        return parts


class BeijingCcgp(_PaginatedHtmlBoard):
    """北京市政府采购网（市级与区级采购/结果/合同/更正静态 .htm 列表与正文）。"""

    source_id = "beijing-ccgp"
    origin = "http://www.ccgp-beijing.gov.cn"
    page_size = 20
    channel_bases = {
        "sj-tenders": "/xxgg/sjxxgg/zbgg/A002004001001",
        "sj-awards": "/xxgg/sjxxgg/zbggs/A002004001002",
        "sj-contracts": "/xxgg/sjxxgg/htgg/A002004001003",
        "sj-amendments": "/xxgg/sjxxgg/gzgg/A002004001004",
        "qj-tenders": "/xxgg/qjxxgg/qjzbgg/A002004002001",
        "qj-awards": "/xxgg/qjxxgg/qjzbggs/A002004002002",
        "qj-contracts": "/xxgg/qjxxgg/qjhtgg/A002004002003",
        "qj-amendments": "/xxgg/qjxxgg/qjgzgg/A002004002004",
    }
    row_xpath = "//ul[contains(concat(' ', normalize-space(@class), ' '), ' inner-ul ')]/li"
    detail_path_pattern = re.compile(
        r"/xxgg/(?P<category>(?:sjxxgg|qjxxgg)/[a-z0-9]+)/20\d{2}/\d{2}/(?P<notice_id>[0-9A-Za-z_-]{8,64})\.htm"
    )
    body_class_tokens = ("vT_detail_content", "mainTextBox")
    strip_xpaths = (".//style", ".//script")

    def _page_url(self, channel: str, page: int) -> str:
        return f"{self.origin}{self._channel_base(channel)}index_{page}.htm"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        match = re.fullmatch(rf"{base}index_([1-9][0-9]{{0,5}})\.htm", path)
        return int(match.group(1)) if match is not None else None

    def _has_next_page(self, doc: HtmlElement, current: int) -> bool:
        target = f"index_{current + 1}.htm"
        return any(target in (node.get("href") or "") for node in doc.xpath("//a[@href]"))

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        parts: list[str] = []
        if not body.xpath(".//h1"):
            for xp in (
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' xl-box-t ')]//h1",
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' xl-box-t ')]//p",
                "//title",
            ):
                for node in doc.xpath(xp):
                    title = " ".join(visible_text(node).split())
                    if title:
                        parts.append(f"<h1>{escape(title)}</h1>")
                        break
                if parts:
                    break
        if "发布时间" not in visible_text(body):
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' xl-box-t ')]/span"):
                meta_text = " ".join(visible_text(node).split())
                if (m := re.search(r"(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", meta_text)):
                    parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    break
        return parts


china_tender_html = ChinaTenderSoe().to_html
csg_bidding_html = CsgBiddingSoe().to_html
shijiazhuang_ggzy_html = ShijiazhuangGgzy().to_html
chnenergy_bidding_html = ChnEnergyBidding().to_html
beijing_ggzy_html = BeijingGgzy().to_html
beijing_ccgp_html = BeijingCcgp().to_html
