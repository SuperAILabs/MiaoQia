"""Document adapters: the announcement HTML inside a live source's original response (evidence live ingest)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
import json

_CHINA_TZ = timezone(timedelta(hours=8))


def anhui_ccgp_html(raw: bytes) -> str:
    """安徽/政采云政府采购网详情接口：正文 HTML 在 result.data.content，标题与发布时间戳在 result.data。"""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("detail response is not UTF-8 JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("detail response is not a JSON object")
    data = (body.get("result") or {}).get("data") or {}
    content, title = data.get("content"), data.get("title") or ""
    if body.get("success") is not True or not isinstance(content, str) or not content.strip():
        raise ValueError("detail response has no content")
    pub_meta = ""
    if "发布时间" not in content:
        pub_str = ""
        raw_ts = data.get("publishDate")
        if type(raw_ts) is int and 946_684_800_000 <= raw_ts <= 4_102_444_800_000:
            pub_str = datetime.fromtimestamp(raw_ts / 1000.0, tz=_CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(data.get("publishDateString"), str) and data["publishDateString"].strip():
            pub_str = data["publishDateString"].strip()
        if pub_str:
            pub_meta = f"<p>发布时间：{escape(pub_str)}</p>"
    # The title and API publishDate live outside the content HTML; inject them cleanly before body HTML.
    return f"<html><body><h1>{escape(title)}</h1>{pub_meta}{content}</body></html>"
