"""解析器 SPI 与字段溯源。

信息领域包实现 Extractor；evidence 的 extraction_orchestrator 为每次解析提供 ExtractionContext。
字段只能通过 ExtractionContext 的构造方法产生，构造时必须给出原文 Span：上下文据此登记证据引用（ev_），
并把 provenance（证据、方法、置信度、解析器版本）写入字段。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import zh
from .document import Document, Span
from .regions import resolve_region

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
VALID_METHODS = ("rule", "model", "manual")
_DECIMAL_RE = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_NON_NEG_DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def _validate_method(method: str) -> str:
    if method not in VALID_METHODS:
        raise ValueError(f"unsupported provenance method: {method!r}")
    return method


def _is_numeric_quote_head(quote: str) -> bool:
    s = quote.lstrip(" \t\u3000￥¥$")
    return bool(s and s[0].isascii() and s[0].isdigit())


def _violates_numeric_left_boundary(text: str, pos: int, quote: str) -> bool:
    lead_ws = 0
    while lead_ws < len(quote) and quote[lead_ws] in " \t\u3000":
        lead_ws += 1
    check_pos = pos + lead_ws
    if check_pos <= 0 or check_pos >= len(text):
        return False
    cur_ch = text[check_pos]
    if not (cur_ch.isascii() and cur_ch.isdigit()):
        return False
    prev_ch = text[check_pos - 1]
    return prev_ch.isascii() and (prev_ch.isdigit() or prev_ch == ".")


def verify_quote_span(
    doc: Document,
    quote: str,
    *,
    hint_block: int | None = None,
    numeric_left_boundary: bool = False,
) -> Span | None:
    """在规范化文档中做严格逐字子串匹配，返回精确 Span；未精确命中返回 None。

    禁止模糊、改写或归一匹配：返回的 Span 必须严格满足 doc.quote(span.locator()) == quote。
    当 numeric_left_boundary=True 且 quote 以数字开头时，拒绝左侧紧邻 [0-9.] 的截断子串（如 14.946 -> 4.946）。
    """
    if not isinstance(quote, str) or not quote or not quote.strip():
        return None
    enforce_num_left = numeric_left_boundary and _is_numeric_quote_head(quote)

    def _find_in(units) -> Span | None:
        for unit in units:
            search_from = 0
            while True:
                pos = unit.text.find(quote, search_from)
                if pos < 0:
                    break
                if enforce_num_left and _violates_numeric_left_boundary(unit.text, pos, quote):
                    search_from = pos + 1
                    continue
                span = unit.span(pos, pos + len(quote))
                if doc.quote(span.locator()) == quote:
                    return span
                search_from = pos + 1
        return None

    all_units = list(doc.units())
    if isinstance(hint_block, int) and not isinstance(hint_block, bool):
        if (found := _find_in(u for u in all_units if u.block == hint_block)) is not None:
            return found
    return _find_in(all_units)


def _lenient_norm_with_map(text: str) -> tuple[str, list[int]]:
    """Normalize width/case/whitespace while preserving exact original character indices."""
    norm_chars: list[str] = []
    idx_map: list[int] = []
    for idx, ch in enumerate(text):
        if ch.isspace() or ch == "\u3000":
            continue
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        elif ch in ("—", "–", "―"):
            ch = "-"
        for lc in ch.lower():
            norm_chars.append(lc)
            idx_map.append(idx)
    return "".join(norm_chars), idx_map


def verify_quote_span_lenient(
    doc: Document,
    quote: str,
    *,
    hint_block: int | None = None,
    numeric_left_boundary: bool = False,
) -> Span | None:
    """Level 2/3 宽松原文锚定：先走严格逐字匹配，未中再做全半角/空格/大小写对齐，仍返回逐字 Span。"""
    if (strict := verify_quote_span(doc, quote, hint_block=hint_block, numeric_left_boundary=numeric_left_boundary)) is not None:
        return strict
    if not isinstance(quote, str) or not quote.strip():
        return None
    norm_quote, _ = _lenient_norm_with_map(quote)
    if not norm_quote:
        return None
    enforce_num_left = numeric_left_boundary and _is_numeric_quote_head(quote)

    def _find_lenient(units) -> Span | None:
        for unit in units:
            norm_unit, idx_map = _lenient_norm_with_map(unit.text)
            search_from = 0
            while True:
                pos = norm_unit.find(norm_quote, search_from)
                if pos < 0:
                    break
                orig_start = idx_map[pos]
                if enforce_num_left and _violates_numeric_left_boundary(unit.text, orig_start, unit.text[orig_start : orig_start + 1]):
                    search_from = pos + 1
                    continue
                orig_end = idx_map[pos + len(norm_quote) - 1] + 1
                span = unit.span(orig_start, orig_end)
                if span.text == unit.text[orig_start:orig_end] and doc.quote(span.locator()) == span.text:
                    return span
                search_from = pos + 1
        return None

    all_units = list(doc.units())
    if isinstance(hint_block, int) and not isinstance(hint_block, bool):
        if (found := _find_lenient(u for u in all_units if u.block == hint_block)) is not None:
            return found
    if (found := _find_lenient(all_units)) is not None:
        return found
    # Bounded cross-block fallback for PDF wrapped table cells (up to 4 consecutive non-table blocks on same page).
    para_blocks = [
        b for b in doc.blocks
        if b.get("kind") != "table" and isinstance(b.get("text"), str) and b["text"].strip()
    ]
    n_pb = len(para_blocks)
    for i in range(n_pb):
        b0 = para_blocks[i]
        b0_idx = b0.get("index")
        if not isinstance(b0_idx, int):
            continue
        p0 = b0.get("page")
        win_norm: list[str] = []
        win_map: list[tuple[int, int]] = []
        last_idx = b0_idx
        for j in range(i, min(i + 4, n_pb)):
            bj = para_blocks[j]
            bj_idx = bj.get("index")
            if not isinstance(bj_idx, int):
                break
            if j > i and bj_idx != last_idx + 1:
                break
            if p0 is not None and bj.get("page") != p0:
                break
            last_idx = bj_idx
            nb, mb = _lenient_norm_with_map(bj["text"])
            if nb:
                win_norm.append(nb)
                win_map.extend((bj_idx, ci) for ci in mb)
            if j == i:
                continue
            joined = "".join(win_norm)
            pos = joined.find(norm_quote)
            if pos >= 0:
                sb, sc = win_map[pos]
                eb, ec = win_map[pos + len(norm_quote) - 1]
                ec += 1
                loc = {"block": sb, "char_start": sc, "char_end": ec}
                if eb != sb:
                    loc["block_end"] = eb
                try:
                    qtxt = doc.quote(loc)
                except Exception:
                    continue
                if qtxt:
                    return Span(text=qtxt, block=sb, char_start=sc, char_end=ec, block_end=(eb if eb != sb else None))
    return None


def _ulid_like(prefix: str, seed: str) -> str:
    """确定性的 26 位 Crockford 标识（用于本地与测试；生产环境由 evidence 分配 ULID）。"""
    n = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:17], "big")
    chars = []
    for _ in range(26):
        chars.append(CROCKFORD[n % 32])
        n //= 32
    return f"{prefix}_{''.join(chars)}"


@dataclass
class ExtractionResult:
    facts: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)


class Extractor(Protocol):
    """信息领域包的解析器：输入规范化文档，输出领域事实（不含 public_fact_meta，由平台补齐）。"""

    id: str
    version: str
    fact_types: tuple[str, ...]

    def applies(self, doc: Document, source: dict) -> bool: ...

    def extract(self, doc: Document, ctx: "ExtractionContext") -> ExtractionResult: ...


_QTY_UNIT_INLINE_RE = re.compile(
    r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z\u4e00-\u9fff㎡²³°]+(?:/[A-Za-z\u4e00-\u9fff]+)?)?\s*$"
)
_QTY_NON_UNIT_RE = re.compile(r"^(?:亿元|万元|元|人民币|[%％])$")


@dataclass
class ExtractionContext:
    doc: Document
    extractor: str                      # 形如 proc.cn-ccgp@0.1.0
    region_resolver: Callable[[str], str | None] = resolve_region
    evidence: dict[str, dict] = field(default_factory=dict)   # ev_ → EvidenceRef

    # ---- 证据 ----
    def evidence_ref(self, span: Span) -> str:
        loc = span.locator()
        quote = self.doc.quote(loc)
        if quote != span.text:
            raise ValueError(f"定位与原文不一致：{quote!r} != {span.text!r}")
        key = f"{self.doc.snapshot_ref}|{self.doc.pipeline_version}|{sorted(loc.items())}"
        ev = _ulid_like("ev", key)
        self.evidence[ev] = {
            "id": ev,
            "snapshot_ref": self.doc.snapshot_ref,
            "pipeline_version": self.doc.pipeline_version,
            "locator": loc,
            "quote_hash": "sha256:" + hashlib.sha256(quote.encode("utf-8")).hexdigest(),
        }
        return ev

    def prov(self, span: Span, confidence: float, method: str = "rule") -> dict:
        _validate_method(method)
        return {"evidence_ref": self.evidence_ref(span), "method": method,
                "confidence": round(confidence, 3), "extractor": self.extractor}

    # ---- 带证据字段的构造（与 contracts/schemas/common/types.schema.json 对应）----
    def text(self, span: Span, confidence: float = 0.95, *, method: str = "rule") -> dict:
        _validate_method(method)
        return {"value": span.text, "prov": self.prov(span, confidence, method=method)}

    def money(self, span: Span, confidence: float = 0.95, default_unit: str | None = None,
              *, method: str = "rule") -> dict | None:
        _validate_method(method)
        parsed = zh.parse_money(span.text, default_unit)
        if parsed is None:
            return None
        value, currency = parsed
        return {"value": value, "currency": currency, "raw": span.text,
                "prov": self.prov(span, confidence, method=method)}

    def instant(self, span: Span, confidence: float = 0.95, tz: str = "+08:00",
                *, method: str = "rule", pick_last: bool = False, end_of_day: bool = False) -> dict | None:
        _validate_method(method)
        parsed = zh.parse_datetime(span.text, tz, pick_last=pick_last, end_of_day=end_of_day)
        if parsed is None:
            return None
        value, precision, tz_raw = parsed
        return {"value": value, "precision": precision, "tz_raw": tz_raw,
                "prov": self.prov(span, confidence, method=method)}

    def quantity(self, span: Span, unit_span: Span | None = None, confidence: float = 0.95,
                 *, method: str = "rule") -> dict | None:
        _validate_method(method)
        raw = span.text
        stripped = raw.strip()
        if "," in stripped:
            dec_compact = zh.parse_strict_grouped_decimal(stripped)
            if dec_compact is not None and dec_compact >= 0:
                compact = format(dec_compact, "f")
                if _NON_NEG_DECIMAL_RE.fullmatch(compact):
                    out = {"value": compact, "prov": self.prov(span, confidence, method=method)}
                    if unit_span is not None:
                        out["unit_raw"] = unit_span.text
                    return out
        elif _NON_NEG_DECIMAL_RE.fullmatch(stripped):
            out = {"value": stripped, "prov": self.prov(span, confidence, method=method)}
            if unit_span is not None:
                out["unit_raw"] = unit_span.text
            return out
        if span.block_end is not None:
            return None
        m = _QTY_UNIT_INLINE_RE.fullmatch(raw)
        if not m:
            return None
        dec_num = zh.parse_strict_grouped_decimal(m.group(1))
        if dec_num is None or dec_num < 0:
            return None
        num_str = format(dec_num, "f")
        unit_str = unit_span.text if unit_span is not None else (m.group(2) or "").strip()
        if not _NON_NEG_DECIMAL_RE.fullmatch(num_str) or not unit_str or _QTY_NON_UNIT_RE.fullmatch(unit_str):
            return None
        num_span = Span(
            text=raw[m.start(1) : m.end(1)],
            block=span.block,
            char_start=span.char_start + m.start(1),
            char_end=span.char_start + m.end(1),
            row=span.row,
            col=span.col,
        )
        return {
            "value": num_str,
            "unit_raw": unit_str,
            "prov": self.prov(num_span, confidence, method=method),
        }

    def org(self, span: Span, confidence: float = 0.95, *, method: str = "rule") -> dict:
        """组织引用只保留原文名称；解析为 org_id 由 entity-graph 完成。"""
        _validate_method(method)
        return {"name_raw": span.text, "prov": self.prov(span, confidence, method=method)}

    def region(self, span: Span, confidence: float = 0.9, *, method: str = "rule") -> dict | None:
        _validate_method(method)
        code = self.region_resolver(span.text)
        if code is None:
            return None
        return {"code": code, "name_raw": span.text, "prov": self.prov(span, confidence, method=method)}

    def new_id(self, prefix: str, *parts: str) -> str:
        return _ulid_like(prefix, "|".join([self.doc.snapshot_ref, prefix, *parts]))
