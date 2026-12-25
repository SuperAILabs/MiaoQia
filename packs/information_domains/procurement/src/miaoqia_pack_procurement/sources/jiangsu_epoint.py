"""Jiangsu provincial and Changzhou municipal Epoint ES public-resources adapters."""
from __future__ import annotations

from datetime import date
from html import escape
import json
import re
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit

from miaoqia.acquisition.api.handlers import (
    DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage, OffsetPage, Window,
)
from miaoqia.sdk.source_html import HtmlElement, serialize

from ..documents import assemble_notice_html
from ..extractors.notice_title import classify_title_text
from .ccgp_http import (
    checked_html, official_url, require_official, response_html, visible_text,
)
from .regional_works import _date, _json_object, _json_response, _json_rows

_NOTICE_ID = r"[0-9A-Za-z_-]{4,80}"
_PUB_TIME_RE = re.compile(r"发布时间\s*[：:]?\s*(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)")
_ZJ_PDF_PATH_RE = re.compile(
    r"^/zhejiang/(?P<notice_id>[0-9a-fA-F-]+)/(?P<file_id>[0-9a-fA-F-]+)/(?P<filename>[^/?#\\]+\.pdf)$",
    re.IGNORECASE,
)
_ZJ_NOISY_PDF_RE = re.compile(r"公平竞争审查表|图纸|工程量清单|投标文件|标底|控制价")
_ZJ_PRIORITY_PDF_RE = re.compile(r"公告|公示|结果|中标|候选人|合同|更正")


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
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        return heading

    @classmethod
    def _extra_suffix_html(cls, doc: HtmlElement) -> str:
        return ""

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
                raw_norm_head = "".join(heading.split())
                heading = cls._normalize_heading(doc, heading)
                if cls.always_prepend_heading:
                    norm_head = "".join(heading.split())
                    strip_marker = classify_title_text(heading) is not None
                    for hnode in list(body.xpath(".//h1|.//h2|.//h3")):
                        htxt = "".join(visible_text(hnode).split())
                        if htxt and (
                            htxt == norm_head
                            or htxt == raw_norm_head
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

        return assemble_notice_html(
            body_html=serialize(body, with_tail=False),
            prefix_html="".join(body_parts_prefix),
            suffix_html="".join(body_parts_suffix) + cls._extra_suffix_html(doc),
        )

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
    body_class_tokens = ("ewb-trade-right", "ewb-trade-main", "detail-info")
    heading_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' detail-info ')]//h1",
        *_JiangsuEpointBase.heading_xpaths,
    )
    channel_categories = {
        "works": "001001",
        "misc-trade": "001002",
        "gov-procurement": "001003",
    }


class ZhejiangGgzy(_JiangsuEpointBase):
    """浙江省公共资源交易服务平台（工程建设 Epoint ES 检索与正文，含 <=15MB 同源 PDF 附件拉取）。"""

    source_id = "zhejiang-ggzy"
    origin = "https://ggzy.zj.gov.cn"
    cnum = "001"
    page_size = 20
    max_attachment_bytes = 15 * 1024 * 1024
    detail_prefix = "/jyxxgk"
    time_field = "infodate"
    sort_field = "infodate"
    date_fields = ("infodate", "webdate")
    body_class_tokens = ("article-info",)
    always_prepend_heading = True
    heading_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article-info ')]//h1",
        "//h1",
        "//h2",
    )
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
    _VIEW_GUID_STAGES = {
        "002001001": "招标公告",
        "002001002": "资格预审公告",
        "002001004": "中标候选人公示",
        "002001005": "中标结果公告",
        "002001006": "更正公告",
        "002001009": "合同订立信息",
    }

    @classmethod
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        if classify_title_text(heading) is not None:
            return heading
        stage = ""
        for dv in doc.xpath("//*[@id='viewGuid']/@data-value"):
            cand_stage = cls._VIEW_GUID_STAGES.get(str(dv).strip(), "")
            if cand_stage:
                stage = cand_stage
                break
        if not stage:
            for node in doc.xpath(
                "//*[contains(@class,'route') or contains(@class,'ewb-location') "
                "or contains(@class,'pos') or contains(@class,'crumb')]"
            ):
                txt = visible_text(node).strip()
                if ">" in txt:
                    seg = txt.rsplit(">", 1)[-1].strip()
                    if 2 <= len(seg) <= 20 and re.search(r"公告|公示|合同订立信息", seg):
                        stage = seg
                        break
        if not stage:
            for anchor in doc.xpath(".//a[@href]"):
                raw_href = (anchor.get("href") or "").strip()
                if "/zhejiang/" in raw_href and raw_href.lower().endswith(".pdf"):
                    atxt = visible_text(anchor).strip()
                    for kw in ("中标候选人公示", "中标结果公告", "中标公告", "更正公告", "变更公告", "招标公告"):
                        if kw in atxt:
                            stage = kw
                            break
                if stage:
                    break
        if not stage:
            return heading
        match = re.match(r"^(?P<stem>.+?)(?P<code>(?:\[[A-Z0-9_-]{5,32}\]|[（(][A-Z0-9_-]{5,32}[)）]))$", heading)
        if match:
            cand = f"{match.group('stem')}{stage}{match.group('code')}"
            if classify_title_text(cand) is not None:
                return cand
        return f"{heading}{stage}"

    def attachment_fetches(self, channel: str, ref: DetailRef, body: FetchResponse) -> tuple[DetailFetch, ...]:
        self._category_code(channel)
        if not ref.source_key:
            return ()
        require_official(self.origin, body)
        root = response_html(body)
        origin_parts = urlsplit(self.origin)
        notice_id_low = ref.source_key.lower()
        candidates: list[tuple[int, int, DetailFetch]] = []
        seen_files: set[str] = set()
        for idx, anchor in enumerate(root.xpath(".//a[@href]")):
            raw_href = (anchor.get("href") or "").strip()
            if (
                not raw_href
                or "#" in raw_href
                or "?" in raw_href
                or "\\" in raw_href
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_href)
            ):
                continue
            try:
                resolved = urlsplit(urljoin(body.url, raw_href))
            except ValueError:
                continue
            if (resolved.scheme, resolved.netloc) != (origin_parts.scheme, origin_parts.netloc) or resolved.query or resolved.fragment:
                continue
            decoded_path = unquote(resolved.path)
            if ".." in decoded_path.split("/") or "\\" in decoded_path:
                continue
            match = _ZJ_PDF_PATH_RE.fullmatch(decoded_path)
            if match is None or match.group("notice_id").lower() != notice_id_low:
                continue
            file_uuid = match.group("file_id")
            if file_uuid.lower() in seen_files:
                continue
            filename = match.group("filename")
            link_text = visible_text(anchor)
            label_hay = f"{filename} {link_text}"
            if _ZJ_NOISY_PDF_RE.search(label_hay):
                continue
            seen_files.add(file_uuid.lower())
            prio = 0 if _ZJ_PRIORITY_PDF_RE.search(label_hay) else 1
            safe_name = link_text or filename
            if not safe_name or len(safe_name) > 512 or re.search(r"[/\\\x00-\x1f\x7f]", safe_name):
                safe_name = filename if 0 < len(filename) <= 512 and not re.search(r"[/\\\x00-\x1f\x7f]", filename) else None
            encoded_path = quote(decoded_path, safe="/")
            candidates.append((
                prio,
                idx,
                DetailFetch(
                    artifact_key=file_uuid,
                    request=FetchRequest("GET", self.origin + encoded_path),
                    kind="attachment",
                    name=safe_name,
                ),
            ))
        candidates.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in candidates[:3])


class GuangzhouGgzy(_JiangsuEpointBase):
    """广州公共资源交易中心 / 广州交易集团（Epoint ES 检索与正文，覆盖全流程 jsgcggfl 分类）。"""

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
        "works-candidates": "002001001",
        "works-awards": "002001001",
        "works-award-notices": "002001001",
        "works-contracts": "002001001",
        "gov-procurement": "002002001003",
    }
    channel_extra_conditions = {
        "works-tenders": (
            {"fieldName": "jsgcggfl", "equal": "01", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
        "works-candidates": (
            {"fieldName": "jsgcggfl", "equal": "03", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
        "works-awards": (
            {"fieldName": "jsgcggfl", "equal": "05", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
        "works-award-notices": (
            {"fieldName": "jsgcggfl", "equal": "06", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
        "works-contracts": (
            {"fieldName": "jsgcggfl", "equal": "07", "notEqual": None, "equalList": None, "notEqualList": None, "isLike": True, "likeType": 2},
        ),
    }


class YantaiGgzy(_JiangsuEpointBase):
    """烟台市公共资源交易网（Epoint ES 检索与正文；覆盖政采与工程交易全生命阶段）。"""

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
        "gp-amendments": "003002003",
        "gp-awards": "003002004",
        "gp-terminations": "003002005",
        "gp-contracts": "003002006",
        "works-tenders": "003001003",
        "works-amendments": "003001006",
        "works-candidates": "003001010",
        "works-awards": "003001011",
        "works-contracts": "003001012",
    }
    _VIEW_GUID_STAGES = {
        "003001003": "招标公告",
        "003001006": "变更公告",
        "003001010": "中标候选人公示",
        "003001011": "中标结果公告",
        "003001012": "合同公告",
        "003002002": "招标公告",
        "003002003": "更正公告",
        "003002004": "中标公告",
        "003002005": "终止公告",
        "003002006": "合同公告",
    }

    @classmethod
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        if classify_title_text(heading) is not None:
            return heading
        stage = ""
        for val in doc.xpath("//*[@id='viewGuid']/@value | //*[@id='viewGuid']/@data-value"):
            raw_v = str(val).strip()
            for code, st in cls._VIEW_GUID_STAGES.items():
                if raw_v == code or f"_{code}_" in raw_v or raw_v.startswith(f"cms_{code}_"):
                    stage = st
                    break
            if stage:
                break
        if not stage:
            body_head = visible_text(doc)[:600]
            for cue, st in (
                ("合同及履约", "合同公告"),
                ("定标候选人公示", "中标候选人公示"),
                ("中标候选人公示", "中标候选人公示"),
                ("中标结果公告", "中标结果公告"),
                ("变更公告", "变更公告"),
            ):
                if cue in body_head:
                    stage = st
                    break
        if stage and classify_title_text(f"{heading}{stage}") is not None:
            return f"{heading}{stage}"
        return heading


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
        "works-amendments": "001001002",
        "works-candidates": "001001005",
        "works-awards": "001001006",
        "works-contracts": "001001007",
    }


class DalianGgzy(_JiangsuEpointBase):
    """大连市公共资源交易平台（Epoint ES 检索与正文，覆盖建设工程与政府采购）。"""

    source_id = "dalian-ggzy"
    origin = "https://ggzyjy.dl.gov.cn"
    cnum = ""
    page_size = 15
    list_path = "/inteligentsearch94/rest/esinteligentsearch/getFullTextDataNew"
    detail_prefix = "/jyxx"
    time_field = "webdate"
    sort_field = "webdate"
    date_fields = ("webdate", "infodate", "showdate")
    body_class_tokens = ("article-info", "article")
    always_prepend_heading = True
    strip_extra_xpaths = (
        ".//img[starts-with(@src, 'data:')]",
    )
    heading_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]/h3",
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]/h2",
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]/h1",
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article-top ')]//*[self::h1 or self::h2 or self::h3]",
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]//*[self::h3 or self::h2 or self::h1]",
        "//h2",
        "//h1",
    )

    @classmethod
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        if re.match(r"^(?:[一二三四五六七八九十]+|\d+)[.．、]", heading):
            for xp in (
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]//*[self::h1 or self::h2 or self::h3]",
                "//title",
            ):
                for node in doc.xpath(xp):
                    cand = visible_text(node).strip()
                    if cand and not re.match(r"^(?:[一二三四五六七八九十]+|\d+)[.．、]", cand) and len(cand) >= 4:
                        heading = cand
                        break
                if not re.match(r"^(?:[一二三四五六七八九十]+|\d+)[.．、]", heading):
                    break
        if classify_title_text(heading) is not None:
            return heading
        for node in doc.xpath(
            "//*[contains(@class,'location') or contains(@class,'crumb') or contains(@class,'pos')]"
        ):
            txt = visible_text(node).strip()
            if ">" in txt:
                seg = txt.rsplit(">", 1)[-1].strip()
                if 2 <= len(seg) <= 16 and classify_title_text(f"{heading}{seg}") is not None:
                    return f"{heading}{seg}"
        body_txt = visible_text(doc)[:600]
        if m := re.search(r"潜在(?:投标人|供应商)应在.{2,60}获取(?:(招标)|(采购|磋商|谈判|询价))文件", body_txt):
            suffix = "招标公告" if m.group(1) else "采购公告"
            if classify_title_text(f"{heading}{suffix}") is not None:
                return f"{heading}{suffix}"
        return heading
    info_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' article-sources ')]",
        "//*[self::div or self::p][contains(.,'信息时间') and string-length(normalize-space(.)) < 220]",
    )
    channel_categories = {
        "works-tenders": "002001001002",
        "works-candidates": "002001001003",
        "works-awards": "002001001004",
        "works-water": "002001003",
        "works-transport": "002001004",
        "works-other": "002001005",
        "gp-tenders": "002002001003",
        "gp-awards": "002002001004",
        "gp-contracts": "002002001005",
    }

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        page = super().parse_list(channel, response)
        if channel != "gp-tenders":
            return page
        kept = tuple(ref for ref in page.refs if "计划公示" not in ref.title)
        return ListPage(
            kept,
            page.has_next,
            coverage_gap=page.coverage_gap,
            ordered_by_publication=page.ordered_by_publication,
            reported_page=page.reported_page,
            offset=page.offset,
        )


class GuangxiGgzy(_JiangsuEpointBase):
    """广西壮族自治区公共资源交易平台（Epoint ES 检索与正文）。"""

    source_id = "guangxi-ggzy"
    origin = "http://ggzy.jgswj.gxzf.gov.cn"
    cnum = ""
    page_size = 30
    list_path = "/inteligentsearchgxes/rest/esinteligentsearch/getFullTextDataNew"
    detail_prefix = "/gxggzy/jyxx"
    time_field = "infodate"
    sort_field = "infodate"
    date_fields = ("infodate", "infodatepx", "webdate", "showdate")
    body_class_tokens = ("ewb-details-info", "ewb-page-main")
    always_prepend_heading = True
    heading_xpaths = (
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' ewb-details-title ')]",
        "//h1",
        "//h2",
    )
    info_xpaths = (
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' ewb-details-sub ')]",
        "//*[self::div or self::p][contains(.,'信息时间') and string-length(normalize-space(.)) < 220]",
    )
    channel_categories = {
        "works": "001001",
        "gp": "001002",
    }

    @classmethod
    def _crumb_text(cls, doc: HtmlElement) -> str:
        for node in doc.xpath(
            "//*[contains(@class,'location') or contains(@class,'crumb') "
            "or contains(@class,'position') or contains(@class,'route')]"
        ):
            txt = visible_text(node).strip()
            if ">" in txt and any(k in txt for k in ("工程建设", "政府采购", "招标", "更正", "中标", "合同")):
                return txt
        return ""

    @classmethod
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        if classify_title_text(heading) is not None:
            return heading
        crumb = cls._crumb_text(doc)
        if ">" in crumb:
            seg = crumb.rsplit(">", 1)[-1].strip()
            if 2 <= len(seg) <= 20:
                if "控制价" in seg or "最高限价" in seg:
                    cand = f"{heading}招标控制价公告"
                else:
                    cand = f"{heading}{seg}"
                if classify_title_text(cand) is not None:
                    return cand
        return heading

    @classmethod
    def _extra_suffix_html(cls, doc: HtmlElement) -> str:
        crumb = cls._crumb_text(doc)
        if crumb and ("工程建设" in crumb or "政府采购" in crumb):
            return f"<p>{escape(crumb)}</p>"
        return ""

    def detail_address(self, href: str, channel: str | None = None) -> SplitResult | None:
        if isinstance(href, str) and href.startswith("/jyxx/"):
            href = "/gxggzy" + href
        return super().detail_address(href, channel)


class ChinaTowerCg(_JiangsuEpointBase):
    """中国铁塔电子采购平台（Epoint ES 检索与静态 HTML 正文）。"""

    source_id = "china-tower-cg"
    origin = "https://ebid.chinatowercom.cn"
    cnum = "001"
    page_size = 15
    detail_prefix = "/gggs"
    time_field = "infodate"
    sort_field = "infodate"
    date_fields = ("infodate", "webdate")
    body_class_tokens = ("ewb-trade-info",)
    always_prepend_heading = True
    heading_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-trade-title ')]",
        "//h1",
        "//h2",
    )
    info_xpaths = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' ewb-article-sources ')]",
        "//*[self::div or self::p][contains(.,'信息时间') and string-length(normalize-space(.)) < 220]",
    )
    channel_categories = {
        "tenders": "003001",
        "candidates": "003003",
    }

    @classmethod
    def _normalize_heading(cls, doc: HtmlElement, heading: str) -> str:
        if classify_title_text(heading) is not None:
            return heading
        stripped = re.sub(
            r"\[(?:采购公告|变更公告|候选人公示|结果公示|招标公告)\]\s*$",
            "",
            heading,
        ).strip()
        if stripped and classify_title_text(stripped) is not None:
            return stripped
        return heading


jiangsu_ggzy_html = JiangsuGgzy().to_html
changzhou_ggzy_html = ChangzhouGgzy().to_html
zhejiang_ggzy_html = ZhejiangGgzy().to_html
guangzhou_ggzy_html = GuangzhouGgzy().to_html
yantai_ggzy_html = YantaiGgzy().to_html
zhangzhou_ggzy_html = ZhangzhouGgzy().to_html
dalian_ggzy_html = DalianGgzy().to_html
guangxi_ggzy_html = GuangxiGgzy().to_html
china_tower_cg_html = ChinaTowerCg().to_html
