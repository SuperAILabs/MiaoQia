"""Dedicated awarded-item & manufacturer attachment helpers for ResultNoticeExtractor & ContractNoticeExtractor."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Callable

from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.sku_hygiene import is_org_name_column_shift
from miaoqia.sdk.canon import is_junk_brand
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.zh import parse_strict_grouped_decimal

from ._common import EXPLICIT_TOTAL_PRICE_LABEL_RE, UNIT_RATE_PREFIX_RE
from .spec_filter import is_valid_model_or_spec
from .table_grid import (
    DOMTableGridParser,
    PENDING,
    PLACEHOLDER_ORG,
    RowRole,
    _build_item_quantity,
    _detect_item_cols,
    _detect_lot_cols,
    _detect_ranked_item_name_cols,
    _is_candidate_name_header,
    _is_header_noise_org,
    _is_manufacturer_header,
    _is_item_name_header,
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
    r"(?:主要)?(?:品目|货物|产品|标的)?名称\s*[：:]\s*([^\s；;，,。]+)"
    r"(?:(?!名称\s*[：:]).){0,120}?"
    r"品牌\s*[：:]\s*([^\s；;，,。]+)"
    r"(?:(?:(?!名称\s*[：:]).){0,40}?规格型号(?:[（(][^）)]*[)）])?\s*[：:]\s*([^\s；;，,。]+(?:\s+[A-Za-z0-9._/\-]+)*?)(?=\s+(?:数量|单价|总价|服务|合同|采购包|合同包|标段|标包|名称)|[；;，,。]|$))?",
    re.S,
)
_BRAND_ORIGIN_SUFFIX_RE = re.compile(
    r"[/／](?:中国|国产|进口|美国|德国|日本|荷兰|瑞典|瑞士|韩国|英国|法国|以色列|意大利|芬兰|奥地利)$"
)
_EMBEDDED_BRAND_PREFIX_RE = re.compile(r"(?:^|[；;，,\s])品牌\s*[:：]\s*([^\s；;，,。]+)")
_KV_LABEL_VALUE_RE = re.compile(r"^\s*([^\n:：]{1,28}?)\s*[:：]\s*(.+?)\s*$")
_TRAILING_DENG_MONEY_RE = re.compile(r"^(.+?)\s*等\s*$")
_ITEM_STOP_HEADING_RE = re.compile(r"^(?:[二三四五六七八九十]、|六、|五、|七、|八、|九、|十、|合同金额|供应商|附件)")
_DENG_EXEMPT_STEMS = frozenset({"一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "特", "优", "同", "平", "中", "初", "高", "上", "下", "低"})


def _subspan(parent: Span, start: int, end: int) -> Span:
    return Span(
        text=parent.text[start:end],
        block=parent.block,
        char_start=parent.char_start + start,
        char_end=parent.char_start + end,
        row=getattr(parent, "row", None),
        col=getattr(parent, "col", None),
    )


def item_dedup_key(entry: dict) -> tuple[object, ...]:
    """Deduplicate items by SKU tuple instead of item name alone so distinct models/prices are preserved."""
    return (
        (entry.get("name") or {}).get("value"),
        (entry.get("brand") or {}).get("value"),
        (entry.get("model") or {}).get("value"),
        (entry.get("spec") or {}).get("value"),
        (entry.get("unit_price") or {}).get("value"),
        (entry.get("total_price") or {}).get("value"),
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
        elif len(lots) == 1:
            # E.g. item tables whose 标项名称 column repeats a descriptive lot title rather than a lot number.
            resolved_key = next(iter(lots))
    elif current_heading_lot:
        if current_heading_lot in lots:
            resolved_key = current_heading_lot
    elif len(lots) == 1:
        resolved_key = next(iter(lots))
    if resolved_key is None:
        return None
    return _single_unambiguous_winner(lots.get(resolved_key))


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


def _strip_embedded_brand(cell: Span) -> tuple[Span | None, Span | None]:
    """Split `品牌:Foo 型号:Bar` inside a single spec/model span into (brand_span, remainder_span)."""
    m = _EMBEDDED_BRAND_PREFIX_RE.search(cell.text)
    if m is None:
        return None, cell
    b_raw = m.group(1)
    b_end = m.end(1)
    if suffix_m := _BRAND_ORIGIN_SUFFIX_RE.search(b_raw):
        b_end = m.start(1) + suffix_m.start()
    brand_span = _trim_trailing_deng_span(_subspan(cell, m.start(1), b_end))
    # Remove the `品牌:...` prefix if anything meaningful remains after it.
    rem = cell.text[m.end(1):].lstrip(" ；;，,\t")
    rem_span: Span | None = None
    if rem:
        off = cell.text.find(rem, m.end(1))
        if off >= 0:
            rem_span = _subspan(cell, off, off + len(rem))
    return brand_span, rem_span


def _parse_money_with_optional_deng(
    ctx: ExtractionContext,
    span: Span,
    *,
    money_fn: Callable[..., dict | None],
    default_unit: str | None = None,
) -> dict | None:
    if (dm := _TRAILING_DENG_MONEY_RE.match(span.text)) is not None:
        prefix = dm.group(1).strip()
        if prefix:
            off = span.text.find(prefix)
            if off >= 0:
                trimmed = _subspan(span, off, off + len(prefix))
                if (m := money_fn(ctx, trimmed, default_unit=default_unit)) is not None:
                    return m
    return money_fn(ctx, span, default_unit=default_unit)


def _default_money_fn(ctx: ExtractionContext, span: Span, default_unit: str | None = None) -> dict | None:
    return ctx.money(span, default_unit=default_unit)


_TAX_EXCLUDED_RE = re.compile(r"(?:不含税|未税|除税|税前)")
_TAX_VAT_RATE_RE = re.compile(r"(?:含\s*\d+(?:\.\d+)?\s*[%％]\s*(?:增值税|税)|(?:增值税)?税率\s*[:：]?\s*\d+(?:\.\d+)?\s*[%％])")
_TAX_INCLUDED_RE = re.compile(
    r"(?<!不)(?:(?:合同总价|中标金额|成交金额|响应报价|投标报价|总价|单价|以上报价|报价|价格|金额)(?:均)?为?含\s*税价?|"
    r"含\s*税(?:总价|单价|金额|报价|价)?|"
    r"含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|"
    r"包含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|"
    r"价税合计|包税)"
)
_AGENCY_FEE_CTX_RE = re.compile(
    r"(?:代理服务费|招标代理服务费|采购代理服务费|收费标准|收费金额|代理费|中标服务费|交易服务费|专家劳务报酬|评审费|公证费|服务费)"
)
_AGENCY_COLLECT_CUE_RE = re.compile(r"(?:收取|收费|缴纳|支付)")
_PRICE_CTX_RE = re.compile(
    r"(?:报价|单价|总价|中标金额|成交金额|中标[（(]成交[）)]金额|中标[（(]成交金额[）)]|投标报价|响应报价|合同金额|合同总价|合同价款?|签约合同价|中标价|成交价|价税合计|数据库金额)"
)
_DELIVERY_SCOPE_RE = re.compile(
    r"(?:不含安装|不包安装|不含运[输费]|不包运[输费]|裸机|仅供货|安装调试|交货期|交货地点|工期[（(]交货期[)）]|质保期|免费质保|免费保修|保修期|原厂质保|送货上门|上门安装|含安装|包安装|免费安装|负责安装|交钥匙|含运输|含运费|含培训)[^。\n；;）)]{0,36}"
)
_DELIVERY_SCOPE_TITLE_NOISE_RE = re.compile(r"(?:公告|公示|中标结果|成交结果|招标项目|采购项目)")
_NOTICE_TITLE_BLOCK_RE = re.compile(r"(?:中标|成交|结果|招标|采购|合同)(?:结果)?(?:公告|公示)\s*$")
_BANNER_DISCRETE_UNIT_RE = re.compile(r"(?:单位|计量单位)\s*[:：]?\s*(台|套|件|个|批|盒|支|瓶|包|片|米|千克|吨|升)")


def _is_agency_fee_tax_match(txt: str, start: int, end: int | None = None, prev_block_text: str = "") -> bool:
    if end is None:
        end = start
    before = txt[max(0, start - 50) : start]
    ag_pos = max((m.end() for m in _AGENCY_FEE_CTX_RE.finditer(before)), default=-1)
    pr_pos = max((m.end() for m in _PRICE_CTX_RE.finditer(before)), default=-1)
    if ag_pos >= 0 and ag_pos > pr_pos:
        return True
    after = txt[end : min(len(txt), end + 50)]
    if after:
        # Allow crossing at most one sentence terminator when before has no price cue or has collection verbs.
        if pr_pos < 0 or _AGENCY_COLLECT_CUE_RE.search(before):
            after_win = after
            first_stop = after_win.find("。")
            if first_stop >= 0:
                second_stop = after_win.find("。", first_stop + 1)
                if second_stop >= 0:
                    after_win = after_win[:second_stop]
            ag_after = min((m.start() for m in _AGENCY_FEE_CTX_RE.finditer(after_win)), default=-1)
            pr_after = min((m.start() for m in _PRICE_CTX_RE.finditer(after_win)), default=-1)
            if ag_after >= 0 and (pr_after < 0 or ag_after < pr_after):
                return True
        else:
            same_clause = after.split("。", 1)[0]
            ag_after = min((m.start() for m in _AGENCY_FEE_CTX_RE.finditer(same_clause)), default=-1)
            pr_after = min((m.start() for m in _PRICE_CTX_RE.finditer(same_clause)), default=-1)
            if ag_after >= 0 and (pr_after < 0 or ag_after < pr_after):
                return True
    if prev_block_text and _AGENCY_FEE_CTX_RE.search(prev_block_text) and not _PRICE_CTX_RE.search(prev_block_text) and pr_pos < 0:
        return True
    return False


def _prev_non_table_text(doc: Document, bi: int) -> str:
    for prev_i in range(bi - 1, max(-1, bi - 3), -1):
        pblk = doc.blocks[prev_i]
        if isinstance(pblk, dict) and pblk.get("kind") != "table":
            ptxt = (pblk.get("text") or "").strip()
            if ptxt:
                return ptxt
    return ""


def _extract_doc_tax_regime_span(doc: Document, table_block_idx: int | None = None) -> tuple[str, Span] | None:
    """Scan table headers/rows, adjacent banner/footnote blocks, and pricing clauses for verbatim tax regime."""
    if table_block_idx is not None:
        neighbor_idxs = [
            i for i in (table_block_idx - 1, table_block_idx + 1, table_block_idx - 2, table_block_idx)
            if 0 <= i < len(doc.blocks)
        ]
    else:
        neighbor_idxs = []
    scan_idxs = neighbor_idxs + [i for i in range(len(doc.blocks)) if i not in neighbor_idxs]
    fallback_hit: tuple[str, Span] | None = None
    for bi in scan_idxs:
        blk = doc.blocks[bi]
        if not isinstance(blk, dict):
            continue
        prev_txt = _prev_non_table_text(doc, bi)
        if blk.get("kind") == "table":
            for r_idx, row in enumerate(blk.get("rows") or ()):
                row_text = " ".join(((c or {}).get("text") or "") for c in (row or ()))
                row_is_agency = bool(_AGENCY_FEE_CTX_RE.search(row_text) and not _PRICE_CTX_RE.search(row_text))
                if row_is_agency:
                    continue
                for c_idx, cell in enumerate(row or ()):
                    ctxt = (cell or {}).get("text") or ""
                    if not ctxt.strip():
                        continue
                    for pat, regime in (
                        (_TAX_EXCLUDED_RE, "tax_excluded"),
                        (_TAX_VAT_RATE_RE, "vat_rate_stated"),
                        (_TAX_INCLUDED_RE, "tax_included"),
                    ):
                        for m in pat.finditer(ctxt):
                            if _is_agency_fee_tax_match(ctxt, m.start(), m.end(), prev_block_text=prev_txt):
                                continue
                            # Also skip if another cell in the same row marks this as an agency fee.
                            if _AGENCY_FEE_CTX_RE.search(row_text) and not _PRICE_CTX_RE.search(ctxt):
                                continue
                            sp = Span(text=m.group(0), block=bi, char_start=m.start(), char_end=m.end(), row=r_idx, col=c_idx)
                            if _PRICE_CTX_RE.search(row_text):
                                return regime, sp
                            if fallback_hit is None:
                                fallback_hit = (regime, sp)
            continue
        txt = blk.get("text") or ""
        if not txt.strip():
            continue
        for pat, regime in (
            (_TAX_EXCLUDED_RE, "tax_excluded"),
            (_TAX_VAT_RATE_RE, "vat_rate_stated"),
            (_TAX_INCLUDED_RE, "tax_included"),
        ):
            for m in pat.finditer(txt):
                if _is_agency_fee_tax_match(txt, m.start(), m.end(), prev_block_text=prev_txt):
                    continue
                sp = Span(
                    text=m.group(0),
                    block=bi,
                    char_start=m.start(),
                    char_end=m.end(),
                )
                ctx_win = txt[max(0, m.start() - 32) : min(len(txt), m.end() + 24)]
                if _PRICE_CTX_RE.search(ctx_win):
                    return regime, sp
                if fallback_hit is None:
                    fallback_hit = (regime, sp)
    return fallback_hit


def _clean_delivery_scope_match(raw: str) -> bool:
    if not raw or not (2 <= len(raw) <= 60):
        return False
    if _DELIVERY_SCOPE_TITLE_NOISE_RE.search(raw):
        return False
    if raw.count("）") > raw.count("（") or raw.count(")") > raw.count("("):
        return False
    return True


def _attach_delivery_scope(
    ctx: ExtractionContext,
    entry: dict,
    spans: list[Span | None],
    *,
    doc: Document | None = None,
    table_block_idx: int | None = None,
) -> None:
    """Attach verbatim-grounded `delivery_scope` from item cells, headers, or nearby service/delivery blocks."""
    if "delivery_scope" in entry:
        return
    for sp in spans:
        if sp is None or not (sp.text or "").strip():
            continue
        txt = sp.text
        if (m := _DELIVERY_SCOPE_RE.search(txt)) is not None:
            matched = m.group(0).strip()
            if _clean_delivery_scope_match(matched):
                ds_sp = _subspan(sp, m.start(), m.end())
                entry["delivery_scope"] = ctx.text(ds_sp, 0.9)
                return
    if doc is None:
        return
    if table_block_idx is not None:
        near = [i for i in (table_block_idx - 1, table_block_idx + 1, table_block_idx - 2, table_block_idx + 2) if 0 <= i < len(doc.blocks)]
        near_set = set(near)
        cand_idxs = near + [i for i in range(len(doc.blocks)) if i not in near_set]
    else:
        cand_idxs = list(range(len(doc.blocks)))
    for bi in cand_idxs:
        if bi == 0:
            continue
        blk = doc.blocks[bi]
        if not isinstance(blk, dict) or blk.get("kind") in ("table", "heading"):
            continue
        txt = blk.get("text") or ""
        stripped = txt.strip()
        if not stripped or _NOTICE_TITLE_BLOCK_RE.search(stripped):
            continue
        if (m := _DELIVERY_SCOPE_RE.search(txt)) is not None:
            val = m.group(0).strip()
            if _clean_delivery_scope_match(val):
                sp = Span(text=val, block=bi, char_start=m.start(), char_end=m.end())
                entry["delivery_scope"] = ctx.text(sp, 0.85)
                return


def _attach_tax_regime(
    ctx: ExtractionContext,
    entry: dict,
    spans: list[Span | None],
    *,
    doc: Document | None = None,
    table_block_idx: int | None = None,
) -> None:
    """Attach verbatim-grounded `tax_regime` + `tax_regime_prov` from cell, header, banner, or document clause."""
    if "tax_regime" in entry:
        return
    for sp in spans:
        if sp is None or not (sp.text or "").strip():
            continue
        txt = sp.text
        prev_txt = _prev_non_table_text(doc, sp.block) if doc is not None else ""
        for pat, regime in (
            (_TAX_EXCLUDED_RE, "tax_excluded"),
            (_TAX_VAT_RATE_RE, "vat_rate_stated"),
            (_TAX_INCLUDED_RE, "tax_included"),
        ):
            for m in pat.finditer(txt):
                if _is_agency_fee_tax_match(txt, m.start(), m.end(), prev_block_text=prev_txt):
                    continue
                entry["tax_regime"] = regime
                entry["tax_regime_prov"] = ctx.prov(sp, 0.9)
                return
    if doc is not None and (found := _extract_doc_tax_regime_span(doc, table_block_idx)) is not None:
        entry["tax_regime"] = found[0]
        entry["tax_regime_prov"] = ctx.prov(found[1], 0.85)


def _money_unit_from_label(text: str) -> str | None:
    if "亿元" in text:
        return "亿元"
    if "万元" in text:
        return "万元"
    if "元" in text:
        return "元"
    return None


def _attach_clean_brand(ctx: ExtractionContext, entry: dict, bcell: Span | None) -> None:
    if bcell is None:
        return
    raw_txt = bcell.text
    if suffix_m := _BRAND_ORIGIN_SUFFIX_RE.search(raw_txt.strip()):
        end_pos = raw_txt.rfind(suffix_m.group(0))
        if end_pos > 0:
            bcell = _subspan(bcell, 0, end_pos)
    bcell = _trim_trailing_deng_span(bcell)
    bt = bcell.text.strip()
    if (
        bt
        and not PLACEHOLDER_ORG.fullmatch(bt)
        and not re.fullmatch(r"(?:无|/|暂无|-+|不涉及)", bt)
        and not is_junk_brand(bt)
    ):
        entry["brand"] = ctx.text(bcell)


def _attach_clean_model_or_spec(
    ctx: ExtractionContext,
    entry: dict,
    mcell: Span | None,
    *,
    prefer_model: bool = True,
) -> Span | None:
    """Attach validated `model` or `spec` (rejecting construction prose & boilerplate); return cleaned cell span."""
    if mcell is None:
        return None
    if "brand" not in entry:
        bspan, rem_span = _strip_embedded_brand(mcell)
        if bspan is not None:
            _attach_clean_brand(ctx, entry, bspan)
        mcell = rem_span
        if mcell is None:
            return None
    mcell = _trim_trailing_deng_span(mcell)
    mt = mcell.text.strip()
    if prefer_model and is_valid_model_or_spec(mt, is_model=True):
        entry["model"] = ctx.text(mcell)
        return mcell
    if is_valid_model_or_spec(mt, is_model=False):
        entry["spec"] = ctx.text(mcell)
        return mcell
    return None


_BARE_NUM_RE = re.compile(r"^[0-9][0-9,]*(?:\.[0-9]+)?$")
_FIRST_POS_DEC_RE = re.compile(r"([0-9][0-9,]*(?:\.[0-9]+)?)")


def _infer_verified_winner_money_unit(
    target_br: dict,
    group_rows: list[list[Span | None]],
    qty_col: int | None,
    unit_price_col: int,
) -> str | None:
    """Infer verified currency unit for a bare '单价' column from winner total price arithmetic."""
    price_obj = target_br.get("price") or {}
    raw_val = price_obj.get("value")
    winner_raw = price_obj.get("raw") or ""
    if raw_val is None or not isinstance(winner_raw, str):
        return None
    try:
        winner_price_dec = Decimal(str(raw_val))
    except InvalidOperation:
        return None
    if not winner_price_dec.is_finite() or winner_price_dec <= 0:
        return None
    cand_unit = _money_unit_from_label(winner_raw)
    if cand_unit not in ("元", "万元"):
        return None
    est_sum = Decimal(0)
    matched_any = False
    for row in group_rows:
        if unit_price_col >= len(row) or (up_cell := row[unit_price_col]) is None:
            continue
        up_s = (up_cell.text or "").strip()
        if not up_s or not _BARE_NUM_RE.fullmatch(up_s):
            continue
        bare_num = parse_strict_grouped_decimal(up_s)
        if bare_num is None or bare_num <= 0:
            continue
        qty_val = Decimal(1)
        if qty_col is not None and qty_col < len(row) and (q_cell := row[qty_col]) is not None:
            qm = _FIRST_POS_DEC_RE.search(q_cell.text or "")
            if qm:
                q_dec = parse_strict_grouped_decimal(qm.group(1))
                if q_dec is not None and q_dec > 0:
                    qty_val = q_dec
        est_sum += bare_num * qty_val
        matched_any = True
    if not matched_any or est_sum <= 0:
        return None
    scale = Decimal("10000") if cand_unit == "万元" else Decimal("1")
    if est_sum * scale > winner_price_dec * Decimal("1.05"):
        return None
    if cand_unit == "元":
        wan_ratio = (est_sum * Decimal("10000")) / winner_price_dec
        if Decimal("0.90") <= wan_ratio <= Decimal("1.10"):
            return None
    return cand_unit


_GENERIC_ITEM_TITLE_ECHO_SUFFIXES = (
    "采购项目", "招标项目", "建设项目", "改造项目", "工程项目", "智能化项目", "信息化项目", "服务项目",
)


def _is_generic_or_project_echo_item_name(text: str) -> bool:
    s = " ".join((text or "").split()).strip()
    if not s:
        return True
    if s.startswith("其他") and len(s) <= 20:
        return True
    return len(s) >= 8 and s.endswith(_GENERIC_ITEM_TITLE_ECHO_SUFFIXES)


def _pick_ranked_item_cell(
    row: list[Span | None],
    ranked_cols: tuple[int, ...],
    *,
    row_idx: int | None = None,
) -> Span | None:
    """Pick the most SKU-specific valid item cell across ranked item-name columns."""
    fallback_cell: Span | None = None
    for col_i in ranked_cols:
        if col_i < 0 or col_i >= len(row):
            continue
        cell = row[col_i]
        if cell is None or not cell.text.strip():
            continue
        if row_idx is not None and (cell.row != row_idx or cell.col != col_i):
            continue
        if (
            _is_header_noise_org(cell.text)
            or is_org_name_column_shift(cell.text)
            or PLACEHOLDER_ORG.fullmatch(cell.text.strip())
            or PENDING.search(cell.text)
        ):
            continue
        if not _is_generic_or_project_echo_item_name(cell.text):
            return cell
        if fallback_cell is None:
            fallback_cell = cell
    return fallback_cell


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
    total_price_col: int | None = None,
    header_spans: list[Span | None] | None = None,
    extra_header_spans: list[Span | None] | None = None,
    banner_unit_span: Span | None = None,
    doc_for_tax: Document | None = None,
    table_block_idx: int | None = None,
    fallback_money_unit: str | None = None,
    ranked_item_cols: tuple[int, ...] | None = None,
) -> dict | None:
    """Extract one structured awarded-item dict (name, brand, model/spec, manufacturer, quantity, unit_price, total_price)."""
    eff_item_cols = (
        ranked_item_cols
        if ranked_item_cols
        else (_detect_ranked_item_name_cols(list(header)) if header else ((item_col,) if item_col is not None else ()))
    )
    if not eff_item_cols and item_col is not None:
        eff_item_cols = (item_col,)
    item_cell = _pick_ranked_item_cell(row, eff_item_cols)
    if item_cell is None:
        return None
    entry: dict = {"name": ctx.text(item_cell)}
    if brand_col is not None and brand_col < len(row):
        _attach_clean_brand(ctx, entry, row[brand_col])
    raw_model_cell = row[model_col] if (model_col is not None and model_col < len(row)) else None
    model_hdr_txt = header[model_col] if (model_col is not None and model_col < len(header)) else ""
    is_explicit_spec_col = ("型号" not in model_hdr_txt) and ("规格" in model_hdr_txt)
    cleaned_spec_cell = _attach_clean_model_or_spec(ctx, entry, raw_model_cell, prefer_model=True)
    spec_for_unit_cell = cleaned_spec_cell if (is_explicit_spec_col and "spec" in entry) else None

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
        up_hdr_txt = header[unit_price_col] if unit_price_col < len(header) else ""
        up_hdr_span = header_spans[unit_price_col] if (header_spans and unit_price_col < len(header_spans)) else None
        up_unit_span = _resolve_unit_price_unit_span(
            up_cell,
            qty_cell,
            item_unit_cell,
            up_hdr_span if up_hdr_span is not None else up_hdr_txt,
            spec_cell=spec_for_unit_cell,
        )
        if up_unit_span is None and banner_unit_span is not None:
            up_unit_span = banner_unit_span
        if up_unit_span is not None:
            up_money_span = up_cell
            if UNIT_RATE_PREFIX_RE.search(up_cell.text):
                if (tot_m := EXPLICIT_TOTAL_PRICE_LABEL_RE.search(up_cell.text)) is not None:
                    prefix_up = up_cell.text[:tot_m.start()].rstrip(" ,，;；、")
                    if prefix_up:
                        p_off = up_cell.text.find(prefix_up)
                        up_money_span = _subspan(up_cell, p_off, p_off + len(prefix_up))
                    if total_price_col is None and "total_price" not in entry:
                        t_off = tot_m.start(1)
                        t_end = tot_m.end(1)
                        if t_off >= 0 and t_end > t_off:
                            tp_sub = _subspan(up_cell, t_off, t_end)
                            if (tp_m := _parse_money_with_optional_deng(ctx, tp_sub, money_fn=money_fn)) is not None:
                                entry["total_price"] = tp_m
            if (slash_m := re.search(r"[/／]\s*[A-Za-z\u4e00-\u9fa5²³]{1,10}\s*$", up_money_span.text)) is not None:
                prefix = up_money_span.text[:slash_m.start()].strip()
                if prefix:
                    p_off = up_money_span.text.find(prefix)
                    up_money_span = _subspan(up_money_span, p_off, p_off + len(prefix))
            default_unit = _money_unit_from_label(up_hdr_txt) or fallback_money_unit
            if (up_money := _parse_money_with_optional_deng(ctx, up_money_span, money_fn=money_fn, default_unit=default_unit)) is not None:
                entry["unit_price"] = up_money
                entry["unit_price_unit"] = ctx.text(up_unit_span)
    if total_price_col is not None and total_price_col < len(row) and (tp_cell := row[total_price_col]) is not None and tp_cell.text.strip():
        tp_hdr_txt = header[total_price_col] if total_price_col < len(header) else ""
        if (tp_money := _parse_money_with_optional_deng(
            ctx, tp_cell, money_fn=money_fn, default_unit=_money_unit_from_label(tp_hdr_txt),
        )) is not None:
            entry["total_price"] = tp_money
    tax_candidate_spans: list[Span | None] = []
    if unit_price_col is not None and header_spans and unit_price_col < len(header_spans):
        tax_candidate_spans.append(header_spans[unit_price_col])
    if total_price_col is not None and header_spans and total_price_col < len(header_spans):
        tax_candidate_spans.append(header_spans[total_price_col])
    if extra_header_spans:
        tax_candidate_spans.extend(extra_header_spans)
    if unit_price_col is not None and unit_price_col < len(row):
        tax_candidate_spans.append(row[unit_price_col])
    if total_price_col is not None and total_price_col < len(row):
        tax_candidate_spans.append(row[total_price_col])
    for ci, htxt in enumerate(header):
        if ci < len(row) and any(k in (htxt or "") for k in ("税", "备注", "说明")):
            tax_candidate_spans.append(row[ci])
    _attach_tax_regime(ctx, entry, tax_candidate_spans, doc=doc_for_tax, table_block_idx=table_block_idx)
    _attach_delivery_scope(ctx, entry, tax_candidate_spans + [item_cell, raw_model_cell], doc=doc_for_tax, table_block_idx=table_block_idx)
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
    """Attach item name/brand/model/spec/quantity/unit_price/total_price from non-winner item tables."""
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
        header_start = 0
        first_unique = {(c.origin_row, c.origin_col): c.text.strip() for c in pgrid.rows[0] if c is not None and c.text.strip()}
        if len(pgrid.rows) >= 3 and len(first_unique) <= 1:
            row1_hdr = [c.text if c else "" for c in pgrid.rows[1]]
            if _detect_item_cols(row1_hdr)[1] is not None:
                header_start = 1
        header_rows, header = DOMTableGridParser.compose_header_rows(pgrid, header_start)
        winner_hdr_col = next((i for i, h in enumerate(header) if _is_winner_name_header(h)), None)
        has_combined_winner_item = (
            winner_hdr_col is not None
            and _detect_item_cols(header)[1] is not None
            and (_detect_item_cols(header)[5] is not None or _detect_item_cols(header)[3] is not None)
        )
        if any(_is_winner_name_header(h) or _is_candidate_name_header(h) for h in header) and not has_combined_winner_item:
            continue
        norm_headers = [re.sub(r"\s+", "", h) for h in header]
        ranked_item_cols = _detect_ranked_item_name_cols(header)
        mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col, total_price_col = _detect_item_cols(header)
        if item_col is None or (
            brand_col is None and model_col is None and qty_col is None and unit_price_col is None and total_price_col is None
        ):
            continue
        lot_col, _ = _detect_lot_cols(header)
        if lot_col is None and len(lots) > 1 and not (current_heading_lot and current_heading_lot in lots):
            continue
        seq_col = next((i for i, h in enumerate(norm_headers) if h == "序号"), None)
        price_col = next(
            (i for i, h in enumerate(norm_headers) if "数量" not in h and any(k in h for k in ("单价", "中标金额", "成交金额", "总价", "投标报价", "报价"))),
            None,
        )
        if (
            total_price_col is None
            and price_col is not None
            and price_col != unit_price_col
            and any(k in norm_headers[price_col] for k in ("中标金额", "成交金额", "中标总价", "成交总价"))
        ):
            total_price_col = price_col
        price_scale = Decimal("10000") if (price_col is not None and "万元" in norm_headers[price_col]) else Decimal("1")
        data_start = header_rows[-1] + 1
        header_spans = pgrid.raw_spans[header_rows[-1]]
        all_header_spans: list[Span | None] = [
            sp for hr in header_rows for sp in pgrid.raw_spans[hr]
        ]
        expected_compact = tuple(re.sub(r"\s+", "", h) for h in header)
        table_banner_unit_span: Span | None = None
        for step_dir in (-1, 1):
            for offset in range(1, 7):
                bi = b["index"] + step_dir * offset
                if not (0 <= bi < len(doc.blocks)):
                    break
                blk = doc.blocks[bi]
                if blk.get("kind") == "table":
                    break
                btxt = blk.get("text") or ""
                if offset > 1 and is_major_section_reset(btxt):
                    break
                if bm := _BANNER_DISCRETE_UNIT_RE.search(btxt):
                    table_banner_unit_span = Span(
                        text=bm.group(1),
                        block=bi,
                        char_start=bm.start(1),
                        char_end=bm.end(1),
                    )
                    break
            if table_banner_unit_span is not None:
                break

        valid_rows: list[tuple[int, list[Span | None], Span]] = []
        for r in range(data_start, len(pgrid.rows)):
            row = pgrid.raw_spans[r]
            if DOMTableGridParser.classify_row(pgrid.rows[r], name_col=item_col, expected_compact_headers=expected_compact) in (
                RowRole.SUBTOTAL,
                RowRole.FOOTNOTE,
                RowRole.HEADER,
            ):
                continue
            item_cell = _pick_ranked_item_cell(row, ranked_item_cols or (item_col,), row_idx=r)
            if item_cell is None:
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

        resolved_rows: list[tuple[int, list[Span | None], Span, dict]] = []
        rows_by_winner: dict[int, list[list[Span | None]]] = {}
        for idx, (r, row, item_cell) in enumerate(valid_rows):
            lot_cell = row[lot_col] if (lot_col is not None and lot_col < len(row)) else None
            target_br = None
            if winner_hdr_col is not None and winner_hdr_col < len(row) and row[winner_hdr_col] is not None:
                row_win_txt = re.sub(r"\s+", "", row[winner_hdr_col].text or "")
                if row_win_txt:
                    all_winners = [
                        br
                        for lv in lots.values()
                        for br in (lv.get("bid_results") or ())
                        if isinstance(br, dict) and br.get("is_winner", True)
                    ]
                    matched_w = [
                        w for w in all_winners
                        if (wn := re.sub(r"\s+", "", ((w.get("bidder") or {}).get("name_raw") or "")))
                        and (wn == row_win_txt or row_win_txt in wn or wn in row_win_txt)
                    ]
                    if len(matched_w) == 1:
                        target_br = matched_w[0]
            if target_br is None:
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
            resolved_rows.append((r, row, item_cell, target_br))
            rows_by_winner.setdefault(id(target_br), []).append(row)

        hdr_money_unit = (
            _money_unit_from_label(header[unit_price_col])
            if (unit_price_col is not None and unit_price_col < len(header))
            else None
        )
        inferred_unit_by_winner: dict[int, str | None] = {}
        if unit_price_col is not None and hdr_money_unit is None:
            for r, row, item_cell, target_br in resolved_rows:
                wid = id(target_br)
                if wid not in inferred_unit_by_winner:
                    inferred_unit_by_winner[wid] = _infer_verified_winner_money_unit(
                        target_br, rows_by_winner[wid], qty_col, unit_price_col,
                    )

        for r, row, item_cell, target_br in resolved_rows:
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
                total_price_col=total_price_col,
                header_spans=header_spans,
                extra_header_spans=all_header_spans,
                banner_unit_span=table_banner_unit_span,
                doc_for_tax=doc,
                table_block_idx=b["index"],
                fallback_money_unit=inferred_unit_by_winner.get(id(target_br)),
                ranked_item_cols=ranked_item_cols,
            )
            if entry is None or not any(
                k in entry for k in ("brand", "model", "spec", "manufacturer", "quantity", "unit_price", "total_price")
            ):
                continue
            existing_items = target_br.get("awarded_items") or []
            ek = item_dedup_key(entry)
            if any(item_dedup_key(ai) == ek for ai in existing_items):
                continue
            target_br.setdefault("awarded_items", []).append(entry)
    _attach_inline_awarded_items(doc, ctx, lots, money_fn=money_fn)


def _assemble_kv_item(
    doc: Document,
    ctx: ExtractionContext,
    fields: dict[str, tuple[Span, Span]],
    *,
    money_fn: Callable[..., dict | None],
) -> dict | None:
    """Build one validated `awarded_item` from labeled spans (`name`, `brand`, `model`, `spec`, `qty`, `unit_price`, `total_price`, `unit`)."""
    name_pair = fields.get("name")
    if name_pair is None:
        return None
    _, name_sp = name_pair
    name_sp = _trim_trailing_deng_span(name_sp)
    name_val = name_sp.text.strip()
    if (
        not name_val
        or _is_header_noise_org(name_val)
        or is_org_name_column_shift(name_val)
        or PLACEHOLDER_ORG.fullmatch(name_val)
        or PENDING.search(name_val)
        or doc.quote(name_sp.locator()) != name_sp.text
    ):
        return None

    entry: dict = {"name": ctx.text(name_sp)}
    if (b_pair := fields.get("brand")) is not None and doc.quote(b_pair[1].locator()) == b_pair[1].text:
        _attach_clean_brand(ctx, entry, b_pair[1])

    spec_for_unit_span: Span | None = None
    if (m_pair := fields.get("model")) is not None and doc.quote(m_pair[1].locator()) == m_pair[1].text:
        _attach_clean_model_or_spec(ctx, entry, m_pair[1], prefer_model=True)
    if (s_pair := fields.get("spec")) is not None and doc.quote(s_pair[1].locator()) == s_pair[1].text:
        spec_for_unit_span = _attach_clean_model_or_spec(ctx, entry, s_pair[1], prefer_model=False)

    unit_pair = fields.get("unit")
    unit_sp = unit_pair[1] if (unit_pair is not None and doc.quote(unit_pair[1].locator()) == unit_pair[1].text) else None
    qty_pair = fields.get("qty")
    qty_sp = qty_pair[1] if (qty_pair is not None and doc.quote(qty_pair[1].locator()) == qty_pair[1].text) else None
    if qty_sp is not None:
        if (q_obj := _build_item_quantity(ctx, qty_sp, unit_sp)) is not None:
            entry["quantity"] = q_obj

    if (up_pair := fields.get("unit_price")) is not None:
        up_lbl_sp, up_val_sp = up_pair
        if doc.quote(up_val_sp.locator()) == up_val_sp.text:
            up_unit_sp = _resolve_unit_price_unit_span(
                up_val_sp,
                qty_sp,
                unit_sp,
                up_lbl_sp,
                spec_cell=spec_for_unit_span,
            )
            if up_unit_sp is not None and doc.quote(up_unit_sp.locator()) == up_unit_sp.text:
                up_money_sp = up_val_sp
                if (slash_m := re.search(r"[/／]\s*[A-Za-z\u4e00-\u9fa5²³]{1,10}(?:\s*等)?\s*$", up_val_sp.text)) is not None:
                    prefix = up_val_sp.text[:slash_m.start()].strip()
                    if prefix:
                        p_off = up_val_sp.text.find(prefix)
                        up_money_sp = _subspan(up_val_sp, p_off, p_off + len(prefix))
                if (up_m := _parse_money_with_optional_deng(
                    ctx, up_money_sp, money_fn=money_fn, default_unit=_money_unit_from_label(up_lbl_sp.text),
                )) is not None:
                    entry["unit_price"] = up_m
                    entry["unit_price_unit"] = ctx.text(up_unit_sp)

    if (tp_pair := fields.get("total_price")) is not None:
        tp_lbl_sp, tp_val_sp = tp_pair
        if doc.quote(tp_val_sp.locator()) == tp_val_sp.text:
            if (tp_m := _parse_money_with_optional_deng(
                ctx, tp_val_sp, money_fn=money_fn, default_unit=_money_unit_from_label(tp_lbl_sp.text),
            )) is not None:
                entry["total_price"] = tp_m

    if not any(k in entry for k in ("brand", "model", "spec", "quantity", "unit_price", "total_price")):
        return None
    tax_spans: list[Span | None] = []
    for k in ("unit_price", "total_price"):
        if (pair := fields.get(k)) is not None:
            tax_spans.extend([pair[0], pair[1]])
    _attach_tax_regime(ctx, entry, tax_spans, doc=doc, table_block_idx=name_sp.block)
    _attach_delivery_scope(ctx, entry, tax_spans + [name_sp, spec_for_unit_span], doc=doc, table_block_idx=name_sp.block)
    return entry


def _classify_kv_label(label_raw: str) -> str | None:
    nl = re.sub(r"\s+", "", label_raw).lstrip("0123456789.、)）")
    if nl in ("主要标的名称", "标的名称", "货物名称", "产品名称", "设备名称", "品目名称", "名称"):
        return "name"
    if nl in ("品牌", "中标品牌", "产品品牌"):
        return "brand"
    if "规格型号" in nl or nl in ("型号", "产品型号"):
        return "model"
    if nl in ("规格", "技术参数", "参数", "规格参数"):
        return "spec"
    if nl in ("主要标的数量", "数量", "采购数量", "中标数量", "成交数量"):
        return "qty"
    if nl in ("单位", "计量单位", "计价单位"):
        return "unit"
    if "单价" in nl and "总" not in nl and "数量" not in nl:
        return "unit_price"
    if nl.startswith("总价") or nl.startswith("合价"):
        return "total_price"
    return None


def _scan_multiline_kv_unit(
    doc: Document,
    ctx: ExtractionContext,
    unit: TextUnit,
    *,
    money_fn: Callable[..., dict | None],
) -> list[dict]:
    """Parse MOF vertical `名称：...\n品牌：...\n规格型号：...\n数量：...\n单价：...` cells or blocks."""
    out: list[dict] = []
    cur: dict[str, tuple[Span, Span]] = {}
    pos = 0
    lines = unit.text.splitlines(keepends=True)
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        line_start = pos
        pos += len(raw_line)
        m = _KV_LABEL_VALUE_RE.match(line)
        if m is None:
            continue
        kind = _classify_kv_label(m.group(1))
        if kind is None:
            continue
        lbl_sp = unit.span(line_start + m.start(1), line_start + m.end(1))
        val_sp = unit.span(line_start + m.start(2), line_start + m.end(2))
        if kind == "name" and "name" in cur:
            if (item := _assemble_kv_item(doc, ctx, cur, money_fn=money_fn)) is not None:
                out.append(item)
            cur = {}
        # A second `规格型号` line (`品牌:X\n规格型号:10条/盒`) goes into `spec` without overwriting `brand`.
        if kind in cur and kind == "model" and "spec" not in cur:
            kind = "spec"
        cur.setdefault(kind, (lbl_sp, val_sp))
    if "name" in cur:
        if (item := _assemble_kv_item(doc, ctx, cur, money_fn=money_fn)) is not None:
            out.append(item)
    return out


def _attach_inline_awarded_items(
    doc: Document,
    ctx: ExtractionContext,
    lots: dict[str, dict],
    *,
    money_fn: Callable[..., dict | None] = _default_money_fn,
) -> None:
    """Attach verbatim item name/brand/model/quantity/unit_price from inline/vertical 主要标的信息 blocks."""
    if not lots:
        return
    if not any((w := _single_unambiguous_winner(lot)) is not None and not w.get("awarded_items") for lot in lots.values()):
        return

    in_item_section = False
    current_heading_lot: str | None = None

    def _target_for(pkg_tok: str | None = None) -> dict | None:
        if pkg_tok:
            target_lk = _lot_key(pkg_tok)
            if target_lk not in lots:
                return None
        elif current_heading_lot and current_heading_lot in lots:
            target_lk = current_heading_lot
        elif len(lots) == 1:
            target_lk = next(iter(lots))
        else:
            return None
        return _single_unambiguous_winner(lots.get(target_lk))

    def _append_unique(target_br: dict, entry: dict) -> None:
        items = target_br.setdefault("awarded_items", [])
        ek = item_dedup_key(entry)
        if not any(item_dedup_key(ai) == ek for ai in items):
            items.append(entry)

    def _scan_unit(unit: TextUnit) -> None:
        # 1) Try structured multiline MOF vertical key-value cell first when it contains 名称： + item lines.
        if "\n" in unit.text:
            if (target_br := _target_for()) is not None:
                kv_items = _scan_multiline_kv_unit(doc, ctx, unit, money_fn=money_fn)
                if kv_items:
                    for item in kv_items:
                        _append_unique(target_br, item)
                    return

        for m in _INLINE_AWARDED_ITEM_RE.finditer(unit.text):
            target_br = _target_for(m.group(1))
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
            model_sp: Span | None = None
            if m.group(4):
                model_sp = unit.span(m.start(4), m.end(4))
                if doc.quote(model_sp.locator()) == model_sp.text:
                    _attach_clean_model_or_spec(ctx, entry, model_sp, prefer_model=True)
            _attach_tax_regime(ctx, entry, [name_sp, brand_sp, model_sp], doc=doc, table_block_idx=unit.block)
            _attach_delivery_scope(ctx, entry, [name_sp, brand_sp, model_sp], doc=doc, table_block_idx=unit.block)
            _append_unique(target_br, entry)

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
            if in_item_section and "名称" in btxt and ("品牌" in btxt or "规格型号" in btxt or "单价" in btxt):
                _scan_unit(TextUnit(btxt, b["index"]))
            continue

        rows = b.get("rows") or []
        if not rows:
            continue
        is_narrow_inline_table = len(rows[0]) <= 2 and any(
            "名称" in (c.get("text") or "") and any(k in (c.get("text") or "") for k in ("品牌", "规格型号", "单价"))
            for row in rows
            for c in row
        )
        if not (in_item_section or is_narrow_inline_table):
            continue
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                ctxt = cell.get("text") or ""
                if "名称" in ctxt and any(k in ctxt for k in ("品牌", "规格型号", "单价")):
                    _scan_unit(TextUnit(ctxt, b["index"], r, c))


def extract_contract_items(
    doc: Document,
    ctx: ExtractionContext,
    *,
    money_fn: Callable[..., dict | None] = _default_money_fn,
) -> list[dict]:
    """Extract verbatim `contract.items` from contract tables and sequential `主要标的名称：` paragraphs."""
    items: list[dict] = []
    seen_keys: set[tuple[object, ...]] = set()

    def _add(entry: dict | None) -> None:
        if entry is None:
            return
        if not any(k in entry for k in ("brand", "model", "spec", "manufacturer", "quantity", "unit_price", "total_price")):
            return
        ek = item_dedup_key(entry)
        if ek in seen_keys:
            return
        seen_keys.add(ek)
        items.append(entry)

    # Pass 1: structured tables in the contract notice.
    for b in doc.blocks:
        if b["kind"] == "table":
            pgrid = DOMTableGridParser.parse_block(doc, b["index"])
            if len(pgrid.rows) < 2:
                continue
            header_rows, header = DOMTableGridParser.compose_header_rows(pgrid, 0)
            mfr_col, item_col, brand_col, model_col, qty_col, unit_price_col, item_unit_col, total_price_col = _detect_item_cols(header)
            if item_col is None or (
                brand_col is None and model_col is None and qty_col is None and unit_price_col is None and total_price_col is None
            ):
                continue
            expected_compact = tuple(re.sub(r"\s+", "", h) for h in header)
            header_spans = pgrid.raw_spans[header_rows[-1]]
            all_header_spans: list[Span | None] = [
                sp for hr in header_rows for sp in pgrid.raw_spans[hr]
            ]
            for r in range(header_rows[-1] + 1, len(pgrid.rows)):
                row = pgrid.raw_spans[r]
                if DOMTableGridParser.classify_row(pgrid.rows[r], name_col=item_col, expected_compact_headers=expected_compact) in (
                    RowRole.SUBTOTAL,
                    RowRole.FOOTNOTE,
                    RowRole.HEADER,
                ):
                    continue
                _add(extract_table_awarded_item(
                    ctx, row, header, item_col, brand_col, model_col, mfr_col, qty_col, unit_price_col, item_unit_col,
                    money_fn=money_fn, total_price_col=total_price_col, header_spans=header_spans,
                    extra_header_spans=all_header_spans,
                    doc_for_tax=doc, table_block_idx=b["index"],
                ))
            for r, cell_row in enumerate(pgrid.raw_spans):
                for cell in cell_row:
                    if cell is not None and "名称" in cell.text and "\n" in cell.text:
                        for kv_it in _scan_multiline_kv_unit(doc, ctx, TextUnit(cell.text, b["index"], cell.row, cell.col), money_fn=money_fn):
                            _add(kv_it)

    # Pass 2: sequential paragraph key-value items (`主要标的名称：` ... `规格型号（或服务要求）：` ... `主要标的单价：` / `单价（元）：`).
    cur: dict[str, tuple[Span, Span]] = {}
    in_section = False
    for b in doc.blocks:
        if b["kind"] == "table":
            continue
        btxt = b.get("text", "")
        if not btxt.strip():
            continue
        if "主要标的信息" in btxt or "货物类主要标的信息" in btxt:
            in_section = True
            continue
        if in_section and _ITEM_STOP_HEADING_RE.match(btxt.strip()):
            if "name" in cur:
                _add(_assemble_kv_item(doc, ctx, cur, money_fn=money_fn))
                cur = {}
            in_section = False
            continue
        unit = TextUnit(btxt, b["index"])
        if "\n" in btxt and "名称" in btxt:
            for kv_it in _scan_multiline_kv_unit(doc, ctx, unit, money_fn=money_fn):
                _add(kv_it)
            continue
        m = _KV_LABEL_VALUE_RE.match(btxt)
        if m is None:
            continue
        kind = _classify_kv_label(m.group(1))
        if kind is None:
            continue
        if not in_section and "主要标的" not in m.group(1) and "name" not in cur:
            continue
        in_section = True
        lbl_sp = unit.span(m.start(1), m.end(1))
        val_sp = unit.span(m.start(2), m.end(2))
        if kind == "name" and "name" in cur:
            _add(_assemble_kv_item(doc, ctx, cur, money_fn=money_fn))
            cur = {}
        if kind in cur and kind == "model" and "spec" not in cur:
            kind = "spec"
        cur.setdefault(kind, (lbl_sp, val_sp))
    if "name" in cur:
        _add(_assemble_kv_item(doc, ctx, cur, money_fn=money_fn))

    return items
