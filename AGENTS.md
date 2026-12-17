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

## 5. Retention, Operational Locks & Gateway BFF Security Boundaries (Mandatory)

- **`kernel_outbox` & `kernel_inbox` Retention Parity**: Keep Python pruning (`mq-db-prune`) and Go kernel pruning (`services/kernel/db/prune.go`) strictly aligned with `docs/03-architecture/02-data-architecture.md`: published `kernel_outbox` default **`7 days`** (`published_at IS NULL` is never deleted); public-domain `kernel_inbox` default **`45 days`**; tenant/platform-domain `kernel_inbox` default **`14 days`**. `kernel_inbox` retention MUST always exceed the corresponding Kafka topic retention plus safety buffer — **never prune `kernel_inbox` with a `72h` TTL**.
- **Cross-Tool Operational Mutual Exclusion & Off-Host DR**:
  - `sea_public` snapshot `ReplayStart` sampling, `PublicProjector.BeginBuild` (`sea_public_generation`), and `mq-db-prune` (`sea_public_delivery` / `sea_public_event`) MUST coordinate under a unified PostgreSQL advisory lock protocol and unconditionally protect **all** unsealed in-progress generations (regardless of `as_of` ordering).
  - OpenSearch blue-green index builds and `mq-version-compact` (`VACUUM FULL`) MUST serialize via mutual exclusion so single-disk free space never drops below safety thresholds. Multi-year cold-tier compaction/deletion requires off-host object archival with verified cold readback and C11 cross-host restore verification (`RPO <= 5m`, `RTO <= 1h`).
  - Preserve primary/foreign-key integrity on versioned history tables (`dom_fact_versions`, `dom_award_lines`) per `docs/03-architecture/02-data-architecture.md` Section 8 (do not split tables with global unique keys or FK dependents into monthly partitions unless partition keys are part of every PK/UNIQUE constraint).
- **Non-Bypassable Go Gateway/BFF Runtime Checks**:
  - Write-side projection converges business semantics (region, taxonomy, lot/stage merge, amounts) only after verified online Shadow Diff (`diff == 0` across sources and notice types).
  - Go Gateway/BFF (`bff.go`, `public_search_authority.go`) permanently enforces runtime authorization, `CommerceCoverage`, dynamic source rights revocation (`acq_rights`), full `Basis` comparison (including `Pinned` versions and `mine` category snapshot cursor binding), version-bound stable pagination, 4-level `strictest` evidence display degradation (`full_text -> excerpt -> citation_only -> none`), `metadata_only` snippet stripping, and per-evidence deterministic sub-key `commerce.EvidenceView` idempotency/quota metering. Never expose raw un-metered `inline_evidence` or trust write-cached permission results.

## 6. Price Benchmark Granularity, Zero-Trust Testing & Active Roadmap (`v2.1`)

- **Separate Winner-Share Rows from Comparable SKU Quote Rows**:
  - `dom_award_lines` models `project × lot × winner` share facts (`explicit_line_price` there aggregates multi-item winner totals and is **not** a single-SKU unit-price record).
  - Comparable unit-price benchmarking (`Stage 2`) MUST fix `awarded_item` schema parity (`total_price`, tax/delivery scope) and persist a dedicated SKU quote fact table (`dom_award_item_quotes`) covering body items and idempotent async BoQ attachment tables. **Never divide bundled/multi-config lot totals by quantity to fabricate unit prices**, and exclude allocated/pro-rata/budget amounts from unit-price percentiles.
- **Zero-Trust Code & Test Integrity**:
  - Never modify or weaken existing test assertions, golden expectations, or `INV-01..10` invariant checks to mask defects; never retain `hasattr` / `to_regclass` compatibility shims; never add case-by-case regex patches (`mqc check` RE2 branches `<= 3,520`).
- **Active Execution Sequence (No Pre-Refactor R29)**:
  - Seal Milestone 4 deterministically via Gates 1–4 (`INV-01..10`, concurrency stress, `gpt-6.1-terra` category precision, Golden Bench), then execute strictly in order: **`Stage 0A` (Retention, Shared Locks, Cold Readback/C11, Docs Alignment) → `Stage 0B` (Source-Template × Notice-Type Stratified Independent Field Benchmark) → `Stage 1` (BFF 3-Boundary Hardening + Bounded Composite Object/Batch/Evidence-Resolve + 4-Metric Dynamic `/v1/capabilities` & `coverage_context`) → `Stage 2` (Independent SKU Quote Table & Async BoQ Parsing) → `Round 29 Dual-Track Blind Eval` (`Track A Mean >= 9.0 & Min >= 8.5` + `Track B PASS`) → `Stage 3 & 4` (Shadow Diff Projection Convergence, Evidence-Graded Corporate/Supply-Chain Graph, Project Diff Watch, Thin Zero-Logic MCP Server)**.
