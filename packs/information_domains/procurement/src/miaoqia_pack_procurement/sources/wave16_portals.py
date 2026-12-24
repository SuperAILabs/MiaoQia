"""Wave 16 verified public portal adapters (Shanghai GGZY, SJTU, SYSU)."""
from __future__ import annotations

from datetime import date, datetime
from html import escape
import json
import re
from urllib.parse import parse_qs, unquote, urlsplit

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, ListRequestPlan, OffsetPage, Window,
)
from miaoqia.sdk.source_html import HtmlElement, serialize

from ..documents import assemble_notice_html
from ..extractors.notice_title import classify_title_text

from . import html_text
from .ccgp_http import (
    checked_html, official_url, publication_date, require_official, response_html, visible_text,
)
from .regional_works import _date, _json_response, _json_rows

_SHGGZY_ONCLICK_RE = re.compile(
    r"window\.open\(\s*['\"](/(?P<board>jyxx[a-z]+)/(?P<notice_id>\d+)\?[^'\"]+)['\"]\s*\)"
)
_SHGGZY_DETAIL_PATH_RE = re.compile(r"^/(?P<board>jyxx[a-z]+)/(?P<notice_id>\d+)$")
_SHGGZY_SHOW_COUNT_RE = re.compile(r"\bvar\s+showCount\s*=\s*(\d+)\s*;")
_SHGGZY_SECTION_HEAD_RE = re.compile(r"^(?:[一二三四五六七八九十]+|\d+)[.．、]")


def _shggzy_apply_stage_suffix(heading: str, stage_text: str) -> str:
    if not heading or not stage_text or classify_title_text(heading) is not None:
        return heading
    if stage_text.endswith("合同"):
        candidates = [f"{heading}公告", f"{heading}合同公告"] if heading.endswith("合同") else [f"{heading}合同公告"]
    else:
        candidates = [f"{heading}{stage_text}"]
    for cand in candidates:
        if classify_title_text(cand) is not None:
            return cand
    return heading

_SJTU_GUID_URL_RE = re.compile(
    r"^https://ebidding\.sjtu\.edu\.cn/[^?#]+\?[^#]*\bguid="
    r"(?P<guid>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b"
)
_SJTU_REC_ID_RE = re.compile(r"^[0-9A-Za-z_-]{8,64}$")
_SJTU_KEY_RE = re.compile(
    r"^[0-9A-Za-z_-]{8,64}:(?P<guid>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
_SYSU_DETAIL_PATH_RE = re.compile(r"^/article/(?P<notice_id>\d+)$")
_CHINAPOST_DETAIL_PATH_RE = re.compile(r"^/biddingBulletin/(?P<day>20\d{2}-\d{2}-\d{2})/(?P<notice_id>\d+)\.html$")
_CHINAPOST_FILE_ID_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")


class ShanghaiGgzy:
    """上海市公共资源交易中心（静态列表 + cExt 详情原件）。"""

    source_id = "shanghai-ggzy"
    origin = "https://www.shggzy.com"
    contract_version = 2
    windowed = False
    page_size = 10
    channel_paths = {
        "works": "/jyxxgc",
        "gp": "/jyxxzc",
    }

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.channel_paths)

    def _channel_path(self, channel: str) -> str:
        path = self.channel_paths.get(channel)
        if path is None:
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        return path

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        path = self._channel_path(channel)
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        url = f"{self.origin}{path}" if page == 1 else f"{self.origin}{path}?pageNo={page}"
        return FetchRequest("GET", url)

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        expected_path = self._channel_path(channel)
        address = require_official(self.origin, response)
        if address.path != expected_path:
            raise ValueError(f"response outside {self.source_id} listing route")
        raw_html = html_text(response)
        doc = checked_html(raw_html)
        refs: dict[str, DetailRef] = {}
        for row in doc.xpath("//div[@id='allList']//li[@onclick]"):
            onclick = row.get("onclick") or ""
            match = _SHGGZY_ONCLICK_RE.search(onclick)
            if match is None:
                continue
            resolved = official_url(self.origin, self.origin, match.group(1))
            if resolved is None:
                continue
            if not (parse_qs(resolved.query).get("cExt") or [""])[0].strip():
                continue
            key = f"{match.group('board')}:{match.group('notice_id')}"
            title_nodes = row.xpath(".//span[contains(concat(' ', normalize-space(@class), ' '), ' cs-span2 ')]")
            title = visible_text(title_nodes[0]).strip() if title_nodes else visible_text(row).strip()
            published = publication_date(visible_text(row))
            if not title or published is None:
                continue
            refs.setdefault(key, DetailRef(key, resolved.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id}")
        page_vals = parse_qs(address.query).get("pageNo") or ["1"]
        try:
            current_page = max(1, int(page_vals[0]))
        except ValueError:
            current_page = 1
        sc_match = _SHGGZY_SHOW_COUNT_RE.search(raw_html)
        if sc_match is not None:
            total = min(int(sc_match.group(1)), 25000)
            has_more = current_page * self.page_size < total
        else:
            has_more = len(refs) >= self.page_size
        return ListPage(tuple(refs.values()), has_more)

    def _validate_detail_url(self, raw_url: str, expected_key: str | None = None) -> str:
        resolved = official_url(self.origin, self.origin, raw_url)
        if resolved is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        match = _SHGGZY_DETAIL_PATH_RE.fullmatch(resolved.path)
        if match is None:
            raise ValueError(f"invalid {self.source_id} detail route")
        if not (parse_qs(resolved.query).get("cExt") or [""])[0].strip():
            raise ValueError(f"missing cExt token on {self.source_id} detail route")
        key = f"{match.group('board')}:{match.group('notice_id')}"
        if expected_key is not None and key != expected_key:
            raise ValueError(f"mismatched detail key for {self.source_id}")
        return resolved.geturl()

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        self._channel_path(channel)
        if not ref.source_key:
            raise ValueError(f"missing source_key for {self.source_id}")
        url = self._validate_detail_url(ref.source_url, expected_key=ref.source_key)
        return (DetailFetch(ref.source_key, FetchRequest("GET", url)),)

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        body: HtmlElement | None = None
        for xp in ("//div[@class='content-box']", "//div[@class='content']"):
            nodes = doc.xpath(xp)
            body = next((n for n in nodes if visible_text(n)), None)
            if body is not None:
                break
        if body is None:
            raise ValueError(f"missing {cls.source_id} notice body container")
        for strip_xp in (
            ".//script",
            ".//style",
            ".//div[contains(concat(' ', normalize-space(@class), ' '), ' article_steps ')]",
            ".//div[contains(concat(' ', normalize-space(@class), ' '), ' login-box ')]",
            ".//div[contains(concat(' ', normalize-space(@class), ' '), ' alert-content ')]",
        ):
            for unwanted in list(body.xpath(strip_xp)):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
        if not visible_text(body):
            raise ValueError(f"empty {cls.source_id} notice body container")

        crumb_nodes = doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' crumbs_top ')]")
        crumb_text = next((visible_text(n).strip() for n in crumb_nodes if visible_text(n).strip()), "")
        stage_text = ""
        for n in doc.xpath(
            "//div[@class='content']//p[contains(concat(' ', normalize-space(@class), ' '), ' cs-detailTxtP ')]"
        ):
            ptxt = visible_text(n).strip()
            if ptxt and re.search(r"(?:公告|公示|合同)", ptxt) and "相关标段" not in ptxt and ptxt != "招标公告和资格预审公告":
                stage_text = ptxt
                break
        if not stage_text and crumb_text:
            for seg in (s.strip() for s in crumb_text.split("/")):
                if seg and re.search(r"(?:公告|公示|合同)", seg) and "交易公告" not in seg:
                    stage_text = "招标公告" if seg == "招标公告和资格预审公告" else seg
                    break

        prefix_parts: list[str] = []
        inner_title_divs = [
            n
            for n in body.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' title ')]")
            if visible_text(n).strip() and not _SHGGZY_SECTION_HEAD_RE.match(visible_text(n).strip())
        ]
        inner_headings = [
            n
            for n in body.xpath(".//h1|.//h2")
            if visible_text(n).strip() and not _SHGGZY_SECTION_HEAD_RE.match(visible_text(n).strip())
        ]
        if inner_headings and not inner_title_divs:
            first_h = inner_headings[0]
            heading = visible_text(first_h).strip()
            cand = _shggzy_apply_stage_suffix(heading, stage_text)
            if cand != heading:
                hp = first_h.getparent()
                if hp is not None:
                    hp.remove(first_h)
                prefix_parts.append(f"<h1>{escape(cand)}</h1>")
        elif not inner_headings:
            for xp in (
                "//div[@id='detail_content']//div[contains(concat(' ', normalize-space(@class), ' '), ' title ')]",
                "//div[@class='content-box']//div[contains(concat(' ', normalize-space(@class), ' '), ' title ')]",
                "//div[@class='content-box']/*[1]",
                "//h1",
                "//h2",
            ):
                nodes = doc.xpath(xp)
                heading = next(
                    (
                        visible_text(n).strip()
                        for n in nodes
                        if visible_text(n).strip() and not _SHGGZY_SECTION_HEAD_RE.match(visible_text(n).strip())
                    ),
                    "",
                )
                if heading:
                    heading = _shggzy_apply_stage_suffix(heading, stage_text)
                    prefix_parts.append(f"<h1>{escape(heading)}</h1>")
                    break
        suffix_html = f"<p>{escape(crumb_text)}</p>" if crumb_text and "交易公告" in crumb_text else ""
        return assemble_notice_html(
            body_html=serialize(body, with_tail=False),
            prefix_html="".join(prefix_parts),
            suffix_html=suffix_html,
        )

    def check_detail(self, response: FetchResponse) -> None:
        require_official(self.origin, response)
        self._validate_detail_url(response.url)
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


class SjtuCg:
    """上海交通大学数字化采购平台（sfw_cms 列表 + 同源检索明细 + ebidding 公开 PDF）。"""

    source_id = "sjtu-cg"
    origin = "https://pboffice.sjtu.edu.cn"
    attachment_origin = "https://file-ebidding.sjtu.edu.cn"
    max_attachment_bytes = 15 * 1024 * 1024
    contract_version = 2
    windowed = False
    page_size = 25
    channels = ("gg",)
    _OPS_UUID = "ead4b3c9fdc3e9249a77d85b02335735"

    def __init__(self) -> None:
        self._ops_uuid = self._OPS_UUID
        self._last_list_request: FetchRequest | None = None

    @staticmethod
    def _extract_ops_uuid(markup: str) -> str | None:
        """Extract 32-char lowercase hex ops_uuid from HTML/JS using pure string scan (zero regexes)."""
        pos = 0
        hex_chars = frozenset("0123456789abcdefABCDEF")
        while True:
            idx = markup.find("ops_uuid", pos)
            if idx < 0:
                return None
            j = idx + len("ops_uuid")
            while j < len(markup) and markup[j] in (" ", "\t", "\r", "\n", "\"", "'", ":", "="):
                j += 1
            cand = markup[j : j + 32]
            if len(cand) == 32 and all(ch in hex_chars for ch in cand):
                return cand.lower()
            pos = idx + len("ops_uuid")

    def list_plan(self, channel: str, window: Window, page: int, now: datetime) -> ListRequestPlan:
        req = self.list_request(channel, window, page)
        self._last_list_request = req
        preflight = FetchRequest("GET", f"{self.origin}/sfw_cms/e?page=cms.psms.gglist&categoryId=103250")
        return ListRequestPlan(identity=req, request=req, preflight=preflight)

    def check_list_preflight(self, response: FetchResponse) -> FetchRequest | None:
        require_official(self.origin, response)
        if response.status != 200:
            raise ValueError(f"unexpected {self.source_id} preflight status {response.status}")
        fresh = self._extract_ops_uuid(html_text(response))
        if not fresh:
            raise ValueError(f"missing ops_uuid in {self.source_id} preflight page")
        self._ops_uuid = fresh
        if self._last_list_request is not None:
            new_form = tuple((k, fresh if k == "ops_uuid" else v) for k, v in self._last_list_request.form)
            return FetchRequest(
                self._last_list_request.method,
                self._last_list_request.url,
                form=new_form,
                headers=self._last_list_request.headers,
            )
        return None

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        if channel != "gg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        form = (
            ("page", "cms.psms.publish.query"),
            ("window_", "json"),
            ("request_method_", "ajax"),
            ("browser_", "notmsie"),
            ("browser_version_", "120"),
            ("limit", str(self.page_size)),
            ("start", str((page - 1) * self.page_size)),
            ("sort", "beginTime desc"),
            ("categoryId", "103250"),
            ("ggType", "GG"),
            ("ops_uuid", self._ops_uuid),
        )
        req = FetchRequest("POST", f"{self.origin}/sfw_cms/e", form=form, headers=(("Accept", "application/json"),))
        self._last_list_request = req
        return req

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        if channel != "gg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        address = require_official(self.origin, response)
        if address.path != "/sfw_cms/e":
            raise ValueError(f"response outside {self.source_id} listing route")
        payload = _json_response(response, accept_html_label=True)
        total = payload.get("count")
        rows = _json_rows(payload.get("resultset"))
        if type(total) is not int or total < 0:
            raise ValueError(f"invalid total count in {self.source_id} response")
        if total == 0 and not rows and payload.get("perpage") == 0 and payload.get("queryId") is None:
            raise ValueError(f"empty zero-count {self.source_id} listing (possible ops_uuid rotation)")
        offset = OffsetPage(total, self.page_size, len(rows))
        refs: dict[str, DetailRef] = {}
        for row in rows:
            url_val = row.get("url")
            if not isinstance(url_val, str):
                continue
            guid_match = _SJTU_GUID_URL_RE.match(url_val.strip())
            if guid_match is None:
                continue
            rec_id = str(row.get("id") or "").strip()
            if not _SJTU_REC_ID_RE.fullmatch(rec_id):
                continue
            guid = guid_match.group("guid").lower()
            title = str(row.get("subject") or "").strip()
            published = _date(row.get("beginTime") or row.get("syncTime"))
            if not title or published is None:
                raise ValueError(f"invalid {self.source_id} announcement row")
            key = f"{rec_id}:{guid}"
            refs.setdefault(
                key,
                DetailRef(
                    key,
                    f"{self.origin}/sfw_cms/e?page=cms.psms.gglist&id={rec_id}&guid={guid}",
                    published,
                    title,
                ),
            )
        return ListPage(tuple(refs.values()), False, offset=offset)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        if channel != "gg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        if not ref.source_key or _SJTU_KEY_RE.fullmatch(ref.source_key) is None:
            raise ValueError(f"invalid {self.source_id} detail key")
        title = (ref.title or "").strip()
        if not title:
            raise ValueError(f"missing title for {self.source_id} detail query")
        form = (
            ("page", "cms.psms.publish.query"),
            ("window_", "json"),
            ("request_method_", "ajax"),
            ("browser_", "notmsie"),
            ("browser_version_", "120"),
            ("limit", "5"),
            ("start", "0"),
            ("sort", "beginTime desc"),
            ("categoryId", "103250"),
            ("ggType", "GG"),
            ("ops_uuid", self._ops_uuid),
            ("keywords", title),
        )
        return (
            DetailFetch(
                ref.source_key,
                FetchRequest("POST", f"{self.origin}/sfw_cms/e", form=form, headers=(("Accept", "application/json"),)),
            ),
        )

    def attachment_fetches(self, channel: str, ref: DetailRef, body: FetchResponse) -> tuple[DetailFetch, ...]:
        if channel != "gg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        match = _SJTU_KEY_RE.fullmatch(ref.source_key or "")
        if match is None:
            return ()
        require_official(self.origin, body)
        guid = match.group("guid")
        return (
            DetailFetch(
                artifact_key="notice-pdf",
                request=FetchRequest("GET", f"{self.attachment_origin}/api/v1/file/openfile?fileguid={guid}"),
                kind="attachment",
                name=f"{guid}.pdf",
            ),
        )

    @classmethod
    def _render_payload(cls, payload: dict) -> str:
        rows = payload.get("resultset")
        if not isinstance(rows, list):
            raise ValueError(f"missing {cls.source_id} detail resultset")
        rec = next((r for r in rows if isinstance(r, dict) and str(r.get("subject") or "").strip()), None)
        if rec is None:
            raise ValueError(f"missing {cls.source_id} detail record")
        subject = str(rec.get("subject") or "").strip()
        tender_no = str(rec.get("tenderNo") or "").strip()
        pub_time = str(rec.get("beginTime") or rec.get("syncTime") or "").strip()
        dept = str(rec.get("baseDepName") or "").strip()
        catalog = str(rec.get("catalog") or "").strip().upper()
        cat_label = {"A": "货物", "B": "工程", "C": "服务"}.get(catalog, "")
        if not cat_label:
            if tender_no.startswith("招设"):
                cat_label = "货物"
            elif tender_no.startswith("招工"):
                cat_label = "工程"
            elif tender_no.startswith("招服"):
                cat_label = "服务"
        parts: list[str] = []
        if len(subject) >= 4 and not subject.isdigit() and any("\u4e00" <= c <= "\u9fff" or c.isalpha() for c in subject):
            parts.append(f"<h1>{escape(subject)}</h1>")
        if tender_no:
            parts.append(f"<p>项目编号：{escape(tender_no)}</p>")
        if cat_label:
            parts.append(f"<p>采购类别：{escape(cat_label)}</p>")
        parts.append("<p>采购人：上海交通大学</p>")
        if dept:
            parts.append(f"<p>采购部门：{escape(dept)}</p>")
        if pub_time:
            parts.append(f"<p>发布时间：{escape(pub_time)}</p>")
        return assemble_notice_html(body_html="".join(parts), wrap_article=True)

    def check_detail(self, response: FetchResponse) -> None:
        address = require_official(self.origin, response)
        if address.path != "/sfw_cms/e":
            raise ValueError(f"response outside {self.source_id} detail route")
        self._render_payload(_json_response(response, accept_html_label=True))

    def to_html(self, raw: bytes) -> str:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"expected JSON object for {self.source_id}")
        return self._render_payload(payload)


class SysuCg:
    """中山大学政府采购与招投标管理中心（Drupal 静态分页列表与正文）。"""

    source_id = "sysu-cg"
    origin = "https://bidding.sysu.edu.cn"
    contract_version = 2
    windowed = False
    page_size = 15
    channel_paths = {
        "notice": "/information/notice",
        "other": "/cat/117",
    }

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.channel_paths)

    def _channel_path(self, channel: str) -> str:
        path = self.channel_paths.get(channel)
        if path is None:
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        return path

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        path = self._channel_path(channel)
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        return FetchRequest("GET", f"{self.origin}{path}?page={page - 1}")

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        expected_path = self._channel_path(channel)
        address = require_official(self.origin, response)
        if address.path != expected_path:
            raise ValueError(f"response outside {self.source_id} listing route")
        doc = checked_html(html_text(response))
        refs: dict[str, DetailRef] = {}
        for link in doc.xpath(".//a[@href]"):
            if link.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            resolved = official_url(self.origin, self.origin, link.get("href", ""))
            if resolved is None or resolved.query or resolved.fragment:
                continue
            match = _SYSU_DETAIL_PATH_RE.fullmatch(resolved.path)
            if match is None:
                continue
            key = f"article:{match.group('notice_id')}"
            title = (link.get("title") or visible_text(link)).strip()
            if not title or title.lower() == "more":
                continue
            published = None
            for xp in ("ancestor::li[1]", "ancestor::tr[1]", "ancestor::div[1]"):
                for ancestor in link.xpath(xp):
                    published = publication_date(visible_text(ancestor))
                    if published is not None:
                        break
                if published is not None:
                    break
            if published is None:
                continue
            refs.setdefault(key, DetailRef(key, resolved.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id}")
        page_vals = parse_qs(address.query).get("page") or ["0"]
        try:
            current_zero = max(0, int(page_vals[0]))
        except ValueError:
            current_zero = 0
        next_page_zero = current_zero + 1
        has_more = bool(doc.xpath(f"//a[contains(@href, 'page={next_page_zero}')]"))
        return ListPage(tuple(refs.values()), has_more)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        self._channel_path(channel)
        resolved = official_url(self.origin, self.origin, ref.source_url)
        if resolved is None or resolved.query or resolved.fragment:
            raise ValueError(f"invalid {self.source_id} detail reference")
        match = _SYSU_DETAIL_PATH_RE.fullmatch(resolved.path)
        if match is None or f"article:{match.group('notice_id')}" != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail key")
        return (DetailFetch(ref.source_key, FetchRequest("GET", resolved.geturl())),)

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        body: HtmlElement | None = None
        for xp in ("//article", "//main"):
            nodes = doc.xpath(xp)
            body = next((n for n in nodes if visible_text(n)), None)
            if body is not None:
                break
        if body is None:
            raise ValueError(f"missing {cls.source_id} notice body container")
        for strip_xp in (
            ".//script",
            ".//style",
            ".//*[contains(concat(' ', normalize-space(@class), ' '), ' breadcrumb ')]",
            ".//*[contains(concat(' ', normalize-space(@class), ' '), ' block-region-top ')]",
        ):
            for unwanted in list(body.xpath(strip_xp)):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
        if not visible_text(body):
            raise ValueError(f"empty {cls.source_id} notice body container")
        prefix_parts: list[str] = []
        if not body.xpath(".//h1|.//h2"):
            for xp in ("//h1", "//h2", "//title"):
                nodes = doc.xpath(xp)
                heading = next((visible_text(n).strip() for n in nodes if visible_text(n).strip()), "")
                if heading:
                    prefix_parts.append(f"<h1>{escape(heading)}</h1>")
                    break
        return assemble_notice_html(body_html=serialize(body, with_tail=False), prefix_html="".join(prefix_parts))

    def check_detail(self, response: FetchResponse) -> None:
        address = require_official(self.origin, response)
        if address.query or address.fragment or _SYSU_DETAIL_PATH_RE.fullmatch(address.path) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


class ChinaPostCg:
    """中国邮政电子采购与物资供应平台（CMS 分页列表 + iframe 同源 PDF 原件）。"""

    source_id = "china-post-cg"
    origin = "https://cg.11185.cn"
    max_attachment_bytes = 15 * 1024 * 1024
    contract_version = 2
    windowed = False
    page_size = 10
    channels = ("bulletins",)

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        if channel != "bulletins":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        if type(page) is not int or page < 1:
            raise ValueError(f"invalid page {page!r} for {self.source_id}")
        url = (
            f"{self.origin}/zgyzcms/category/bulletinList.html"
            f"?dates=300&categoryId=88&page={page}"
        )
        return FetchRequest("GET", url)

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        if channel != "bulletins":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        address = require_official(self.origin, response)
        if address.path != "/zgyzcms/category/bulletinList.html":
            raise ValueError(f"response outside {self.source_id} listing route")
        doc = checked_html(html_text(response))
        refs: dict[str, DetailRef] = {}
        for link in doc.xpath(".//a[@href]"):
            if link.xpath("ancestor-or-self::*[@hidden or @aria-hidden='true']"):
                continue
            resolved = official_url(self.origin, response.url, link.get("href", ""))
            if resolved is None or resolved.query or resolved.fragment:
                continue
            match = _CHINAPOST_DETAIL_PATH_RE.fullmatch(resolved.path)
            if match is None:
                continue
            day = match.group("day")
            notice_id = match.group("notice_id")
            key = f"{day}:{notice_id}"
            title = (link.get("title") or "").strip()
            if not title:
                for xp in (
                    "ancestor::li[1]//*[@title]",
                    "ancestor::tr[1]//*[@title]",
                    "ancestor::li[1]",
                    "ancestor::tr[1]",
                ):
                    for cand_node in link.xpath(xp):
                        cand_title = (cand_node.get("title") or visible_text(cand_node)).strip()
                        if cand_title:
                            title = cand_title
                            break
                    if title:
                        break
            if not title:
                title = visible_text(link).strip()
            if not title:
                continue
            published = date.fromisoformat(day)
            refs.setdefault(key, DetailRef(key, resolved.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id}")
        has_more = len(refs) >= self.page_size
        return ListPage(tuple(refs.values()), has_more)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        if channel != "bulletins":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        resolved = official_url(self.origin, self.origin, ref.source_url)
        if resolved is None or resolved.query or resolved.fragment:
            raise ValueError(f"invalid {self.source_id} detail reference")
        match = _CHINAPOST_DETAIL_PATH_RE.fullmatch(resolved.path)
        if match is None or f"{match.group('day')}:{match.group('notice_id')}" != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail key")
        return (DetailFetch(ref.source_key, FetchRequest("GET", resolved.geturl())),)

    def attachment_fetches(self, channel: str, ref: DetailRef, body: FetchResponse) -> tuple[DetailFetch, ...]:
        if channel != "bulletins":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        require_official(self.origin, body)
        doc = response_html(body)
        for node in doc.xpath("//iframe[@id='pdfContainer' or contains(@src, 'openFileById')]"):
            src = (node.get("src") or "").strip()
            if not src:
                continue
            file_vals = parse_qs(urlsplit(src).query).get("file") or []
            if not file_vals:
                continue
            resolved = official_url(self.origin, self.origin, unquote(file_vals[0]))
            if resolved is None or resolved.path != "/dzzb/cgUploadController.do":
                continue
            if "openFileById" not in resolved.query:
                continue
            file_id = (parse_qs(resolved.query).get("id") or [""])[0].strip()
            if not file_id:
                file_id = (parse_qs(urlsplit(src).query).get("id") or [""])[0].strip()
            if not _CHINAPOST_FILE_ID_RE.fullmatch(file_id):
                continue
            return (
                DetailFetch(
                    artifact_key="notice-pdf",
                    request=FetchRequest("GET", f"{self.origin}/dzzb/cgUploadController.do?openFileById&id={file_id}"),
                    kind="attachment",
                    name=f"{file_id}.pdf",
                ),
            )
        return ()

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        heading = ""
        site_banner = "中国邮政电子采购与物资供应平台"
        for xp in (
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' topTitle ')]//*[self::h1 or self::h2 or self::h3]",
            "//h1",
            "//h2",
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' title ') or contains(concat(' ', normalize-space(@class), ' '), ' tt ')]",
            "//title",
        ):
            for node in doc.xpath(xp):
                cand = visible_text(node).strip()
                if len(cand) > 6 and cand != site_banner and classify_title_text(cand) is not None:
                    heading = cand
                    break
            if heading:
                break
        if not heading:
            for xp in (
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' topTitle ')]//*[self::h1 or self::h2 or self::h3]",
                "//h1",
                "//h2",
                "//title",
            ):
                nodes = doc.xpath(xp)
                cand = next(
                    (
                        visible_text(n).strip()
                        for n in nodes
                        if len(visible_text(n).strip()) > 6 and visible_text(n).strip() != site_banner
                    ),
                    "",
                )
                if cand:
                    heading = cand
                    break
        if not heading:
            raise ValueError(f"missing {cls.source_id} notice title")
        parts = [f"<h1>{escape(heading)}</h1>"]
        text_all = visible_text(doc)
        if (m := re.search(r"(?:发布(?:日期|时间)|时间)\s*[：:]?\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", text_all)):
            parts.append(f"<p>发布时间：{escape(m.group(1))}</p>")
        return assemble_notice_html(body_html="".join(parts), wrap_article=True)

    def check_detail(self, response: FetchResponse) -> None:
        address = require_official(self.origin, response)
        if address.query or address.fragment or _CHINAPOST_DETAIL_PATH_RE.fullmatch(address.path) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


_QILU_DETAIL_PATH_RE = re.compile(r"^/info/1674/(?P<notice_id>[0-9]{1,12})\.htm$")
_QILU_LIST_DATE_RE = re.compile(r"^\s*(?P<d>\d{1,2})\s*/\s*(?P<m>\d{1,2})\s+(?P<y>20\d{2})\b")
_QILU_DETAIL_DATE_RE = re.compile(
    r"(?:日期|发布(?:日期|时间)|时间)\s*[：:]?\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)"
)


class QiluHospital:
    """山东大学齐鲁医院招标采购信息网（WebPlus 静态列表与 VSB 正文）。"""

    source_id = "qilu-hospital"
    origin = "https://www.qiluhospital.cn"
    contract_version = 2
    windowed = False
    page_size = 10
    channels = ("zbcg",)

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        if channel != "zbcg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        if type(page) is not int or page != 1:
            raise ValueError(f"unsupported page {page!r} for {self.source_id}")
        return FetchRequest("GET", f"{self.origin}/xxgkx/zbcg.htm")

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        if channel != "zbcg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        address = require_official(self.origin, response)
        if address.path != "/xxgkx/zbcg.htm" or address.query or address.fragment:
            raise ValueError(f"response outside {self.source_id} listing route")
        doc = response_html(response)
        refs: dict[str, DetailRef] = {}
        for anchor in doc.xpath("//a[@href]"):
            resolved = official_url(self.origin, response.url, anchor.get("href") or "")
            if resolved is None or resolved.query or resolved.fragment:
                continue
            match = _QILU_DETAIL_PATH_RE.fullmatch(resolved.path)
            if match is None:
                continue
            notice_id = match.group("notice_id")
            raw_text = visible_text(anchor).strip()
            published: date | None = None
            title = ""
            if m_date := _QILU_LIST_DATE_RE.match(raw_text):
                try:
                    published = date(int(m_date.group("y")), int(m_date.group("m")), int(m_date.group("d")))
                except ValueError:
                    published = None
                title = re.sub(r"\s+", " ", raw_text[m_date.end():]).strip()
            else:
                title = re.sub(r"\s+", " ", (anchor.get("title") or raw_text)).strip()
                for li in anchor.xpath("ancestor::li[1]"):
                    li_text = visible_text(li).strip()
                    if m_li := _QILU_LIST_DATE_RE.search(li_text):
                        try:
                            published = date(int(m_li.group("y")), int(m_li.group("m")), int(m_li.group("d")))
                        except ValueError:
                            published = None
                    if published is None:
                        published = publication_date(li_text)
                    break
            if published is None or not title:
                raise ValueError(f"invalid {self.source_id} announcement row")
            refs.setdefault(notice_id, DetailRef(notice_id, resolved.geturl(), published, title))
        if not refs:
            raise ValueError(f"no announcement links recognized on {self.source_id}")
        return ListPage(tuple(refs.values()), False, coverage_gap="homepage_current_window")

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        if channel != "zbcg":
            raise ValueError(f"unsupported channel {channel!r} for {self.source_id}")
        resolved = official_url(self.origin, self.origin, ref.source_url)
        if resolved is None or resolved.query or resolved.fragment:
            raise ValueError(f"invalid {self.source_id} detail reference")
        match = _QILU_DETAIL_PATH_RE.fullmatch(resolved.path)
        if match is None or match.group("notice_id") != ref.source_key:
            raise ValueError(f"invalid {self.source_id} detail key")
        return (DetailFetch(ref.source_key, FetchRequest("GET", resolved.geturl())),)

    @classmethod
    def _extract_body(cls, doc: HtmlElement) -> str:
        nodes = doc.xpath(
            "//div[@id='vsb_content'] | //div[contains(concat(' ', normalize-space(@class), ' '), ' v_news_content ')]"
        )
        body = next((n for n in nodes if visible_text(n).strip()), None)
        if body is None:
            raise ValueError(f"missing {cls.source_id} notice content container")
        for unwanted in list(body.xpath(".//script | .//style | .//iframe | .//title")):
            parent = unwanted.getparent()
            if parent is not None:
                parent.remove(unwanted)
        body_text = visible_text(body).strip()
        if not body_text:
            raise ValueError(f"empty {cls.source_id} notice content")
        heading = next((visible_text(h).strip() for h in doc.xpath("//h1") if visible_text(h).strip()), "")
        if not heading:
            heading = next(
                (visible_text(h).strip() for h in doc.xpath("//h2") if len(visible_text(h).strip()) > 6),
                "",
            )
        if not heading:
            raise ValueError(f"missing {cls.source_id} notice title")
        pub_html = ""
        if "发布时间" not in body_text:
            for node in doc.xpath("//*[contains(@class,'date') or contains(@class,'time') or contains(@class,'info')]"):
                if m := _QILU_DETAIL_DATE_RE.search(visible_text(node)):
                    pub_html = f"<p>发布时间：{escape(m.group(1))}</p>"
                    break
        return assemble_notice_html(
            body_html=serialize(body, with_tail=False),
            title=heading,
            prefix_html=pub_html,
            wrap_article=True,
        )

    def check_detail(self, response: FetchResponse) -> None:
        address = require_official(self.origin, response)
        if address.query or address.fragment or _QILU_DETAIL_PATH_RE.fullmatch(address.path) is None:
            raise ValueError(f"response outside {self.source_id} detail route")
        self._extract_body(response_html(response))

    def to_html(self, raw: bytes) -> str:
        return self._extract_body(checked_html(raw.decode("utf-8")))


shanghai_ggzy_html = ShanghaiGgzy().to_html
sjtu_cg_html = SjtuCg().to_html
sysu_cg_html = SysuCg().to_html
china_post_cg_html = ChinaPostCg().to_html
qilu_hospital_html = QiluHospital().to_html
