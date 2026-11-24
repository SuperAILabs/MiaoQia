"""Opt-in OpenAI-compatible HTTP proposer for second-stage Extract-then-Verify fallback.

Uses stdlib urllib.request with explicit base_url (compatible with OpenAI, DeepSeek,
Qwen, Gemini OpenAI endpoint, SiliconFlow, and self-hosted gateways). All returned
proposals are untrusted candidates verified verbatim by ModelVerifiedNoticeExtractor.
"""
from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from miaoqia.sdk import Document

log = logging.getLogger("miaoqia.evidence.llm_proposer")

_MAX_DOC_CHARS = 12_000
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SYSTEM_PROMPT = """\
You extract structured procurement notice fields strictly as VERBATIM substrings from the provided document blocks.
Return ONLY a JSON object with keys from:
- notice_type: one of "tender", "award", "candidate", "contract"
- title_quote, project_code_quote, buyer_quote, buyer_uscc_quote, agency_quote, budget_quote, max_price_quote, award_amount_quote, published_at_quote, location_quote
- result_details_pending_quote: verbatim substring when document states winners are in attachment (e.g. "详见附件" or "见PDF附件")
- contract: {"supplier_quote": ..., "supplier_uscc_quote": ..., "amount_quote": ...} (for contract notices)
- lots: [{"lot_key": "1", "bid_results": [{"stage": "award"|"candidate", "result_kind": "contract_award"|"framework_shortlist", "is_winner": true|false, "rank": 1, "bidder_quote": ..., "bidder_uscc_quote": ..., "price_quote": ..., "price_kind": "total"|"unit"|"annual_unit_sum"}]}]

Rules:
1. Every *_quote value MUST appear VERBATIM inside one of the numbered blocks below (do NOT paraphrase or normalize).
2. Omit any field not explicitly present in the document.
3. For candidates (stage="candidate"), NEVER set is_winner=true.
"""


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


@dataclass(frozen=True)
class OpenAICompatibleProposer:
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 20.0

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

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def __call__(self, doc: Document) -> dict | None:
        rendered = _render_blocks(doc)
        if not rendered:
            return None
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": rendered},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    log.warning("llm verify response exceeded cap model=%s", self.model)
                    return None
                envelope = json.loads(raw.decode("utf-8"))
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as exc:
            log.warning("llm verify call failed model=%s error=%s", self.model, type(exc).__name__)
            return None
        choices = envelope.get("choices") if isinstance(envelope, dict) else None
        if not isinstance(choices, list) or not choices:
            return None
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return None
        return _extract_json_object(content)


def build_proposer_from_env() -> OpenAICompatibleProposer | None:
    """Build OpenAICompatibleProposer when MIAOQIA_LLM_VERIFY_ENABLED is truthy; else None."""
    enabled = os.environ.get("MIAOQIA_LLM_VERIFY_ENABLED", "").strip().lower()
    if enabled not in ("1", "true", "yes"):
        return None
    base_url = os.environ.get("MIAOQIA_LLM_VERIFY_BASE_URL", "").strip()
    api_key = os.environ.get("MIAOQIA_LLM_VERIFY_API_KEY", "").strip()
    model = os.environ.get("MIAOQIA_LLM_VERIFY_MODEL", "").strip()
    if not base_url or not model:
        log.warning("MIAOQIA_LLM_VERIFY_ENABLED=true but BASE_URL or MODEL is unset; fallback disabled")
        return None
    raw_timeout = os.environ.get("MIAOQIA_LLM_VERIFY_TIMEOUT_SECONDS", "20").strip()
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = 20.0
    return OpenAICompatibleProposer(base_url=base_url, api_key=api_key, model=model, timeout_seconds=timeout)
