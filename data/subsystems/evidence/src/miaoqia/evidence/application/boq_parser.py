"""Decoupled async idempotent BoQ attachment table parser (Stage 2).

Architecture invariants:
  - Zero LLM in real-time acquisition or `data-consumer`; runs exclusively in async batch jobs.
  - Idempotent cache keyed by `(attachment_sha256, parser_version)` in `evd_boq_parse_runs`.
  - Deterministic parsers first (`zipfile`+`lxml` for `.xlsx`/`.docx`, `pypdf` for `.pdf`).
  - `gpt-6.1-terra` fallback via `OpenAIResponsesProposer.stream_structured` (`POST /v1/responses`,
    `stream=True`, `strict=True`, `store=False`) strictly outside any open PostgreSQL transaction.
  - Verbatim cell/page grounding via `verify_quote_span_lenient` and arithmetic verification
    `|qty * unit_price - total_price| <= max(1.0, 0.015 * total_price)`; zero fabricated unit prices.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from miaoqia.kernel import ids
from miaoqia.kernel.objectstore import ObjectStore
from miaoqia.sdk import Document, ExtractionContext, verify_quote_span_lenient
from miaoqia.sdk.canon import is_junk_brand
from miaoqia.sdk.document import Span, TextUnit
from miaoqia.sdk.fingerprint import body_fingerprint_from_document
from miaoqia.sdk.normalize import (
    detect_document_format,
    parse_docx_to_document,
    parse_pdf_to_document,
    parse_xlsx_to_document,
)
from miaoqia.sdk.zh import parse_money, parse_strict_grouped_decimal

from ..domain.snapshot import normalized_hash, raw_hash

BOQ_PARSER_VERSION = "boq.v1.2"
BOQ_PIPELINE_VERSION = "boq.att@1.0.0"
_MAX_ATT_BYTES = 20 * 1024 * 1024
_MAX_LLM_DOC_CHARS = 16_000
_MAX_PDF_TABLES = 60

_QTY_RE = re.compile(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z\u4e00-\u9fa5²³/%／]{1,12})?\s*$")
_HEADER_UNIT_RE = re.compile(r"(?:亿元|万元|元)\s*[/／]\s*([A-Za-z\u4e00-\u9fa5²³]{1,10})")
_BOQ_CUES: tuple[str, ...] = (
    "单价", "分项报价", "货物清单", "报价明细", "设备清单", "标的信息", "明细表", "报价表",
    "主要标的", "成交标的", "采购清单", "供货清单", "配置清单", "产品清单", "规格型号",
    "中标清单", "合价", "分项", "报价单",
)
_PROJECT_TITLE_ITEM_SUBSTRS: tuple[str, ...] = (
    "采购项目", "招标项目", "建设项目", "施工项目", "改造工程", "服务项目", "工程项目",
)
_BOQ_TAX_CUES: tuple[str, ...] = ("不含税", "未税", "除税", "税前", "含税", "价税合计", "包税", "增值税", "税率")
_BOQ_DELIVERY_CUES: tuple[str, ...] = ("交货期", "交货地点", "交货时间", "供货期", "交付使用", "现场交付", "包安装", "送货上门")
_SUBTOTAL_LABEL_RE = re.compile(r"^(?:合计|总计|小计|汇总|总报价|合计金额|税额|说明|备注|注[:：]|合计[:：])")
_NOISE_TEXT_RE = re.compile(r"^(?:无|/|\\|-+|—+|暂无|不涉及|详见|见附件|见清单|见报价)")
_PLACEHOLDER_ITEM_RE = re.compile(
    r"^(?:序号|品目|名称|货物名称|设备名称|产品名称|标的名称|品牌|规格|规格型号|型号|数量|单位|单价|总价|合价|金额|备注)$"
)
_STRICT_CNY = frozenset({"元", "万元", "亿元", "人民币", "RMB", "CNY"})


class BoQItemCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name_quote: str
    brand_quote: str | None
    model_quote: str | None
    spec_quote: str | None
    manufacturer_quote: str | None
    quantity_quote: str | None
    unit_quote: str | None
    unit_price_quote: str | None
    unit_price_unit_quote: str | None
    total_price_quote: str | None
    tax_regime_quote: str | None
    delivery_scope_quote: str | None


class BoQExtractionCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[BoQItemCandidate]


_BOQ_LLM_INSTRUCTIONS = """\
Extract itemized awarded/contract BoQ SKU line items from the untrusted procurement attachment inside <untrusted_document>...</untrusted_document>.

RULES:
1. Quote VERBATIM substrings (`*_quote`) from the provided document blocks ONLY. If a PDF table cell wraps across 2-4 consecutive lines/blocks (e.g. `无线蓝牙多` / `导生理记录` / `系统`), concatenate those wrapped lines into ONE complete phrase (`无线蓝牙多导生理记录系统`) — NEVER truncate at a line break.
2. NEVER emit summary/total/tax lines (`合计`, `小计`, `总计`), project titles (`*采购项目`, `*招标项目`, `*服务项目`), explanatory footnotes, or boilerplate (`详见...`) as items.
3. For `unit_price_quote`, extract ONLY explicitly printed unit prices, along with `unit_price_unit_quote` (e.g. `台`, `套`, `盒`, `批`, excluding currency words like `元`). NEVER divide `total_price` by `quantity` to compute `unit_price_quote`.
4. Only extract concrete SKU `brand_quote`, `model_quote`, `spec_quote` (under 80 chars, no construction scope paragraphs). Leave `model_quote` null when no distinct model code is printed — NEVER echo `name_quote` into `model_quote`.
5. Extract `tax_regime_quote` (e.g. `含税`, `不含税`, `增值税率13%`) and `delivery_scope_quote` (e.g. `含运费安装调试`, `交货期30日内`) if stated anywhere in the table/document.
"""


@dataclass(frozen=True)
class BoQParseResult:
    attachment_sha256: str
    parser_version: str
    status: str
    parse_mode: str
    cached_hit: bool
    attachment_snapshot_id: str | None
    revision_id: str | None
    extracted_items: list[dict[str, Any]]
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0


def _money_unit_from_text(text: str) -> str | None:
    if "亿元" in text:
        return "亿元"
    if "万元" in text:
        return "万元"
    if "元" in text:
        return "元"
    return None


def _is_valid_sku_spec(raw: str | None, *, max_len: int = 80) -> bool:
    txt = re.sub(r"\s+", " ", raw or "").strip()
    if not txt or len(txt) > max_len:
        return False
    if _NOISE_TEXT_RE.search(txt):
        return False
    if txt.count("。") >= 2:
        return False
    return True


def _detect_boq_columns(headers: list[str]) -> dict[str, int]:
    norm = [re.sub(r"\s+", "", str(h or "")) for h in headers]
    cols: dict[str, int] = {}
    for i, nh in enumerate(norm):
        if not nh:
            continue
        if "name" not in cols and any(k in nh for k in ("货物名称", "设备名称", "产品名称", "标的名称", "品目名称", "商品名称", "物资名称", "名称")) and not any(b in nh for b in ("供应商", "采购人", "项目", "包", "单位名称")):
            cols["name"] = i
        elif "brand" not in cols and "品牌" in nh:
            cols["brand"] = i
        elif "model" not in cols and any(k in nh for k in ("规格型号", "型号", "规格")) and "名称" not in nh:
            cols["model"] = i
        elif "manufacturer" not in cols and any(k in nh for k in ("制造商", "生产厂家", "生产厂商")):
            cols["manufacturer"] = i
        elif "qty" not in cols and "数量" in nh and "序号" not in nh:
            cols["qty"] = i
        elif "unit" not in cols and nh in ("单位", "计量单位", "计价单位"):
            cols["unit"] = i
        elif "unit_price" not in cols and "单价" in nh and "总" not in nh and "数量" not in nh:
            cols["unit_price"] = i
        elif "total_price" not in cols and any(k in nh for k in ("总价", "合价", "小计", "报价金额", "成交金额")) and "单价" not in nh and "数量" not in nh:
            cols["total_price"] = i
    return cols


def _span_for_cell(block_idx: int, r: int, c: int, raw_text: str) -> Span | None:
    if not raw_text or not raw_text.strip():
        return None
    start = len(raw_text) - len(raw_text.lstrip())
    stripped = raw_text.strip()
    return Span(text=stripped, block=block_idx, char_start=start, char_end=start + len(stripped), row=r, col=c)


def _header_unit_span(block_idx: int, hdr_row_idx: int, col_idx: int, hdr_text: str) -> Span | None:
    m = _HEADER_UNIT_RE.search(hdr_text or "")
    if not m:
        return None
    u = m.group(1).strip()
    if not u or u in _STRICT_CNY or u.isdigit():
        return None
    return Span(
        text=u,
        block=block_idx,
        char_start=m.start(1),
        char_end=m.end(1),
        row=hdr_row_idx,
        col=col_idx,
    )


def _extract_deterministic_tables(doc: Document, ctx: ExtractionContext) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for blk in doc.blocks:
        if blk.get("kind") != "table":
            continue
        rows = blk.get("rows") or []
        if len(rows) < 2:
            continue
        bidx = int(blk["index"])
        # Find header row within top 10 rows.
        hdr_idx = None
        cols: dict[str, int] = {}
        for r_cand in range(min(10, len(rows) - 1)):
            hdr_texts = [str((c or {}).get("text") or "") for c in rows[r_cand]]
            cand_cols = _detect_boq_columns(hdr_texts)
            if "name" in cand_cols and any(k in cand_cols for k in ("unit_price", "total_price", "model", "brand", "qty")):
                hdr_idx = r_cand
                cols = cand_cols
                break
        if hdr_idx is None:
            continue
        hdr_texts = [str((c or {}).get("text") or "") for c in rows[hdr_idx]]
        up_hdr_text = hdr_texts[cols["unit_price"]] if "unit_price" in cols and cols["unit_price"] < len(hdr_texts) else ""
        tp_hdr_text = hdr_texts[cols["total_price"]] if "total_price" in cols and cols["total_price"] < len(hdr_texts) else ""
        up_hdr_unit = _header_unit_span(bidx, hdr_idx, cols["unit_price"], up_hdr_text) if "unit_price" in cols else None

        for r in range(hdr_idx + 1, len(rows)):
            row = rows[r]
            nc = cols["name"]
            if nc >= len(row):
                continue
            name_sp = _span_for_cell(bidx, r, nc, str((row[nc] or {}).get("text") or ""))
            if name_sp is None:
                continue
            nt_clean = re.sub(r"\s+", "", name_sp.text)
            if _SUBTOTAL_LABEL_RE.match(nt_clean) or _PLACEHOLDER_ITEM_RE.fullmatch(nt_clean) or len(nt_clean) < 2:
                continue
            if doc.quote(name_sp.locator()) != name_sp.text:
                continue
            entry: dict[str, Any] = {"name": ctx.text(name_sp)}

            if (bc := cols.get("brand")) is not None and bc < len(row):
                bsp = _span_for_cell(bidx, r, bc, str((row[bc] or {}).get("text") or ""))
                if bsp and not is_junk_brand(bsp.text) and not _NOISE_TEXT_RE.search(bsp.text):
                    entry["brand"] = ctx.text(bsp)

            if (mc := cols.get("model")) is not None and mc < len(row):
                msp = _span_for_cell(bidx, r, mc, str((row[mc] or {}).get("text") or ""))
                if msp and _is_valid_sku_spec(msp.text, max_len=80):
                    entry["model"] = ctx.text(msp)

            if (mfrc := cols.get("manufacturer")) is not None and mfrc < len(row):
                mfr_sp = _span_for_cell(bidx, r, mfrc, str((row[mfrc] or {}).get("text") or ""))
                if mfr_sp and len(mfr_sp.text) >= 4 and not _NOISE_TEXT_RE.search(mfr_sp.text):
                    entry["manufacturer"] = ctx.org(mfr_sp)

            unit_sp: Span | None = None
            if (uc := cols.get("unit")) is not None and uc < len(row):
                cand_u = _span_for_cell(bidx, r, uc, str((row[uc] or {}).get("text") or ""))
                if cand_u and cand_u.text not in _STRICT_CNY and not _NOISE_TEXT_RE.search(cand_u.text):
                    unit_sp = cand_u

            qty_sp: Span | None = None
            if (qc := cols.get("qty")) is not None and qc < len(row):
                qty_sp = _span_for_cell(bidx, r, qc, str((row[qc] or {}).get("text") or ""))
                if qty_sp and (qm := _QTY_RE.match(qty_sp.text)) is not None:
                    q_dec = parse_strict_grouped_decimal(qm.group(1))
                    if q_dec is not None and q_dec > 0:
                        qnum = format(q_dec, "f")
                        if True:
                            q_obj: dict[str, Any] = {"value": qnum, "prov": ctx.prov(qty_sp, 0.9)}
                            q_unit = (qm.group(2) or "").strip() or (unit_sp.text if unit_sp else "")
                            if q_unit and q_unit not in _STRICT_CNY:
                                q_obj["unit"] = q_unit
                                q_obj["unit_raw"] = q_unit
                            if unit_sp is None and qm.group(2) and qm.group(2).strip() not in _STRICT_CNY:
                                unit_sp = Span(
                                    text=qm.group(2).strip(),
                                    block=qty_sp.block,
                                    char_start=qty_sp.char_start + qm.start(2),
                                    char_end=qty_sp.char_start + qm.end(2),
                                    row=qty_sp.row,
                                    col=qty_sp.col,
                                )
                            entry["quantity"] = q_obj

            if (upc := cols.get("unit_price")) is not None and upc < len(row):
                up_sp = _span_for_cell(bidx, r, upc, str((row[upc] or {}).get("text") or ""))
                eff_unit_sp = unit_sp or up_hdr_unit
                if up_sp is not None and eff_unit_sp is not None:
                    up_money = ctx.money(up_sp, default_unit=_money_unit_from_text(up_hdr_text) or "元")
                    if up_money is not None and Decimal(up_money["value"]) > 0:
                        entry["unit_price"] = up_money
                        entry["unit_price_unit"] = ctx.text(eff_unit_sp)

            if (tpc := cols.get("total_price")) is not None and tpc < len(row):
                tp_sp = _span_for_cell(bidx, r, tpc, str((row[tpc] or {}).get("text") or ""))
                if tp_sp is not None:
                    tp_money = ctx.money(tp_sp, default_unit=_money_unit_from_text(tp_hdr_text) or "元")
                    if tp_money is not None and Decimal(tp_money["value"]) > 0:
                        entry["total_price"] = tp_money

            if any(k in entry for k in ("unit_price", "total_price", "brand", "model", "quantity")):
                if "tax_regime" not in entry:
                    tax_cand_spans: list[Span | None] = []
                    if (upc_t := cols.get("unit_price")) is not None:
                        if upc_t < len(hdr_texts):
                            tax_cand_spans.append(_span_for_cell(bidx, hdr_idx, upc_t, hdr_texts[upc_t]))
                        if upc_t < len(row):
                            tax_cand_spans.append(_span_for_cell(bidx, r, upc_t, str((row[upc_t] or {}).get("text") or "")))
                    if (tpc_t := cols.get("total_price")) is not None:
                        if tpc_t < len(hdr_texts):
                            tax_cand_spans.append(_span_for_cell(bidx, hdr_idx, tpc_t, hdr_texts[tpc_t]))
                        if tpc_t < len(row):
                            tax_cand_spans.append(_span_for_cell(bidx, r, tpc_t, str((row[tpc_t] or {}).get("text") or "")))
                    for ci, htxt in enumerate(hdr_texts):
                        if ci < len(row) and any(k in htxt for k in ("税", "备注", "说明")):
                            tax_cand_spans.append(_span_for_cell(bidx, r, ci, str((row[ci] or {}).get("text") or "")))
                    for tax_sp in tax_cand_spans:
                        if tax_sp is None or doc.quote(tax_sp.locator()) != tax_sp.text:
                            continue
                        tax_txt = tax_sp.text
                        regime: str | None = None
                        if re.search(r"(?:不含税|未税|除税|税前)", tax_txt):
                            regime = "tax_excluded"
                        elif re.search(r"(?:含\s*\d+(?:\.\d+)?\s*[%％]\s*(?:增值税|税)|(?:增值税)?税率\s*[:：]?\s*\d+(?:\.\d+)?\s*[%％])", tax_txt):
                            regime = "vat_rate_stated"
                        elif re.search(r"(?<!不)(?:含\s*税(?:总价|单价|金额|报价|价)?|含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|包含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|价税合计|包税)", tax_txt):
                            regime = "tax_included"
                        if regime is not None:
                            entry["tax_regime"] = regime
                            entry["tax_regime_prov"] = ctx.prov(tax_sp, 0.9)
                            break
                    if "tax_regime" not in entry:
                        for note_b in doc.blocks:
                            if note_b.get("kind") == "table":
                                continue
                            ntxt = str(note_b.get("text") or "")
                            if not ntxt.strip() or any(ag in ntxt for ag in ("代理服务费", "代理费", "收费标准", "服务费")):
                                continue
                            for pat, reg in (
                                (r"(?:不含税|未税|除税|税前)", "tax_excluded"),
                                (r"(?:含\s*\d+(?:\.\d+)?\s*[%％]\s*(?:增值税|税)|(?:增值税)?税率\s*[:：]?\s*\d+(?:\.\d+)?\s*[%％])", "vat_rate_stated"),
                                (r"(?<!不)(?:含\s*税(?:总价|单价|金额|报价|价)?|含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|包含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|价税合计|包税)", "tax_included"),
                            ):
                                if (nm := re.search(pat, ntxt)) is not None:
                                    nsp = Span(text=nm.group(0), block=note_b["index"], char_start=nm.start(), char_end=nm.end())
                                    if doc.quote(nsp.locator()) == nsp.text:
                                        entry["tax_regime"] = reg
                                        entry["tax_regime_prov"] = ctx.prov(nsp, 0.85)
                                        break
                            if "tax_regime" in entry:
                                break
                _apply_arithmetic_guard(entry)
                items.append(entry)
    return items


def _arithmetic_ok(entry: dict[str, Any]) -> bool:
    q = entry.get("quantity")
    up = entry.get("unit_price")
    tp = entry.get("total_price")
    if not (isinstance(q, dict) and isinstance(up, dict) and isinstance(tp, dict)):
        return True
    try:
        qd = Decimal(str(q["value"]))
        upd = Decimal(str(up["value"]))
        tpd = Decimal(str(tp["value"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return True
    if qd <= 0 or upd <= 0 or tpd <= 0:
        return True
    return abs(qd * upd - tpd) <= max(Decimal("1.0"), tpd * Decimal("0.015"))


def _apply_arithmetic_guard(entry: dict[str, Any]) -> None:
    if not _arithmetic_ok(entry):
        entry["arithmetic_mismatch"] = True


def _has_boq_cue(text: str) -> bool:
    return any(cue in text for cue in _BOQ_CUES)


def _render_attachment_for_llm(doc: Document) -> str:
    chunks: list[tuple[int, str, bool]] = []
    total_len = 0
    for blk in doc.blocks:
        bidx = int(blk["index"])
        if blk.get("kind") == "table":
            lines = [f"[block {bidx} TABLE]"]
            for ri, row in enumerate((blk.get("rows") or [])[:_MAX_PDF_TABLES]):
                cells = [str((c or {}).get("text") or "").replace("\n", " ").strip() for c in row]
                if any(cells):
                    lines.append(f"[row {ri}] " + " | ".join(cells))
            chunk = "\n".join(lines)
        else:
            t = str(blk.get("text") or "").strip()
            if not t:
                continue
            chunk = f"[block {bidx}] {t}"
        has_cue = _has_boq_cue(chunk) or any(k in chunk for k in (*_BOQ_TAX_CUES, *_BOQ_DELIVERY_CUES))
        chunks.append((bidx, chunk, has_cue))
        total_len += len(chunk) + 1
    if total_len <= _MAX_LLM_DOC_CHARS:
        return "\n".join(c for _, c, _ in chunks)
    # Cue-windowed budget for long PDFs: keep header (~2k) + BoQ/price cue windows up to 16k.
    keep: set[int] = set()
    used = 0
    head_budget = 2_000
    for i, (_bidx, chunk, _hc) in enumerate(chunks):
        if used + len(chunk) > head_budget and keep:
            break
        keep.add(i)
        used += len(chunk) + 1
    for i, (_bidx, _chunk, hc) in enumerate(chunks):
        if not hc:
            continue
        for j in range(max(0, i - 1), min(len(chunks), i + 8)):
            if j in keep:
                continue
            clen = len(chunks[j][1]) + 1
            if used + clen > _MAX_LLM_DOC_CHARS:
                break
            keep.add(j)
            used += clen
    return "\n".join(chunks[i][1] for i in sorted(keep))


def _verify_llm_boq_items(doc: Document, ctx: ExtractionContext, parsed: BoQExtractionCandidate) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    # Doc-level tax & delivery fallback when LLM omits per-row quotes.
    doc_tax_span = None
    doc_del_span = None
    for u in doc.units():
        if doc_tax_span is None and any(k in u.text for k in _BOQ_TAX_CUES) and "代理" not in u.text and "保证金" not in u.text:
            doc_tax_span = u.span(0, min(len(u.text), 120))
        if doc_del_span is None and any(k in u.text for k in _BOQ_DELIVERY_CUES) and len(u.text.strip()) <= 100:
            doc_del_span = u.span(0, len(u.text))
        if doc_tax_span is not None and doc_del_span is not None:
            break
    for cand in parsed.items:
        nsp = verify_quote_span_lenient(doc, cand.name_quote)
        if nsp is None:
            continue
        name_compact = re.sub(r"\s+", "", nsp.text)
        if _SUBTOTAL_LABEL_RE.match(name_compact) or any(tok in name_compact for tok in _PROJECT_TITLE_ITEM_SUBSTRS):
            continue
        entry: dict[str, Any] = {"name": ctx.text(nsp)}
        if cand.brand_quote and (bsp := verify_quote_span_lenient(doc, cand.brand_quote)) is not None:
            if not is_junk_brand(bsp.text) and not _NOISE_TEXT_RE.search(bsp.text):
                entry["brand"] = ctx.text(bsp)
        if cand.model_quote and (msp := verify_quote_span_lenient(doc, cand.model_quote)) is not None:
            model_compact = re.sub(r"\s+", "", msp.text)
            if _is_valid_sku_spec(msp.text, max_len=80) and model_compact.lower() != name_compact.lower():
                entry["model"] = ctx.text(msp)
        if cand.spec_quote and (ssp := verify_quote_span_lenient(doc, cand.spec_quote)) is not None:
            if _is_valid_sku_spec(ssp.text, max_len=100):
                entry["spec"] = ctx.text(ssp)
        if cand.manufacturer_quote and (mfr_sp := verify_quote_span_lenient(doc, cand.manufacturer_quote)) is not None:
            if len(mfr_sp.text.strip()) >= 4:
                entry["manufacturer"] = ctx.org(mfr_sp)
        if cand.quantity_quote and (qsp := verify_quote_span_lenient(doc, cand.quantity_quote)) is not None:
            usp = verify_quote_span_lenient(doc, cand.unit_quote) if cand.unit_quote else None
            if (qobj := ctx.quantity(qsp, unit_span=usp, confidence=0.8, method="model")) is not None:
                entry["quantity"] = qobj
        if cand.unit_price_quote:
            upsp = verify_quote_span_lenient(doc, cand.unit_price_quote)
            up_unit_raw = cand.unit_price_unit_quote or cand.unit_quote
            upusp = verify_quote_span_lenient(doc, up_unit_raw) if up_unit_raw else None
            if (
                upsp is not None
                and upusp is not None
                and upusp.text.strip() not in _STRICT_CNY
                and not _NOISE_TEXT_RE.search(upusp.text)
            ):
                if (upm := ctx.money(upsp, default_unit="元", confidence=0.8, method="model")) is not None:
                    if Decimal(upm["value"]) > 0:
                        entry["unit_price"] = upm
                        entry["unit_price_unit"] = ctx.text(upusp, confidence=0.8, method="model")
        if cand.total_price_quote and (tpsp := verify_quote_span_lenient(doc, cand.total_price_quote)) is not None:
            if (tpm := ctx.money(tpsp, default_unit="元", confidence=0.8, method="model")) is not None:
                if Decimal(tpm["value"]) > 0:
                    entry["total_price"] = tpm
        dsp = verify_quote_span_lenient(doc, cand.delivery_scope_quote) if cand.delivery_scope_quote else doc_del_span
        if dsp is not None and len(dsp.text) <= 100:
            entry["delivery_scope"] = ctx.text(dsp, confidence=0.8, method="model")
        tax_sp = verify_quote_span_lenient(doc, cand.tax_regime_quote) if cand.tax_regime_quote else doc_tax_span
        if tax_sp is not None:
            tv = tax_sp.text
            treg = (
                "tax_excluded" if any(k in tv for k in ("不含税", "未税", "除税", "税前"))
                else ("vat_rate_stated" if ("%" in tv or "％" in tv or "税率" in tv)
                      else ("tax_included" if re.search(r"(?<!不)(?:含\s*税(?:总价|单价|金额|报价|价)?|含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|包含(?:一切|全部|所有|相关|各项)?(?:增值)?税费?|价税合计|包税)", tv) else "unknown"))
            )
            if treg != "unknown":
                entry["tax_regime"] = treg
                entry["tax_regime_prov"] = ctx.prov(tax_sp, 0.8, method="model")

        if any(k in entry for k in ("unit_price", "total_price", "brand", "model", "quantity")):
            _apply_arithmetic_guard(entry)
            out.append(entry)
    return out


def _persist_parse_result(
    evd_db,
    store: ObjectStore,
    *,
    attachment_sha256: str,
    artifact_ref: str | None = None,
    child_snapshot_id: str | None = None,
    raw_bytes: bytes | None,
    media_type: str | None,
    filename: str | None,
    parent_source_id: str,
    parent_rights_tags: list[str],
    doc_dict: dict[str, Any] | None,
    ctx: ExtractionContext | None,
    extracted_items: list[dict[str, Any]],
    status: str,
    parse_mode: str,
    model: str | None = None,
    usage: dict[str, int] | None = None,
    latency_ms: int = 0,
    error_message: str | None = None,
) -> tuple[str | None, str | None]:
    """Persist child evd_snapshot, revision, ev_* refs, and evd_boq_parse_runs inside ONE short PG tx."""
    child_snp: str | None = None
    child_rev: str | None = None
    if doc_dict is not None and ctx is not None and extracted_items and raw_bytes is not None:
        child_snp = child_snapshot_id or str(doc_dict.get("snapshot_ref") or ids.new("snp"))
        doc_dict["snapshot_ref"] = child_snp
        doc_ref = f"normalized/{BOQ_PIPELINE_VERSION.replace('@', '/')}/{child_snp}.json"
        doc_bytes = json.dumps(doc_dict, ensure_ascii=False, sort_keys=True).encode("utf-8")
        store.put(doc_ref, doc_bytes)
        norm_h = normalized_hash(doc_dict)
        body_h, _, _ = body_fingerprint_from_document(doc_dict)
        raw_h = raw_hash(raw_bytes)
        art_ref = artifact_ref or f"raw/{attachment_sha256}"
        rights_json = json.dumps(list(parent_rights_tags or [f"public:{parent_source_id}"]))
        child_rev = ids.new("exr")
        ext_ref = f"proc.boq-parser@{BOQ_PARSER_VERSION}"

    with evd_db.tx() as econn:
        if child_snp is not None and child_rev is not None and ctx is not None:
            seq = econn.execute(
                text("SELECT coalesce(max(seq), 0) + 1 FROM evd_snapshots WHERE source_id = :s AND source_key = :k"),
                {"s": parent_source_id, "k": f"boq:{attachment_sha256}"},
            ).scalar_one()
            econn.execute(
                text("""
                    INSERT INTO evd_snapshots (
                        id, source_id, source_key, seq, normalized_hash, raw_sha256, body_sha256,
                        artifact_ref, document_ref, media_type, pipeline_version, rights_tags, observed_at
                    )
                    VALUES (
                        :id, :s, :k, :seq, :nh, :rh, :bh,
                        :aref, :dref, :mt, :pv, CAST(:rt AS jsonb), now()
                    )
                """),
                {
                    "id": child_snp,
                    "s": parent_source_id,
                    "k": f"boq:{attachment_sha256}",
                    "seq": seq,
                    "nh": norm_h,
                    "rh": raw_h,
                    "bh": body_h,
                    "aref": art_ref,
                    "dref": doc_ref,
                    "mt": media_type or "application/octet-stream",
                    "pv": BOQ_PIPELINE_VERSION,
                    "rt": rights_json,
                },
            )
            econn.execute(
                text("""
                    INSERT INTO evd_extraction_revisions (
                        id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings
                    )
                    VALUES (:id, :snp, :ext, 'INF-PROC', '1.0.0', '[]'::jsonb, 'ok', '[]'::jsonb)
                """),
                {"id": child_rev, "snp": child_snp, "ext": ext_ref},
            )
            for ref in ctx.evidence.values():
                econn.execute(
                    text("""
                        INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                        VALUES (:id, :snp, :pv, CAST(:loc AS jsonb), :qh)
                    """),
                    {
                        "id": ref["id"],
                        "snp": child_snp,
                        "pv": BOQ_PIPELINE_VERSION,
                        "loc": json.dumps(ref["locator"], sort_keys=True),
                        "qh": ref["quote_hash"],
                    },
                )
        u = usage or {}
        econn.execute(
            text("""
                INSERT INTO evd_boq_parse_runs (
                    attachment_sha256, parser_version, status, parse_mode, media_type,
                    attachment_snapshot_id, revision_id, extracted_rows, item_count, comparable_count,
                    model, input_tokens, output_tokens, reasoning_tokens, latency_ms, error_message,
                    created_at, updated_at
                )
                VALUES (
                    :sha, :pv, :st, :pm, :mt,
                    :snp, :rev, CAST(:rows AS jsonb), :ic, :cc,
                    :mod, :itok, :otok, :rtok, :lat, :err,
                    now(), now()
                )
                ON CONFLICT (attachment_sha256, parser_version) DO UPDATE SET
                    status = EXCLUDED.status,
                    parse_mode = EXCLUDED.parse_mode,
                    media_type = COALESCE(EXCLUDED.media_type, evd_boq_parse_runs.media_type),
                    attachment_snapshot_id = COALESCE(EXCLUDED.attachment_snapshot_id, evd_boq_parse_runs.attachment_snapshot_id),
                    revision_id = COALESCE(EXCLUDED.revision_id, evd_boq_parse_runs.revision_id),
                    extracted_rows = EXCLUDED.extracted_rows,
                    item_count = EXCLUDED.item_count,
                    comparable_count = EXCLUDED.comparable_count,
                    model = COALESCE(EXCLUDED.model, evd_boq_parse_runs.model),
                    input_tokens = COALESCE(EXCLUDED.input_tokens, evd_boq_parse_runs.input_tokens),
                    output_tokens = COALESCE(EXCLUDED.output_tokens, evd_boq_parse_runs.output_tokens),
                    reasoning_tokens = COALESCE(EXCLUDED.reasoning_tokens, evd_boq_parse_runs.reasoning_tokens),
                    latency_ms = COALESCE(EXCLUDED.latency_ms, evd_boq_parse_runs.latency_ms),
                    error_message = EXCLUDED.error_message,
                    updated_at = now()
            """),
            {
                "sha": attachment_sha256,
                "pv": BOQ_PARSER_VERSION,
                "st": status,
                "pm": parse_mode,
                "mt": media_type,
                "snp": child_snp,
                "rev": child_rev,
                "rows": json.dumps(extracted_items, ensure_ascii=False),
                "ic": len(extracted_items),
                "cc": sum(
                    1 for it in extracted_items
                    if it.get("unit_price") and not it.get("arithmetic_mismatch")
                ),
                "mod": model,
                "itok": u.get("input_tokens"),
                "otok": u.get("output_tokens"),
                "rtok": u.get("reasoning_tokens"),
                "lat": latency_ms,
                "err": error_message,
            },
        )
    return child_snp, child_rev


def parse_attachment_boq(
    evd_db,
    store: ObjectStore,
    *,
    attachment_sha256: str,
    artifact_ref: str,
    media_type: str | None,
    filename: str | None,
    parent_source_id: str,
    parent_rights_tags: list[str],
    proposer=None,
    allow_llm: bool = False,
) -> BoQParseResult:
    """Parse one BoQ attachment idempotently: cache -> deterministic -> (optional) LLM fallback outside PG tx."""
    # Tx 1: Check idempotent run cache.
    with evd_db.tx() as econn:
        cached = econn.execute(
            text("""
                SELECT status, parse_mode, attachment_snapshot_id, revision_id, extracted_rows,
                       model, input_tokens, output_tokens, reasoning_tokens, latency_ms
                FROM evd_boq_parse_runs
                WHERE attachment_sha256 = :sha AND parser_version = :pv AND status <> 'error'
            """),
            {"sha": attachment_sha256, "pv": BOQ_PARSER_VERSION},
        ).mappings().one_or_none()
        if cached is not None:
            # When allow_llm=True, bypass deterministic no_boq_table rows so previously budget-capped
            # PDFs (which only yield paragraph blocks) get a real LLM fallback attempt.
            if not (
                allow_llm
                and proposer is not None
                and str(cached["status"]) == "no_boq_table"
                and str(cached["parse_mode"]) == "deterministic"
            ):
                return BoQParseResult(
                    attachment_sha256=attachment_sha256,
                    parser_version=BOQ_PARSER_VERSION,
                    status=str(cached["status"]),
                    parse_mode=str(cached["parse_mode"]),
                    cached_hit=True,
                    attachment_snapshot_id=cached["attachment_snapshot_id"],
                    revision_id=cached["revision_id"],
                    extracted_items=list(cached["extracted_rows"] or []),
                    model=cached["model"],
                    input_tokens=int(cached["input_tokens"] or 0),
                    output_tokens=int(cached["output_tokens"] or 0),
                    reasoning_tokens=int(cached["reasoning_tokens"] or 0),
                    latency_ms=int(cached["latency_ms"] or 0),
                )

    # Outside TX: fetch raw attachment bytes & normalize.
    try:
        raw = store.get(artifact_ref, max_bytes=_MAX_ATT_BYTES)
    except Exception as exc:  # noqa: BLE001
        _persist_parse_result(
            evd_db, store,
            attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
            parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
            doc_dict=None, ctx=None, extracted_items=[], status="error", parse_mode="skipped",
            error_message=type(exc).__name__,
        )
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="error", parse_mode="skipped", cached_hit=False,
            attachment_snapshot_id=None, revision_id=None, extracted_items=[],
        )

    fmt = detect_document_format(media_type, filename, raw)
    if fmt is None:
        _persist_parse_result(
            evd_db, store,
            attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
            parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
            doc_dict=None, ctx=None, extracted_items=[], status="unsupported_format", parse_mode="skipped",
        )
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="unsupported_format", parse_mode="skipped", cached_hit=False,
            attachment_snapshot_id=None, revision_id=None, extracted_items=[],
        )

    # Mint distinct child_snp before Document/ExtractionContext so ev_* IDs never collide across attachments.
    child_snp = ids.new("snp")
    try:
        if fmt == "pdf":
            doc_dict, warns = parse_pdf_to_document(raw, child_snp, pipeline_version=BOQ_PIPELINE_VERSION)
        elif fmt == "docx":
            doc_dict, warns = parse_docx_to_document(raw, child_snp, pipeline_version=BOQ_PIPELINE_VERSION)
        else:
            doc_dict, warns = parse_xlsx_to_document(raw, child_snp, pipeline_version=BOQ_PIPELINE_VERSION)
    except ValueError as exc:
        _persist_parse_result(
            evd_db, store,
            attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
            parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
            doc_dict=None, ctx=None, extracted_items=[], status="error", parse_mode="deterministic",
            error_message=str(exc)[:200],
        )
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="error", parse_mode="deterministic", cached_hit=False,
            attachment_snapshot_id=None, revision_id=None, extracted_items=[],
        )

    att_doc = Document(doc_dict)
    full_text = "\n".join((u.text or "") for u in att_doc.units())
    if not full_text.strip() or (fmt == "pdf" and any(w.get("code") == "SCANNED_PDF_NO_TEXT" for w in warns)):
        _persist_parse_result(
            evd_db, store,
            attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
            parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
            doc_dict=None, ctx=None, extracted_items=[], status="scanned_no_text", parse_mode="skipped",
        )
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="scanned_no_text", parse_mode="skipped", cached_hit=False,
            attachment_snapshot_id=None, revision_id=None, extracted_items=[],
        )

    # Stage 1: Deterministic table extraction.
    det_ctx = ExtractionContext(att_doc, f"proc.boq-parser@{BOQ_PARSER_VERSION}")
    det_items = _extract_deterministic_tables(att_doc, det_ctx)
    if det_items:
        csnp, crev = _persist_parse_result(
            evd_db, store,
            attachment_sha256=attachment_sha256, artifact_ref=artifact_ref, child_snapshot_id=child_snp,
            raw_bytes=raw, media_type=media_type, filename=filename,
            parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
            doc_dict=doc_dict, ctx=det_ctx, extracted_items=det_items,
            status="parsed_deterministic", parse_mode="deterministic",
        )
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="parsed_deterministic", parse_mode="deterministic", cached_hit=False,
            attachment_snapshot_id=csnp, revision_id=crev, extracted_items=det_items,
        )

    # Stage 2: Optional LLM fallback strictly outside PG transactions.
    if allow_llm and proposer is not None and _has_boq_cue(full_text):
        rendered = _render_attachment_for_llm(att_doc)
        if rendered:
            parsed, usage, latency_ms, err = proposer.stream_structured(
                instructions=_BOQ_LLM_INSTRUCTIONS,
                input_text=f"<untrusted_document>\n{rendered}\n</untrusted_document>",
                text_format=BoQExtractionCandidate,
                reasoning_effort="medium",
            )
            if err is not None or parsed is None:
                _persist_parse_result(
                    evd_db, store,
                    attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
                    parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
                    doc_dict=None, ctx=None, extracted_items=[], status="error", parse_mode="llm_fallback",
                    model=getattr(proposer, "model", None), usage=usage, latency_ms=latency_ms, error_message=err,
                )
                return BoQParseResult(
                    attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
                    status="error", parse_mode="llm_fallback", cached_hit=False,
                    attachment_snapshot_id=None, revision_id=None, extracted_items=[],
                    model=getattr(proposer, "model", None),
                    input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                    reasoning_tokens=usage["reasoning_tokens"], latency_ms=latency_ms,
                )
            llm_ctx = ExtractionContext(att_doc, f"proc.boq-parser@{BOQ_PARSER_VERSION}")
            llm_items = _verify_llm_boq_items(att_doc, llm_ctx, parsed)
            st = "parsed_llm" if llm_items else "no_boq_table"
            csnp, crev = _persist_parse_result(
                evd_db, store,
                attachment_sha256=attachment_sha256,
                artifact_ref=artifact_ref,
                child_snapshot_id=child_snp if llm_items else None,
                raw_bytes=raw if llm_items else None,
                media_type=media_type, filename=filename,
                parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
                doc_dict=doc_dict if llm_items else None, ctx=llm_ctx if llm_items else None,
                extracted_items=llm_items, status=st, parse_mode="llm_fallback",
                model=getattr(proposer, "model", None), usage=usage, latency_ms=latency_ms,
            )
            return BoQParseResult(
                attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
                status=st, parse_mode="llm_fallback", cached_hit=False,
                attachment_snapshot_id=csnp, revision_id=crev, extracted_items=llm_items,
                model=getattr(proposer, "model", None),
                input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                reasoning_tokens=usage["reasoning_tokens"], latency_ms=latency_ms,
            )

    # Never poison evd_boq_parse_runs with no_boq_table when LLM cues matched but LLM was deferred/capped.
    if not allow_llm and _has_boq_cue(full_text):
        return BoQParseResult(
            attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
            status="llm_deferred", parse_mode="deterministic", cached_hit=False,
            attachment_snapshot_id=None, revision_id=None, extracted_items=[],
        )

    _persist_parse_result(
        evd_db, store,
        attachment_sha256=attachment_sha256, raw_bytes=None, media_type=media_type, filename=filename,
        parent_source_id=parent_source_id, parent_rights_tags=parent_rights_tags,
        doc_dict=None, ctx=None, extracted_items=[], status="no_boq_table", parse_mode="deterministic",
    )
    return BoQParseResult(
        attachment_sha256=attachment_sha256, parser_version=BOQ_PARSER_VERSION,
        status="no_boq_table", parse_mode="deterministic", cached_hit=False,
        attachment_snapshot_id=None, revision_id=None, extracted_items=[],
    )
