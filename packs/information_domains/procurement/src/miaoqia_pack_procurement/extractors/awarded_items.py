"""Dedicated awarded-item & manufacturer attachment helpers for ResultNoticeExtractor."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Callable

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.canon import is_junk_brand
from miaoqia.sdk.document import Span, TextUnit

from .table_grid import (
    DOMTableGridParser,
    PENDING,
    PLACEHOLDER_ORG,
    RowRole,
    _build_item_quantity,
    _detect_item_cols,
    _detect_lot_cols,
    _is_candidate_name_header,
    _is_header_noise_org,
    _is_item_name_header,
    _is_manufacturer_header,
    _is_valid_legal_manufacturer,
    _is_winner_name_header,
    _resolve_unit_price_unit_span,
    _within_org_bytes,
    clean_org_span,
    extract_standalone_lot_heading,
    is_major_section_reset,
    normalize_lot_key as _lot_key,
)


_INLINE_AWARDED_ITEM_RE = re.compile(
    r"(?:(?:采购包|合同包|标段|标包|包件|分包|标项|包)\s*([0-9A-Za-z一二三四五六七八九十]+)\s*[：:]\s*)?"
    r"(?:品目|货物|产品|标的)?名称\s*[：:]\s*([^\s；;，,。]+)"
    r"(?:(?!名称\s*[：:]).){0,120}?"
    r"品牌\s*[：:]\s*([^\s；;，,。]+)"
    r"(?:(?:(?!名称\s*[：:]).){0,40}?规格型号\s*[：:]\s*([^\s；;，,。]+(?:\s+[A-Za-z0-9._/\-]+)*?)(?=\s+(?:数量|单价|总价|服务|合同|采购包|合同包|标段|标包|名称)|[；;，,。]|$))?",
    re.S,
)
_BRAND_ORIGIN_SUFFIX_RE = re.compile(
    r"[/／](?:中国|国产|进口|美国|德国|日本|荷兰|瑞典|瑞士|韩国|英国|法国|以色列|意大利|芬兰|奥地利)$"
)


def _single_unambiguous_winner(lot: dict | None) -> dict | None:
    brs = (lot or {}).get("bid_results") or []
    winners = [x for x in brs if x.get("is_winner") is True]
    return winners[0] if len(winners) == 1 else None


def _resolve_single_lot_winner(
    lots: dict[str, dict],
    *,
    lot_cell: Span | None,
    current_heading_lot: str | None,
) -> dict | None:
    """Resolve unambiguous winner by explicit lot cell, preceding heading, parent X-Y lot, or single-lot fallback."""
    resolved_key: str | None = None
    if lot_cell is not None:
        lk = _lot_key(lot_cell.text)
        if lk in lots:
            resolved_key = lk
        elif current_heading_lot and current_heading_lot in lots:
            resolved_key = current_heading_lot
        elif re.fullmatch(r"\d+-\d+", lk):
            parent_lk = lk.split("-", 1)[0]
            if parent_lk in lots:
                resolved_key = parent_lk
    elif current_heading_lot:
        if current_heading_lot in lots:
            resolved_key = current_heading_lot
    elif len(lots) == 1:
        resolved_key = next(iter(lots))
    if resolved_key is None:
        return None
    return _single_unambiguous_winner(lots.get(resolved_key))


_DENG_EXEMPT_STEMS = frozenset({"一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "特", "优", "同", "平", "中", "初", "高", "上", "下", "低"})


def _trim_trailing_deng_span(span: Span) -> Span:
    raw = span.text
    end = len(raw)
    while end > 0 and raw[end - 1].isspace():
        end -= 1
    sub = raw[:end]
    if sub.endswith("等品牌") and len(sub) >= 5:
        end -= 3
    elif sub.endswith("等") and len(sub) >= 3:
        stem = sub[:-1].rstrip()
        if len(stem) >= 2 and stem not in _DENG_EXEMPT_STEMS:
            end = len(stem)
    while end > 0 and raw[end - 1].isspace():
        end -= 1
    if end == len(raw) or end <= 0 or getattr(span, "block_end", None) is not None:
        return span
    return Span(
        text=raw[:end],
        block=span.block,
        char_start=span.char_start,
        char_end=span.char_start + end,
        row=getattr(span, "row", None),
        col=getattr(span, "col", None),
    )


def extract_table_awarded_item(
    ctx: ExtractionContext,
    row: list[Span | None],
    header: list[str] | tuple[str, ...],
    item_col: int | None,
    brand_col: int | None,
    model_col: int | None,
    mfr_col: int | None,
    qty_col: int | None,
    unit_price_col: int | None,
    item_unit_col: int | None,
    *,
    money_fn: Callable[..., dict | None],
) -> dict | None:
    """Extract one structured awarded-item dict (name, brand, model, manufacturer, quantity, unit_price)."""
    if item_col is None or item_col >= len(row):
        return None
    item_cell = row[item_col]
    if (
        item_cell is None
        or _is_header_noise_org(item_cell.text)
        or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
        or PENDING.search(item_cell.text)
    ):
        return None
    entry: dict = {"name": ctx.text(item_cell)}
    if brand_col is not None and brand_col < len(row) and (bcell := row[brand_col]) is not None:
        bcell = _trim_trailing_deng_span(bcell)
        bt = bcell.text.strip()
        if (
            bt
            and not PLACEHOLDER_ORG.fullmatch(bt)
            and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", bt)
            and not is_junk_brand(bt)
        ):
            entry["brand"] = ctx.text(bcell)
    if model_col is not None and model_col < len(row) and (mcell := row[model_col]) is not None:
        mcell = _trim_trailing_deng_span(mcell)
        mt = mcell.text.strip()
        if (
            mt
            and not PLACEHOLDER_ORG.fullmatch(mt)
            and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", mt)
            and not re.search(r"^(?:详见|见附件|报价明细|见报价)", mt)
        ):
            entry["model"] = ctx.text(mcell)
    if mfr_col is not None and mfr_col < len(row) and (mfr_cell := row[mfr_col]) is not None:
        if (
            not PENDING.search(mfr_cell.text)
            and (mfr_span := clean_org_span(mfr_cell)) is not None
            and _within_org_bytes(mfr_span)
            and not _is_header_noise_org(mfr_span.text)
            and _is_valid_legal_manufacturer(mfr_span.text)
        ):
            entry["manufacturer"] = ctx.org(mfr_span)
    qty_cell = row[qty_col] if (qty_col is not None and qty_col < len(row)) else None
    item_unit_cell = row[item_unit_col] if (item_unit_col is not None and item_unit_col < len(row)) else None
    if qty_cell is not None and qty_cell.text.strip():
        if (qty_obj := _build_item_quantity(ctx, qty_cell, item_unit_cell)) is not None:
            entry["quantity"] = qty_obj
    if unit_price_col is not None and unit_price_col < len(row) and (up_cell := row[unit_price_col]) is not None and up_cell.text.strip():
        up_hdr = header[unit_price_col] if unit_price_col < len(header) else ""
        up_unit_span = _resolve_unit_price_unit_span(up_cell, qty_cell, item_unit_cell, up_hdr)
        if up_unit_span is not None:
            up_money_span = up_cell
            if (slash_m := re.search(r"[/／]\s*[A-Za-z\u4e00-\u9fa5²³]{1,10}\s*$", up_cell.text)) is not None:
                prefix = up_cell.text[:slash_m.start()].strip()
                if prefix:
                    p_off = up_cell.text.find(prefix)
                    up_money_span = Span(
                        text=prefix,
                        block=up_cell.block,
                        char_start=up_cell.char_start + p_off,
                        char_end=up_cell.char_start + p_off + len(prefix),
                        row=up_cell.row,
                        col=up_cell.col,
                    )
            default_unit = "亿元" if "亿元" in up_hdr else ("万元" if "万元" in up_hdr else ("元" if "元" in up_hdr else None))
            if (up_money := money_fn(ctx, up_money_span, default_unit=default_unit)) is not None:
                entry["unit_price"] = up_money
                entry["unit_price_unit"] = ctx.text(up_unit_span)
    return entry


def attach_awarded_item_manufacturers(doc: Document, ctx: ExtractionContext, lots: dict[str, dict]) -> None:
    """Attach verbatim legal manufacturer OrgRefs from dedicated awarded-item tables to unambiguous winners."""
    if not lots:
        return
    current_heading_lot: str | None = None
    for b in doc.blocks:
        if b["kind"] != "table":
            btxt = b.get("text", "")
            if (hlk := extract_standalone_lot_heading(btxt)) is not None:
                current_heading_lot = hlk
            elif is_major_section_reset(btxt):
                current_heading_lot = None
            continue
        pgrid = DOMTableGridParser.parse_block(doc, b["index"])
        if len(pgrid.rows) < 2:
            continue
        header_idx = 0
        header = pgrid.rows[0] and [c.text if c else "" for c in pgrid.rows[0]] or []
        if any(_is_winner_name_header(h) or _is_candidate_name_header(h) for h in header):
            continue
        mfr_col = next((i for i, h in enumerate(header) if _is_manufacturer_header(h)), None)
        item_col = next((i for i, h in enumerate(header) if _is_item_name_header(h)), None)
        if mfr_col is None or item_col is None:
            continue
        lot_col = next((i for i, h in enumerate(header) if re.sub(r"\s+", "", h) in ("包号", "包件号", "标包号")), None)
        expected_compact = tuple(c.compact if c else "" for c in pgrid.rows[header_idx])
        for r in range(1, len(pgrid.rows)):
            row = pgrid.raw_spans[r]
            if DOMTableGridParser.classify_row(pgrid.rows[r], name_col=item_col, expected_compact_headers=expected_compact) in (
                RowRole.SUBTOTAL,
                RowRole.FOOTNOTE,
                RowRole.HEADER,
            ):
                continue
            mfr_cell = row[mfr_col] if mfr_col < len(row) else None
            item_cell = row[item_col] if item_col < len(row) else None
            if (
                mfr_cell is None
                or item_cell is None
                or mfr_cell.row != r
                or mfr_cell.col != mfr_col
                or _is_header_noise_org(item_cell.text)
                or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
                or PENDING.search(mfr_cell.text)
            ):
                continue
            mfr_span = clean_org_span(mfr_cell)
            if (
                mfr_span is None
                or not _within_org_bytes(mfr_span)
                or _is_header_noise_org(mfr_span.text)
                or not _is_valid_legal_manufacturer(mfr_span.text)
            ):
                continue
            lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
            target_br = _resolve_single_lot_winner(lots, lot_cell=lot_cell, current_heading_lot=current_heading_lot)
            if target_br is None:
                continue
            aitems = target_br.setdefault("awarded_items", [])
            aitems.append({"name": ctx.text(item_cell), "manufacturer": ctx.org(mfr_span)})


def attach_awarded_items_by_lot(
    doc: Document,
    ctx: ExtractionContext,
    lots: dict[str, dict],
    *,
    money_fn: Callable[..., dict | None],
) -> None:
    """Attach item name/brand/model from non-winner item breakdown tables keyed by lot or winner match."""
    if not lots:
        return

    def _row_decimal(raw_s: str, default_scale: Decimal) -> Decimal | None:
        cleaned = re.sub(r"[\s,，]", "", raw_s or "")
        if not cleaned:
            return None
        scale = Decimal("10000") if "万元" in cleaned else default_scale
        m_num = re.search(r"([0-9]+(?:\.[0-9]+)?)", cleaned)
        if not m_num:
            return None
        try:
            return Decimal(m_num.group(1)) * scale
        except InvalidOperation:
            return None

    def _winner_price_dec(winner: dict) -> Decimal | None:
        pval = (winner.get("price") or {}).get("value")
        if pval is None:
            return None
        try:
            return Decimal(str(pval))
        except InvalidOperation:
            return None

    only_winners: list[dict] = []
    if len(lots) == 1:
        only_lot = next(iter(lots.values()))
        only_winners = [x for x in (only_lot.get("bid_results") or []) if x.get("is_winner") is True]

    current_heading_lot: str | None = None
    for b in doc.blocks:
        if b["kind"] != "table":
            btxt = b.get("text", "")
            if (hlk := extract_standalone_lot_heading(btxt)) is not None:
                current_heading_lot = hlk
            elif is_major_section_reset(btxt):
                current_heading_lot = None
            continue
        pgrid = DOMTableGridParser.parse_block(doc, b["index"])
        if len(pgrid.rows) < 2:
            continue
        header = [c.text if c else "" for c in pgrid.rows[0]]
        if any(_is_winner_name_header(h) or _is_candidate_name_header(h) for h in header):
            continue
        norm_headers = [re.sub(r"\s+", "", h) for h in header]
        mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col = _detect_item_cols(header)
        if item_col is None or (brand_col is None and model_col is None and qty_col is None and unit_price_col is None):
            continue
        lot_col, _ = _detect_lot_cols(header)
        if lot_col is None and len(lots) > 1 and not (current_heading_lot and current_heading_lot in lots):
            continue
        seq_col = next((i for i, h in enumerate(norm_headers) if h == "序号"), None)
        price_col = next(
            (i for i, h in enumerate(norm_headers) if "数量" not in h and any(k in h for k in ("单价", "中标金额", "成交金额", "总价", "投标报价", "报价"))),
            None,
        )
        price_scale = Decimal("10000") if (price_col is not None and "万元" in norm_headers[price_col]) else Decimal("1")
        expected_compact = tuple(c.compact if c else "" for c in pgrid.rows[0])

        valid_rows: list[tuple[int, list[Span | None], Span]] = []
        for r in range(1, len(pgrid.rows)):
            row = pgrid.raw_spans[r]
            if DOMTableGridParser.classify_row(pgrid.rows[r], name_col=item_col, expected_compact_headers=expected_compact) in (
                RowRole.SUBTOTAL,
                RowRole.FOOTNOTE,
                RowRole.HEADER,
            ):
                continue
            item_cell = row[item_col] if item_col < len(row) else None
            if (
                item_cell is None
                or item_cell.row != r
                or item_cell.col != item_col
                or _is_header_noise_org(item_cell.text)
                or PLACEHOLDER_ORG.fullmatch(item_cell.text.strip())
                or PENDING.search(item_cell.text)
            ):
                continue
            valid_rows.append((r, row, item_cell))
        if not valid_rows:
            continue

        seq_is_1_to_n = False
        lot_is_1_to_n = False
        if len(lots) == 1 and len(only_winners) > 1 and len(valid_rows) == len(only_winners):
            expected_seq = [str(i) for i in range(1, len(only_winners) + 1)]
            if seq_col is not None:
                seq_vals = [
                    re.sub(r"\s+", "", row[seq_col].text)
                    if seq_col < len(row) and row[seq_col] is not None else ""
                    for _, row, _ in valid_rows
                ]
                seq_is_1_to_n = seq_vals == expected_seq
            if lot_col is not None:
                lot_vals = [
                    _lot_key(row[lot_col].text)
                    if lot_col < len(row) and row[lot_col] is not None else ""
                    for _, row, _ in valid_rows
                ]
                lot_is_1_to_n = lot_vals == expected_seq

        for idx, (r, row, item_cell) in enumerate(valid_rows):
            lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
            target_br = _resolve_single_lot_winner(lots, lot_cell=lot_cell, current_heading_lot=current_heading_lot)

            if target_br is None and len(lots) == 1 and len(only_winners) > 1:
                if price_col is not None and price_col < len(row) and row[price_col] is not None:
                    row_price = _row_decimal(row[price_col].text, price_scale)
                    if row_price is not None:
                        matched = [
                            w for w in only_winners
                            if (wp := _winner_price_dec(w)) is not None and abs(wp - row_price) <= Decimal("0.01")
                        ]
                        if len(matched) == 1:
                            target_br = matched[0]
                if target_br is None and (seq_is_1_to_n or lot_is_1_to_n):
                    target_br = only_winners[idx]

            if target_br is None:
                continue
            existing_items = target_br.get("awarded_items") or []
            if any((ai.get("name") or {}).get("value") == item_cell.text.strip() for ai in existing_items):
                continue
            entry = extract_table_awarded_item(
                ctx,
                row,
                header,
                item_col,
                brand_col,
                model_col,
                mfr_col,
                qty_col,
                unit_price_col,
                item_unit_col,
                money_fn=money_fn,
            )
            if entry is not None and any(k in entry for k in ("brand", "model", "manufacturer", "quantity", "unit_price")):
                target_br.setdefault("awarded_items", []).append(entry)
    _attach_inline_awarded_items(doc, ctx, lots)


def _attach_inline_awarded_items(doc: Document, ctx: ExtractionContext, lots: dict[str, dict]) -> None:
    """Attach verbatim item name/brand/model from inline key-value 主要标的信息 blocks when structured tables missed them."""
    if not lots:
        return
    if not any((w := _single_unambiguous_winner(lot)) is not None and not w.get("awarded_items") for lot in lots.values()):
        return

    in_item_section = False
    current_heading_lot: str | None = None

    def _scan_unit(unit: TextUnit) -> None:
        for m in _INLINE_AWARDED_ITEM_RE.finditer(unit.text):
            pkg_tok = m.group(1)
            if pkg_tok:
                target_lk = _lot_key(pkg_tok)
                if target_lk not in lots:
                    continue
            elif current_heading_lot:
                if current_heading_lot not in lots:
                    continue
                target_lk = current_heading_lot
            elif len(lots) == 1:
                target_lk = next(iter(lots))
            else:
                continue

            target_br = _single_unambiguous_winner(lots.get(target_lk))
            if target_br is None:
                continue

            name_sp = unit.span(m.start(2), m.end(2))
            name_val = name_sp.text.strip()
            if (
                not name_val
                or _is_header_noise_org(name_val)
                or PLACEHOLDER_ORG.fullmatch(name_val)
                or PENDING.search(name_val)
            ):
                continue
            if any((ai.get("name") or {}).get("value") == name_val for ai in (target_br.get("awarded_items") or [])):
                continue

            b_s, b_e = m.start(3), m.end(3)
            raw_brand = unit.text[b_s:b_e]
            if suffix_m := _BRAND_ORIGIN_SUFFIX_RE.search(raw_brand):
                b_e = b_s + suffix_m.start()
            brand_sp = _trim_trailing_deng_span(unit.span(b_s, b_e))
            brand_val = brand_sp.text.strip()
            if (
                not brand_val
                or PLACEHOLDER_ORG.fullmatch(brand_val)
                or re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", brand_val)
                or is_junk_brand(brand_val)
                or doc.quote(brand_sp.locator()) != brand_sp.text
                or doc.quote(name_sp.locator()) != name_sp.text
            ):
                continue

            entry: dict = {"name": ctx.text(name_sp), "brand": ctx.text(brand_sp)}
            if m.group(4):
                model_sp = _trim_trailing_deng_span(unit.span(m.start(4), m.end(4)))
                model_val = model_sp.text.strip()
                if (
                    model_val
                    and not PLACEHOLDER_ORG.fullmatch(model_val)
                    and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", model_val)
                    and not re.search(r"^(?:详见|见附件|报价明细|见报价)", model_val)
                    and doc.quote(model_sp.locator()) == model_sp.text
                ):
                    entry["model"] = ctx.text(model_sp)
            target_br.setdefault("awarded_items", []).append(entry)

    for b in doc.blocks:
        if b["kind"] != "table":
            btxt = b.get("text", "")
            if is_major_section_reset(btxt):
                current_heading_lot = None
                in_item_section = "主要标的信息" in btxt
            elif "主要标的信息" in btxt:
                in_item_section = True
            elif (hlk := extract_standalone_lot_heading(btxt)) is not None:
                current_heading_lot = hlk
            if in_item_section and "名称" in btxt and "品牌" in btxt:
                _scan_unit(TextUnit(btxt, b["index"]))
            continue

        rows = b.get("rows") or []
        if not rows:
            continue
        is_narrow_inline_table = len(rows[0]) <= 2 and any(
            "名称" in (c.get("text") or "") and "品牌" in (c.get("text") or "")
            for row in rows
            for c in row
        )
        if not (in_item_section or is_narrow_inline_table):
            continue
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                ctxt = cell.get("text") or ""
                if "名称" in ctxt and "品牌" in ctxt:
                    _scan_unit(TextUnit(ctxt, b["index"], r, c))
