"""国家公共资源交易平台-交易公告（national-public-resources），试点只采集“央企招投标”来源的工程建设公告。

列表：POST /information/pubTradingInfo/getTradList（JSON，每页 20 条），按日期区间过滤；单次查询最多 1 000 条，
运行时按天切分窗口。服务端判定时返回 code 829 与验证码：来源停止，不处理验证码。
正文：详情路径 /information/deal/html/a/… 是外壳，正文在把 /a/ 换成 /b/ 的 HTML 页。
"""
from __future__ import annotations

import logging
import re
from datetime import date

from miaoqia.acquisition.api.handlers import (DetailFetch, DetailRef, FetchRequest, FetchResponse, ListPage,
                                              OffsetPage, SourceBlocked, Window)
from miaoqia.sdk.canon import region_display_name
from miaoqia.sdk.normalize import decode_html_bytes

from . import html_text, json_body
from .ccgp_http import checked_html, visible_text

BASE = "https://www.ggzy.gov.cn"
LIST_URL = f"{BASE}/information/pubTradingInfo/getTradList"
SOURCE_CENTRAL_SOE = "2"
CLASSIFY_CONSTRUCTION = "01"
DETAIL_PREFIX = "/information/deal/html/a/"
CAPTCHA, REFINE = 829, 804
RESULT_CAP = 1000
DETAIL_METADATA_ONLY = "national_detail_metadata_only"
_PROVINCE_CODE_RE = re.compile(r"^[1-6]\d0000$")
_MYAREA_ID_RE = re.compile(r"\bvar\s+myareaId\s*=\s*['\"](\d{6})['\"]")
_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_EMPTY_DETAIL_STUB_RE = re.compile(r"^(?:无公告内容|暂无公告内容|暂无内容|无内容|公示内容|公告内容|原文链接地址|\s)+$")
log = logging.getLogger(__name__)


def national_ggzy_html(raw: bytes) -> str:
    """Decode national-public-resources detail HTML and surface authoritative non-central myareaId when present."""
    html_str = decode_html_bytes(raw)
    if "信息来源地区：" in html_str or "信息来源地区:" in html_str:
        return html_str
    m = _MYAREA_ID_RE.search(html_str)
    if not m:
        return html_str
    area_id = m.group(1)
    if area_id in ("000000", "100000"):
        return html_str
    label = region_display_name(area_id)
    if not label:
        return html_str
    tag = f"<p>信息来源地区：{label}</p>"
    if _BODY_CLOSE_RE.search(html_str):
        return _BODY_CLOSE_RE.sub(lambda _: f"{tag}</body>", html_str, count=1)
    return html_str + tag


class NationalPublicResources:
    source_id = "national-public-resources"
    channels = (
        "2:01",
        "1:01:0104",
        "1:02:0202",
        "1:02:0201",
        "1:01:0101:370000",
        "1:01:0104:370000",
        "1:01:0101:130000",
        "1:01:0104:130000",
        "1:02:0202:130000",
        "1:01:0104:350000",
        "1:02:0202:350000",
        "1:01:0104:440000",
        "1:02:0202:440000",
        "1:01:0104:320000",
        "1:02:0202:320000",
        "1:01:0104:110000",
    )
    windowed = True

    def list_request(self, channel: str, window: Window, page: int) -> FetchRequest:
        parts = channel.split(":")
        if len(parts) not in (2, 3, 4) or any(not p for p in parts):
            raise ValueError(f"invalid national channel {channel!r}")
        source, classify = parts[0], parts[1]
        form: list[tuple[str, str]] = [
            ("SOURCE_TYPE", source), ("DEAL_TIME", "06"), ("TIMEBEGIN", window.since.isoformat()),
            ("TIMEEND", window.until.isoformat()), ("DEAL_CLASSIFY", classify), ("PAGENUMBER", str(page)),
        ]
        if len(parts) >= 3:
            form.append(("DEAL_STAGE", parts[2]))
        if len(parts) == 4:
            if _PROVINCE_CODE_RE.fullmatch(parts[3]) is None:
                raise ValueError(f"invalid national province code in channel {channel!r}")
            form.append(("DEAL_PROVINCE", parts[3]))
        return FetchRequest("POST", LIST_URL, form=tuple(form),
                            headers=(("Referer", f"{BASE}/deal/dealList.html"),))

    def parse_list(self, channel: str, response: FetchResponse) -> ListPage:
        body = json_body(response)
        code = body.get("code")
        if code == CAPTCHA:
            raise SourceBlocked("captcha_challenge")
        if code == REFINE:
            raise ValueError("query exceeds the platform result cap")
        data = body.get("data")
        if code != 200 or not isinstance(data, dict):
            raise ValueError(f"unexpected list response code {code!r}")
        records = data.get("records")
        page, pages = data.get("current"), data.get("pages")
        if not isinstance(records, list) or type(page) is not int or type(pages) is not int:
            raise ValueError("invalid national pagination metadata")
        offset = OffsetPage(data.get("total"), data.get("size"), len(records))
        if pages != (offset.total_records + offset.page_size - 1) // offset.page_size:
            raise ValueError("national page count disagrees with the total")
        continuation = offset.has_more(page)
        refs = []
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("publishTime"), str):
                raise ValueError("invalid national list record")
            path, rid = record.get("url"), record.get("id")
            if not isinstance(path, str) or not path.startswith(DETAIL_PREFIX):
                raise ValueError("record lacks detail path")
            source_key = rid if isinstance(rid, str) and rid.strip() else None
            refs.append(DetailRef(source_key=source_key, source_url=BASE + path,
                                  published=date.fromisoformat(record["publishTime"]), title=record.get("title") or ""))
        gap = "publisher_result_cap" if offset.total_records >= RESULT_CAP else None
        return ListPage(tuple(refs), continuation, coverage_gap=gap, reported_page=page, offset=offset)

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        body = ref.source_url.replace(DETAIL_PREFIX, "/information/deal/html/b/", 1)
        return (DetailFetch(ref.source_key or "body", FetchRequest("GET", body)),)

    def check_detail(self, response: FetchResponse) -> None:
        root = checked_html(html_text(response))
        content = root.xpath("//*[@id='mycontent']//*[contains(concat(' ', normalize-space(@class), ' '), ' detail_content ')]")
        if len(content) == 1:
            txt = visible_text(content[0]).strip()
            if txt and not _EMPTY_DETAIL_STUB_RE.fullmatch(txt):
                return
        if root.xpath("//*[@id='mycontent']//table[.//tr[th and td]]"):
            log.warning("source=%s reason=%s", self.source_id, DETAIL_METADATA_ONLY)
            raise ValueError(DETAIL_METADATA_ONLY)
        raise ValueError("detail body missing")
