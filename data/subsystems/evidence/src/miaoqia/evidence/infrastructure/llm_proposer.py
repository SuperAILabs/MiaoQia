"""OpenAI-compatible HTTP proposer for Extract-then-Verify & standalone LLM cleaning.

Uses stdlib urllib.request with explicit base_url (compatible with OpenAI, DeepSeek,
Qwen, Gemini OpenAI endpoint, SiliconFlow, and self-hosted gateways). All returned
proposals are untrusted candidates verified verbatim by ModelVerifiedNoticeExtractor /
verify_model_extraction before anything enters evidence.
"""
from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Literal

from miaoqia.sdk import Document

log = logging.getLogger("miaoqia.evidence.llm_proposer")

_MAX_DOC_CHARS = 12_000
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SYSTEM_PROMPT = """\
You extract structured Chinese procurement notice fields strictly as VERBATIM substrings from the provided document blocks.
Return ONLY a single JSON object with keys from:
- non_procurement: true ONLY if the document is clearly NOT a procurement/bidding/contract/intent notice (e.g., generic site notice, policy news, error page); otherwise omit or false
- notice_type: one of "tender", "award", "candidate", "contract", "intent"
- procurement_category: one of "goods", "works", "services" (when clearly indicated)
- trading_system: one of "government_procurement", "construction_bidding", "soe_procurement" (when clearly indicated)
- title_quote, project_code_quote, buyer_quote, buyer_uscc_quote, agency_quote, project_owner_quote, budget_quote, max_price_quote, award_amount_quote, published_at_quote, location_quote
- subject_categories: 1 to 3 items of {"code": <allowed_code>, "evidence_quote": "<verbatim substring that appears inside title_quote>"}
  Allowed codes: "construction_engineering", "municipal_infrastructure", "it_software", "medical_equipment", "electrical_power", "building_materials", "property_service", "consulting_design", "environmental_protection", "transport_logistics", "industrial_equipment", "office_supplies"
- result_details_pending_quote: verbatim substring when document states winners are in attachment (e.g. "详见附件" or "见PDF附件")
- contract: {"supplier_quote": ..., "supplier_uscc_quote": ..., "amount_quote": ...} (for contract notices)
- lots: [{"lot_key": "1", "bid_results": [{"stage": "award"|"candidate", "result_kind": "contract_award"|"framework_shortlist", "is_winner": true|false, "rank": 1, "bidder_quote": ..., "bidder_uscc_quote": ..., "price_quote": ..., "price_kind": "total"|"unit"|"annual_unit_sum"}]}]

Rules:
1. Every *_quote value and every subject_categories[].evidence_quote MUST appear VERBATIM inside one of the numbered blocks below (do NOT paraphrase, translate, or add punctuation).
2. Each subject_categories[].evidence_quote MUST be an exact substring of title_quote.
3. For buyer_quote, agency_quote, project_owner_quote, supplier_quote, and bidder_quote, quote ONLY the organization name itself without leading labels such as "采购人：" or "招标人：".
4. Omit any field not explicitly present in the document.
5. For candidates (stage="candidate") or framework_shortlist, NEVER set is_winner=true.
"""


@dataclass(frozen=True)
class ProposalOutcome:
    candidate: dict | None
    status: Literal["ok", "error"]
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    error: str | None = None


def _render_blocks(doc: Document, max_chars: int = _MAX_DOC_CHARS) -> str:
    lines: list[str] = []
    used = 0
    for block in doc.blocks:
        idx = block["index"]
        if block["kind"] == "table":
            row_parts = []
            for row in block.get("rows", []):
                cells = [c["text"] for c in row if c.get("text")]
                if cells:
                    row_parts.append(" | ".join(cells))
            chunk = f"[block {idx} table]\n" + "\n".join(row_parts)
        else:
            text = block.get("text", "")
            if not text:
                continue
            chunk = f"[block {idx} {block['kind']}] {text}"
        if used + len(chunk) > max_chars:
            remaining = max_chars - used
            if remaining > 40:
                lines.append(chunk[:remaining])
            break
        lines.append(chunk)
        used += len(chunk) + 1
    return "\n".join(lines)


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


_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})


@dataclass(frozen=True)
class OpenAICompatibleProposer:
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 20.0
    max_retries: int = 2
    retry_backoff_seconds: float = 1.5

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
            raise ValueError("invalid LLM verify base_url")
        if not self.model.strip():
            raise ValueError("LLM verify model must be non-empty")
        if (
            type(self.timeout_seconds) not in (int, float)
            or not math.isfinite(self.timeout_seconds)
            or not (0 < self.timeout_seconds <= 120)
        ):
            raise ValueError("invalid LLM verify timeout_seconds")
        if type(self.max_retries) is not int or not (0 <= self.max_retries <= 5):
            raise ValueError("invalid LLM verify max_retries")
        if (
            type(self.retry_backoff_seconds) not in (int, float)
            or not math.isfinite(self.retry_backoff_seconds)
            or not (0 <= self.retry_backoff_seconds <= 10)
        ):
            raise ValueError("invalid LLM verify retry_backoff_seconds")

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def propose_with_usage(self, doc: Document) -> ProposalOutcome:
        started = time.monotonic()
        rendered = _render_blocks(doc)
        if not rendered:
            return ProposalOutcome(candidate=None, status="error", model=self.model, error="empty_document")
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": rendered},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "miaoqia-evidence/0.1",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        envelope = None
        latency_ms = 0
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                self.endpoint,
                data=body_bytes,
                headers=headers,
                method="POST",
            )
            try:
                with opener.open(req, timeout=self.timeout_seconds) as resp:
                    raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                    latency_ms = max(0, int((time.monotonic() - started) * 1000))
                    if len(raw) > _MAX_RESPONSE_BYTES:
                        log.warning("llm proposer response exceeded cap model=%s", self.model)
                        return ProposalOutcome(
                            candidate=None,
                            status="error",
                            model=self.model,
                            latency_ms=latency_ms,
                            error="response_too_large",
                        )
                    envelope = json.loads(raw.decode("utf-8"))
                    break
            except urllib.error.HTTPError as exc:
                latency_ms = max(0, int((time.monotonic() - started) * 1000))
                if exc.code in _TRANSIENT_HTTP_CODES and attempt < self.max_retries:
                    log.info("llm proposer transient http=%s attempt=%d/%d retrying", exc.code, attempt + 1, self.max_retries + 1)
                    if self.retry_backoff_seconds > 0:
                        time.sleep(self.retry_backoff_seconds * (attempt + 1))
                    continue
                log.warning("llm proposer http error model=%s status=%s", self.model, exc.code)
                return ProposalOutcome(
                    candidate=None,
                    status="error",
                    model=self.model,
                    latency_ms=latency_ms,
                    error=f"http_{exc.code}",
                )
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ) as exc:
                latency_ms = max(0, int((time.monotonic() - started) * 1000))
                log.warning("llm proposer call failed model=%s error=%s", self.model, type(exc).__name__)
                return ProposalOutcome(
                    candidate=None,
                    status="error",
                    model=self.model,
                    latency_ms=latency_ms,
                    error=type(exc).__name__,
                )

        usage = envelope.get("usage") if isinstance(envelope, dict) else None
        prompt_tokens = _nonneg_int(usage.get("prompt_tokens")) if isinstance(usage, dict) else 0
        completion_tokens = _nonneg_int(usage.get("completion_tokens")) if isinstance(usage, dict) else 0

        choices = envelope.get("choices") if isinstance(envelope, dict) else None
        if not isinstance(choices, list) or not choices:
            return ProposalOutcome(
                candidate=None,
                status="error",
                model=self.model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency_ms,
                error="empty_choices",
            )
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return ProposalOutcome(
                candidate=None,
                status="error",
                model=self.model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency_ms,
                error="non_string_content",
            )
        candidate = _extract_json_object(content)
        if candidate is None:
            return ProposalOutcome(
                candidate=None,
                status="error",
                model=self.model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency_ms,
                error="invalid_json_content",
            )
        return ProposalOutcome(
            candidate=candidate,
            status="ok",
            model=self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )

    def __call__(self, doc: Document) -> dict | None:
        return self.propose_with_usage(doc).candidate


def _build_from_prefix(prefix: str, *, default_timeout: float) -> OpenAICompatibleProposer | None:
    enabled = os.environ.get(f"{prefix}_ENABLED", "").strip().lower()
    if enabled not in ("1", "true", "yes"):
        return None
    base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
    api_key = os.environ.get(f"{prefix}_API_KEY", "").strip()
    model = os.environ.get(f"{prefix}_MODEL", "").strip()
    if not base_url or not model:
        log.warning("%s_ENABLED=true but BASE_URL or MODEL is unset; disabled", prefix)
        return None
    raw_timeout = os.environ.get(f"{prefix}_TIMEOUT_SECONDS", str(default_timeout)).strip()
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = default_timeout
    if not math.isfinite(timeout) or not (0 < timeout <= 120):
        timeout = default_timeout
    return OpenAICompatibleProposer(base_url=base_url, api_key=api_key, model=model, timeout_seconds=timeout)


def build_proposer_from_env() -> OpenAICompatibleProposer | None:
    """Build OpenAICompatibleProposer when MIAOQIA_LLM_VERIFY_ENABLED is truthy; else None."""
    return _build_from_prefix("MIAOQIA_LLM_VERIFY", default_timeout=20.0)


def build_cleaner_proposer_from_env() -> OpenAICompatibleProposer | None:
    """Build standalone cleaning OpenAICompatibleProposer from MIAOQIA_LLM_CLEAN_* env vars."""
    return _build_from_prefix("MIAOQIA_LLM_CLEAN", default_timeout=45.0)
