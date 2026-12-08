"""Deterministic GB/T 2260 administrative region resolver and verbatim document span finder.

All region dictionaries, boundary rules, and patterns are loaded from the single-source
canonical bundle (`miaoqia.sdk.canon`) compiled from `contracts/canon/regions.yaml`.
"""
from __future__ import annotations

from .canon import load_bundle
from .canon.regions import (
    find_region_match_span,
    is_central_soe_hq,
    resolve_region,
)
from .document import Document, Span

_REGIONS = load_bundle()["regions"]
PROVINCES: dict[str, str] = dict(_REGIONS["provinces"])
CITIES: dict[str, str] = dict(_REGIONS["cities"])
COUNTIES: dict[str, str] = dict(_REGIONS["counties"])
REGION_CODES: dict[str, str] = {**PROVINCES, **CITIES, **COUNTIES}
LOCATION_LABELS: list[str] = list(_REGIONS["location_labels"])

__all__ = [
    "CITIES",
    "COUNTIES",
    "LOCATION_LABELS",
    "PROVINCES",
    "REGION_CODES",
    "find_buyer_region_span",
    "find_region_span",
    "find_title_region_span",
    "resolve_region",
]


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


def find_title_region_span(doc: Document, title_span: Span | None) -> Span | None:
    """Resolve a verbatim region sub-span strictly inside an already-verified notice title Span."""
    if title_span is None:
        return None
    return _sub_span_match(doc, title_span)


def find_buyer_region_span(doc: Document, buyer_span: Span | None) -> Span | None:
    """Resolve a verbatim local region sub-span inside a buyer org Span, guarding against bare central-SOE HQs."""
    if buyer_span is None or not buyer_span.text:
        return None
    if is_central_soe_hq(buyer_span.text):
        return None
    return _sub_span_match(doc, buyer_span)


def find_region_span(
    doc: Document,
    *,
    buyer_span: Span | None = None,
    allow_title_or_buyer: bool = False,
) -> Span | None:
    """Find a verbatim region Span in doc from explicit labeled location fields.

    Per notice.schema.json (location = project implementation site; do not conflate with
    buyer registration or portal banner), title/buyer fallback is opt-in via allow_title_or_buyer=True.
    """
    if (labeled := doc.find_labeled(LOCATION_LABELS)) is not None:
        if (found := _sub_span_match(doc, labeled)) is not None:
            return found
    if not allow_title_or_buyer:
        return None
    if doc.blocks and doc.blocks[0].get("kind") != "table" and doc.blocks[0].get("text"):
        title_span = doc.block_span(0)
        if (found := _sub_span_match(doc, title_span)) is not None:
            return found
    if buyer_span is not None:
        if (found := _sub_span_match(doc, buyer_span)) is not None:
            return found
    return None
