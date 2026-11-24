"""Shared helpers for the procurement pack's publisher-specific handlers.

Source declarations and access contracts are in sources.yaml. Verified
endpoints and coverage are recorded in docs/05-delivery/12-public-source-probe.md.
"""
from __future__ import annotations

import codecs
import json
import re
from datetime import date, datetime, timedelta, timezone

from miaoqia.acquisition.api.handlers import DetailFetch, DetailRef, FetchResponse

CHINA = timezone(timedelta(hours=8))
_META_CHARSET = re.compile(rb'charset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)', re.I)


def json_body(response: FetchResponse) -> dict:
    try:
        data = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("response is not JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("response is not a JSON object")
    return data


_GB_ALIASES = frozenset({"gbk", "gb2312", "gb18030", "cp936", "gb_2312", "gb_2312-80", "csgb2312", "x-gbk"})


def html_text(response: FetchResponse) -> str:
    if response.media_type not in ("text/html", "text/plain"):
        raise ValueError(f"unexpected media type {response.media_type}")
    raw = response.body
    if b"\x00" in raw:
        raise ValueError("response contains binary NUL bytes")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    tried: list[str] = []
    if match := _META_CHARSET.search(raw[:4096]):
        declared = match.group(1).decode("ascii", errors="ignore").strip().lower()
        if declared in _GB_ALIASES:
            tried.append("gb18030")
        elif declared:
            try:
                info = codecs.lookup(declared)
                if getattr(info, "_is_text_encoding", True):
                    tried.append(info.name)
            except LookupError:
                pass
    if "gb18030" not in tried:
        tried.append("gb18030")
    for enc in tried:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    raise ValueError("response is not decodable HTML")


def china_date(epoch_ms: int) -> date:
    return datetime.fromtimestamp(epoch_ms / 1000, CHINA).date()


class DiscoveryOnly:
    """Keep publisher list identities until its body retrieval is verified."""

    @staticmethod
    def to_html(raw: bytes) -> str:
        raise ValueError("this listing has no independently fetchable announcement body")

    def detail_fetches(self, channel: str, ref: DetailRef) -> tuple[DetailFetch, ...]:
        return ()

    def check_detail(self, response: FetchResponse) -> None:
        self.to_html(response.body)
