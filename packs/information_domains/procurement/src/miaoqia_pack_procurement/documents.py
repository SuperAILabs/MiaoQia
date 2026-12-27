"""Document adapters and CMS envelope strategy registry for announcement HTML normalization."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
import json
import re

from miaoqia.acquisition.api.handlers import SourceBlocked
from miaoqia.sdk.canon import is_plausible_uscc, is_six_digits, region_display_name
from miaoqia.sdk.normalize import decode_html_bytes, maybe_unescape_embedded_html
from miaoqia.sdk.source_html import HtmlElement, parse_document, serialize

_CHINA_TZ = timezone(timedelta(hours=8))
_JUNK_ENV_VAL_RE = re.compile(r"^(?:[-—/\\\s]+|无|暂无|空|null|none|n/?a|0+)$", re.IGNORECASE)
_CAPTCHA_TITLES = {"访问验证", "安全验证", "人机验证"}
_LOGIN_TITLES = {"登录", "用户登录", "请先登录"}


def _visible_text(node: HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).split())


def _parse_checked_dom(source: str) -> HtmlElement:
    root = parse_document(source)
    for node in root.xpath(".//script|.//style|.//noscript"):
        node.drop_tree()
    headings = {_visible_text(node) for node in root.xpath("//title|//h1|//h2")}
    text = _visible_text(root)
    if headings & _CAPTCHA_TITLES or ("为保证您的正常访问" in text and "日志ID" in text):
        raise SourceBlocked("captcha_challenge")
    if headings & _LOGIN_TITLES or root.xpath(".//form//input[@type='password']"):
        raise SourceBlocked("login_required")
    return root


def render_origin_envelope_table(rows: list[tuple[str, str]]) -> str:
    """Render non-empty whitelisted JSON envelope fields as an appended KV table preserving 0..N-1 block indices."""
    clean_rows = [
        (lbl.strip(), val.strip())
        for lbl, val in rows
        if isinstance(lbl, str) and lbl.strip() and isinstance(val, str) and val.strip() and not _JUNK_ENV_VAL_RE.fullmatch(val.strip())
    ]
    if not clean_rows:
        return ""
    trs = "".join(f"<tr><td>{escape(lbl)}</td><td>{escape(val)}</td></tr>" for lbl, val in clean_rows)
    return f'<table data-mq-origin-envelope="1"><tbody>{trs}</tbody></table>'


def extract_json_envelope_rows(payload: dict) -> list[tuple[str, str]]:
    """Extract whitelisted provenance-safe metadata rows from portal JSON envelopes (never platform code or agency author)."""
    rows: list[tuple[str, str]] = []
    for code_key in ("projectCode", "tenderProjectCode", "bidSectionCode", "proCode", "xmbh", "tenderCode"):
        raw_code = payload.get(code_key)
        if isinstance(raw_code, str) and len(raw_code.strip()) >= 4 and not _JUNK_ENV_VAL_RE.fullmatch(raw_code.strip()):
            rows.append(("项目编号", raw_code.strip()))
            break
    for name_key in ("projectName", "tenderProjectName"):
        raw_pname = payload.get(name_key)
        if isinstance(raw_pname, str) and len(raw_pname.strip()) >= 4 and not _JUNK_ENV_VAL_RE.fullmatch(raw_pname.strip()):
            rows.append(("关联项目名称", raw_pname.strip()))
            break
    for dist_key in ("districtCode", "regionCode", "areaCode"):
        raw_dist = payload.get(dist_key)
        dist_str = str(raw_dist).strip() if isinstance(raw_dist, (str, int)) and not isinstance(raw_dist, bool) else ""
        if is_six_digits(dist_str) and dist_str not in ("000000", "100000"):
            if label := region_display_name(dist_str):
                rows.append(("信息来源地区", label))
                break
    raw_addr = payload.get("address")
    if isinstance(raw_addr, str) and len(raw_addr.strip()) >= 2 and not _JUNK_ENV_VAL_RE.fullmatch(raw_addr.strip()):
        rows.append(("项目地点", raw_addr.strip()))
    for buyer_key in ("purchaserName", "tendereeName", "buyerName", "purchaserOrgName", "tenderCompanyName"):
        raw_buyer = payload.get(buyer_key)
        if isinstance(raw_buyer, str) and len(raw_buyer.strip()) >= 3 and not _JUNK_ENV_VAL_RE.fullmatch(raw_buyer.strip()):
            rows.append(("采购人", raw_buyer.strip()))
            for u_key in ("purchaserCode", "tendereeCode", "buyerOrgCode", "purchaserCreditCode"):
                raw_u = payload.get(u_key)
                if isinstance(raw_u, str) and is_plausible_uscc(raw_u.strip()):
                    rows.append(("统一社会信用代码", raw_u.strip().upper()))
                    break
            break
    for pub_key in ("publishTime", "publishDate", "releaseTime", "pubTime", "pubDate", "publishedAt"):
        raw_pub = payload.get(pub_key)
        if isinstance(raw_pub, str) and len(raw_pub.strip()) >= 8 and not _JUNK_ENV_VAL_RE.fullmatch(raw_pub.strip()):
            rows.append(("发布时间", raw_pub.strip()))
            break
    raw_ddl = payload.get("bidDeadlineTime")
    if isinstance(raw_ddl, str) and len(raw_ddl.strip()) >= 8 and not _JUNK_ENV_VAL_RE.fullmatch(raw_ddl.strip()):
        rows.append(("投标截止时间", raw_ddl.strip()))
    return rows


def assemble_notice_html(
    *,
    body_html: str,
    title: str = "",
    published_at: str = "",
    prefix_html: str = "",
    suffix_html: str = "",
    envelope_rows: list[tuple[str, str]] | None = None,
    body_attrs: str = "",
    wrap_article: bool = False,
    skip_pub_if_present_in: str | None = None,
) -> str:
    """Assemble standardized announcement HTML while keeping body block indices 0..N-1 stable."""
    parts: list[str] = []
    if title:
        parts.append(f"<h1>{escape(title)}</h1>")
    if published_at and (skip_pub_if_present_in is None or "发布时间" not in skip_pub_if_present_in):
        parts.append(f"<p>发布时间：{escape(published_at)}</p>")
    if prefix_html:
        parts.append(prefix_html)
    if body_html:
        parts.append(body_html)
    if suffix_html:
        parts.append(suffix_html)
    if envelope_rows:
        if env_tbl := render_origin_envelope_table(envelope_rows):
            parts.append(env_tbl)
    inner = "".join(parts)
    if wrap_article:
        inner = f"<article>{inner}</article>"
    attrs = f" {body_attrs.strip()}" if body_attrs and body_attrs.strip() else ""
    return f"<html><body{attrs}>{inner}</body></html>"


class SourceEnvelopeStrategy(ABC):
    """Strategy interface for normalizing portal detail bytes into clean notice HTML."""

    @abstractmethod
    def render(self, raw: bytes) -> str:
        """Transform raw detail payload bytes into standardized notice HTML."""


class ZcyJsonEnvelopeStrategy(SourceEnvelopeStrategy):
    """Strategy for Zcygov JSON detail payloads (result.data.{title, content, publishDate})."""

    def render(self, raw: bytes) -> str:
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
        pub_str = ""
        if "发布时间" not in content:
            raw_ts = data.get("publishDate")
            if type(raw_ts) is int and 946_684_800_000 <= raw_ts <= 4_102_444_800_000:
                pub_str = datetime.fromtimestamp(raw_ts / 1000.0, tz=_CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S")
            elif isinstance(data.get("publishDateString"), str) and data["publishDateString"].strip():
                pub_str = data["publishDateString"].strip()
        content = maybe_unescape_embedded_html(content)
        env_rows = extract_json_envelope_rows(data) if isinstance(data, dict) else []
        return assemble_notice_html(body_html=content, title=title, published_at=pub_str, envelope_rows=env_rows)


@dataclass(frozen=True)
class GenericJsonEnvelopeStrategy(SourceEnvelopeStrategy):
    """Parameterized JSON envelope strategy extracting title, content HTML, timestamp, and whitelisted metadata."""

    source_label: str
    data_key: str | None = "data"
    title_fields: tuple[str, ...] = ("title", "noticeTitle")
    content_fields: tuple[str, ...] = ("txt", "content")
    pub_time_fields: tuple[str, ...] = ("releaseTime", "publishTime")
    strip_xpath: str = ".//script|.//style|.//meta|.//title"
    append_origin_envelope: bool = True

    def render_payload(self, body: object) -> str:
        if not isinstance(body, dict):
            raise ValueError(f"{self.source_label} detail response is not a JSON object")
        data = body.get(self.data_key) if self.data_key else body
        if not isinstance(data, dict):
            raise ValueError(f"{self.source_label} detail response missing {self.data_key or 'root'} object")
        content = ""
        for cf in self.content_fields:
            raw_c = data.get(cf)
            if isinstance(raw_c, str) and raw_c.strip():
                content = raw_c
                break
        if not content:
            raise ValueError(f"{self.source_label} detail response has no content")
        title = ""
        for tf in self.title_fields:
            raw_t = str(data.get(tf) or "").strip()
            if raw_t:
                title = raw_t
                break
        pub_time = ""
        for pf in self.pub_time_fields:
            raw_p = str(data.get(pf) or "").strip()
            if raw_p:
                pub_time = raw_p
                break
        content = maybe_unescape_embedded_html(content)
        doc = _parse_checked_dom(f"<div>{content}</div>")
        if self.strip_xpath:
            for unwanted in doc.xpath(self.strip_xpath):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
        body_text = _visible_text(doc)
        if not body_text:
            raise ValueError(f"{self.source_label} detail body has no visible text")
        env_rows = extract_json_envelope_rows(data) if self.append_origin_envelope else []
        return assemble_notice_html(
            body_html=serialize(doc, with_tail=False),
            title=title,
            published_at=pub_time,
            envelope_rows=env_rows,
            skip_pub_if_present_in=body_text,
        )

    def render(self, raw: bytes) -> str:
        try:
            body = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{self.source_label} detail response is not UTF-8 JSON") from exc
        return self.render_payload(body)


class PassthroughHtmlStrategy(SourceEnvelopeStrategy):
    """Strategy for standalone official detail HTML pages decoded safely without boilerplate injection."""

    def render(self, raw: bytes) -> str:
        return decode_html_bytes(raw)


@dataclass(frozen=True)
class HtmlContainerEnvelopeStrategy(SourceEnvelopeStrategy):
    """Reusable HTML container extractor strategy for static CMS announcement pages."""

    source_label: str
    body_xpaths: tuple[str, ...]
    heading_xpaths: tuple[str, ...] = ("//h1", "//h2")
    info_xpaths: tuple[str, ...] = ()
    strip_xpaths: tuple[str, ...] = (".//script", ".//style", ".//meta", ".//title")
    wrap_article: bool = False
    always_prepend_heading: bool = False

    def render(self, raw: bytes) -> str:
        doc = _parse_checked_dom(decode_html_bytes(raw))
        body: HtmlElement | None = None
        for xp in self.body_xpaths:
            nodes = doc.xpath(xp)
            body = next((n for n in nodes if _visible_text(n)), None)
            if body is not None:
                break
        if body is None:
            raise ValueError(f"missing {self.source_label} notice content container")
        if self.strip_xpaths:
            for unwanted in body.xpath("|".join(self.strip_xpaths)):
                parent = unwanted.getparent()
                if parent is not None:
                    parent.remove(unwanted)
        body_html = serialize(body, with_tail=False)
        unescaped_body_html = maybe_unescape_embedded_html(body_html)
        if unescaped_body_html != body_html:
            body = _parse_checked_dom(unescaped_body_html)
            if self.strip_xpaths:
                for unwanted in body.xpath("|".join(self.strip_xpaths)):
                    parent = unwanted.getparent()
                    if parent is not None:
                        parent.remove(unwanted)
            body_html = serialize(body, with_tail=False)
        body_text = _visible_text(body)
        if not body_text:
            raise ValueError(f"empty {self.source_label} notice body container")
        heading = ""
        if self.always_prepend_heading or not body.xpath(".//h1|.//h2|.//h3"):
            for xp in self.heading_xpaths:
                cand = next((_visible_text(n).strip() for n in doc.xpath(xp) if _visible_text(n).strip()), "")
                if cand:
                    heading = cand
                    break
        suffix_html = ""
        if "发布时间" not in body_text:
            for xp in self.info_xpaths:
                cand = next((_visible_text(n).strip() for n in doc.xpath(xp) if _visible_text(n).strip()), "")
                if cand:
                    suffix_html = f"<p>{escape(cand)}</p>"
                    break
        return assemble_notice_html(
            body_html=body_html,
            title=heading,
            suffix_html=suffix_html,
            wrap_article=self.wrap_article,
        )


class CMSAdapterRegistry:
    """Registry decoupling CMS portal response formats from individual source modules."""

    def __init__(self) -> None:
        self._strategies: dict[str, SourceEnvelopeStrategy] = {}

    def register(self, key: str, strategy: SourceEnvelopeStrategy) -> None:
        if not key or not isinstance(strategy, SourceEnvelopeStrategy):
            raise ValueError("invalid strategy registration")
        self._strategies[key] = strategy

    def get(self, key: str) -> SourceEnvelopeStrategy:
        try:
            return self._strategies[key]
        except KeyError as exc:
            raise KeyError(f"unregistered CMS adapter strategy: {key!r}") from exc

    def render(self, key: str, raw: bytes) -> str:
        return self.get(key).render(raw)

    def as_callable(self, key: str) -> Callable[[bytes], str]:
        strategy = self.get(key)
        return strategy.render

    def keys(self) -> tuple[str, ...]:
        return tuple(self._strategies)


CMS_ADAPTER_REGISTRY = CMSAdapterRegistry()
CMS_ADAPTER_REGISTRY.register("zcy_json", ZcyJsonEnvelopeStrategy())
CMS_ADAPTER_REGISTRY.register(
    "shenzhen_ggzy_json",
    GenericJsonEnvelopeStrategy(
        source_label="shenzhen-ggzy",
        data_key="data",
        title_fields=("title", "noticeTitle"),
        content_fields=("txt", "content"),
        pub_time_fields=("releaseTime", "publishTime"),
    ),
)
CMS_ADAPTER_REGISTRY.register("national_ggzy_html", PassthroughHtmlStrategy())

anhui_ccgp_html = CMS_ADAPTER_REGISTRY.as_callable("zcy_json")
