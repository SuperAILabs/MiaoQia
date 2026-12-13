"""Document adapters: the announcement HTML inside a live source's original response (evidence live ingest)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
import json
import re

from miaoqia.sdk.canon import is_plausible_uscc, is_six_digits, region_display_name

_CHINA_TZ = timezone(timedelta(hours=8))
_JUNK_ENV_VAL_RE = re.compile(r"^(?:[-—/\\\s]+|无|暂无|空|null|none|n/?a|0+)$", re.IGNORECASE)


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
    for code_key in ("projectCode", "tenderProjectCode", "bidSectionCode", "proCode", "xmbh"):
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
    for buyer_key in ("purchaserName", "tendereeName", "buyerName", "purchaserOrgName"):
        raw_buyer = payload.get(buyer_key)
        if isinstance(raw_buyer, str) and len(raw_buyer.strip()) >= 3 and not _JUNK_ENV_VAL_RE.fullmatch(raw_buyer.strip()):
            rows.append(("采购人", raw_buyer.strip()))
            for u_key in ("purchaserCode", "tendereeCode", "buyerOrgCode", "purchaserCreditCode"):
                raw_u = payload.get(u_key)
                if isinstance(raw_u, str) and is_plausible_uscc(raw_u.strip()):
                    rows.append(("统一社会信用代码", raw_u.strip().upper()))
                    break
            break
    return rows


def anhui_ccgp_html(raw: bytes) -> str:
    """安徽/政采云政府采购网详情接口：正文 HTML 在 result.data.content，标题与发布时间戳及结构化项目编码在 result.data。"""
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
    env_table = render_origin_envelope_table(extract_json_envelope_rows(data) if isinstance(data, dict) else [])
    # Append envelope table AFTER content so block indices 0..N-1 remain 100% stable and body labels always take precedence.
    return f"<html><body><h1>{escape(title)}</h1>{pub_meta}{content}{env_table}</body></html>"
