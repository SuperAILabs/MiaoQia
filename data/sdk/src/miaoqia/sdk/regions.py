"""Deterministic GB/T 2260 administrative region resolver and verbatim document span finder.

All region dictionaries, boundary rules, and patterns are loaded from the single-source
canonical bundle (`miaoqia.sdk.canon`) compiled from `contracts/canon/regions.yaml`.
"""
from __future__ import annotations

import re

from .canon import load_bundle
from .canon.regions import (
    find_region_match_span,
    is_central_soe_hq,
    resolve_region,
)
from .canon.taxonomy import strip_agency_about_prefix
from .document import Document, SEP, Span, TextUnit, _ATTACHMENT_DEFER_RE, _trim

_REGIONS = load_bundle()["regions"]
PROVINCES: dict[str, str] = dict(_REGIONS["provinces"])
CITIES: dict[str, str] = dict(_REGIONS["cities"])
COUNTIES: dict[str, str] = dict(_REGIONS["counties"])
REGION_CODES: dict[str, str] = {**PROVINCES, **CITIES, **COUNTIES}
LOCATION_LABELS: list[str] = list(_REGIONS["location_labels"])
SOURCE_AREA_REGION_LABELS: tuple[str, ...] = ("信息来源地区", "交易平台地区")

_PERF_TABLE_CUE_RE = re.compile(
    r"资审业绩|评分业绩|企业业绩|类似业绩|历史业绩|投标人业绩|项目负责人业绩|主要业绩|业绩情况|业绩表|类似项目业绩|获奖情况|获奖名称|竣工时间|开工时间|资格预审得分"
)
_PERF_SECTION_HEADING_RE = re.compile(
    r"(?:资审业绩|评分业绩|企业业绩|类似业绩|历史业绩|投标人业绩|项目负责人业绩|主要业绩|业绩证明|业绩要求|资格要求|资质要求|投标人资格|供应商资格|类似项目业绩)"
)
_MAJOR_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]{1,3}\s*[、.．]|[0-9]{1,2}\s*[、.．]|（[一二三四五六七八九十0-9]{1,2}）|\([一二三四五六七八九十0-9]{1,2}\))"
)

__all__ = [
    "CITIES",
    "COUNTIES",
    "LOCATION_LABELS",
    "PROVINCES",
    "REGION_CODES",
    "SOURCE_AREA_REGION_LABELS",
    "find_buyer_region_span",
    "find_region_span",
    "find_source_area_region_span",
    "find_title_region_span",
    "resolve_region",
]


def _is_perf_table(block: dict) -> bool:
    if block.get("kind") != "table":
        return False
    joined = " ".join(
        str(cell.get("text") or "")
        for row in block.get("rows") or ()
        for cell in row
        if isinstance(cell, dict)
    )
    return bool(_PERF_TABLE_CUE_RE.search(joined))


def _filtered_location_blocks(doc: Document) -> list[dict]:
    eligible: list[dict] = []
    in_perf_section = False
    for b in doc.blocks:
        if b.get("kind") == "table":
            if in_perf_section or _is_perf_table(b):
                continue
            eligible.append(b)
            continue
        txt = b.get("text") or ""
        if _PERF_SECTION_HEADING_RE.search(txt):
            in_perf_section = True
            continue
        if in_perf_section and _MAJOR_SECTION_HEADING_RE.match(txt):
            in_perf_section = False
        if in_perf_section:
            continue
        eligible.append(b)
    return eligible


def _iter_labeled_in_blocks(doc: Document, blocks: list[dict], labels: list[str]):
    alt = "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))
    placeholder_fallbacks: list[Span] = []
    inline = re.compile(rf"(?:^|[\s\u3000，,；;。）)】\].、0-9\u2460-\u2473])(?:{alt}){SEP}")
    for b in blocks:
        units: list[TextUnit] = []
        if b.get("kind") == "table":
            for r, row in enumerate(b.get("rows") or ()):
                for c, cell in enumerate(row):
                    units.append(TextUnit(cell["text"], b["index"], r, c))
        elif b.get("text"):
            units.append(TextUnit(b["text"], b["index"]))
        for u in units:
            for m in inline.finditer(u.text):
                start = m.end()
                end = len(u.text)
                nxt = re.search(r"[\s\u3000，,；;。]\s*[一-龥（）()A-Za-z]{2,12}" + SEP, u.text[start:])
                if nxt:
                    end = start + nxt.start()
                nl = u.text.find("\n", start)
                if 0 <= nl < end:
                    end = nl
                start, end = _trim(u.text, start, end)
                if end > start:
                    span = u.span(start, end)
                    if _ATTACHMENT_DEFER_RE.fullmatch(span.text.strip()):
                        placeholder_fallbacks.append(span)
                        continue
                    yield span
    exact = re.compile(rf"^\s*(?:{alt})\s*[：:]?\s*$")
    for b in blocks:
        if b.get("kind") != "table":
            continue
        grid = doc.table_grid(b["index"])
        for row in grid:
            for c, cell in enumerate(row):
                if cell is None or cell.col != c or not exact.match(cell.text):
                    continue
                c2 = c + 1
                while c2 < len(row) and row[c2] is not None and (row[c2].row, row[c2].col) == (cell.row, cell.col):
                    c2 += 1
                if c2 < len(row) and row[c2] is not None:
                    if _ATTACHMENT_DEFER_RE.fullmatch(row[c2].text.strip()):
                        placeholder_fallbacks.append(row[c2])
                        continue
                    yield row[c2]
    exact_colon = re.compile(rf"^\s*(?:{alt})\s*[：:]\s*$")
    eligible_idx = {b["index"] for b in blocks}
    for idx in range(len(doc.blocks) - 1):
        if idx not in eligible_idx or (idx + 1) not in eligible_idx:
            continue
        cur = doc.blocks[idx]
        nxt_b = doc.blocks[idx + 1]
        if cur.get("kind") == "table" or nxt_b.get("kind") == "table":
            continue
        if not exact_colon.match(cur.get("text", "")):
            continue
        cand = doc.block_span(nxt_b["index"])
        if not cand.text or "\n" in cand.text:
            continue
        if re.match(r"^\s*[一-龥（）()A-Za-z]{2,12}\s*[：:]\s*$", cand.text):
            continue
        if _ATTACHMENT_DEFER_RE.fullmatch(cand.text.strip()):
            placeholder_fallbacks.append(cand)
            continue
        yield cand
    for pf in placeholder_fallbacks:
        yield pf


def _find_labeled_in_blocks(doc: Document, blocks: list[dict], labels: list[str]) -> Span | None:
    return next(_iter_labeled_in_blocks(doc, blocks, labels), None)


def _sub_span_match(doc: Document, span: Span) -> Span | None:
    if span.block_end is not None or not span.text:
        return None
    if span.text in REGION_CODES:
        return span if doc.quote(span.locator()) == span.text else None
    matched = find_region_match_span(span.text)
    if matched is None:
        return None
    _, start_off, end_off = matched
    sub = Span(
        text=span.text[start_off:end_off],
        block=span.block,
        char_start=span.char_start + start_off,
        char_end=span.char_start + end_off,
        row=span.row,
        col=span.col,
    )
    return sub if doc.quote(sub.locator()) == sub.text else None


def _title_sub_span_match(doc: Document, title_span: Span) -> Span | None:
    if title_span.block_end is not None or not title_span.text:
        return None
    core = strip_agency_about_prefix(title_span.text)
    prefix_off = 0
    search_text = title_span.text
    if core and core != title_span.text:
        idx = title_span.text.find(core)
        if idx > 0:
            prefix_off = idx
            search_text = core
    matched = find_region_match_span(search_text)
    if matched is None and prefix_off > 0:
        prefix_off = 0
        matched = find_region_match_span(title_span.text)
    if matched is None:
        return None
    _, start_off, end_off = matched
    sub = Span(
        text=title_span.text[prefix_off + start_off:prefix_off + end_off],
        block=title_span.block,
        char_start=title_span.char_start + prefix_off + start_off,
        char_end=title_span.char_start + prefix_off + end_off,
        row=title_span.row,
        col=title_span.col,
    )
    return sub if doc.quote(sub.locator()) == sub.text else None


def find_title_region_span(doc: Document, title_span: Span | None) -> Span | None:
    """Resolve a verbatim region sub-span strictly inside an already-verified notice title Span."""
    if title_span is None:
        return None
    return _title_sub_span_match(doc, title_span)


def find_buyer_region_span(doc: Document, buyer_span: Span | None) -> Span | None:
    """Resolve a verbatim local region sub-span inside a buyer org Span, guarding against bare central-SOE HQs."""
    if buyer_span is None or not buyer_span.text:
        return None
    if is_central_soe_hq(buyer_span.text):
        return None
    return _sub_span_match(doc, buyer_span)


def find_source_area_region_span(doc: Document) -> Span | None:
    """Resolve a verbatim region sub-span strictly from portal-injected source-area metadata labels."""
    for labeled in _iter_labeled_in_blocks(doc, _filtered_location_blocks(doc), list(SOURCE_AREA_REGION_LABELS)):
        if (found := _sub_span_match(doc, labeled)) is not None:
            return found
    return None


def find_region_span(
    doc: Document,
    *,
    buyer_span: Span | None = None,
    allow_title_or_buyer: bool = False,
) -> Span | None:
    """Find a verbatim region Span in doc from explicit labeled location fields.

    Per notice.schema.json (location = project implementation site; do not conflate with
    buyer registration or portal banner), title/buyer fallback is opt-in via allow_title_or_buyer=True.
    Skips bidder performance tables & qualification sections to avoid misattribution.
    """
    for labeled in _iter_labeled_in_blocks(doc, _filtered_location_blocks(doc), LOCATION_LABELS):
        if (found := _sub_span_match(doc, labeled)) is not None:
            return found
    if not allow_title_or_buyer:
        return None
    if doc.blocks and doc.blocks[0].get("kind") != "table" and doc.blocks[0].get("text"):
        title_span = doc.block_span(0)
        if (found := _title_sub_span_match(doc, title_span)) is not None:
            return found
    if buyer_span is not None:
        if (found := _sub_span_match(doc, buyer_span)) is not None:
            return found
    return None
