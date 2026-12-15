"""Paginated static HTML adapters for central SOE portals and Shijiazhuang GGZY."""
from __future__ import annotations

from datetime import date
from html import escape
import re
from urllib.parse import SplitResult, parse_qs

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, Window,
)
from miaoqia.sdk.source_html import HtmlElement, element, serialize

from ..documents import assemble_notice_html
from ..extractors.notice_title import classify_title_text
from . import html_text
from .ccgp_http import (
    checked_html, official_url, publication_date, require_official, visible_text,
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

    def _list_page_from_address(self, channel: str, address: SplitResult) -> int | None:
        if address.query or address.fragment:
            raise ValueError(f"unexpected query/fragment in {self.source_id} listing route")
        return self._page_from_path(channel, _strip_default_port(address).path)

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        address = require_official(self.origin, response)
        current = self._list_page_from_address(channel, address)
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
        return assemble_notice_html(body_html=serialize(body, with_tail=False), prefix_html="".join(prefix_parts))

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

    @classmethod
    def _clean_raw_html(cls, source: str) -> str:
        return source

    @classmethod
    def _parse_html_text(cls, source: str) -> HtmlElement:
        return checked_html(cls._clean_raw_html(source))

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        if self.detail_address(response.url) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(self._parse_html_text(html_text(response)))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(self._parse_html_text(raw.decode("utf-8")))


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


class FudanCggg(_PaginatedHtmlBoard):
    """复旦大学采购与招标管理中心（WebPlus 静态 HTML 列表与正文，跳过外链 _redirect）。"""

    source_id = "fudan-cggg"
    origin = "https://czzx.fudan.edu.cn"
    page_size = 10
    channel_bases = {
        "goods-tenders": "/hwl",
        "goods-results": "/hwl_39574",
        "services-tenders": "/fwl",
        "services-results": "/fwl_39575",
        "works-tenders": "/gcl",
        "works-results": "/gcl_39576",
        "single-source": "/dylyshqgs_39584",
    }
    row_xpath = "//li[contains(concat(' ', normalize-space(@class), ' '), ' news ')]"
    detail_path_pattern = re.compile(
        r"/(?P<category>[0-9a-f]{2}/[0-9a-f]{2})/(?P<notice_id>c\d+a\d+)/page\.htm"
    )
    body_class_tokens = ("wp_articlecontent",)
    strip_xpaths = (".//style", ".//script")

    def _page_filename(self, page: int) -> str:
        return "list.htm" if page == 1 else f"list{page}.htm"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        if re.fullmatch(rf"{base}/list\.htm", path):
            return 1
        match = re.fullmatch(rf"{base}/list([1-9][0-9]{{0,5}})\.htm", path)
        return int(match.group(1)) if match is not None else None

    def notice_key(self, address: SplitResult) -> str | None:
        match = self.detail_path_pattern.fullmatch(address.path)
        return match.group("notice_id") if match is not None else None

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        parts: list[str] = []
        if not body.xpath(".//h1"):
            for node in doc.xpath("//h1[contains(concat(' ', normalize-space(@class), ' '), ' arti_title ')]"):
                title = " ".join(visible_text(node).split())
                if title:
                    parts.append(f"<h1>{escape(title)}</h1>")
                    break
        if "发布时间" not in visible_text(body):
            for node in doc.xpath("//span[contains(concat(' ', normalize-space(@class), ' '), ' arti_update ')]"):
                meta_text = " ".join(visible_text(node).split())
                if (m := re.search(r"(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", meta_text)):
                    parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    break
        return parts


class NanjingGgzy(_PaginatedHtmlBoard):
    """南京市公共资源交易平台（EpointWebBuilder 政府采购静态 HTML 列表与正文）。"""

    source_id = "nanjing-ggzy"
    origin = "https://njggzy.nanjing.gov.cn"
    page_size = 10
    channel_bases = {
        "tenders": "/njweb/zfcg/067001/067001001",
        "amendments": "/njweb/zfcg/067001/067001002",
        "awards": "/njweb/zfcg/067002/067002001",
        "terminations": "/njweb/zfcg/067002/067002002",
        "contracts": "/njweb/zfcg/067007",
    }
    channel_page1 = {
        "tenders": "moreinfozfcg.html",
        "amendments": "moreinfozfcg.html",
        "awards": "moreinfozfcg2.html",
        "terminations": "moreinfozfcg2.html",
        "contracts": "moreinfozfcg3.html",
    }
    row_xpath = "//li[contains(concat(' ', normalize-space(@class), ' '), ' ewb-info-item2 ')]"
    detail_path_pattern = re.compile(
        r"/njweb/zfcg/(?P<category>(?:067001/06700100[12]|067002/06700200[12]|067007))/20\d{6}/(?P<notice_id>[0-9a-fA-F]{16,64})\.html"
    )
    body_class_tokens = ("article-info",)
    strip_xpaths = (
        ".//style",
        ".//script",
        ".//span[a[contains(@href,'window.print')]]",
    )
    _ONCLICK_URL_RE = re.compile(r"window\.open\(\s*['\"]([^'\"]+)['\"]")

    def _page_filename(self, page: int, channel: str = "tenders") -> str:
        if page == 1:
            return self.channel_page1[channel]
        return f"{page}.html"

    def _page_url(self, channel: str, page: int) -> str:
        return f"{self.origin}{self._channel_base(channel)}/{self._page_filename(page, channel)}"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        p1 = re.escape(self.channel_page1[channel])
        if re.fullmatch(rf"{base}/{p1}", path):
            return 1
        match = re.fullmatch(rf"{base}/([1-9][0-9]{{0,5}})\.html", path)
        return int(match.group(1)) if match is not None else None

    def _has_next_page(self, doc: HtmlElement, current: int) -> bool:
        target = f"/{current + 1}.html"
        for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-page ')]//a[@onclick or @href]"):
            for attr in ("onclick", "href"):
                val = node.get(attr) or ""
                if target in val:
                    return True
        return any(
            target in " ".join(node.itertext())
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-page ')]//span")
        )

    def notice_key(self, address: SplitResult) -> str | None:
        match = self.detail_path_pattern.fullmatch(address.path)
        if match is None:
            return None
        cat = match.group("category").replace("/", "-")
        return f"{cat}-{match.group('notice_id')}"

    def _pick_row_match(self, row: HtmlElement) -> tuple[SplitResult, str, str] | None:
        onclick = row.get("onclick") or ""
        m = self._ONCLICK_URL_RE.search(onclick)
        if m is None:
            return None
        detail = self.detail_address(m.group(1))
        if detail is None:
            return None
        key = self.notice_key(detail)
        if not key:
            return None
        title = ""
        cols = row.xpath("./div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-info-num2 ')]//p")
        if len(cols) >= 2:
            title = (cols[1].get("title") or visible_text(cols[1])).strip()
        if not title:
            for p in cols:
                cand = (p.get("title") or visible_text(p)).strip()
                if cand and not cand.startswith("JSZC-") and publication_date(cand) is None and not cand.isdigit():
                    if len(cand) > len(title):
                        title = cand
        if not title:
            return None
        return (detail, key, title)

    @classmethod
    def _clean_raw_html(cls, source: str) -> str:
        # 南京从江苏省采同步的 JSZC 正文带有未闭合 <![CDATA[，若直接交给 lxml HTML 会将整段正文吞为注释。
        return source.replace("<![CDATA[", "").replace("]]>", "")


class SanmingGgzy(_PaginatedHtmlBoard):
    """三明市公共资源交易网（工程建设与政府采购静态 HTML 列表与正文）。"""

    source_id = "sanming-ggzy"
    origin = "https://smggzy.sm.gov.cn"
    page_size = 20
    channel_bases = {
        "gp-tenders": "/smwz/jyxx/022002/022002001",
        "gp-amendments": "/smwz/jyxx/022002/022002002",
        "gp-awards": "/smwz/jyxx/022002/022002005",
        "works-tenders": "/smwz/jyxx/022001/022001001",
        "works-candidates": "/smwz/jyxx/022001/022001004",
        "works-awards": "/smwz/jyxx/022001/022001005",
    }
    row_xpath = "//ul[contains(concat(' ', normalize-space(@class), ' '), ' ewb-notice-items ')]/li"
    body_xpaths = ("//div[@id='mainContent']",)
    strip_xpaths = (".//style", ".//script", ".//iframe")
    _INFO_ID_RE = re.compile(r"^[0-9A-Za-z_-]{8,80}$")
    _CAT_NUM_RE = re.compile(r"^02200[12][0-9]{3}$")

    def _page_url(self, channel: str, page: int) -> str:
        base = self._channel_base(channel)
        if page == 1:
            return f"{self.origin}{base}/"
        return f"{self.origin}{base}/?Paging={page}"

    def _list_page_from_address(self, channel: str, address: SplitResult) -> int | None:
        if address.fragment:
            raise ValueError(f"unexpected fragment in {self.source_id} listing route")
        base = self._channel_base(channel)
        path = _strip_default_port(address).path
        if path not in (base, f"{base}/"):
            return None
        if not address.query:
            return 1
        qs = parse_qs(address.query, keep_blank_values=True)
        if set(qs) != {"Paging"} or len(qs["Paging"]) != 1 or not qs["Paging"][0].isdigit():
            raise ValueError(f"unexpected query in {self.source_id} listing route")
        page = int(qs["Paging"][0])
        return page if page >= 1 else None

    def detail_address(self, href: str) -> SplitResult | None:
        address = official_url(self.origin, self.origin, href)
        if address is None or address.fragment:
            return None
        normalized = _strip_default_port(address)
        if normalized.path not in ("/smwz/InfoDetail/", "/smwz/InfoDetail"):
            return None
        qs = parse_qs(normalized.query, keep_blank_values=False)
        info_ids = qs.get("InfoID") or qs.get("infoid") or []
        cats = qs.get("CategoryNum") or qs.get("categorynum") or []
        if len(info_ids) != 1 or len(cats) != 1:
            return None
        info_id, cat_num = info_ids[0].strip(), cats[0].strip()
        if not self._INFO_ID_RE.fullmatch(info_id) or not self._CAT_NUM_RE.fullmatch(cat_num):
            return None
        return normalized._replace(
            path="/smwz/InfoDetail/",
            query=f"InfoID={info_id}&CategoryNum={cat_num}",
        )

    def notice_key(self, address: SplitResult) -> str | None:
        if address.path != "/smwz/InfoDetail/":
            return None
        qs = parse_qs(address.query, keep_blank_values=False)
        info_ids = qs.get("InfoID") or ()
        if len(info_ids) == 1 and self._INFO_ID_RE.fullmatch(info_ids[0]):
            return info_ids[0]
        return None

    def _has_next_page(self, doc: HtmlElement, current: int) -> bool:
        target = current + 1
        pat = re.compile(rf"ShowAjaxNewPage\([^)]*,\s*{target}\s*\)|Paging={target}\b")
        for node in doc.xpath("//a[@onclick or @href]"):
            for attr in ("onclick", "href"):
                val = node.get(attr) or ""
                if pat.search(val):
                    return True
        return False

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        parts: list[str] = []
        raw_title = ""
        for xp in (
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-show-title ')]",
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-show-tt ')]",
        ):
            for node in doc.xpath(xp):
                title = " ".join(visible_text(node).split())
                title = re.sub(r"[【（(](?:公告)?发布时间[：:][^】）)]+[】）)]\s*$", "", title).strip()
                if title:
                    raw_title = title
                    parts.append(f"<h1>{escape(title)}</h1>")
                    break
            if parts:
                break
        if parts and classify_title_text(raw_title) is not None:
            for hnode in list(body.xpath(".//h1|.//h2|.//h3")):
                htxt = "".join(visible_text(hnode).split())
                if htxt in ("招标公告", "采购公告", "竞争性磋商公告", "中标候选人公示", "中标结果公示", "成交公告", "结果公告"):
                    hp = hnode.getparent()
                    if hp is not None:
                        hp.remove(hnode)
        elif parts and classify_title_text(raw_title) is None:
            body_txt = visible_text(body)
            has_inner_mark = any(
                "".join(visible_text(hnode).split()) in ("招标公告", "采购公告", "竞争性磋商公告")
                for hnode in body.xpath(".//h1|.//h2|.//h3")
            )
            if not has_inner_mark and "项目概况" in body_txt and ("公开招标" in body_txt or "招标文件" in body_txt):
                parts.append("<h2>招标公告</h2>")
        if "发布时间" not in visible_text(body) and "信息时间" not in visible_text(body):
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-show-sub ')]"):
                meta_text = " ".join(visible_text(node).split())
                if (m := re.search(r"(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", meta_text)):
                    parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    break
        return parts


class WuhanGgzy(_PaginatedHtmlBoard):
    """武汉市公共资源交易电子服务系统（JEECMS 静态 HTML 列表与正文）。"""

    source_id = "wuhan-ggzy"
    origin = "https://ggzyfw.wuhan.gov.cn"
    page_size = 10
    channel_bases = {
        "gp-tenders": "/whggzy/jygkcgzs",
        "gp-awards": "/whggzy/jygkzbgg",
    }
    row_xpath = "//li[contains(@onclick,'/whggzy/')]"
    detail_path_pattern = re.compile(
        r"/whggzy/(?P<category>jygk(?:cgzs|zbgg))/(?P<notice_id>[0-9]{1,20})\.jhtml"
    )
    body_xpaths = ("//div[@id='body']",)
    body_class_tokens = ("report-text",)
    strip_xpaths = (
        ".//style",
        ".//script",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' div-title2 ')]",
        ".//*[not(.//p or .//div or .//table or .//tr)][contains(.,'上一篇') or contains(.,'下一篇')][string-length(normalize-space(.)) < 240]",
    )
    _LOC_URL_RE = re.compile(r"window\.location\s*=\s*['\"]([^'\"]+)['\"]")
    _GYCQ_SPLIT_RE = re.compile(
        r"(?=(?<![一二三四五六七八九十])[一二三四五六七八九十]{1,3}、\s*(?:项目|申请人|获取|提交|公告|其他|对本次|凡对本次|中标|主要|评审|代理|采购计划|合同|资格|供应商|标的)"
        r"|(?:1\s*[.．、]\s*(?:项目编号|满足|时间|开始时间|采购人信息|评审时间|代理服务收费))"
        r"|(?:2\s*[.．、]\s*(?:采购计划备案号|单位负责人|地点|截止时间|采购代理机构信息|评审地点|收费金额))"
        r"|(?:3\s*[.．、]\s*(?:项目名称|为本采购|方式|地点|项目联系方式))"
        r"|(?:4\s*[.．、]\s*(?:采购方式|未被列入|售价))"
        r"|(?:5\s*[.．、]\s*(?:预算金额|落实政府采购))"
        r"|(?:6\s*[.．、]\s*(?:最高限价|本项目的特定))"
        r"|(?:7\s*[.．、]\s*采购需求)"
        r"|(?:8\s*[.．、]\s*合同履行期限)"
        r"|(?:9\s*[.．、]\s*本项目)"
        r"|(?:1[0-3]\s*[.．、]\s*(?:是否可采购|本项目|面向中小微))"
        r"|(?:包\s*\d+\s*[：:]|合同包\s*\d+)"
        r"|(?:上一篇|下一篇)\s*[：:]"
        r"|(?<![、\s])(?:项目编号|采购计划备案号|项目名称|采购方式|预算金额|最高限价|采购需求)(?=[：:]|（万元）|[A-Za-z0-9]|20\d{2})"
        r"|(?:供应商名称|供应商地址|中标[（(]成交[)）]金额|中标金额|成交金额|综合评分法|最低评标价法|评审总得分|项目联系人|招标人|采购人名称)\s*[：:]"
        r"|(?<![目商人构位])名\s*称\s*[：:]"
        r"|(?<![商构人])地\s*址\s*[：:]"
        r"|(?<![系])(?:联系方式|电\s*话)\s*[：:])"
    )

    def detail_address(self, href: str) -> SplitResult | None:
        cleaned = (href or "").strip()
        if cleaned.startswith("http://ggzyfw.wuhan.gov.cn:80/"):
            cleaned = "https://ggzyfw.wuhan.gov.cn/" + cleaned[len("http://ggzyfw.wuhan.gov.cn:80/"):]
        elif cleaned.startswith("http://ggzyfw.wuhan.gov.cn/"):
            cleaned = "https://ggzyfw.wuhan.gov.cn/" + cleaned[len("http://ggzyfw.wuhan.gov.cn/"):]
        return super().detail_address(cleaned)

    def _pick_row_match(self, row: HtmlElement) -> tuple[SplitResult, str, str] | None:
        onclick = row.get("onclick") or ""
        m = self._LOC_URL_RE.search(onclick)
        if m is None:
            return None
        detail = self.detail_address(m.group(1))
        if detail is None:
            return None
        key = self.notice_key(detail)
        if not key:
            return None
        title = ""
        for p in row.xpath(".//p[contains(concat(' ', normalize-space(@class), ' '), ' name ')]"):
            raw_title = re.sub(r"\s+", " ", "".join(p.itertext())).strip()
            if raw_title:
                title = raw_title
                break
        if not title:
            return None
        return (detail, key, title)

    def _has_next_page(self, doc: HtmlElement, current: int) -> bool:
        target = self._page_filename(current + 1)
        return any(
            target in ((node.get("onclick") or "") + " " + (node.get("href") or ""))
            for node in doc.xpath("//ul[contains(concat(' ', normalize-space(@class), ' '), ' pages-list ')]//a[@onclick or @href]")
        )

    @classmethod
    def _body_prefix_parts(cls, doc: HtmlElement, body: HtmlElement) -> list[str]:
        parts: list[str] = []
        if not body.xpath(".//h1"):
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' title ')]//p[contains(concat(' ', normalize-space(@class), ' '), ' main ')]"):
                title = " ".join(visible_text(node).split())
                if title:
                    parts.append(f"<h1>{escape(title)}</h1>")
                    break
        if "发布时间" not in visible_text(body):
            for node in doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' title ')]//p[contains(concat(' ', normalize-space(@class), ' '), ' details1 ')]"):
                meta_text = " ".join(visible_text(node).split())
                if (m := re.search(r"(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", meta_text)):
                    parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    break
        return parts

    @classmethod
    def _split_prose_lines(cls, text: str) -> list[str]:
        norm = re.sub(r"[\u00a0\t\r\n]+", " ", text)
        norm = re.sub(r"\s+", " ", norm).strip()
        if not norm:
            return []
        chunks = [c.strip() for c in cls._GYCQ_SPLIT_RE.split(norm) if c and c.strip()]
        out: list[str] = []
        for chunk in chunks:
            # Split glued space-separated labels: e.g. "名 称：武汉市中心医院" vs "采购人信息 1、名 称：..."
            out.append(re.sub(r"^(?:[1-9]\d*[.．、])\s*(?=(?:名\s*称|地\s*址|联系方式)[：:])", "", chunk).strip() or chunk)
        return out

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        for table in list(doc.xpath("//table[contains(concat(' ', normalize-space(@class), ' '), ' gycq-table ')] | //div[@id='body']//table")):
            rows = table.xpath(".//tr")
            cells = table.xpath(".//td|.//th")
            if len(rows) == 1 and len(cells) == 1 and not cells[0].xpath(".//table"):
                raw_txt = visible_text(cells[0])
                if len(raw_txt.strip()) >= 40:
                    lines = cls._split_prose_lines(raw_txt)
                    parent = table.getparent()
                    if parent is not None and lines:
                        wrapper = element("div")
                        for line in lines:
                            p = element("p")
                            p.text = line
                            wrapper.append(p)
                        idx = list(parent).index(table)
                        parent.remove(table)
                        parent.insert(idx, wrapper)
        return super()._extract_body(doc)


class HebeiCcgp(_PaginatedHtmlBoard):
    """中国河北政府采购网（TRS 静态栏目分页 + 传统 txt7 与 2025 announcementData 双模板正文）。"""

    source_id = "hebei-ccgp"
    origin = "https://www.ccgp-hebei.gov.cn"
    page_size = 50
    ordered_by_publication = True
    channel_bases = {
        "tenders": "/province/cggg/zbgg",
        "awards": "/province/cggg/zhbgg",
        "amendments": "/province/cggg/gzgg",
        "terminations": "/province/cggg/fbgg",
        "contracts": "/province/cggg/htgg",
    }
    row_xpath = "//div[contains(concat(' ', normalize-space(@class), ' '), ' list-item ')]"
    detail_path_pattern = re.compile(
        r"/(?P<scope>[a-z0-9_]+(?:/[a-z0-9_]+)?)/cggg/(?P<category>[a-zA-Z0-9_/]+)/20\d{4}/(?P<notice_id>t20\d{6}_\d+)\.html"
    )
    _CREATE_PAGE_RE = re.compile(r"createPageHTML\s*\(\s*(\d+)\s*,")
    _USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")

    def _page_filename(self, page: int) -> str:
        return "index.html" if page == 1 else f"index_{page - 1}.html"

    def _page_from_path(self, channel: str, path: str) -> int | None:
        base = re.escape(self._channel_base(channel))
        if re.fullmatch(rf"{base}/(?:index\.html)?", path):
            return 1
        match = re.fullmatch(rf"{base}/index_([1-9][0-9]{{0,4}})\.html", path)
        return int(match.group(1)) + 1 if match is not None else None

    def detail_address(self, href: str, base_url: str | None = None) -> SplitResult | None:
        cleaned = (href or "").strip()
        if cleaned.startswith("http://www.ccgp-hebei.gov.cn/"):
            cleaned = "https://www.ccgp-hebei.gov.cn/" + cleaned[len("http://www.ccgp-hebei.gov.cn/"):]
        address = official_url(self.origin, base_url or self.origin, cleaned)
        if address is None or address.query or address.fragment:
            return None
        normalized = _strip_default_port(address)
        return normalized if self.detail_path_pattern.fullmatch(normalized.path) else None

    def notice_key(self, address: SplitResult) -> str | None:
        match = self.detail_path_pattern.fullmatch(address.path)
        return match.group("notice_id") if match is not None else None

    def _pick_row_match(self, row: HtmlElement, base_url: str | None = None) -> tuple[SplitResult, str, str] | None:
        best: tuple[SplitResult, str, str, int] | None = None
        for link in row.xpath(".//a[@href]"):
            if link.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            detail = self.detail_address(link.get("href", ""), base_url=base_url)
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

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        address = require_official(self.origin, response)
        current = self._list_page_from_address(channel, address)
        if current is None:
            raise ValueError(f"response outside {self.source_id} listing route")
        raw_html = html_text(response)
        doc = checked_html(raw_html)
        base_url = address.geturl()
        refs: dict[str, DetailRef] = {}
        for row in doc.xpath(self.row_xpath):
            if row.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            matched = self._pick_row_match(row, base_url=base_url)
            if matched is None:
                continue
            detail, key, title = matched
            published = self._row_date(row, detail)
            if published is None:
                continue
            refs.setdefault(key, DetailRef(key, detail.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id} page {current}")
        m_page = self._CREATE_PAGE_RE.search(raw_html)
        has_next = (current < int(m_page.group(1))) if m_page is not None else self._has_next_page(doc, current)
        return ListPage(
            tuple(refs.values()),
            has_next,
            ordered_by_publication=self.ordered_by_publication,
            reported_page=current,
        )

    @staticmethod
    def _meta_content(doc: HtmlElement, name: str) -> str:
        for node in doc.xpath(f"//meta[@name='{name}']"):
            val = (node.get("content") or "").strip()
            if val:
                return val
        return ""

    @staticmethod
    def _scan_js_string(text: str, quote_idx: int) -> tuple[str, int] | None:
        quote = text[quote_idx]
        if quote not in ("`", '"', "'"):
            return None
        out: list[str] = []
        i = quote_idx + 1
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                out.append("\n" if nxt == "n" else ("\r" if nxt == "r" else ("\t" if nxt == "t" else nxt)))
                i += 2
                continue
            if ch == quote:
                return ("".join(out), i + 1)
            out.append(ch)
            i += 1
        return None

    @classmethod
    def _extract_js_block(cls, text: str, key: str) -> str:
        m = re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}\s*:\s*\{{", text)
        if m is None:
            return ""
        start = text.find("{", m.start())
        i, depth, n = start, 0, len(text)
        while i < n:
            ch = text[i]
            if ch in ("`", '"', "'"):
                scanned = cls._scan_js_string(text, i)
                if scanned is None:
                    break
                i = scanned[1]
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start + 1 : i]
            i += 1
        return ""

    @classmethod
    def _extract_js_field(cls, block: str, key: str) -> str:
        if not block:
            return ""
        m = re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}\s*:\s*([`\"'])", block)
        if m is None:
            return ""
        scanned = cls._scan_js_string(block, m.start(1))
        if scanned is None:
            return ""
        val = scanned[0].strip()
        return "" if val.lower() in ("null", "undefined") else val

    @staticmethod
    def _clean_pack_cell(val: str) -> str:
        s = val.strip()
        return "" if s.lower() in ("null", "undefined", "/") else s

    @classmethod
    def _render_announcement_data_html(cls, raw_html: str, meta_title: str, meta_date: str) -> str | None:
        m_root = re.search(r"\bconst\s+announcementData\s*=\s*\{", raw_html)
        if m_root is None:
            return None
        root_block = cls._extract_js_block(raw_html[m_root.start() :], "announcementData")
        if not root_block:
            # Find opening '{' directly if extracted from const announcementData = {
            start = raw_html.find("{", m_root.start())
            i, depth, n = start, 0, len(raw_html)
            while i < n:
                ch = raw_html[i]
                if ch in ("`", '"', "'"):
                    scanned = cls._scan_js_string(raw_html, i)
                    if scanned is None:
                        break
                    i = scanned[1]
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        root_block = raw_html[start + 1 : i]
                        break
                i += 1
        if not root_block:
            return None

        base_info = cls._extract_js_block(root_block, "baseInfo")
        bid_win = cls._extract_js_block(root_block, "bidWinningAnnouncement")
        title = (
            cls._extract_js_field(base_info, "docTitle")
            or cls._extract_js_field(bid_win, "DOCTITLE")
            or meta_title
        )
        pub_date = (
            cls._extract_js_field(base_info, "docRelTime")
            or cls._extract_js_field(base_info, "anncTime")
            or cls._extract_js_field(bid_win, "ANNCTIME")
            or meta_date
        )
        project_code = (
            cls._extract_js_field(bid_win, "PROCUREMENTCODE")
            or cls._extract_js_field(base_info, "projectCode")
        )
        project_name = (
            cls._extract_js_field(base_info, "projectName")
            or cls._extract_js_field(bid_win, "PROJECTNAME")
            or cls._extract_js_field(bid_win, "projectname")
        )
        buyer = (
            cls._extract_js_field(bid_win, "PurchaserName2020")
            or cls._extract_js_field(bid_win, "PurchaserName")
        )
        buyer_addr = cls._extract_js_field(bid_win, "PurchaserAddr")
        buyer_tel = cls._extract_js_field(bid_win, "PurchaseContactTel")
        agency = cls._extract_js_field(bid_win, "AGENCYFULLNAME")
        agency_tel = cls._extract_js_field(bid_win, "AgencyContactTel")
        purchase_way = cls._extract_js_field(bid_win, "PURCHASEWAY")

        content_raw = cls._extract_js_field(root_block, "content") or cls._extract_js_field(root_block, "htmlContent")
        parts: list[str] = []
        if title:
            parts.append(f"<h1>{escape(title)}</h1>")
        if pub_date:
            parts.append(f"<p>发布时间：{escape(pub_date)}</p>")
        if project_code:
            parts.append(f"<p>项目编号：{escape(project_code)}</p>")
        if project_name:
            parts.append(f"<p>项目名称：{escape(project_name)}</p>")
        if purchase_way:
            parts.append(f"<p>采购方式：{escape(purchase_way)}</p>")
        if buyer:
            parts.append(f"<p>采购人名称：{escape(buyer)}</p>")
        if buyer_addr:
            parts.append(f"<p>采购人地址：{escape(buyer_addr)}</p>")
        if buyer_tel:
            parts.append(f"<p>采购人联系方式：{escape(buyer_tel)}</p>")
        if agency:
            parts.append(f"<p>采购代理机构名称：{escape(agency)}</p>")
        if agency_tel:
            parts.append(f"<p>采购代理机构联系方式：{escape(agency_tel)}</p>")

        if content_raw:
            normalized = content_raw.replace("#@_@", "#_@_@")
            main_part, _, rest = normalized.partition("#detail#")
            main_clean = cls._clean_pack_cell(main_part)
            if main_clean and main_clean != "详见招标文件":
                parts.append(f"<p>{escape(main_clean)}</p>")
            pack_str = rest.split("#filename#", 1)[0] if rest else ""
            pack_data = pack_str.split("#_@_@") if pack_str else []
            version = cls._extract_js_field(bid_win, "ANNCVERSION")
            if version == "V2020" and len(pack_data) >= 11:
                names = [cls._clean_pack_cell(x) for x in pack_data[3].split("#_#")]
                usccs = [cls._clean_pack_cell(x) for x in pack_data[2].split("#_#")] if len(pack_data) > 2 else []
                addrs = [cls._clean_pack_cell(x) for x in pack_data[4].split("#_#")] if len(pack_data) > 4 else []
                amounts = [cls._clean_pack_cell(x) for x in pack_data[10].split("#_#")] if len(pack_data) > 10 else []
                pkgs = [cls._clean_pack_cell(x) for x in pack_data[27].split("#_#")] if len(pack_data) > 27 else []
                items = [cls._clean_pack_cell(x) for x in pack_data[5].split("#_#")] if len(pack_data) > 5 else []
                specs = [cls._clean_pack_cell(x) for x in pack_data[7].split("#_#")] if len(pack_data) > 7 else []
                qtys = [cls._clean_pack_cell(x) for x in pack_data[8].split("#_#")] if len(pack_data) > 8 else []
                brands = [cls._clean_pack_cell(x) for x in pack_data[15].split("#_#")] if len(pack_data) > 15 else []

                if any(names):
                    has_pkg = len(names) > 1 and any(pkgs)
                    hdr = "".join(f"<th>{h}</th>" for h in (
                        (["包号"] if has_pkg else [])
                        + ["中标供应商名称", "统一社会信用代码", "中标供应商地址", "中标金额（元）"]
                    ))
                    rows_html: list[str] = []
                    for i, wname in enumerate(names):
                        if not wname:
                            continue
                        uscc = usccs[i] if i < len(usccs) and cls._USCC_RE.fullmatch(usccs[i]) else ""
                        addr = addrs[i] if i < len(addrs) else ""
                        amt = amounts[i] if i < len(amounts) else ""
                        pkg_cell = f"<td>{escape(pkgs[i] if i < len(pkgs) else '')}</td>" if has_pkg else ""
                        rows_html.append(
                            f"<tr>{pkg_cell}<td>{escape(wname)}</td><td>{escape(uscc)}</td><td>{escape(addr)}</td><td>{escape(amt)}</td></tr>"
                        )
                    if rows_html:
                        parts.append(f"<table><tr>{hdr}</tr>{''.join(rows_html)}</table>")

                item_rows: list[str] = []
                for i, iname in enumerate(items):
                    if not iname:
                        continue
                    br = brands[i] if i < len(brands) else ""
                    sp = specs[i] if i < len(specs) else ""
                    qt = qtys[i] if i < len(qtys) else ""
                    item_rows.append(
                        f"<tr><td>{escape(iname)}</td><td>{escape(br)}</td><td>{escape(sp)}</td><td>{escape(qt)}</td></tr>"
                    )
                if item_rows:
                    parts.append(
                        "<table><tr><th>主要标的名称</th><th>品牌</th><th>规格型号</th><th>数量</th></tr>"
                        f"{''.join(item_rows)}</table>"
                    )
            elif len(pack_data) >= 9:
                pkgs = [cls._clean_pack_cell(x) for x in pack_data[0].split("#_#")]
                names = [cls._clean_pack_cell(x) for x in pack_data[1].split("#_#")]
                amounts = [cls._clean_pack_cell(x) for x in pack_data[2].split("#_#")]
                addrs = [cls._clean_pack_cell(x) for x in pack_data[3].split("#_#")]
                rows_html = []
                has_pkg = len(names) > 1 and any(pkgs)
                for i, wname in enumerate(names):
                    if not wname:
                        continue
                    pkg_cell = f"<td>{escape(pkgs[i] if i < len(pkgs) else '')}</td>" if has_pkg else ""
                    addr = addrs[i] if i < len(addrs) else ""
                    amt = amounts[i] if i < len(amounts) else ""
                    rows_html.append(f"<tr>{pkg_cell}<td>{escape(wname)}</td><td>{escape(addr)}</td><td>{escape(amt)}</td></tr>")
                if rows_html:
                    hdr = "".join(f"<th>{h}</th>" for h in ((["包号"] if has_pkg else []) + ["中标供应商名称", "中标供应商地址", "中标金额（元）"]))
                    parts.append(f"<table><tr>{hdr}</tr>{''.join(rows_html)}</table>")

        rendered = f"<html><body>{''.join(parts)}</body></html>"
        rendered_text = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", rendered))
        return rendered if len(rendered_text) >= 40 else None

    @classmethod
    def _txt7_blocks_html(cls, body: HtmlElement) -> str:
        # Unwrap nested inline tags (<span id="amt">, <font>, etc.) and split <br/> into clean <p> blocks
        # so html_to_document preserves every field line as a separate block, while keeping any <table>.
        for tag_name in ("span", "font", "b", "strong", "u", "em", "i"):
            for el in list(body.xpath(f".//{tag_name}")):
                if not el.xpath(".//table|.//p|.//div|.//ul|.//ol"):
                    el.drop_tag()

        chunks: list[str] = []
        buf: list[str] = []

        def flush_buf() -> None:
            raw_txt = "".join(buf)
            buf.clear()
            for raw_line in raw_txt.splitlines():
                line = re.sub(r"\s+", " ", raw_line.replace("#detail#null", "")).strip()
                if line:
                    chunks.append(f"<p>{escape(line)}</p>")

        def walk_node(node: HtmlElement, is_root: bool = False) -> None:
            tag = (node.tag or "").lower() if isinstance(node.tag, str) else ""
            if tag == "br":
                buf.append("\n")
                if node.tail:
                    buf.append(node.tail)
                return
            if not is_root and tag in ("table", "p", "div", "ul", "ol", "h1", "h2", "h3"):
                flush_buf()
                chunks.append(serialize(node, with_tail=False))
                if node.tail:
                    buf.append(node.tail)
                return
            if node.text:
                buf.append(node.text)
            for child in node:
                walk_node(child)
            if not is_root and node.tail:
                buf.append(node.tail)

        walk_node(body, is_root=True)
        flush_buf()
        return "".join(chunks)

    @classmethod
    def _render_detail_html(cls, raw_html: str) -> str:
        doc = cls._parse_html_text(raw_html)
        meta_title = cls._meta_content(doc, "ArticleTitle")
        meta_date = cls._meta_content(doc, "PubDate")

        txt7_nodes = [
            node for node in doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' txt7 ')]")
            if len(visible_text(node).strip()) >= 40
        ]
        if txt7_nodes:
            body = max(txt7_nodes, key=lambda n: len(visible_text(n).strip()))
            for unwanted in body.xpath(".//style|.//script|.//noscript"):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
            body_html = cls._txt7_blocks_html(body)
            body_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body_html)).strip()
            prefix_parts: list[str] = []
            if meta_title and not re.search(r"<h[123]\b", body_html, re.I):
                prefix_parts.append(f"<h1>{escape(meta_title)}</h1>")
            if meta_date and "发布时间" not in body_txt and "公告时间" not in body_txt:
                prefix_parts.append(f"<p>发布时间：{escape(meta_date)}</p>")
            return assemble_notice_html(body_html=body_html, prefix_html="".join(prefix_parts))

        rendered = cls._render_announcement_data_html(raw_html, meta_title, meta_date)
        if rendered is not None:
            return rendered
        raise ValueError(f"missing {cls.source_id} notice body container")

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        if self.detail_address(response.url) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._render_detail_html(html_text(response))

    def to_html(self, raw: bytes) -> str:
        return self._render_detail_html(raw.decode("utf-8"))


china_tender_html = ChinaTenderSoe().to_html
csg_bidding_html = CsgBiddingSoe().to_html
shijiazhuang_ggzy_html = ShijiazhuangGgzy().to_html
chnenergy_bidding_html = ChnEnergyBidding().to_html
beijing_ggzy_html = BeijingGgzy().to_html
beijing_ccgp_html = BeijingCcgp().to_html
fudan_cggg_html = FudanCggg().to_html
nanjing_ggzy_html = NanjingGgzy().to_html
sanming_ggzy_html = SanmingGgzy().to_html
wuhan_ggzy_html = WuhanGgzy().to_html
hebei_ccgp_html = HebeiCcgp().to_html
