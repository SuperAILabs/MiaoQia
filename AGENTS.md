# MiaoQia Project Engineering Memory & Mandatory Rules

## 1. OpenAI Protocol & SDK Standard (Mandatory)

- **Always use the OpenAI Responses API (`POST /v1/responses`)** for all OpenAI and OpenAI-compatible model integrations. **Do NOT build new integrations on the legacy `/v1/chat/completions` endpoint** (Chat Completions is deprecated/being phased out).
- **Prefer official OpenAI SDKs** (`openai` Python SDK with `client.responses.stream` / `client.responses.parse` / `client.responses.create`, and `openai-go` for Go services) instead of hand-rolled `urllib` / `net/http` JSON plumbing, unless a specific non-OpenAI vendor requires a thin adapter.
- **Structured Outputs on Responses API**:
  - Use `text.format` with `type="json_schema"`, `strict=True`, `additionalProperties=False`, and all keys listed in `required` (or pass a Pydantic `BaseModel` via `text_format=...` in the Python SDK).
  - Use `instructions` (system prompt), `input` (user content), and `store=False` for stateless extraction/cleaning jobs.
  - Read token metering from `usage.input_tokens`, `usage.output_tokens`, and `usage.output_tokens_details.reasoning_tokens`.
- **Relay / Model Notes (`orbit.paiart.com` & `gpt-6.1-terra`)**:
  - Default primary model for cost-effective data cleaning/enrichment: `gpt-6.1-terra` via `POST /v1/responses`.
  - Required request pattern verified empirically on `orbit.paiart.com/v1/responses`:
    - `reasoning={"effort": "medium"}` (supported values: `none | low | medium | high | xhigh | max`; `minimal` is rejected with HTTP 400).
    - `text.format={"type": "json_schema", "strict": True, ...}` (do **NOT** use `type="json_object"` on `/v1/responses` on this relay — it triggers origin HTTP 502).
    - `stream=True` (`client.responses.stream`) to avoid non-streaming gateway timeouts and receive explicit SSE lifecycle events (`response.completed` / `response.failed`).
    - Handle transient upstream capacity errors (`server_is_overloaded` / `service_unavailable_error` in SSE `response.failed`/`error` events, as well as HTTP `429/502/503/504`) with bounded exponential backoff + jitter.

## 2. Secrets & Configuration Safety

- **Never commit real API keys, DB passwords, or private credentials** to git. Local overrides belong in gitignored `config/local/*.env` (`chmod 600`); tracked `.example` files must contain placeholders only.
- On VPS deployments, keep LLM cleaning credentials isolated in `/etc/miaoqia/infra/llm-cleaning.env` (`0600 root:root`), never loaded by deterministic real-time `data-consumer`.

## 3. Data-Plane & Evidence Invariants

- Real-time acquisition and deterministic parsing (`data-consumer`) remain **100% deterministic and zero-token**; LLM cleaning/enrichment runs exclusively in decoupled async batch jobs.
- Every LLM-proposed fact field must pass strict **Extract-then-Verify** verbatim grounding (`verify_quote_span`) before entering `evd_extraction_revisions` / `evd_evidence_refs`, with zero orphan `ev_` references and never overwriting valid deterministic rule fields.
- Never run LLM HTTP calls inside open PostgreSQL transactions.
- Run independent `evaluator` audit and all repository gates (`lint-imports`, `check_python_boundaries.py`, `check_installed_migrations.py`, `mqc check`, real-PG tests) before committing.

## 4. Source Quality & Access-Gated Portal Policy (Mandatory)

- Never bypass login walls, CAPTCHAs, sliders, WAFs, or anti-bot challenges in automated crawlers; never leave login-wall empty stubs active in public search (stage in `sources.yaml` and revoke stub records via `mq-source-rights` if previously ingested).
- **Do NOT permanently write off (`一棒子打死`) access-gated portals**: classify portals gated by login walls, CAPTCHAs, sliders, or WAF/anti-bot challenges as `deferred_access_review` (`tech.access_mode: auth_or_challenge_gated`) in `packs/information_domains/procurement/discovery/` with explicit `blocker_reason` and `recheck_after`, so they remain tracked in the deferred review queue for future compliant evaluation (official APIs, authorized institutional accounts, licensed data vendors, or portal policy changes).
- Separate **origin/access defects** (login stub or unavailable body -> pause runtime & defer to `deferred_access_review`) from **parser defects** (complete origin body with low structured field yield -> keep active and fix extractor), and reserve `decommissioned` strictly for genuinely shut-down or permanently merged portals.
