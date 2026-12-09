"""Jiangsu provincial and Changzhou municipal Epoint ES public-resources adapters."""
from __future__ import annotations

from datetime import date
from html import escape
import json
import re
from urllib.parse import SplitResult

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, OffsetPage, Window,
)
from miaoqia.sdk.source_html import HtmlElement, serialize

from ..extractors.notice_title import classify_title_text
from .ccgp_http import (
    checked_html, official_url, require_official, response_html, visible_text,
)
from .regional_works import _date, _json_object, _json_response, _json_rows

_NOTICE_ID = r"[0-9A-Za-z_-]{4,80}"
_PUB_TIME_RE = re.compile(r"发布时间\s*[：:]?\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)")


def _clean_epoint_title(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    if "<" in stripped and ">" in stripped:
        node = checked_html(f"<span>{stripped}</span>")
        return re.sub(r"\s+", " ", "".join(node.itertext())).strip()
    return stripped


class _JiangsuEpointBase:
    """Shared Epoint ES full-text search + static HTML detail adapter."""

    contract_version = 2
    windowed = True
    page_size = 10
    cnum = ""
    list_path = "/inteligentsearch/rest/esinteligentsearch/getFullTextDataNew"
    detail_prefix = "/jyxx"
    time_field = "infodate"
    sort_field = "infodate"
    date_fields: tuple[str, ...] = ("infodate", "webdate", "showdate")
    body_class_tokens: tuple[str, ...] = ("ewb-trade-right", "ewb-trade-main")
    strip_extra_xpaths: tuple[str, ...] = ()
    always_prepend_heading: bool = False
    channel_categories: dict[str, str] = {}
    channel_extra_conditions: dict[str, tuple[dict[str, object], ...]] = {}
    heading_xpaths: tuple[str, ...] = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-trade-main ')]"
        "//*[self::h1 or self::h2 or self::h3 or contains(concat(' ', normalize-space(@class), ' '), ' ewb-article-tt ') or contains(concat(' ', normalize-space(@class), ' '), ' article-title ')]",
    )
    info_xpaths: tuple[str, ...] = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-trade-info ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' info-sources ')]",
    )

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.channel_categories)

    def _category_code(self, channel: str) -> str:
        code = self.channel_categories.get(channel)
        if code is None:
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        return code

    def _detail_pattern(self, channel: str) -> re.Pattern[str]:
        code = re.escape(self._category_code(channel))
        prefix = re.escape(self.detail_prefix)
        return re.compile(rf"{prefix}/(?P<category>(?:[0-9]+/)*{code}(?:/[0-9]+)*)/20\d{{6}}/(?P<notice_id>{_NOTICE_ID})\.html")

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        code = self._category_code(channel)
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        payload = {
            "token": "",
            "pn": (page - 1) * self.page_size,
            "rn": self.page_size,
            "sdt": "",
            "edt": "",
            "wd": "",
            "inc_wd": "",
            "exc_wd": "",
            "fields": "title",
            "cnum": self.cnum,
            "sort": json.dumps({self.sort_field: "0"}, ensure_ascii=False, separators=(",", ":")),
            "ssort": "title",
            "cl": 500,
            "terminal": "",
            "condition": [
                {"fieldName": "categorynum", "isLike": True, "likeType": 2, "equal": code},
                *self.channel_extra_conditions.get(channel, ()),
            ],
            "time": [
                {
                    "fieldName": self.time_field,
                    "startTime": f"{window.since.isoformat()} 00:00:00",
                    "endTime": f"{window.until.isoformat()} 23:59:59",
                },
            ],
            "highlights": "",
            "statistics": None,
            "unionCondition": None,
            "accuracy": "",
            "noParticiple": "0",
            "searchRange": None,
            "isBusiness": "1",
        }
        return FetchRequest.post_json(
            self.origin + self.list_path,
            payload,
            headers=(("Accept", "application/json"),),
        )

    def _row_date(self, row: dict) -> date | None:
        for key in self.date_fields:
            parsed = _date(row.get(key))
            if parsed is not None:
                return parsed
        return None

    def detail_address(self, href: str, channel: str | None = None) -> SplitResult | None:
        address = official_url(self.origin, self.origin, href)
        if address is None or address.query or address.fragment:
            return None
        if channel is not None:
            return address if self._detail_pattern(channel).fullmatch(address.path) else None
        for ch in self.channel_categories:
            if self._detail_pattern(ch).fullmatch(address.path):
                return address
        return None

    def notice_key(self, address: SplitResult, channel: str | None = None) -> str | None:
        patterns = (
            [self._detail_pattern(channel)]
            if channel is not None
            else [self._detail_pattern(ch) for ch in self.channel_categories]
        )
        for pattern in patterns:
            match = pattern.fullmatch(address.path)
            if match is not None:
                return match.group("notice_id")
        return None

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        code = self._category_code(channel)
        address = require_official(self.origin, response)
        if address.path != self.list_path or address.query or address.fragment:
            raise ValueError(f"response outside {self.source_id} listing route")
        body = _json_response(response, accept_html_label=True)
        if body.get("result") is None and isinstance(body.get("content"), str):
            try:
                body = _json_object(json.loads(body["content"]))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid wrapped JSON content in {self.source_id} response") from exc
        result = _json_object(body.get("result"))
        total = result.get("totalcount")
        rows = _json_rows(result.get("records"))
        if type(total) is not int or total < 0:
            raise ValueError(f"invalid totalcount in {self.source_id} response")
        offset = OffsetPage(total, self.page_size, len(rows))
        refs: dict[str, DetailRef] = {}
        for row in rows:
            href = row.get("linkurl") or row.get("infourl")
            title = _clean_epoint_title(row.get("title") or row.get("titlenew"))
            row_cat = row.get("categorynum")
            if isinstance(row_cat, str) and row_cat and not row_cat.startswith(code):
                raise ValueError(f"unexpected categorynum {row_cat!r} for channel {channel!r}")
            detail = self.detail_address(href, channel) if isinstance(href, str) else None
            key = self.notice_key(detail, channel) if detail is not None else None
            published = self._row_date(row)
            if detail is None or key is None or published is None or not title:
                raise ValueError(f"invalid {self.source_id} announcement row")
            refs.setdefault(key, DetailRef(key, detail.geturl(), published, title))
        return ListPage(tuple(refs.values()), False, offset=offset)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        self._category_code(channel)
        address = self.detail_address(ref.source_url, channel)
        if address is None or self.notice_key(address, channel) != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail reference")
        return (DetailFetch(ref.source_key, FetchRequest("GET", address.geturl())),)

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        body: HtmlElement | None = None
        for token in cls.body_class_tokens:
            nodes = doc.xpath(
                f"//div[contains(concat(' ', normalize-space(@class), ' '), ' {token} ')]"
            )
            body = next((node for node in nodes if visible_text(node)), None)
            if body is not None:
                break
        if body is None:
            raise ValueError(f"missing {cls.source_id} notice content container")

        body_parts_prefix: list[str] = []
        body_parts_suffix: list[str] = []
        for unwanted in body.xpath("|".join([".//title", ".//script", ".//style", *cls.strip_extra_xpaths])):
            parent = unwanted.getparent()
            if parent is not None:
                parent.remove(unwanted)
        if cls.always_prepend_heading or not body.xpath(".//h1|.//h2|.//h3"):
            heading = ""
            for xp in cls.heading_xpaths:
                headings = doc.xpath(xp)
                heading = next((visible_text(h).strip() for h in headings if visible_text(h).strip()), "")
                if heading:
                    break
            if heading:
                if cls.always_prepend_heading:
                    norm_head = "".join(heading.split())
                    strip_marker = classify_title_text(heading) is not None
                    for hnode in list(body.xpath(".//h1|.//h2|.//h3")):
                        htxt = "".join(visible_text(hnode).split())
                        if htxt and (
                            htxt == norm_head
                            or norm_head.endswith(htxt)
                            or (
                                strip_marker
                                and htxt in ("公开招标公告", "竞争性磋商公告", "竞争性谈判公告", "询价公告", "招标公告", "采购公告", "成交公告", "中标公告", "更正公告", "变更公告", "废标公告", "中标候选人公示")
                            )
                        ):
                            hp = hnode.getparent()
                            if hp is not None:
                                hp.remove(hnode)
                body_parts_prefix.append(f"<h1>{escape(heading)}</h1>")

        body_text = visible_text(body)
        if "发布时间" not in body_text:
            for xp in cls.info_xpaths:
                for info in doc.xpath(xp):
                    if body in info.iterancestors():
                        continue
                    info_text = visible_text(info).strip()
                    info_text = re.sub(r"【\s*(?:我要打印|关闭)\s*】", "", info_text).strip()
                    if not info_text:
                        continue
                    if (m := _PUB_TIME_RE.search(info_text)):
                        body_parts_suffix.append(f"<p>发布时间：{escape(m.group(1))}</p>")
                    else:
                        body_parts_suffix.append(f"<p>{escape(info_text)}</p>")
                    break
                if body_parts_suffix:
                    break

        return f"<html><body>{''.join(body_parts_prefix)}{serialize(body, with_tail=False)}{''.join(body_parts_suffix)}</body></html>"

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        if self.detail_address(response.url) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


class JiangsuGgzy(_JiangsuEpointBase):
    source_id = "jiangsu-ggzy-construction"
    origin = "https://jsggzy.jszwfw.gov.cn"
    detail_prefix = "/jyxx"
    time_field = "infodate"
    sort_field = "infodatepx"
    date_fields = ("infodatepx", "infodate", "webdate")
    channel_categories = {
        "works": "003001",
        "transport-water": "003002",
        "gov-procurement": "003004",
    }


class ChangzhouGgzy(_JiangsuEpointBase):
    source_id = "changzhou-ggzy"
    origin = "https://ggzy.changzhou.gov.cn"
    detail_prefix = "/jyzx"
    time_field = "webdate"
    sort_field = "webdate"
    date_fields = ("webdate", "infodate", "showdate")
    channel_categories = {
        "works": "001001",
        "misc-trade": "001002",
        "gov-procurement": "001003",
    }


class ZhejiangGgzy(_JiangsuEpointBase):
    """浙江省公共资源交易服务平台（工程建设 Epoint ES 检索与正文，排除 002002 政采以免重复）。"""

    source_id = "zhejiang-ggzy"
    origin = "https://ggzy.zj.gov.cn"
    cnum = "001"
    page_size = 20
    detail_prefix = "/jyxxgk"
    time_field = "infodate"
    sort_field = "infodate"
    date_fields = ("infodate", "webdate")
    body_class_tokens = ("article-info",)
    strip_extra_xpaths = (
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' info-sources-right ')]",
    )
    channel_categories = {
        "works-tenders": "002001001",
        "works-candidates": "002001004",
        "works-awards": "002001005",
        "works-amendments": "002001006",
        "works-contracts": "002001009",
    }


class GuangzhouGgzy(_JiangsuEpointBase):
    """广州公共资源交易中心 / 广州交易集团（Epoint ES 检索与正文）。"""

    source_id = "guangzhou-ggzy"
    origin = "https://ywtb.gzggzy.cn"
    cnum = "002"
    page_size = 15
    detail_prefix = "/jyfw"
    time_field = "webdate"
    sort_field = "webdate"
    date_fields = ("webdate", "infodate", "showdate")
    body_class_tokens = ("article-info", "content")
    always_prepend_heading = True
    strip_extra_xpaths = (
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' article-file ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' countdown-wrap ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' progress ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' font ')]",
    )
    heading_xpaths = (
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' article-title ')]",
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' progress-head-title ')]",
        "//h1",
        "//h2",
    )
    info_xpaths = (
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' article-sources ')]",
    )
    channel_categories = {
        "works-tenders": "002001001",
        "gov-procurement": "002002001003",
    }
    channel_extra_conditions = {
        "works-tenders": (
            {"fieldName": "jsgcggfl", "equal": "01", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
    }


class YantaiGgzy(_JiangsuEpointBase):
    """烟台市公共资源交易网（Epoint ES 检索与正文；已验证政府采购采购/结果公告频道）。"""

    source_id = "yantai-ggzy"
    origin = "https://ggzyjy.yantai.gov.cn"
    cnum = "001"
    page_size = 15
    detail_prefix = "/jyxx"
    time_field = "webdate"
    sort_field = "webdate"
    date_fields = ("webdate", "infodate", "showdate")
    body_class_tokens = ("txt-content", "com-detail-content")
    always_prepend_heading = True
    strip_extra_xpaths = (
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' stage ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' result-notice ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' progress ')]",
    )
    heading_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' com-detail-content ')]//h2",
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' com-detail-content ')]//h1",
        "//h1",
        "//h2",
    )
    info_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' sub-title ')]",
        "//*[self::div or self::p][contains(.,'发布时间') and string-length(normalize-space(.)) < 220]",
    )
    channel_categories = {
        "gp-tenders": "003002002",
        "gp-awards": "003002004",
    }


class ZhangzhouGgzy(_JiangsuEpointBase):
    """漳州市工程项目交易中心（Epoint ES 检索与正文）。"""

    source_id = "zhangzhou-ggzy"
    origin = "https://gcjyzx.zhangzhou.gov.cn"
    cnum = "001"
    page_size = 15
    detail_prefix = "/gcxx"
    time_field = "webdate"
    sort_field = "webdate"
    date_fields = ("webdate", "infodate", "showdate")
    body_class_tokens = ("content-main", "content")
    always_prepend_heading = True
    strip_extra_xpaths = (
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' link ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' chain ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' progress ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' link-info ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' article-fj ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' attachment-list ')]",
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' font ')]",
    )
    heading_xpaths = (
        "//*[self::h1 or self::h2 or self::h3 or self::div or self::p][contains(concat(' ', normalize-space(@class), ' '), ' title ') and (contains(.,'公告') or contains(.,'公示')) and not(contains(.,'区块链'))]",
        "//*[self::h1 or self::h2 or self::h3 or self::div or self::p][contains(concat(' ', normalize-space(@class), ' '), ' title ') and not(contains(.,'区块链')) and string-length(normalize-space(.)) > 6]",
        "//h2[(contains(.,'公告') or contains(.,'公示')) and not(contains(.,'发布公告')) and not(normalize-space(.)='招标公告') and not(normalize-space(.)='中标结果公示') and not(normalize-space(.)='中标候选人公示') and string-length(normalize-space(.)) > 8]",
        "//h1",
        "//h3[not(contains(.,'区块链')) and string-length(normalize-space(.)) > 6]",
    )
    info_xpaths = (
        "//*[self::div or self::p][contains(.,'发布时间') and string-length(normalize-space(.)) < 220]",
    )
    channel_categories = {
        "works-tenders": "001001001",
    }


jiangsu_ggzy_html = JiangsuGgzy().to_html
changzhou_ggzy_html = ChangzhouGgzy().to_html
zhejiang_ggzy_html = ZhejiangGgzy().to_html
guangzhou_ggzy_html = GuangzhouGgzy().to_html
yantai_ggzy_html = YantaiGgzy().to_html
zhangzhou_ggzy_html = ZhangzhouGgzy().to_html
