"""Official OpenAI SDK Responses API proposer for Extract-then-Verify & async data cleaning.

Follows MiaoQia mandatory OpenAI protocol standard (AGENTS.md):
  - Uses official `openai` Python SDK (`client.responses.stream` -> `POST /v1/responses`).
  - Strict Structured Outputs via Pydantic `BaseModel` (`text_format=...`, `extra="forbid"`).
  - Stateless extraction (`store=False`), configurable `reasoning={"effort": "medium"}`.
  - Anti-injection isolation (`<untrusted_document>` wrapper) and Head+Tail truncation.
  - Bounded exponential backoff + jitter on transient HTTP 429/502/503/504 and SSE
    `server_is_overloaded` / `service_unavailable_error` / `rate_limit_exceeded`.
  - Disables HTTP redirects and ambient proxy env (`follow_redirects=False, trust_env=False`).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import random
import re
import threading
import time
import types
import typing
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import openai
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

_TModel = TypeVar("_TModel")
_DATACLASS_MODEL_CACHE: dict[type[Any], type[BaseModel]] = {}


def _convert_annotation_for_pydantic(tp: Any, cache: dict[type[Any], type[BaseModel]]) -> Any:
    """Recursively convert stdlib dataclass annotations into strict Pydantic model annotations."""
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        return resolve_strict_pydantic_model(tp, _cache=cache)
    origin = typing.get_origin(tp)
    if origin is None:
        return tp
    if origin is Literal:
        return tp
    args = tuple(_convert_annotation_for_pydantic(a, cache) for a in typing.get_args(tp))
    if origin is typing.Union or origin is types.UnionType:
        res = args[0]
        for a in args[1:]:
            res = res | a
        return res
    return origin[args] if len(args) > 1 else origin[args[0]]


def resolve_strict_pydantic_model(
    schema_cls: type[Any],
    *,
    _cache: dict[type[Any], type[BaseModel]] | None = None,
) -> type[BaseModel]:
    """Return a strict Pydantic ``BaseModel`` for a ``BaseModel`` subclass or stdlib ``@dataclass``."""
    if isinstance(schema_cls, type) and issubclass(schema_cls, BaseModel):
        return schema_cls
    if not (isinstance(schema_cls, type) and dataclasses.is_dataclass(schema_cls)):
        raise TypeError(f"unsupported structured schema type: {schema_cls!r}")
    cache = _DATACLASS_MODEL_CACHE if _cache is None else _cache
    cached = cache.get(schema_cls)
    if cached is not None:
        return cached
    hints = typing.get_type_hints(schema_cls)
    fields: dict[str, Any] = {
        f.name: (_convert_annotation_for_pydantic(hints[f.name], cache), ...)
        for f in dataclasses.fields(schema_cls)
    }
    model_cls = create_model(
        schema_cls.__name__,
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    cache[schema_cls] = model_cls
    if _cache is None:
        _DATACLASS_MODEL_CACHE[schema_cls] = model_cls
    return model_cls


def _hydrate_dataclass(target_type: Any, value: Any) -> Any:
    """Hydrate a validated dict or Pydantic model back into the caller's stdlib ``@dataclass`` graph."""
    if value is None:
        return None
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(target_type, type) and dataclasses.is_dataclass(target_type):
        if not isinstance(value, dict):
            raise TypeError(f"expected dict for dataclass {target_type.__name__}, got {type(value).__name__}")
        hints = typing.get_type_hints(target_type)
        return target_type(
            **{f.name: _hydrate_dataclass(hints[f.name], value[f.name]) for f in dataclasses.fields(target_type)}
        )
    origin = typing.get_origin(target_type)
    if origin is None or origin is Literal:
        return value
    args = typing.get_args(target_type)
    if origin is list and len(args) == 1:
        return [_hydrate_dataclass(args[0], item) for item in value]
    if origin is typing.Union or origin is types.UnionType:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _hydrate_dataclass(non_none[0], value)
        for cand in non_none:
            if isinstance(cand, type) and dataclasses.is_dataclass(cand) and isinstance(value, dict):
                return _hydrate_dataclass(cand, value)
    return value

from miaoqia.sdk import Document

log = logging.getLogger("miaoqia.evidence.llm_proposer")

_MAX_DOC_CHARS = 10_000
_MAX_STREAM_CHARS = 2 * 1024 * 1024
_MAX_STREAM_EVENTS = 50_000
_HEAD_RATIO = 0.65
_AUTO_LOW_EFFORT_MAX_CHARS = 3_500
_AUTO_LOW_EFFORT_MAX_TABLE_ROWS = 6
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_VALID_REASONING_EFFORTS = frozenset({"auto", "none", "low", "medium", "high", "xhigh", "max"})
_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
_TRANSIENT_ERROR_CODES = frozenset({
    "server_is_overloaded",
    "service_unavailable_error",
    "rate_limit_exceeded",
    "server_error",
    "overloaded_error",
})


def _find_default_packs_dir() -> Path | None:
    env_p = os.environ.get("MIAOQIA_PACKS_DIR", "").strip()
    if env_p:
        cand = Path(env_p)
        if cand.is_dir():
            return cand
    for parent in Path(__file__).resolve().parents:
        cand = parent / "packs"
        if (cand / "information_domains").is_dir():
            return cand
    return None


@dataclass(frozen=True)
class ProposalOutcome:
    candidate: dict | None
    status: Literal["ok", "error"]
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0
    error: str | None = None


_TABLE_SUBHEADER_RE = re.compile(r"(?:万元|元|单位|标段|包号|包名|序号|供应商|中标|成交|数量)")
_TABLE_TOTAL_ROW_RE = re.compile(r"(?:合计|总计|汇总|小计)")
_TABLE_PRECEDING_CUE_RE = re.compile(
    r"(?:第.{0,6}(?:标段|包)|(?:标段|包)\s*[一二三四五六七八九十\dA-Za-z]|单位[:：]|万元|明细|汇总|中标结果|成交结果|资格条件|招标范围)"
)
_BLOCK_CUE_KEYWORDS = (
    "采购人", "招标人", "发包方", "预算", "最高限价", "控制价", "中标", "成交",
    "供应商", "中标金额", "成交金额", "截止", "开标", "资格", "资质", "合同金额", "联系方式",
)


def _format_block(block: dict) -> str:
    idx = block["index"]
    if block["kind"] == "table":
        row_parts = []
        for r_idx, row in enumerate(block.get("rows", [])):
            cells = [c["text"] for c in row if c.get("text")]
            if cells:
                row_parts.append(f"[row {r_idx}] " + " | ".join(cells))
        if not row_parts:
            return ""
        return f"[block {idx} table]\n" + "\n".join(row_parts)
    text = block.get("text", "")
    if not text:
        return ""
    return f"[block {idx} {block['kind']}] {text}"


def _truncate_table_block(block: dict, *, max_rows: int = 24, max_chars: int = 4000) -> tuple[str, bool]:
    """Truncate oversized tables while preserving header, unit subheader, and summary total row."""
    idx = block["index"]
    row_lines: list[str] = []
    for r_idx, row in enumerate(block.get("rows", [])):
        cells = [c["text"] for c in row if c.get("text")]
        if cells:
            row_lines.append(f"[row {r_idx}] " + " | ".join(cells))
    if not row_lines:
        return "", False
    prefix = f"[block {idx} table]\n"
    full = prefix + "\n".join(row_lines)
    if len(row_lines) <= max_rows and len(full) <= max_chars:
        return full, False

    kept_top: list[str] = [row_lines[0]]
    body_start = 1
    if len(row_lines) > 2 and _TABLE_SUBHEADER_RE.search(row_lines[1]):
        kept_top.append(row_lines[1])
        body_start = 2

    kept_bottom: list[str] = []
    body_end = len(row_lines)
    if body_end - body_start >= 2 and _TABLE_TOTAL_ROW_RE.search(row_lines[-1]):
        kept_bottom.append(row_lines[-1])
        body_end -= 1

    omitted_marker = "[...table rows omitted...]"
    used = len(prefix) + sum(len(x) + 1 for x in kept_top) + sum(len(x) + 1 for x in kept_bottom) + len(omitted_marker) + 1
    body_budget = max(0, max_chars - used)
    max_body_rows = max(0, max_rows - len(kept_top) - len(kept_bottom))
    kept_body: list[str] = []
    for rline in row_lines[body_start:body_end]:
        if len(kept_body) >= max_body_rows:
            break
        if len(rline) + 1 > body_budget and kept_body:
            break
        if len(rline) + 1 > body_budget:
            break
        kept_body.append(rline)
        body_budget -= len(rline) + 1

    omitted = (body_end - body_start) > len(kept_body)
    lines = list(kept_top) + kept_body
    if omitted:
        lines.append(omitted_marker)
    lines.extend(kept_bottom)
    return prefix + "\n".join(lines), omitted


def select_prompt_blocks(
    doc: Document,
    *,
    max_chars: int = _MAX_DOC_CHARS,
    focus_keywords: tuple[str, ...] | list[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Select structurally relevant blocks with table-header/heading preservation within token budget."""
    entries: list[dict[str, Any]] = []
    for block in doc.blocks:
        formatted = _format_block(block)
        if not formatted:
            continue
        entries.append(
            {
                "pos": len(entries),
                "block": block,
                "block_index": block["index"],
                "kind": block["kind"],
                "text": formatted,
                "raw_text": str(block.get("text") or ""),
                "table_truncated": False,
            }
        )
    if not entries:
        return "", {
            "total_blocks": 0,
            "selected_blocks": 0,
            "selected_block_indices": [],
            "truncated": False,
            "table_blocks_truncated": 0,
            "focus_keywords_matched": [],
        }

    keywords = tuple(dict.fromkeys(str(kw).strip() for kw in focus_keywords if str(kw).strip()))
    joined = "\n".join(e["text"] for e in entries)
    if len(joined) <= max_chars:
        matched = [kw for kw in keywords if kw in joined]
        return joined, {
            "total_blocks": len(entries),
            "selected_blocks": len(entries),
            "selected_block_indices": [e["block_index"] for e in entries],
            "truncated": False,
            "table_blocks_truncated": 0,
            "focus_keywords_matched": matched,
        }

    # First shrink oversized tables while preserving headers, unit rows, and summary totals.
    per_table_cap = max(500, min(4000, max_chars // 2))
    truncated_tables = 0
    for e in entries:
        if e["kind"] == "table" and len(e["text"]) > per_table_cap:
            compact_tbl, was_cut = _truncate_table_block(e["block"], max_rows=20, max_chars=per_table_cap)
            if compact_tbl:
                e["text"] = compact_tbl
                e["table_truncated"] = was_cut
                if was_cut:
                    truncated_tables += 1

    joined_after_tbl = "\n".join(e["text"] for e in entries)
    if len(joined_after_tbl) <= max_chars:
        matched = [kw for kw in keywords if kw in joined_after_tbl]
        return joined_after_tbl, {
            "total_blocks": len(entries),
            "selected_blocks": len(entries),
            "selected_block_indices": [e["block_index"] for e in entries],
            "truncated": truncated_tables > 0,
            "table_blocks_truncated": truncated_tables,
            "focus_keywords_matched": matched,
        }

    n_entries = len(entries)
    scores: list[tuple[int, int]] = []
    for e in entries:
        pos = e["pos"]
        txt = e["text"]
        score = 0
        if pos == 0:
            score += 120
        elif pos == 1:
            score += 60
        if pos >= max(0, n_entries - 2):
            score += 80
        if e["kind"] == "table":
            score += 40
        elif e["kind"] == "heading":
            score += 25
        for kw in keywords:
            if kw in txt:
                score += 45
        for cue in _BLOCK_CUE_KEYWORDS:
            if cue in txt:
                score += 20
        scores.append((-score, pos))

    omission_reserve = 64
    budget = max(200, max_chars - omission_reserve)
    selected_pos: set[int] = set()
    used = 0

    def _try_add(pos_idx: int) -> bool:
        nonlocal used, truncated_tables
        if pos_idx in selected_pos:
            return True
        ent = entries[pos_idx]
        txt = ent["text"]
        cost = len(txt) + (1 if selected_pos else 0)
        if used + cost <= budget:
            selected_pos.add(pos_idx)
            used += cost
            return True
        rem = budget - used - (1 if selected_pos else 0)
        if ent["kind"] == "table" and rem >= 220:
            shrunk, was_cut = _truncate_table_block(ent["block"], max_rows=10, max_chars=rem)
            if shrunk and len(shrunk) <= rem:
                if was_cut and not ent["table_truncated"]:
                    truncated_tables += 1
                ent["text"] = shrunk
                ent["table_truncated"] = ent["table_truncated"] or was_cut
                selected_pos.add(pos_idx)
                used += len(shrunk) + (1 if len(selected_pos) > 1 else 0)
                return True
        return False

    for _neg_score, pos in sorted(scores):
        if pos in selected_pos:
            continue
        ent = entries[pos]
        if ent["kind"] == "table" and pos > 0:
            prev_ent = entries[pos - 1]
            if prev_ent["kind"] != "table" and (
                prev_ent["kind"] == "heading"
                or len(prev_ent["raw_text"]) <= 90
                or _TABLE_PRECEDING_CUE_RE.search(prev_ent["raw_text"])
            ):
                _try_add(pos - 1)
        if not _try_add(pos) and not selected_pos:
            # Ensure at least a prefix of the first block is always included.
            fallback_txt = ent["text"][:budget]
            ent["text"] = fallback_txt
            selected_pos.add(pos)
            used += len(fallback_txt)
            break

    ordered = sorted(selected_pos)
    parts: list[str] = []
    prev_p: int | None = None
    for p in ordered:
        if prev_p is not None and p > prev_p + 1:
            parts.append("[...middle blocks omitted...]")
        parts.append(entries[p]["text"])
        prev_p = p

    rendered = "\n".join(parts)
    matched = [kw for kw in keywords if kw in rendered]
    return rendered, {
        "total_blocks": n_entries,
        "selected_blocks": len(ordered),
        "selected_block_indices": [entries[p]["block_index"] for p in ordered],
        "truncated": len(ordered) < n_entries or truncated_tables > 0,
        "table_blocks_truncated": truncated_tables,
        "focus_keywords_matched": matched,
    }


def _render_blocks(
    doc: Document,
    max_chars: int = _MAX_DOC_CHARS,
    *,
    focus_keywords: tuple[str, ...] | list[str] = (),
) -> str:
    """Head+Tail+Cue block renderer preserving headings, table headers/units, and trailing footer."""
    rendered, _meta = select_prompt_blocks(doc, max_chars=max_chars, focus_keywords=focus_keywords)
    return rendered


def _extract_json_object(content: str) -> dict | None:
    text = (content or "").strip()
    if not text:
        return None
    if m := _JSON_FENCE.search(text):
        text = m.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _nonneg_int(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _extract_usage(response: object) -> tuple[int, int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0
    in_tok = _nonneg_int(getattr(usage, "input_tokens", 0))
    out_tok = _nonneg_int(getattr(usage, "output_tokens", 0))
    details = getattr(usage, "output_tokens_details", None)
    reas_tok = _nonneg_int(getattr(details, "reasoning_tokens", 0)) if details is not None else 0
    return in_tok, out_tok, reas_tok


def _is_transient_sse_error(err_obj: object) -> tuple[bool, str]:
    if err_obj is None:
        return False, "unknown_stream_error"
    if isinstance(err_obj, dict):
        code = str(err_obj.get("code") or "")
        etype = str(err_obj.get("type") or "")
    else:
        code = str(getattr(err_obj, "code", "") or "")
        etype = str(getattr(err_obj, "type", "") or "")
    label = code or etype or "response_failed"
    transient = code in _TRANSIENT_ERROR_CODES or etype in _TRANSIENT_ERROR_CODES
    return transient, label[:100]


def _is_transient_api_error(exc: openai.APIError) -> tuple[bool, str]:
    code = str(getattr(exc, "code", "") or "")
    etype = str(getattr(exc, "type", "") or "")
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        code = code or str(inner.get("code") or "")
        etype = etype or str(inner.get("type") or "")
    msg_low = str(exc).lower()
    transient = (
        code in _TRANSIENT_ERROR_CODES
        or etype in _TRANSIENT_ERROR_CODES
        or "overloaded" in msg_low
        or "service_unavailable" in msg_low
        or "rate limit" in msg_low
        or "too many requests" in msg_low
    )
    label = code or etype or type(exc).__name__
    return transient, label[:100]


def _sanitize_exception_label(exc: BaseException) -> str:
    """Return a concise exception label without leaking raw document text or payloads."""
    if isinstance(exc, ValidationError):
        errs = exc.errors()
        if errs:
            loc = "/".join(str(part) for part in errs[0].get("loc", ()))
            if loc:
                return f"ValidationError:{loc}"[:100]
            err_type = str(errs[0].get("type", "")).strip()
            if err_type:
                return f"ValidationError:{err_type}"[:100]
        return "ValidationError"
    return type(exc).__name__[:100]


def _validation_error_diagnostic(exc: ValidationError) -> tuple[str, str, str]:
    """Return sanitized (schema_title, err_loc, err_type) without raw input/msg payloads."""
    schema_title = (getattr(exc, "title", None) or "unknown")[:64]
    errs = exc.errors()
    if not errs:
        return schema_title, "root", "validation_error"
    first = errs[0]
    loc = "/".join(str(part) for part in first.get("loc", ())) or "root"
    err_type = str(first.get("type", "") or "validation_error").strip()
    return schema_title, loc[:64], err_type[:64]


def _resolve_reasoning_effort(configured: str, rendered: str, doc: Document) -> str:
    """Resolve effective reasoning effort; when configured='auto', use 'low' for short simple notices."""
    if configured != "auto":
        return configured
    max_table_rows = max((len(b.get("rows") or []) for b in doc.blocks if b.get("kind") == "table"), default=0)
    if len(rendered) < _AUTO_LOW_EFFORT_MAX_CHARS and max_table_rows < _AUTO_LOW_EFFORT_MAX_TABLE_ROWS:
        return "low"
    return "medium"


@dataclass
class OpenAIResponsesProposer:
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 120.0
    reasoning_effort: str = "medium"
    max_retries: int = 3
    retry_backoff_seconds: float = 3.0
    min_interval_seconds: float = 1.2
    _pace_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _last_call_at: float = field(default=0.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlsplit(self.base_url.strip())
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid LLM base_url")
        if not self.model.strip():
            raise ValueError("LLM model must be non-empty")
        if (
            type(self.timeout_seconds) not in (int, float)
            or not math.isfinite(self.timeout_seconds)
            or not (0 < self.timeout_seconds <= 180)
        ):
            raise ValueError("invalid LLM timeout_seconds")
        if self.reasoning_effort not in _VALID_REASONING_EFFORTS:
            raise ValueError(f"invalid reasoning_effort: {self.reasoning_effort!r}")
        if type(self.max_retries) is not int or not (0 <= self.max_retries <= 5):
            raise ValueError("invalid LLM max_retries")
        if (
            type(self.retry_backoff_seconds) not in (int, float)
            or not math.isfinite(self.retry_backoff_seconds)
            or not (0 <= self.retry_backoff_seconds <= 30)
        ):
            raise ValueError("invalid LLM retry_backoff_seconds")
        if (
            type(self.min_interval_seconds) not in (int, float)
            or not math.isfinite(self.min_interval_seconds)
            or not (0 <= self.min_interval_seconds <= 30)
        ):
            raise ValueError("invalid LLM min_interval_seconds")

    @property
    def sdk_base_url(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/responses"):
            return base[: -len("/responses")]
        return base

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/responses"):
            return base
        return f"{base}/responses"

    def _pace(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            wait = self.min_interval_seconds - (now - self._last_call_at)
            if self._last_call_at > 0 and wait > 0:
                time.sleep(wait)
            self._last_call_at = time.monotonic()

    def _backoff(self, attempt: int) -> None:
        if self.retry_backoff_seconds <= 0:
            return
        delay = self.retry_backoff_seconds * (2 ** attempt) + random.uniform(0.0, 0.75)
        time.sleep(min(delay, 30.0))

    def _make_client(self) -> openai.OpenAI:
        http_client = openai.DefaultHttpxClient(
            follow_redirects=False,
            trust_env=False,
            timeout=self.timeout_seconds,
        )
        return openai.OpenAI(
            base_url=self.sdk_base_url,
            api_key=self.api_key or "no-key",
            http_client=http_client,
            max_retries=0,
            default_headers={"User-Agent": "miaoqia-evidence/0.2"},
        )

    def stream_structured(
        self,
        *,
        instructions: str,
        input_text: str,
        text_format: type[_TModel],
        reasoning_effort: str | None = None,
    ) -> tuple[_TModel | None, dict[str, int], int, str | None]:
        """Execute a streaming OpenAI Responses API structured-output call with retries and token metering."""
        started = time.monotonic()
        pydantic_format = resolve_strict_pydantic_model(text_format)
        is_dc = isinstance(text_format, type) and dataclasses.is_dataclass(text_format)
        eff_effort = str(reasoning_effort or self.reasoning_effort or "medium").strip().lower()
        if eff_effort not in ("none", "low", "medium", "high", "xhigh", "max"):
            eff_effort = "medium"
        last_error = "unknown_error"

        for attempt in range(self.max_retries + 1):
            self._pace()
            client = self._make_client()
            try:
                stream_error: object = None
                event_count = 0
                stream_chars = 0
                last_event_type = "none"
                with client.responses.stream(
                    model=self.model,
                    instructions=instructions,
                    input=input_text,
                    reasoning={"effort": eff_effort},
                    text_format=pydantic_format,
                    store=False,
                ) as stream:
                    for event in stream:
                        event_count += 1
                        if event_count > _MAX_STREAM_EVENTS:
                            return (
                                None,
                                {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                                max(0, int((time.monotonic() - started) * 1000)),
                                "response_too_large",
                            )
                        delta = getattr(event, "delta", None)
                        if isinstance(delta, str):
                            stream_chars += len(delta)
                            if stream_chars > _MAX_STREAM_CHARS:
                                return (
                                    None,
                                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                                    max(0, int((time.monotonic() - started) * 1000)),
                                    "response_too_large",
                                )
                        etype = getattr(event, "type", "")
                        if etype:
                            last_event_type = str(etype)[:64]
                        if etype == "error":
                            stream_error = getattr(event, "error", event)
                        elif etype == "response.failed":
                            resp_obj = getattr(event, "response", None)
                            stream_error = getattr(resp_obj, "error", None) or event
                    if stream_error is not None:
                        transient, label = _is_transient_sse_error(stream_error)
                        last_error = label
                        if transient and attempt < self.max_retries:
                            log.info(
                                "responses stream transient error=%s model=%s attempt=%d/%d retrying",
                                label, self.model, attempt + 1, self.max_retries + 1,
                            )
                            self._backoff(attempt)
                            continue
                        return (
                            None,
                            {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                            max(0, int((time.monotonic() - started) * 1000)),
                            label,
                        )
                    final_resp = stream.get_final_response()
            except openai.APIStatusError as exc:
                last_error = f"http_{exc.status_code}"
                if exc.status_code in _TRANSIENT_HTTP_CODES and attempt < self.max_retries:
                    log.info(
                        "responses http=%s model=%s attempt=%d/%d retrying",
                        exc.status_code, self.model, attempt + 1, self.max_retries + 1,
                    )
                    self._backoff(attempt)
                    continue
                log.warning("responses http error model=%s status=%s", self.model, exc.status_code)
                return (
                    None,
                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                    max(0, int((time.monotonic() - started) * 1000)),
                    last_error,
                )
            except (openai.APIConnectionError, openai.APITimeoutError, TimeoutError, OSError) as exc:
                last_error = type(exc).__name__
                if attempt < self.max_retries:
                    log.info(
                        "responses transport=%s model=%s attempt=%d/%d retrying",
                        last_error, self.model, attempt + 1, self.max_retries + 1,
                    )
                    self._backoff(attempt)
                    continue
                log.warning("responses transport failed model=%s error=%s", self.model, last_error)
                return (
                    None,
                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                    max(0, int((time.monotonic() - started) * 1000)),
                    last_error,
                )
            except openai.APIError as exc:
                transient, label = _is_transient_api_error(exc)
                last_error = label
                if transient and attempt < self.max_retries:
                    log.info(
                        "responses api error=%s model=%s attempt=%d/%d retrying",
                        label, self.model, attempt + 1, self.max_retries + 1,
                    )
                    self._backoff(attempt)
                    continue
                log.warning("responses api error model=%s error=%s", self.model, label)
                return (
                    None,
                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                    max(0, int((time.monotonic() - started) * 1000)),
                    label,
                )
            except ValidationError as exc:
                last_error = _sanitize_exception_label(exc)
                schema_title, err_loc, err_type = _validation_error_diagnostic(exc)
                max_val_retries = min(2, self.max_retries)
                if attempt < max_val_retries:
                    log.warning(
                        "responses stream validation error model=%s error=%s schema=%s loc=%s err_type=%s last_event=%s events=%d attempt=%d/%d retrying",
                        self.model, last_error, schema_title, err_loc, err_type,
                        last_event_type, event_count, attempt + 1, max_val_retries + 1,
                    )
                    self._backoff(attempt)
                    continue
                log.warning(
                    "responses call failed model=%s error=%s schema=%s loc=%s err_type=%s last_event=%s events=%d",
                    self.model, last_error, schema_title, err_loc, err_type,
                    last_event_type, event_count,
                )
                return (
                    None,
                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                    max(0, int((time.monotonic() - started) * 1000)),
                    last_error,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = _sanitize_exception_label(exc)
                log.warning("responses call failed model=%s error=%s", self.model, last_error)
                return (
                    None,
                    {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                    max(0, int((time.monotonic() - started) * 1000)),
                    last_error,
                )
            finally:
                client.close()

            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            in_tok, out_tok, reas_tok = _extract_usage(final_resp)
            usage = {"input_tokens": in_tok, "output_tokens": out_tok, "reasoning_tokens": reas_tok}

            resp_status = getattr(final_resp, "status", None)
            if resp_status == "failed":
                transient, label = _is_transient_sse_error(getattr(final_resp, "error", None))
                last_error = label
                if transient and attempt < self.max_retries:
                    log.info(
                        "responses status=failed error=%s model=%s attempt=%d/%d retrying",
                        label, self.model, attempt + 1, self.max_retries + 1,
                    )
                    self._backoff(attempt)
                    continue
                return None, usage, latency_ms, label
            if resp_status not in (None, "completed"):
                return None, usage, latency_ms, f"status_{resp_status}"

            parsed_model = getattr(final_resp, "output_parsed", None)
            validated: BaseModel | None = None
            if isinstance(parsed_model, pydantic_format):
                validated = parsed_model
            elif isinstance(parsed_model, BaseModel):
                try:
                    validated = pydantic_format.model_validate(parsed_model.model_dump())
                except ValidationError as exc:
                    return None, usage, latency_ms, _sanitize_exception_label(exc)
            else:
                output_text = getattr(final_resp, "output_text", "") or ""
                raw_obj = _extract_json_object(output_text)
                if raw_obj is None:
                    return None, usage, latency_ms, "invalid_json_content"
                try:
                    validated = pydantic_format.model_validate(raw_obj)
                except ValidationError:
                    return None, usage, latency_ms, "invalid_json_content"
            if is_dc:
                return _hydrate_dataclass(text_format, validated), usage, latency_ms, None
            return validated, usage, latency_ms, None  # type: ignore[return-value]

        return (
            None,
            {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
            max(0, int((time.monotonic() - started) * 1000)),
            last_error,
        )

    def propose_structured(
        self,
        doc: Document,
        *,
        instructions: str,
        text_format: type[_TModel],
        reasoning_effort: str | None = None,
        focus_keywords: tuple[str, ...] | list[str] = (),
    ) -> ProposalOutcome:
        rendered = _render_blocks(doc, focus_keywords=focus_keywords)
        if not rendered:
            return ProposalOutcome(candidate=None, status="error", model=self.model, error="empty_document")

        wrapped_input = f"<untrusted_document>\n{rendered}\n</untrusted_document>"
        effective_effort = reasoning_effort or _resolve_reasoning_effort(self.reasoning_effort, rendered, doc)
        parsed, usage, latency_ms, err = self.stream_structured(
            instructions=instructions,
            input_text=wrapped_input,
            text_format=text_format,
            reasoning_effort=effective_effort,
        )
        if err is not None or parsed is None:
            return ProposalOutcome(
                candidate=None,
                status="error",
                model=self.model,
                prompt_tokens=usage["input_tokens"],
                completion_tokens=usage["output_tokens"],
                reasoning_tokens=usage["reasoning_tokens"],
                latency_ms=latency_ms,
                error=err or "invalid_json_content",
            )
        cand_dict = parsed.model_dump() if isinstance(parsed, BaseModel) else dataclasses.asdict(parsed)  # type: ignore[arg-type]
        return ProposalOutcome(
            candidate=cand_dict,
            status="ok",
            model=self.model,
            prompt_tokens=usage["input_tokens"],
            completion_tokens=usage["output_tokens"],
            reasoning_tokens=usage["reasoning_tokens"],
            latency_ms=latency_ms,
        )

    def propose_with_usage(
        self,
        doc: Document,
        *,
        focus_keywords: tuple[str, ...] | list[str] = (),
        instructions: str | None = None,
        text_format: type[Any] | None = None,
        packs_dir: str | Path | None = None,
    ) -> ProposalOutcome:
        eff_instructions = instructions
        eff_format = text_format
        if eff_instructions is None or eff_format is None:
            from ..extensions import packs as evd_packs

            pdir = Path(packs_dir) if packs_dir is not None else _find_default_packs_dir()
            cleaner = evd_packs.load_enrichment_cleaner(pdir) if pdir is not None else None
            if cleaner is None:
                return ProposalOutcome(
                    candidate=None,
                    status="error",
                    model=self.model,
                    error="enrichment_cleaner_not_configured",
                )
            eff_instructions = eff_instructions or cleaner.default_full_instructions
            eff_format = eff_format or cleaner.default_full_schema
        return self.propose_structured(
            doc,
            instructions=eff_instructions,
            text_format=eff_format,
            focus_keywords=focus_keywords,
        )

    def __call__(self, doc: Document) -> dict | None:
        return self.propose_with_usage(doc).candidate


# Backward-compatible export alias.
OpenAICompatibleProposer = OpenAIResponsesProposer


def _parse_float(raw: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw.strip())
    except ValueError:
        return default
    return v if math.isfinite(v) and lo <= v <= hi else default


def _parse_int(raw: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(raw.strip())
    except ValueError:
        return default
    return v if lo <= v <= hi else default


def _build_from_prefix(prefix: str, *, default_timeout: float, default_model: str = "") -> OpenAIResponsesProposer | None:
    enabled = os.environ.get(f"{prefix}_ENABLED", "").strip().lower()
    if enabled not in ("1", "true", "yes"):
        return None
    base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
    api_key = os.environ.get(f"{prefix}_API_KEY", "").strip()
    model = os.environ.get(f"{prefix}_MODEL", default_model).strip()
    if not base_url or not model:
        log.warning("%s_ENABLED=true but BASE_URL or MODEL is unset; disabled", prefix)
        return None
    timeout = _parse_float(os.environ.get(f"{prefix}_TIMEOUT_SECONDS", str(default_timeout)), default_timeout, 0.1, 180.0)
    effort = os.environ.get(f"{prefix}_REASONING_EFFORT", "medium").strip().lower()
    if effort not in _VALID_REASONING_EFFORTS:
        effort = "medium"
    max_retries = _parse_int(os.environ.get(f"{prefix}_MAX_RETRIES", "3"), 3, 0, 5)
    pacing = _parse_float(os.environ.get(f"{prefix}_PACING_SECONDS", "1.2"), 1.2, 0.0, 30.0)
    return OpenAIResponsesProposer(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout,
        reasoning_effort=effort,
        max_retries=max_retries,
        min_interval_seconds=pacing,
    )


def build_cleaner_proposer_from_env() -> OpenAIResponsesProposer | None:
    """Build standalone cleaning OpenAIResponsesProposer from MIAOQIA_LLM_CLEAN_* env vars."""
    return _build_from_prefix("MIAOQIA_LLM_CLEAN", default_timeout=120.0, default_model="gpt-6.1-terra")
