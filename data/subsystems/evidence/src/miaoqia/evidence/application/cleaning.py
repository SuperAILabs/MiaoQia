"""独立异步数据清洗与增强管线：与实时采集/确定性解析完全解耦的两阶段作业。

阶段 A（reextract_legacy_snapshots，零 Token）：
  从不可变原始制品（artifact_ref）重新用生产 HTML 规范化管线（doc.html@1.0.0）与当前全量确定性解析器
  重建历史试点快照（doc.html-dev@0.1.0），自动通过 evidence.extraction.revised.v1 驱动下游物化更新。

阶段 B（clean_snapshots_with_llm，Extract-then-Verify）：
  按优先级挑选未匹配或关键字段/主题品类缺失的快照，在数据库事务外调用 OpenAI 协议 LLM，
  通过领域包 verify_model_extraction 逐字核验原文、通过 merge_verified_fact 安全合入（绝不覆盖有效规则字段、
  绝不留下孤儿证据、绝不产出不合 notice.schema.json 的修订），在同一短事务内写入新修订、发件箱事件与
  evd_cleaning_runs 计量记录。
"""
from __future__ import annotations

import inspect
import json
import logging
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from opentelemetry import context as otel_context
from sqlalchemy import Connection, text

from miaoqia.kernel import db, ids, outbox, payloads, reqctx, tracing
from miaoqia.kernel.objectstore import ObjectStore
from miaoqia.sdk import Document, ExtractionContext
from miaoqia.sdk.regions import resolve_region
from miaoqia.sdk.validation import evidence_links, validate_extraction

from ..api import EXTRACTION_RETRACTED, EXTRACTION_REVISED, NAME
from ..domain.snapshot import OBJECT_READ_MAX, quality_status
from ..extensions import packs
from ..infrastructure.llm_proposer import ProposalOutcome, _sanitize_exception_label, select_prompt_blocks
from .live import root_traceparent
from .pipeline import (
    DOCX_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    Artifact,
    Attachment,
    Pipeline,
    writer,
)

log = logging.getLogger("miaoqia.evidence.cleaning")

LEGACY_PIPELINE_VERSION = "doc.html-dev@0.1.0"
DEFAULT_CLEANER_VERSION = "proc.llm-cleaner@0.9.0"
VALID_CLEAN_MODES = ("dev", "prod")
VALID_SELECTIVE_MODES = ("off", "waste-only", "strict")
DEFAULT_DAILY_TOKEN_BUDGET = 2_000_000
DEFAULT_ESTIMATED_TOKENS_PER_CALL = 2500
DEFAULT_DEV_LIMIT = 25
DEFAULT_PROD_LIMIT = 100
DEFAULT_CLEANER_WORKERS = 1
DEFAULT_DEV_WORKERS = 4
DEFAULT_PROD_WORKERS = 8
MAX_CLEANER_WORKERS = 16
DEFAULT_LEASE_TTL_SECONDS = 300
MIN_LEASE_TTL_SECONDS = 30
MAX_LEASE_TTL_SECONDS = 3600
_MAX_CLAIM_ROUNDS = 3
_ATTACHMENT_KEYS = frozenset({
    "part_key", "required", "status", "name", "artifact_ref", "content_hash", "media_type", "size_bytes",
})


@dataclass
class ReextractSummary:
    scanned: int = 0
    reextracted: int = 0
    new_revisions: int = 0
    unchanged: int = 0
    skipped: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "reextracted": self.reextracted,
            "new_revisions": self.new_revisions,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "errors": self.errors,
        }


_VOLATILE_FACT_KEYS = frozenset({
    "prov",
    "evidence_ref",
    "extractor",
    "revision_ref",
    "snapshot_ref",
    "recorded_at",
    "observed_at",
    "id",
    "version",
    "schema_version",
    "rights_tags",
})


def _strip_volatile_fact_meta(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: _strip_volatile_fact_meta(v)
            for k, v in node.items()
            if k not in _VOLATILE_FACT_KEYS
        }
    if isinstance(node, list):
        return [_strip_volatile_fact_meta(item) for item in node]
    return node


def _normalize_facts_for_diff(facts: list[dict] | None) -> list[dict]:
    if not isinstance(facts, list):
        return []
    return [_strip_volatile_fact_meta(item) for item in facts if isinstance(item, dict)]


@dataclass
class RestoreOverlaySummary:
    scanned: int = 0
    restored: int = 0
    unchanged: int = 0
    skipped: int = 0
    errors: int = 0
    revisions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "restored": self.restored,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "errors": self.errors,
            "revisions": list(self.revisions),
        }


def _load_snapshot_evidence(conn: Connection, snap_id: str) -> dict[str, dict]:
    ev_rows = conn.execute(
        text("""
            SELECT id, snapshot_id, pipeline_version, locator, quote_hash
            FROM evd_evidence_refs WHERE snapshot_id = :s
        """),
        {"s": snap_id},
    ).all()
    return {
        r[0]: {
            "id": r[0],
            "snapshot_ref": r[1],
            "pipeline_version": r[2],
            "locator": r[3],
            "quote_hash": r[4],
        }
        for r in ev_rows
    }


@dataclass
class CleaningSummary:
    scanned: int = 0
    cleaned: int = 0
    unchanged: int = 0
    non_procurement: int = 0
    skipped: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_latency_ms: int = 0
    budget_exhausted: bool = False
    fields_added: dict[str, int] = field(default_factory=dict)
    revisions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "cleaned": self.cleaned,
            "unchanged": self.unchanged,
            "non_procurement": self.non_procurement,
            "skipped": self.skipped,
            "errors": self.errors,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_latency_ms": self.total_latency_ms,
            "budget_exhausted": self.budget_exhausted,
            "fields_added": dict(self.fields_added),
            "revisions": list(self.revisions),
        }


def _load_attachments(conn: Connection, snapshot_id: str) -> tuple[Attachment, ...]:
    receipts = conn.execute(
        text("SELECT receipts FROM evd_snapshot_attachments WHERE snapshot_id = :id"),
        {"id": snapshot_id},
    ).scalar_one_or_none()
    if not isinstance(receipts, list):
        return ()
    out: list[Attachment] = []
    for item in receipts:
        if not isinstance(item, dict):
            continue
        filtered = {k: v for k, v in item.items() if k in _ATTACHMENT_KEYS}
        if {"part_key", "required", "status"} <= filtered.keys():
            out.append(Attachment(**filtered))
    return tuple(out)


def _read_source_url(store: ObjectStore, document_ref: str) -> str | None:
    try:
        raw_doc = store.get(document_ref, max_bytes=OBJECT_READ_MAX)
        parsed = json.loads(raw_doc.decode("utf-8"))
        url = parsed.get("source_url") if isinstance(parsed, dict) else None
        return url if isinstance(url, str) and url else None
    except Exception:
        return None


def reextract_legacy_snapshots(
    database: db.Database,
    store: ObjectStore,
    pipeline: Pipeline,
    adapters: dict[str, packs.DocumentAdapter],
    *,
    limit: int = 200,
    source_id: str | None = None,
    legacy_pipeline: str = LEGACY_PIPELINE_VERSION,
    snapshot_ids: list[str] | tuple[str, ...] | None = None,
) -> ReextractSummary:
    """阶段 A：从不可变原件重跑历史试点快照（doc.html-dev@0.1.0 → doc.html@1.0.0），零 LLM Token。"""
    summary = ReextractSummary()
    if limit <= 0:
        return summary
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    if snapshot_ids is not None and not target_sids:
        return summary

    with reqctx.use(reqctx.service(NAME)):
        with database.tx() as conn:
            rows = conn.execute(
                text("""
                    WITH latest AS (
                        SELECT DISTINCT ON (s.source_id, s.source_key)
                            s.id, s.source_id, s.source_key, s.artifact_ref, s.document_ref,
                            s.media_type, s.pipeline_version, s.rights_tags, s.observed_at, s.published_on
                        FROM evd_snapshots s
                        WHERE (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                        ORDER BY s.source_id, s.source_key, s.seq DESC
                    )
                    SELECT l.id, l.source_id, l.source_key, l.artifact_ref, l.document_ref,
                           l.media_type, l.rights_tags, l.observed_at, l.published_on
                    FROM latest l
                    WHERE (CAST(:sids AS text[]) IS NULL OR l.id = ANY(CAST(:sids AS text[])))
                      AND (CAST(:sids AS text[]) IS NOT NULL OR l.pipeline_version = :legacy)
                      AND NOT EXISTS (SELECT 1 FROM evd_grouped_observations g WHERE g.snapshot_id = l.id)
                      AND NOT EXISTS (SELECT 1 FROM evd_browser_observations b WHERE b.snapshot_id = l.id)
                    ORDER BY l.observed_at DESC, l.id DESC
                    LIMIT :limit
                """),
                {
                    "source_id": source_id,
                    "legacy": legacy_pipeline,
                    "sids": target_sids if snapshot_ids is not None else None,
                    "limit": limit,
                },
            ).all()

        for snap_id, src_id, src_key, artifact_ref, document_ref, media_type, rights_tags, observed_at, published_on in rows:
            summary.scanned += 1
            try:
                raw = store.get(artifact_ref)
            except Exception as exc:  # noqa: BLE001
                log.warning("legacy reextract failed to read artifact snapshot=%s ref=%s error=%s", snap_id, artifact_ref, exc)
                summary.errors += 1
                continue

            adapter = adapters.get(src_id)
            html: str | None = None
            if (
                adapter is not None
                and not adapter.browser_projection
                and adapter.to_selected_html is None
                and adapter.to_html is not None
                and adapter.media_type == media_type
            ):
                try:
                    html = adapter.to_html(raw)
                except Exception as exc:  # noqa: BLE001
                    log.warning("legacy reextract adapter failed snapshot=%s source=%s error=%s", snap_id, src_id, exc)
                    summary.errors += 1
                    continue
            elif media_type not in ("text/html", DOCX_MEDIA_TYPE, PDF_MEDIA_TYPE, XLSX_MEDIA_TYPE, "text/plain"):
                summary.skipped += 1
                continue

            source_url = _read_source_url(store, document_ref)
            tags = tuple(dict.fromkeys(str(t) for t in (rights_tags or []) if t))
            if not tags:
                summary.skipped += 1
                continue

            token = otel_context.attach(tracing.context_from(root_traceparent()))
            try:
                lock_missed = False
                ingested = None
                with database.tx() as conn:
                    locked = bool(
                        conn.execute(
                            text("SELECT pg_try_advisory_xact_lock(hashtext('evd:reextract'), hashtext(:sid))"),
                            {"sid": snap_id},
                        ).scalar_one()
                    )
                    if not locked:
                        lock_missed = True
                    else:
                        attachments = _load_attachments(conn, snap_id)
                        art = Artifact(
                            source_id=src_id,
                            source_key=src_key,
                            media_type=media_type,
                            raw=raw,
                            rights_tags=tags,
                            observed_at=observed_at,
                            published_on=published_on,
                            source_url=source_url,
                            html=html,
                            attachments=attachments,
                        )
                        ingested = pipeline.ingest(conn, art, archived_ref=artifact_ref)
                if lock_missed or ingested is None:
                    summary.skipped += 1
                else:
                    if ingested.snapshot_created:
                        summary.reextracted += 1
                    summary.new_revisions += len(ingested.revisions)
            except Exception as exc:  # noqa: BLE001
                log.warning("legacy reextract ingest failed snapshot=%s source=%s error=%s", snap_id, src_id, exc)
                summary.errors += 1
            finally:
                otel_context.detach(token)

    return summary


def _preview_head_differs_from_llm(
    conn: Connection,
    *,
    snap_id: str,
    doc: Document,
    rule_fact: dict,
    prior_llm_fact: dict,
    cleaner: packs.PackCleaner,
) -> bool:
    """Return True if re-applying current cleaner.overlay/merge atop rule_fact produces a head distinct from prior_llm_fact."""
    import copy
    import inspect

    snap_ev = _load_snapshot_evidence(conn, snap_id)
    overlay_kwargs: dict[str, Any] = {"doc": doc}
    if callable(cleaner.overlay):
        if "llm_evidence" in inspect.signature(cleaner.overlay).parameters:
            overlay_kwargs["llm_evidence"] = snap_ev
        overlay = cleaner.overlay(prior_llm_fact, rule_fact, **overlay_kwargs)
    else:
        overlay = {}
    if overlay:
        merged_fact, _, fields_added = cleaner.merge(
            copy.deepcopy(rule_fact),
            snap_ev,
            overlay,
            snap_ev,
            doc=doc,
        )
        if callable(cleaner.normalize_category):
            if cleaner.normalize_category(merged_fact) and "procurement_category" not in fields_added:
                fields_added.append("procurement_category")
        candidate_head = merged_fact if fields_added else rule_fact
    else:
        candidate_head = copy.deepcopy(rule_fact)
        if callable(cleaner.normalize_category):
            cleaner.normalize_category(candidate_head)
    return _normalize_facts_for_diff([candidate_head]) != _normalize_facts_for_diff([prior_llm_fact])


def _sanitize_llm_only_revision(
    conn: Connection,
    *,
    snap_id: str,
    src_id: str,
    src_key: str,
    rights_tags: list[str],
    doc: Document,
    head_row: Any,
    cleaner: packs.PackCleaner | None,
    attachments: tuple[Attachment, ...],
    unchanged_ver: str | None,
) -> tuple[bool, int, int]:
    """Re-verify an LLM-only snapshot when no deterministic rule extractor applies."""
    if (
        head_row is None
        or not str(head_row[1]).startswith("proc.llm-cleaner@")
        or head_row[3] == "suspect"
        or not isinstance(head_row[2], list)
        or len(head_row[2]) != 1
        or cleaner is None
        or not callable(cleaner.sanitize_llm_only)
    ):
        return False, 0, 0

    prior_fact = head_row[2][0]
    snap_ev = _load_snapshot_evidence(conn, snap_id)
    sanitized, pruned_ev, changed_fields = cleaner.sanitize_llm_only(
        prior_fact,
        doc=doc,
        llm_evidence=snap_ev,
    )
    if not changed_fields or _normalize_facts_for_diff([sanitized]) == _normalize_facts_for_diff([prior_fact]):
        if unchanged_ver:
            conn.execute(
                text("""
                    INSERT INTO evd_cleaning_runs (
                        snapshot_id, cleaner_version, status, run_mode, revision_id
                    )
                    VALUES (:sid, :ver, 'unchanged', 'prod', :rev_id)
                    ON CONFLICT (snapshot_id, cleaner_version) DO NOTHING
                """),
                {"sid": snap_id, "ver": unchanged_ver, "rev_id": head_row[0]},
            )
        return False, 0, 1
    if not cleaner.is_complete(sanitized):
        return False, 0, 0

    rev_warnings = list((sanitized.get("quality") or {}).get("warnings") or [])
    if any(part.required and part.status == "pending" for part in attachments):
        if not any(isinstance(w, dict) and w.get("code") == "REQUIRED_ATTACHMENT_PENDING" for w in rev_warnings):
            rev_warnings.append({"code": "REQUIRED_ATTACHMENT_PENDING", "message": "来源声明的必需附件待补采"})
    errors = validate_extraction(doc, [sanitized], pruned_ev, semantic_validator=cleaner.semantic_validator)
    q_status = quality_status(errors, rev_warnings, [sanitized])
    if errors or q_status == "suspect":
        return False, 0, 0

    head_ts = head_row[4]
    if head_ts.tzinfo is None:
        head_ts = head_ts.replace(tzinfo=timezone.utc)
    max_ts = conn.execute(
        text("SELECT MAX(created_at) FROM evd_extraction_revisions WHERE snapshot_id = :s"),
        {"s": snap_id},
    ).scalar_one_or_none()
    if max_ts is not None and max_ts.tzinfo is None:
        max_ts = max_ts.replace(tzinfo=timezone.utc)
    san_ts = max(
        datetime.now(timezone.utc),
        head_ts + timedelta(milliseconds=1),
        (max_ts + timedelta(milliseconds=1)) if max_ts is not None else head_ts + timedelta(milliseconds=1),
    )
    san_ver = _next_overlay_version(conn, snap_id)
    new_rev = _persist_cleaned_revision(
        conn,
        snapshot_id=snap_id,
        source_id=src_id,
        source_key=src_key,
        rights_tags=rights_tags,
        cleaner_version=san_ver,
        run_mode="prod",
        cleaner=cleaner,
        final_fact=sanitized,
        final_evidence=pruned_ev,
        q_status=q_status,
        rev_warnings=rev_warnings,
        fields_added=changed_fields,
        outcome=ProposalOutcome(candidate=None, status="ok", model="llm-sanitize"),
        created_at=san_ts,
    )
    if new_rev is None:
        return False, 0, 0
    return False, 1, 0


def reextract_rule_upgrades(
    database: db.Database,
    store: ObjectStore,
    pipeline: Pipeline,
    *,
    limit: int = 500,
    source_id: str | None = None,
    max_scan: int | None = None,
    include_unmatched: bool = True,
    only_if_changed: bool = True,
    notice_types: Sequence[str] | None = None,
    snapshot_ids: list[str] | tuple[str, ...] | None = None,
    packs_dir: str | Path | None = None,
) -> ReextractSummary:
    """阶段 0 确定性规则补跑（零 Token）：对现有最新快照中尚未运行当前规则版本的快照执行确定性提取。

    当 ``include_unmatched=False`` 时，仅扫描已有非 LLM（确定性规则）历史修订、需要升级到新版规则的快照，
    跳过 0 修订或仅含 ``proc.llm-cleaner@*`` 修订的历史无匹配快照；直接读取既有规范化文档并追加新修订，
    无需重抓原件、无需新建快照、消耗零 Token。若提供 ``packs_dir`` 且快照此前存在有效
    ``proc.llm-cleaner@*`` 修订，自动以零 Token 保留并重建其 ``method='model'`` 增强覆层。
    当 ``only_if_changed=True``（默认）时，若同族历史规则修订的规范语义值与当前规则完全一致，仅在
    ``evd_cleaning_runs`` 记录轻量级 ``unchanged`` 检查点，不写入重复修订或下游衍生版本。
    """
    summary = ReextractSummary()
    if limit <= 0 or not pipeline.extractors:
        return summary
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    if snapshot_ids is not None and not target_sids:
        return summary
    clean_notice_types = sorted({str(t).strip() for t in (notice_types or ()) if str(t).strip()})

    cleaner = packs.load_llm_cleaner(packs_dir) if packs_dir is not None else None
    if cleaner is not None and not callable(cleaner.overlay):
        cleaner = None

    current_refs = [pe.ref for pe in pipeline.extractors]
    scan_cap = max_scan if max_scan is not None else max(limit * 20, 5000)
    page_size = min(200, max(limit, 50))
    cursor_prio: int | None = None
    cursor_obs = None
    cursor_id: str | None = None

    with reqctx.use(reqctx.service(NAME)):
        while summary.reextracted < limit and summary.scanned < scan_cap:
            with database.tx() as conn:
                rows = conn.execute(
                    text("""
                        WITH latest AS (
                            SELECT s.id, s.source_id, s.source_key, s.document_ref,
                                   s.media_type, s.rights_tags, s.observed_at
                            FROM evd_snapshots s
                            WHERE CAST(:sids AS text[]) IS NOT NULL
                              AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                              AND s.id = ANY(CAST(:sids AS text[]))
                            UNION ALL
                            SELECT d.id, d.source_id, d.source_key, d.document_ref,
                                   d.media_type, d.rights_tags, d.observed_at
                            FROM (
                                SELECT DISTINCT ON (s.source_id, s.source_key)
                                    s.id, s.source_id, s.source_key, s.document_ref,
                                    s.media_type, s.rights_tags, s.observed_at
                                FROM evd_snapshots s
                                WHERE CAST(:sids AS text[]) IS NULL
                                  AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                                ORDER BY s.source_id, s.source_key, s.seq DESC
                            ) d
                        ),
                        pending AS (
                            SELECT l.id, l.source_id, l.source_key, l.document_ref, l.media_type,
                                   l.rights_tags, l.observed_at,
                                   CASE WHEN EXISTS (
                                       SELECT 1 FROM evd_extraction_revisions r0
                                       WHERE r0.snapshot_id = l.id
                                         AND r0.extractor NOT LIKE 'proc.llm-cleaner@%'
                                   ) THEN 0 ELSE 1 END AS prio
                            FROM latest l
                            WHERE (
                                (
                                    NOT EXISTS (
                                        SELECT 1 FROM evd_extraction_revisions r
                                        WHERE r.snapshot_id = l.id AND r.extractor = ANY(:refs)
                                    )
                                    AND (
                                        NOT :only_if_changed
                                        OR NOT EXISTS (
                                            SELECT 1 FROM evd_cleaning_runs cr
                                            WHERE cr.snapshot_id = l.id
                                              AND cr.cleaner_version = ANY(:refs)
                                              AND cr.status IN ('unchanged', 'skipped')
                                        )
                                    )
                                )
                                OR (
                                    :has_cleaner
                                    AND (CAST(:sids AS text[]) IS NOT NULL OR NOT :only_if_changed)
                                    AND EXISTS (
                                        SELECT 1 FROM (
                                            SELECT r_head.extractor
                                            FROM evd_extraction_revisions r_head
                                            WHERE r_head.snapshot_id = l.id
                                            ORDER BY r_head.created_at DESC, r_head.id DESC
                                            LIMIT 1
                                        ) rh
                                        WHERE rh.extractor LIKE 'proc.llm-cleaner@%'
                                    )
                                )
                            )
                              AND (
                                  :include_unmatched
                                  OR EXISTS (
                                      SELECT 1 FROM evd_extraction_revisions r0
                                      WHERE r0.snapshot_id = l.id
                                        AND r0.extractor NOT LIKE 'proc.llm-cleaner@%'
                                  )
                              )
                              AND (
                                  CAST(:ntypes AS text[]) IS NULL
                                  OR EXISTS (
                                      SELECT 1 FROM evd_extraction_revisions r_nt
                                      WHERE r_nt.snapshot_id = l.id
                                        AND (
                                            r_nt.extractor NOT LIKE 'proc.llm-cleaner@%'
                                            OR :include_unmatched
                                        )
                                        AND (r_nt.facts->0->>'notice_type') = ANY(CAST(:ntypes AS text[]))
                                  )
                                  OR (
                                      :include_unmatched
                                      AND NOT EXISTS (
                                          SELECT 1 FROM evd_extraction_revisions r_any
                                          WHERE r_any.snapshot_id = l.id
                                            AND r_any.extractor NOT LIKE 'proc.llm-cleaner@%'
                                      )
                                  )
                              )
                        )
                        SELECT id, source_id, source_key, document_ref, media_type, rights_tags, observed_at, prio
                        FROM pending
                        WHERE (
                            CAST(:c_prio AS integer) IS NULL
                            OR prio > CAST(:c_prio AS integer)
                            OR (prio = CAST(:c_prio AS integer) AND observed_at < CAST(:c_obs AS timestamptz))
                            OR (prio = CAST(:c_prio AS integer) AND observed_at = CAST(:c_obs AS timestamptz) AND id < CAST(:c_id AS text))
                        )
                        ORDER BY prio ASC, observed_at DESC, id DESC
                        LIMIT :page_size
                    """),
                    {
                        "source_id": source_id,
                        "sids": target_sids if snapshot_ids is not None else None,
                        "refs": current_refs,
                        "include_unmatched": include_unmatched,
                        "only_if_changed": only_if_changed,
                        "has_cleaner": cleaner is not None,
                        "ntypes": clean_notice_types if clean_notice_types else None,
                        "c_prio": cursor_prio,
                        "c_obs": cursor_obs,
                        "c_id": cursor_id,
                        "page_size": page_size,
                    },
                ).all()

            if not rows:
                break

            for snap_id, src_id, src_key, document_ref, media_type, rights_tags, observed_at, prio in rows:
                cursor_prio, cursor_obs, cursor_id = prio, observed_at, snap_id
                if summary.reextracted >= limit or summary.scanned >= scan_cap:
                    break
                summary.scanned += 1
                try:
                    raw_doc = store.get(document_ref, max_bytes=OBJECT_READ_MAX)
                    doc_dict = json.loads(raw_doc.decode("utf-8"))
                    doc_dict["snapshot_ref"] = snap_id
                    doc = Document(doc_dict)
                except Exception as exc:  # noqa: BLE001
                    log.warning("rule upgrade read failed snapshot=%s error=%s", snap_id, exc)
                    summary.errors += 1
                    continue

                tags = tuple(dict.fromkeys(str(t) for t in (rights_tags or []) if t))
                if not tags:
                    summary.skipped += 1
                    continue

                source = {"source_id": src_id, "source_url": doc_dict.get("source_url")}
                applicable = [pe for pe in pipeline.extractors if pe.extractor.applies(doc, source)]

                token = otel_context.attach(tracing.context_from(root_traceparent()))
                try:
                    def _apply_locked_tx(conn) -> tuple[bool, int, int]:
                        locked = bool(
                            conn.execute(
                                text("SELECT pg_try_advisory_xact_lock(hashtext('evd:reextract'), hashtext(:sid))"),
                                {"sid": snap_id},
                            ).scalar_one()
                        )
                        if not locked:
                            return True, 0, 0
                        created_local = 0
                        unchanged_local = 0
                        attachments = _load_attachments(conn, snap_id)
                        head_row = conn.execute(
                            text("""
                                SELECT id, extractor, facts, quality_status, created_at
                                FROM evd_extraction_revisions
                                WHERE snapshot_id = :s
                                ORDER BY created_at DESC, id DESC
                                LIMIT 1
                            """),
                            {"s": snap_id},
                        ).first()
                        head_is_llm = head_row is not None and str(head_row[1]).startswith("proc.llm-cleaner@")

                        if not applicable:
                            return _sanitize_llm_only_revision(
                                conn,
                                snap_id=snap_id,
                                src_id=src_id,
                                src_key=src_key,
                                rights_tags=list(tags),
                                doc=doc,
                                head_row=head_row,
                                cleaner=cleaner,
                                attachments=attachments,
                                unchanged_ver=current_refs[0] if current_refs else None,
                            )

                        art = Artifact(
                            source_id=src_id,
                            source_key=src_key,
                            media_type=media_type,
                            raw=b"",
                            rights_tags=tags,
                            observed_at=observed_at,
                            source_url=doc_dict.get("source_url"),
                            attachments=attachments,
                        )
                        last_rule_rev_id: str | None = None
                        existing_rule_rev_id: str | None = None
                        prior_llm_fact: dict | None = None
                        if cleaner is not None:
                            prior_row = conn.execute(
                                text("""
                                    SELECT facts, quality_status
                                    FROM evd_extraction_revisions
                                    WHERE snapshot_id = :s
                                      AND extractor LIKE 'proc.llm-cleaner@%'
                                    ORDER BY created_at DESC, id DESC
                                    LIMIT 1
                                """),
                                {"s": snap_id},
                            ).first()
                            if (
                                prior_row is not None
                                and prior_row[1] != "suspect"
                                and isinstance(prior_row[0], list)
                                and len(prior_row[0]) == 1
                            ):
                                prior_llm_fact = prior_row[0][0]
                        for pe in applicable:
                            exists_row = conn.execute(
                                text("""
                                    SELECT id, facts, quality_status
                                    FROM evd_extraction_revisions
                                    WHERE snapshot_id = :s AND extractor = :e
                                """),
                                {"s": snap_id, "e": pe.ref},
                            ).first()
                            if exists_row is not None:
                                if (
                                    head_is_llm
                                    and exists_row[2] != "suspect"
                                    and isinstance(exists_row[1], list)
                                    and len(exists_row[1]) == 1
                                ):
                                    existing_rule_rev_id = str(exists_row[0])
                                continue
                            if only_if_changed or clean_notice_types:
                                fam_prefix = pe.ref.split("@", 1)[0] + "@%"
                                prior_same_fam = conn.execute(
                                    text("""
                                        SELECT id, facts, quality_status
                                        FROM evd_extraction_revisions
                                        WHERE snapshot_id = :s AND extractor LIKE :fam
                                        ORDER BY created_at DESC, id DESC
                                        LIMIT 1
                                    """),
                                    {"s": snap_id, "fam": fam_prefix},
                                ).first()
                                eval_res, _, _, eval_status = pipeline._evaluate(doc, art, pe)
                                if clean_notice_types:
                                    eval_ntypes = {
                                        str(f.get("notice_type") or "").strip()
                                        for f in (eval_res.facts or ())
                                        if isinstance(f, dict)
                                    }
                                    if not (eval_ntypes & set(clean_notice_types)):
                                        continue
                                if (
                                    only_if_changed
                                    and prior_same_fam is not None
                                    and eval_status == prior_same_fam[2]
                                    and _normalize_facts_for_diff(eval_res.facts) == _normalize_facts_for_diff(prior_same_fam[1])
                                ):
                                    head_differs = (
                                        head_is_llm
                                        and prior_llm_fact is not None
                                        and cleaner is not None
                                        and eval_status != "suspect"
                                        and isinstance(eval_res.facts, list)
                                        and len(eval_res.facts) == 1
                                        and _preview_head_differs_from_llm(
                                            conn,
                                            snap_id=snap_id,
                                            doc=doc,
                                            rule_fact=eval_res.facts[0],
                                            prior_llm_fact=prior_llm_fact,
                                            cleaner=cleaner,
                                        )
                                    )
                                    if not head_differs:
                                        conn.execute(
                                            text("""
                                                INSERT INTO evd_cleaning_runs (
                                                    snapshot_id, cleaner_version, status, run_mode, revision_id
                                                )
                                                VALUES (:sid, :ver, 'unchanged', 'prod', :rev_id)
                                                ON CONFLICT (snapshot_id, cleaner_version) DO NOTHING
                                            """),
                                            {"sid": snap_id, "ver": pe.ref, "rev_id": prior_same_fam[0]},
                                        )
                                        unchanged_local += 1
                                        continue
                            rev_id = pipeline._extract(conn, doc, art, pe)
                            if rev_id is not None:
                                created_local += 1
                                last_rule_rev_id = rev_id
                        base_rule_rev_id = last_rule_rev_id or existing_rule_rev_id
                        overlay_handled = False
                        if (
                            base_rule_rev_id is not None
                            and prior_llm_fact is not None
                            and cleaner is not None
                            and (created_local > 0 or head_is_llm)
                        ):
                            rule_row = conn.execute(
                                text("SELECT facts, quality_status, created_at FROM evd_extraction_revisions WHERE id = :id"),
                                {"id": base_rule_rev_id},
                            ).first()
                            if (
                                rule_row is not None
                                and rule_row[1] != "suspect"
                                and isinstance(rule_row[0], list)
                                and len(rule_row[0]) == 1
                            ):
                                overlay_handled = True
                                rule_ts = rule_row[2]
                                if rule_ts.tzinfo is None:
                                    rule_ts = rule_ts.replace(tzinfo=timezone.utc)
                                head_ts = head_row[4] if head_row is not None else rule_ts
                                if head_ts.tzinfo is None:
                                    head_ts = head_ts.replace(tzinfo=timezone.utc)
                                overlay_ts = max(
                                    datetime.now(timezone.utc),
                                    rule_ts + timedelta(milliseconds=1),
                                    head_ts + timedelta(milliseconds=1),
                                )
                                overlay_ver = _next_overlay_version(conn, snap_id)
                                o_status, o_rev = _merge_and_persist_overlay(
                                    conn,
                                    snap_id=snap_id,
                                    src_id=src_id,
                                    src_key=src_key,
                                    rights_tags=list(tags),
                                    doc=doc,
                                    rule_fact=rule_row[0][0],
                                    llm_fact=prior_llm_fact,
                                    cleaner=cleaner,
                                    overlay_version=overlay_ver,
                                    attachments=attachments,
                                    created_at=overlay_ts,
                                )
                                if o_status == "restored" and o_rev is not None:
                                    created_local += 1
                                elif (
                                    o_status == "unchanged"
                                    and head_is_llm
                                    and _normalize_facts_for_diff(rule_row[0]) != _normalize_facts_for_diff([prior_llm_fact])
                                    and cleaner.is_complete(rule_row[0][0])
                                ):
                                    rule_fact0 = rule_row[0][0]
                                    snap_ev = _load_snapshot_evidence(conn, snap_id)
                                    used_refs = {ref for _, ref in evidence_links([rule_fact0])}
                                    pruned_ev = {k: v for k, v in snap_ev.items() if k in used_refs}
                                    rev_warnings = list((rule_fact0.get("quality") or {}).get("warnings") or [])
                                    if any(part.required and part.status == "pending" for part in attachments):
                                        if not any(isinstance(w, dict) and w.get("code") == "REQUIRED_ATTACHMENT_PENDING" for w in rev_warnings):
                                            rev_warnings.append({"code": "REQUIRED_ATTACHMENT_PENDING", "message": "来源声明的必需附件待补采"})
                                    r_errors = validate_extraction(doc, [rule_fact0], pruned_ev, semantic_validator=cleaner.semantic_validator)
                                    r_qstatus = quality_status(r_errors, rev_warnings, [rule_fact0])
                                    if not r_errors and r_qstatus != "suspect":
                                        pruned_rev = _persist_cleaned_revision(
                                            conn,
                                            snapshot_id=snap_id,
                                            source_id=src_id,
                                            source_key=src_key,
                                            rights_tags=list(tags),
                                            cleaner_version=overlay_ver,
                                            run_mode="prod",
                                            cleaner=cleaner,
                                            final_fact=rule_fact0,
                                            final_evidence=pruned_ev,
                                            q_status=r_qstatus,
                                            rev_warnings=rev_warnings,
                                            fields_added=["overlay_pruned"],
                                            outcome=ProposalOutcome(candidate=None, status="ok", model="overlay-prune"),
                                            created_at=overlay_ts,
                                        )
                                        if pruned_rev is not None:
                                            created_local += 1
                                elif head_is_llm and o_status == "unchanged" and created_local == 0:
                                    unchanged_local += 1
                        if not overlay_handled and head_is_llm and cleaner is not None:
                            _, san_created, san_unchanged = _sanitize_llm_only_revision(
                                conn,
                                snap_id=snap_id,
                                src_id=src_id,
                                src_key=src_key,
                                rights_tags=list(tags),
                                doc=doc,
                                head_row=head_row,
                                cleaner=cleaner,
                                attachments=attachments,
                                unchanged_ver=current_refs[0] if current_refs else None,
                            )
                            created_local += san_created
                            unchanged_local += san_unchanged
                        return False, created_local, unchanged_local

                    with database.tx() as conn:
                        lock_missed, created_here, unchanged_here = _apply_locked_tx(conn)
                    if lock_missed:
                        summary.skipped += 1
                    elif created_here > 0:
                        summary.reextracted += 1
                        summary.new_revisions += created_here
                    elif unchanged_here > 0:
                        summary.unchanged += 1
                    else:
                        summary.skipped += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("rule upgrade extract failed snapshot=%s error=%s", snap_id, exc)
                    summary.errors += 1
                finally:
                    otel_context.detach(token)

    return summary


def _daily_tokens_used(conn: Connection) -> int:
    val = conn.execute(
        text("""
            SELECT coalesce(sum(prompt_tokens + completion_tokens), 0)
            FROM evd_cleaning_runs
            WHERE cleaned_at >= date_trunc('day', now())
        """)
    ).scalar_one()
    return int(val)


def _normalize_selective_mode(selective: bool | str | None) -> str:
    if selective is False or selective is None:
        return "off"
    if selective is True:
        return "strict"
    if isinstance(selective, str) and selective in VALID_SELECTIVE_MODES:
        return selective
    raise ValueError(f"selective must be bool or one of {VALID_SELECTIVE_MODES}, got {selective!r}")


def _doc_block_chars(block: dict) -> int:
    if block.get("kind") == "table":
        return sum(
            len(str(cell.get("text") or ""))
            for row in (block.get("rows") or ())
            if isinstance(row, list)
            for cell in row
            if isinstance(cell, dict) and not cell.get("covered_by")
        )
    return len(str(block.get("text") or ""))


def _reserve_daily_budget(
    conn: Connection,
    *,
    daily_token_budget: int,
    snapshot_id: str,
    cleaner_version: str,
    owner_id: str,
    estimated_tokens: int = DEFAULT_ESTIMATED_TOKENS_PER_CALL,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    allow_partial: bool = False,
) -> tuple[str | None, int]:
    """Atomically reserve tokens for today's daily_token_budget under PG advisory xact lock."""
    conn.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "  hashtext('evd:daily-budget'),"
            "  (CURRENT_DATE - DATE '2000-01-01')::integer"
            ")"
        )
    )
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'released', settled_at = now()
            WHERE budget_day = CURRENT_DATE
              AND status = 'reserved'
              AND expires_at <= now()
        """)
    )
    used = _daily_tokens_used(conn)
    inflight = int(
        conn.execute(
            text("""
                SELECT coalesce(sum(reserved_tokens), 0)
                FROM evd_cleaning_budget_reservations
                WHERE budget_day = CURRENT_DATE
                  AND status = 'reserved'
                  AND expires_at > now()
            """)
        ).scalar_one()
    )
    need = max(1, int(estimated_tokens))
    remaining = int(daily_token_budget) - (used + inflight)
    if remaining <= 0:
        return None, 0
    if remaining < need:
        settled_today = int(
            conn.execute(
                text("""
                    SELECT count(*)
                    FROM evd_cleaning_budget_reservations
                    WHERE budget_day = CURRENT_DATE
                      AND status = 'settled'
                """)
            ).scalar_one()
        )
        if not (allow_partial and inflight == 0 and settled_today == 0):
            return None, 0
        reserve_amt = remaining
    else:
        reserve_amt = need
    reservation_id = f"bdg_{uuid.uuid4().hex[:26]}"
    conn.execute(
        text("""
            INSERT INTO evd_cleaning_budget_reservations (
                reservation_id, budget_day, snapshot_id, cleaner_version, owner_id,
                reserved_tokens, status, expires_at
            )
            VALUES (
                :rid, CURRENT_DATE, :sid, :ver, :owner,
                :amt, 'reserved', now() + make_interval(secs => :ttl)
            )
        """),
        {
            "rid": reservation_id,
            "sid": snapshot_id,
            "ver": cleaner_version,
            "owner": owner_id,
            "amt": reserve_amt,
            "ttl": max(30, int(ttl_seconds)),
        },
    )
    return reservation_id, reserve_amt


def _settle_daily_budget(conn: Connection, reservation_id: str | None, *, actual_tokens: int) -> None:
    if not reservation_id:
        return
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'settled',
                actual_tokens = :actual,
                settled_at = now()
            WHERE reservation_id = :rid
              AND status = 'reserved'
        """),
        {"rid": reservation_id, "actual": max(0, int(actual_tokens))},
    )


def _release_daily_budget(conn: Connection, reservation_id: str | None) -> None:
    if not reservation_id:
        return
    conn.execute(
        text("""
            UPDATE evd_cleaning_budget_reservations
            SET status = 'released',
                settled_at = now()
            WHERE reservation_id = :rid
              AND status = 'reserved'
        """),
        {"rid": reservation_id},
    )


def _invoke_proposer(
    proposer: Any,
    doc: Document,
    *,
    focus_keywords: tuple[str, ...] = (),
) -> ProposalOutcome:
    propose_fn = getattr(proposer, "propose_with_usage", None)
    if callable(propose_fn):
        try:
            sig = inspect.signature(propose_fn)
            accepts_focus = "focus_keywords" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_focus = False
        if accepts_focus:
            return propose_fn(doc, focus_keywords=focus_keywords)
        return propose_fn(doc)
    started = time.monotonic()
    try:
        candidate = proposer(doc)
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        if isinstance(candidate, dict):
            return ProposalOutcome(candidate=candidate, status="ok", model=getattr(proposer, "model", "custom"), latency_ms=latency_ms)
        return ProposalOutcome(
            candidate=None,
            status="error",
            model=getattr(proposer, "model", "custom"),
            latency_ms=latency_ms,
            error="empty_candidate",
        )
    except Exception as exc:  # noqa: BLE001
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return ProposalOutcome(
            candidate=None,
            status="error",
            model=getattr(proposer, "model", "custom"),
            latency_ms=latency_ms,
            error=_sanitize_exception_label(exc),
        )


def _release_lease(
    conn: Connection,
    *,
    snapshot_id: str,
    cleaner_version: str,
    owner_id: str,
) -> None:
    conn.execute(
        text("""
            DELETE FROM evd_cleaning_leases
            WHERE snapshot_id = :sid AND cleaner_version = :ver AND owner_id = :owner
        """),
        {"sid": snapshot_id, "ver": cleaner_version, "owner": owner_id},
    )


def _acquire_reextract_lock_and_check_rule_rev(
    conn: Connection,
    *,
    snapshot_id: str,
    cleaner_version: str,
    owner_id: str | None,
    verify_base_rev: bool,
    expected_base_rev_id: str | None,
) -> bool:
    locked = conn.execute(
        text("SELECT pg_try_advisory_xact_lock(hashtext('evd:reextract'), hashtext(:s))"),
        {"s": snapshot_id},
    ).scalar_one()
    if not locked:
        log.warning("clean persist skipped due to concurrent reextract lock snapshot=%s", snapshot_id)
        if owner_id is not None:
            _release_lease(conn, snapshot_id=snapshot_id, cleaner_version=cleaner_version, owner_id=owner_id)
        return False
    if verify_base_rev:
        latest_rule_rev = conn.execute(
            text("""
                SELECT id FROM evd_extraction_revisions
                WHERE snapshot_id = :s AND extractor NOT LIKE 'proc.llm-cleaner@%'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            """),
            {"s": snapshot_id},
        ).scalar_one_or_none()
        if latest_rule_rev != expected_base_rev_id:
            log.warning(
                "clean persist skipped due to drifted rule revision snapshot=%s expected=%s actual=%s",
                snapshot_id,
                expected_base_rev_id,
                latest_rule_rev,
            )
            if owner_id is not None:
                _release_lease(conn, snapshot_id=snapshot_id, cleaner_version=cleaner_version, owner_id=owner_id)
            return False
    return True


def _record_cleaning_run(
    conn: Connection,
    *,
    snapshot_id: str,
    cleaner_version: str,
    status: str,
    run_mode: str = "dev",
    revision_id: str | None = None,
    model: str | None = None,
    fields_added: list[str] | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    reasoning_tokens: int = 0,
    latency_ms: int = 0,
    error: str | None = None,
    rule_llm_diff: dict[str, Any] | None = None,
    verification_stats: dict[str, Any] | None = None,
    owner_id: str | None = None,
    verify_base_rev: bool = False,
    expected_base_rev_id: str | None = None,
    reservation_id: str | None = None,
) -> bool:
    if reservation_id:
        _settle_daily_budget(
            conn,
            reservation_id,
            actual_tokens=max(0, int(prompt_tokens)) + max(0, int(completion_tokens)),
        )
    if verify_base_rev and not _acquire_reextract_lock_and_check_rule_rev(
        conn,
        snapshot_id=snapshot_id,
        cleaner_version=cleaner_version,
        owner_id=owner_id,
        verify_base_rev=True,
        expected_base_rev_id=expected_base_rev_id,
    ):
        return False
    conn.execute(
        text("""
            INSERT INTO evd_cleaning_runs (
                snapshot_id, cleaner_version, status, run_mode, revision_id, model,
                fields_added, prompt_tokens, completion_tokens, reasoning_tokens, latency_ms, error,
                rule_llm_diff, verification_stats, cleaned_at
            )
            VALUES (
                :sid, :ver, :status, :mode, :rev_id, :model,
                CAST(:fields AS jsonb), :pt, :ct, :rt, :lat, :err,
                CAST(:diff AS jsonb), CAST(:vstats AS jsonb), now()
            )
            ON CONFLICT (snapshot_id, cleaner_version) DO UPDATE SET
                status = EXCLUDED.status,
                run_mode = EXCLUDED.run_mode,
                revision_id = EXCLUDED.revision_id,
                model = EXCLUDED.model,
                fields_added = EXCLUDED.fields_added,
                prompt_tokens = EXCLUDED.prompt_tokens,
                completion_tokens = EXCLUDED.completion_tokens,
                reasoning_tokens = EXCLUDED.reasoning_tokens,
                latency_ms = EXCLUDED.latency_ms,
                error = EXCLUDED.error,
                rule_llm_diff = EXCLUDED.rule_llm_diff,
                verification_stats = EXCLUDED.verification_stats,
                cleaned_at = now()
            WHERE evd_cleaning_runs.status = 'error'
        """),
        {
            "sid": snapshot_id,
            "ver": cleaner_version,
            "status": status,
            "mode": run_mode if run_mode in VALID_CLEAN_MODES else "dev",
            "rev_id": revision_id,
            "model": model,
            "fields": json.dumps(fields_added or [], ensure_ascii=False),
            "pt": max(0, int(prompt_tokens)),
            "ct": max(0, int(completion_tokens)),
            "rt": max(0, int(reasoning_tokens)),
            "lat": max(0, int(latency_ms)),
            "err": error[:300] if error else None,
            "diff": json.dumps(rule_llm_diff or {}, ensure_ascii=False),
            "vstats": json.dumps(verification_stats or {}, ensure_ascii=False),
        },
    )
    if owner_id is not None:
        _release_lease(conn, snapshot_id=snapshot_id, cleaner_version=cleaner_version, owner_id=owner_id)
    return True


def _emit_extraction_retracted(
    conn: Connection,
    *,
    snapshot_id: str,
    revision_id: str,
    source_id: str,
    source_key: str,
    pack_id: str,
    pack_version: str,
    reason_code: str,
) -> None:
    data = {
        "snapshot_ref": snapshot_id,
        "revision_ref": revision_id,
        "source_id": source_id,
        "source_key": source_key,
        "pack_id": pack_id,
        "pack_version": pack_version,
        "reason_code": reason_code,
    }
    payloads.validator(EXTRACTION_RETRACTED, {}).validate(data)
    writer.append(
        conn,
        outbox.Event(
            type=EXTRACTION_RETRACTED,
            subject=revision_id,
            partition_key=f"{source_id}|{source_key}",
            data=data,
        ),
    )


def _persist_non_procurement_supersession(
    conn: Connection,
    *,
    snapshot_id: str,
    cleaner_version: str,
    run_mode: str,
    cleaner: packs.PackCleaner,
    outcome: ProposalOutcome,
    source_id: str | None = None,
    source_key: str | None = None,
    reason_code: str = "non_procurement",
    owner_id: str | None = None,
    reservation_id: str | None = None,
) -> str | None:
    """Record a superseding suspect empty-facts revision and emit EXTRACTION_RETRACTED."""
    existing = conn.execute(
        text("SELECT id FROM evd_extraction_revisions WHERE snapshot_id = :s AND extractor = :e"),
        {"s": snapshot_id, "e": cleaner_version},
    ).scalar_one_or_none()
    if existing is not None:
        _record_cleaning_run(
            conn,
            snapshot_id=snapshot_id,
            cleaner_version=cleaner_version,
            status="non_procurement",
            run_mode=run_mode,
            revision_id=existing,
            model=outcome.model,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
            reasoning_tokens=outcome.reasoning_tokens,
            latency_ms=outcome.latency_ms,
            owner_id=owner_id,
            reservation_id=reservation_id,
        )
        return existing

    if source_id is None or source_key is None:
        srow = conn.execute(
            text("SELECT source_id, source_key FROM evd_snapshots WHERE id = :s"),
            {"s": snapshot_id},
        ).first()
        if srow is not None:
            source_id = source_id or str(srow[0])
            source_key = source_key or str(srow[1])

    revision_id = ids.new("exr")
    inserted_rev = conn.execute(
        text("""
            INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
            VALUES (:id, :s, :e, :pid, :pv, '[]'::jsonb, 'suspect', CAST(:w AS jsonb))
            ON CONFLICT (snapshot_id, extractor) DO NOTHING
            RETURNING id
        """),
        {
            "id": revision_id,
            "s": snapshot_id,
            "e": cleaner_version,
            "pid": cleaner.pack_id,
            "pv": cleaner.pack_version,
            "w": json.dumps([
                {
                    "code": "NON_PROCUREMENT_DOCUMENT",
                    "field_path": "",
                    "message": "模型判定历史纯LLM修订所属文档为非采购类页面",
                }
            ], ensure_ascii=False),
        },
    ).scalar_one_or_none()
    effective_rev = inserted_rev or conn.execute(
        text("SELECT id FROM evd_extraction_revisions WHERE snapshot_id = :s AND extractor = :e"),
        {"s": snapshot_id, "e": cleaner_version},
    ).scalar_one_or_none()
    if inserted_rev is not None and source_id and source_key:
        _emit_extraction_retracted(
            conn,
            snapshot_id=snapshot_id,
            revision_id=inserted_rev,
            source_id=source_id,
            source_key=source_key,
            pack_id=cleaner.pack_id,
            pack_version=cleaner.pack_version,
            reason_code=reason_code,
        )
    _record_cleaning_run(
        conn,
        snapshot_id=snapshot_id,
        cleaner_version=cleaner_version,
        status="non_procurement",
        run_mode=run_mode,
        revision_id=effective_rev,
        model=outcome.model,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        reasoning_tokens=outcome.reasoning_tokens,
        latency_ms=outcome.latency_ms,
        owner_id=owner_id,
        reservation_id=reservation_id,
    )
    return effective_rev


def _persist_cleaned_revision(
    conn: Connection,
    *,
    snapshot_id: str,
    source_id: str,
    source_key: str,
    rights_tags: list[str],
    cleaner_version: str,
    run_mode: str,
    cleaner: packs.PackCleaner,
    final_fact: dict,
    final_evidence: dict[str, dict],
    q_status: str,
    rev_warnings: list[dict],
    fields_added: list[str],
    outcome: ProposalOutcome,
    rule_llm_diff: dict[str, Any] | None = None,
    verification_stats: dict[str, Any] | None = None,
    owner_id: str | None = None,
    created_at: datetime | None = None,
    verify_base_rev: bool = False,
    expected_base_rev_id: str | None = None,
    reservation_id: str | None = None,
) -> str | None:
    if not _acquire_reextract_lock_and_check_rule_rev(
        conn,
        snapshot_id=snapshot_id,
        cleaner_version=cleaner_version,
        owner_id=owner_id,
        verify_base_rev=verify_base_rev,
        expected_base_rev_id=expected_base_rev_id,
    ):
        _settle_daily_budget(
            conn,
            reservation_id,
            actual_tokens=max(0, int(outcome.prompt_tokens)) + max(0, int(outcome.completion_tokens)),
        )
        return None

    existing = conn.execute(
        text("SELECT id FROM evd_extraction_revisions WHERE snapshot_id = :s AND extractor = :e"),
        {"s": snapshot_id, "e": cleaner_version},
    ).scalar_one_or_none()
    if existing is not None:
        _record_cleaning_run(
            conn,
            snapshot_id=snapshot_id,
            cleaner_version=cleaner_version,
            status="skipped",
            run_mode=run_mode,
            revision_id=existing,
            model=outcome.model,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
            reasoning_tokens=outcome.reasoning_tokens,
            latency_ms=outcome.latency_ms,
            error="revision_already_exists",
            rule_llm_diff=rule_llm_diff,
            verification_stats=verification_stats,
            owner_id=owner_id,
            reservation_id=reservation_id,
        )
        return None

    revision_id = ids.new("exr")
    if created_at is not None:
        insert_sql = text("""
            INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings, created_at)
            VALUES (:id, :s, :e, :pid, :pv, CAST(:f AS jsonb), :q, CAST(:w AS jsonb), :ts)
            ON CONFLICT (snapshot_id, extractor) DO NOTHING
            RETURNING id
        """)
    else:
        insert_sql = text("""
            INSERT INTO evd_extraction_revisions (id, snapshot_id, extractor, pack_id, pack_version, facts, quality_status, warnings)
            VALUES (:id, :s, :e, :pid, :pv, CAST(:f AS jsonb), :q, CAST(:w AS jsonb))
            ON CONFLICT (snapshot_id, extractor) DO NOTHING
            RETURNING id
        """)
    insert_params: dict[str, Any] = {
        "id": revision_id,
        "s": snapshot_id,
        "e": cleaner_version,
        "pid": cleaner.pack_id,
        "pv": cleaner.pack_version,
        "f": json.dumps([final_fact], ensure_ascii=False),
        "q": q_status,
        "w": json.dumps(rev_warnings, ensure_ascii=False),
    }
    if created_at is not None:
        insert_params["ts"] = created_at
    inserted_rev = conn.execute(insert_sql, insert_params).scalar_one_or_none()
    if inserted_rev is None:
        _settle_daily_budget(
            conn,
            reservation_id,
            actual_tokens=max(0, int(outcome.prompt_tokens)) + max(0, int(outcome.completion_tokens)),
        )
        if owner_id is not None:
            _release_lease(conn, snapshot_id=snapshot_id, cleaner_version=cleaner_version, owner_id=owner_id)
        return None
    for ref in final_evidence.values():
        stored = conn.execute(
            text("""
                INSERT INTO evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                VALUES (:id, :s, :p, CAST(:l AS jsonb), :q)
                ON CONFLICT (id) DO NOTHING RETURNING id
            """),
            {
                "id": ref["id"],
                "s": ref["snapshot_ref"],
                "p": ref["pipeline_version"],
                "l": json.dumps(ref["locator"], sort_keys=True),
                "q": ref["quote_hash"],
            },
        ).first()
        if stored is None:
            same = conn.execute(
                text("""
                    SELECT snapshot_id = :s AND pipeline_version = :p
                           AND locator = CAST(:l AS jsonb) AND quote_hash = :q
                    FROM evd_evidence_refs WHERE id = :id
                """),
                {
                    "id": ref["id"],
                    "s": ref["snapshot_ref"],
                    "p": ref["pipeline_version"],
                    "l": json.dumps(ref["locator"], sort_keys=True),
                    "q": ref["quote_hash"],
                },
            ).scalar_one()
            if not same:
                raise ValueError(f"证据引用冲突：{ref['id']}")

    writer.append(
        conn,
        outbox.Event(
            type=EXTRACTION_REVISED,
            subject=revision_id,
            partition_key=f"{source_id}|{source_key}",
            data={
                "snapshot_ref": snapshot_id,
                "revision_ref": revision_id,
                "rights_tags": list(rights_tags),
                "pack_id": cleaner.pack_id,
                "pack_version": cleaner.pack_version,
                "quality_status": q_status,
            },
        ),
    )
    _record_cleaning_run(
        conn,
        snapshot_id=snapshot_id,
        cleaner_version=cleaner_version,
        status="cleaned",
        run_mode=run_mode,
        revision_id=revision_id,
        model=outcome.model,
        fields_added=fields_added,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        reasoning_tokens=outcome.reasoning_tokens,
        latency_ms=outcome.latency_ms,
        rule_llm_diff=rule_llm_diff,
        verification_stats=verification_stats,
        owner_id=owner_id,
        reservation_id=reservation_id,
    )
    return revision_id


@dataclass
class _ItemOutcome:
    status: str  # cleaned | unchanged | non_procurement | skipped | error | budget_exhausted
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0
    revision_id: str | None = None
    fields_added: tuple[str, ...] = ()


def _claim_candidates(
    database: db.Database,
    *,
    limit: int,
    cleaner_version: str,
    retry_errors: bool,
    source_id: str | None,
    owner_id: str,
    lease_ttl_seconds: int,
    snapshot_ids: Sequence[str] | None = None,
) -> list[Any]:
    """Atomically claim up to `limit` eligible snapshots with distributed TTL leases."""
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    if snapshot_ids is not None and not target_sids:
        return []
    claimed: list[Any] = []
    claimed_set: set[str] = set()

    try:
        for _round in range(_MAX_CLAIM_ROUNDS):
            need = limit - len(claimed)
            if need <= 0:
                break
            with database.tx() as conn:
                rows = conn.execute(
                    text("""
                        WITH latest_snapshots AS (
                            SELECT DISTINCT ON (s.source_id, s.source_key)
                                s.id, s.source_id, s.source_key, s.seq, s.document_ref,
                                s.rights_tags, s.observed_at, s.body_sha256
                            FROM evd_snapshots s
                            WHERE (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                              AND (CAST(:snapshot_ids AS text[]) IS NULL OR s.id = ANY(CAST(:snapshot_ids AS text[])))
                            ORDER BY s.source_id, s.source_key, s.seq DESC
                        ),
                        latest_revisions AS (
                            SELECT DISTINCT ON (r.snapshot_id)
                                r.snapshot_id, r.id AS rev_id, r.extractor, r.facts, r.quality_status, r.warnings
                            FROM evd_extraction_revisions r
                            ORDER BY r.snapshot_id, r.created_at DESC, r.id DESC
                        ),
                        latest_rule_revisions AS (
                            SELECT DISTINCT ON (r.snapshot_id)
                                r.snapshot_id, r.id AS rule_rev_id, r.facts AS rule_facts,
                                r.quality_status AS rule_quality_status, r.warnings AS rule_warnings
                            FROM evd_extraction_revisions r
                            WHERE r.extractor NOT LIKE 'proc.llm-cleaner@%'
                            ORDER BY r.snapshot_id, r.created_at DESC, r.id DESC
                        )
                        SELECT
                            ls.id, ls.source_id, ls.source_key, ls.document_ref, ls.rights_tags,
                            lr.rev_id, lr.facts, lr.quality_status, lr.warnings,
                            CASE
                                WHEN ls.observed_at >= now() - interval '48 hours'
                                     AND (lr.rev_id IS NULL OR lr.extractor NOT LIKE 'proc.llm-cleaner@%')
                                     THEN 0
                                WHEN lr.rev_id IS NULL THEN 1
                                WHEN lr.quality_status = 'suspect'
                                     OR jsonb_typeof(lr.facts) <> 'array'
                                     OR jsonb_array_length(lr.facts) = 0 THEN 1
                                WHEN EXISTS (
                                    SELECT 1 FROM jsonb_array_elements(
                                        CASE WHEN jsonb_typeof(lr.warnings) = 'array' THEN lr.warnings ELSE '[]'::jsonb END
                                    ) w
                                    WHERE w->>'code' IN ('NO_RESULT', 'MISSING_KEY_FIELD')
                                ) THEN 2
                                WHEN lr.facts->0->>'notice_type' IN ('award', 'candidate')
                                     AND NOT COALESCE((lr.facts->0->>'result_details_pending')::boolean, false)
                                     AND NOT EXISTS (
                                         SELECT 1 FROM jsonb_array_elements(
                                             CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                         ) lot
                                         CROSS JOIN LATERAL jsonb_array_elements(
                                             CASE WHEN jsonb_typeof(lot->'bid_results') = 'array' THEN lot->'bid_results' ELSE '[]'::jsonb END
                                         ) br
                                         WHERE regexp_replace(COALESCE(br->'bidder'->>'name_raw', ''), '[\\s：:]+', '', 'g') <> ''
                                           AND regexp_replace(COALESCE(br->'bidder'->>'name_raw', ''), '[\\s：:]+', '', 'g') NOT IN (
                                               '名称', '投标人名称', '中标人名称', '中标单位', '中标单位名称',
                                               '中标供应商', '中标供应商名称', '供应商名称', '单位名称', '详见附件'
                                           )
                                     ) THEN 2
                                WHEN EXISTS (
                                    SELECT 1 FROM jsonb_array_elements(
                                        CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                    ) lot
                                    WHERE (lot->>'authorization_required') = 'true'
                                )
                                     AND (lr.extractor IS NULL OR lr.extractor !~ '^proc\\.llm-cleaner@(0\\.[89]|[1-9][0-9]*\\.)')
                                     THEN 2
                                WHEN EXISTS (
                                    SELECT 1 FROM jsonb_array_elements(
                                        CASE WHEN jsonb_typeof(lr.facts->0->'subject_categories') = 'array' THEN lr.facts->0->'subject_categories' ELSE '[]'::jsonb END
                                    ) sc
                                    WHERE sc->'category'->>'code' = 'medical_equipment'
                                )
                                     AND (lr.extractor IS NULL OR lr.extractor !~ '^proc\\.llm-cleaner@(0\\.[89]|[1-9][0-9]*\\.)')
                                     THEN 2
                                WHEN lr.facts->0->>'notice_type' = 'tender'
                                     AND (lr.facts->0->'title'->>'value') ~ '(更正|变更|延期|补充|修正|澄清|答疑)公告'
                                     AND (lr.extractor IS NULL OR lr.extractor !~ '^proc\\.llm-cleaner@(0\\.[89]|[1-9][0-9]*\\.)')
                                     THEN 2
                                WHEN lr.facts->0->'buyer' IS NULL
                                     OR lr.facts->0->'subject_categories' IS NULL
                                     OR (lr.facts->0->>'notice_type' IN ('tender', 'intent') AND lr.facts->0->'budget' IS NULL)
                                     THEN 3
                                WHEN lr.facts->0->>'notice_type' IN ('tender', 'negotiation', 'consultation', 'inquiry', 'framework', 'prequalification')
                                     AND (lr.facts->0->'decision_brief' IS NULL OR lr.facts->0->'semantic_tags' IS NULL OR lr.facts->0->'search_keywords' IS NULL)
                                     THEN 4
                                WHEN lr.facts->0->>'notice_type' IN ('award', 'candidate', 'intent', 'contract', 'single_source')
                                     AND (
                                         lr.facts->0->'decision_brief' IS NULL
                                         OR lr.facts->0->'semantic_tags' IS NULL
                                         OR lr.facts->0->'search_keywords' IS NULL
                                         OR lr.facts->0->'subject_categories' IS NULL
                                     )
                                     THEN 4
                                WHEN (lr.facts->0->'title'->>'value') ~ '(医疗|医院|磁共振|监护仪|呼吸机|实验室|信息化|安防|弱电|智能化|系统集成|运维|CT|超声|品牌|授权|华为|海康|迈瑞|西门子)'
                                     AND (lr.facts->0->'decision_brief' IS NULL OR lr.facts->0->'semantic_tags' IS NULL OR lr.facts->0->'search_keywords' IS NULL)
                                     THEN 4
                                WHEN lr.facts->0->'procurement_category' IS NULL
                                     OR lr.facts->0->'trading_system' IS NULL
                                     OR (
                                         lr.facts->0->>'notice_type' IN ('tender', 'negotiation', 'consultation', 'inquiry', 'framework', 'prequalification')
                                         AND NOT EXISTS (
                                             SELECT 1 FROM jsonb_array_elements(
                                                 CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                             ) lot
                                             WHERE (jsonb_typeof(lot->'items') = 'array' AND jsonb_array_length(lot->'items') > 0)
                                                OR (jsonb_typeof(lot->'requirements') = 'array' AND jsonb_array_length(lot->'requirements') > 0)
                                                OR (jsonb_typeof(lot->'conditions') = 'object' AND lot->'conditions' <> '{}'::jsonb)
                                         )
                                     )
                                     THEN 5
                                WHEN lr.facts->0->'decision_brief' IS NULL
                                     OR lr.facts->0->'semantic_tags' IS NULL
                                     OR lr.facts->0->'search_keywords' IS NULL
                                     THEN 6
                                ELSE 9
                            END AS priority,
                            lrule.rule_rev_id, lrule.rule_facts, lrule.rule_quality_status,
                            lr.extractor AS prior_extractor, lrule.rule_warnings
                        FROM latest_snapshots ls
                        LEFT JOIN latest_revisions lr ON lr.snapshot_id = ls.id
                        LEFT JOIN latest_rule_revisions lrule ON lrule.snapshot_id = ls.id
                        LEFT JOIN evd_cleaning_runs cr
                            ON cr.snapshot_id = ls.id AND cr.cleaner_version = :cleaner_version
                        WHERE (
                            cr.snapshot_id IS NULL
                            OR (:retry_errors AND cr.status = 'error')
                        )
                          AND (
                              CAST(:snapshot_ids AS text[]) IS NOT NULL
                              OR NOT (
                                  ls.body_sha256 IS NOT NULL
                                  AND EXISTS (
                                      SELECT 1 FROM evd_snapshots s_dup
                                      WHERE s_dup.source_id = ls.source_id
                                        AND s_dup.source_key <> ls.source_key
                                        AND s_dup.body_sha256 = ls.body_sha256
                                        AND (
                                            s_dup.observed_at < ls.observed_at
                                            OR (s_dup.observed_at = ls.observed_at AND s_dup.id < ls.id)
                                        )
                                  )
                              )
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM evd_extraction_revisions r2
                              WHERE r2.snapshot_id = ls.id AND r2.extractor = :cleaner_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM evd_cleaning_leases cl
                              WHERE cl.snapshot_id = ls.id
                                AND cl.cleaner_version = :cleaner_version
                                AND cl.expires_at > now()
                          )
                          AND (
                              CAST(:snapshot_ids AS text[]) IS NOT NULL
                              OR (
                                  COALESCE(lr.extractor, '') NOT LIKE '%+retract.%'
                                  AND NOT EXISTS (
                                      SELECT 1 FROM jsonb_array_elements(
                                          CASE WHEN jsonb_typeof(lr.warnings) = 'array' THEN lr.warnings ELSE '[]'::jsonb END
                                      ) w_np
                                      WHERE w_np->>'code' IN ('NON_PROCUREMENT_DOCUMENT', 'NON_PROCUREMENT_SUPERSEDED')
                                  )
                                  AND NOT EXISTS (
                                      SELECT 1 FROM evd_cleaning_runs cr_np
                                      WHERE cr_np.snapshot_id = ls.id
                                        AND cr_np.status = 'non_procurement'
                                  )
                              )
                          )
                          AND (
                              CAST(:snapshot_ids AS text[]) IS NOT NULL
                              OR lr.rev_id IS NULL
                              OR lr.quality_status = 'suspect'
                              OR jsonb_typeof(lr.facts) <> 'array'
                              OR jsonb_array_length(lr.facts) = 0
                              OR EXISTS (
                                  SELECT 1 FROM jsonb_array_elements(
                                      CASE WHEN jsonb_typeof(lr.warnings) = 'array' THEN lr.warnings ELSE '[]'::jsonb END
                                  ) w
                                  WHERE w->>'code' IN ('NO_RESULT', 'MISSING_KEY_FIELD')
                              )
                              OR (
                                  lr.facts->0->>'notice_type' IN ('award', 'candidate')
                                  AND NOT COALESCE((lr.facts->0->>'result_details_pending')::boolean, false)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM jsonb_array_elements(
                                          CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                      ) lot
                                      CROSS JOIN LATERAL jsonb_array_elements(
                                          CASE WHEN jsonb_typeof(lot->'bid_results') = 'array' THEN lot->'bid_results' ELSE '[]'::jsonb END
                                      ) br
                                      WHERE regexp_replace(COALESCE(br->'bidder'->>'name_raw', ''), '[\\s：:]+', '', 'g') <> ''
                                        AND regexp_replace(COALESCE(br->'bidder'->>'name_raw', ''), '[\\s：:]+', '', 'g') NOT IN (
                                            '名称', '投标人名称', '中标人名称', '中标单位', '中标单位名称',
                                            '中标供应商', '中标供应商名称', '供应商名称', '单位名称', '详见附件'
                                        )
                                  )
                              )
                              OR lr.facts->0->'buyer' IS NULL
                              OR lr.facts->0->'subject_categories' IS NULL
                              OR (lr.facts->0->>'notice_type' IN ('tender', 'intent') AND lr.facts->0->'budget' IS NULL)
                              OR lr.facts->0->'procurement_category' IS NULL
                              OR lr.facts->0->'trading_system' IS NULL
                              OR (
                                  lr.facts->0->>'notice_type' IN ('tender', 'negotiation', 'consultation', 'inquiry', 'framework', 'prequalification')
                                  AND NOT EXISTS (
                                      SELECT 1 FROM jsonb_array_elements(
                                          CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                      ) lot
                                      WHERE (jsonb_typeof(lot->'items') = 'array' AND jsonb_array_length(lot->'items') > 0)
                                         OR (jsonb_typeof(lot->'requirements') = 'array' AND jsonb_array_length(lot->'requirements') > 0)
                                         OR (jsonb_typeof(lot->'conditions') = 'object' AND lot->'conditions' <> '{}'::jsonb)
                                  )
                              )
                              OR (
                                  (lr.extractor IS NULL OR lr.extractor !~ '^proc\\.llm-cleaner@(0\\.[89]|[1-9][0-9]*\\.)')
                                  AND (
                                      EXISTS (
                                          SELECT 1 FROM jsonb_array_elements(
                                              CASE WHEN jsonb_typeof(lr.facts->0->'lots') = 'array' THEN lr.facts->0->'lots' ELSE '[]'::jsonb END
                                          ) lot
                                          WHERE (lot->>'authorization_required') = 'true'
                                      )
                                      OR EXISTS (
                                          SELECT 1 FROM jsonb_array_elements(
                                              CASE WHEN jsonb_typeof(lr.facts->0->'subject_categories') = 'array' THEN lr.facts->0->'subject_categories' ELSE '[]'::jsonb END
                                          ) sc
                                          WHERE sc->'category'->>'code' = 'medical_equipment'
                                      )
                                      OR (
                                          lr.facts->0->>'notice_type' = 'tender'
                                          AND (lr.facts->0->'title'->>'value') ~ '(更正|变更|延期|补充|修正|澄清|答疑)公告'
                                      )
                                  )
                              )
                              OR lr.facts->0->'decision_brief' IS NULL
                              OR lr.facts->0->'semantic_tags' IS NULL
                              OR lr.facts->0->'search_keywords' IS NULL
                          )
                        ORDER BY priority ASC, ls.observed_at DESC, ls.id DESC
                        LIMIT :need
                    """),
                    {
                        "source_id": source_id,
                        "snapshot_ids": target_sids or None,
                        "cleaner_version": cleaner_version,
                        "retry_errors": bool(retry_errors),
                        "need": need,
                    },
                ).all()
                if not rows:
                    break

                sorted_ids = sorted(str(r[0]) for r in rows if str(r[0]) not in claimed_set)
                if not sorted_ids:
                    break

                won_rows = conn.execute(
                    text("""
                        INSERT INTO evd_cleaning_leases (snapshot_id, cleaner_version, owner_id, claimed_at, expires_at)
                        SELECT s_id, :ver, :owner, now(), now() + make_interval(secs => :ttl)
                        FROM unnest(CAST(:sids AS text[])) AS s_id
                        WHERE NOT EXISTS (
                            SELECT 1 FROM evd_extraction_revisions r2
                            WHERE r2.snapshot_id = s_id AND r2.extractor = :ver
                        )
                          AND NOT EXISTS (
                            SELECT 1 FROM evd_cleaning_runs cr
                            WHERE cr.snapshot_id = s_id
                              AND cr.cleaner_version = :ver
                              AND NOT (:retry_errors AND cr.status = 'error')
                        )
                        ON CONFLICT (snapshot_id, cleaner_version) DO UPDATE
                            SET owner_id = EXCLUDED.owner_id,
                                claimed_at = EXCLUDED.claimed_at,
                                expires_at = EXCLUDED.expires_at
                            WHERE evd_cleaning_leases.expires_at <= now()
                        RETURNING snapshot_id
                    """),
                    {
                        "ver": cleaner_version,
                        "owner": owner_id,
                        "ttl": int(lease_ttl_seconds),
                        "sids": sorted_ids,
                        "retry_errors": bool(retry_errors),
                    },
                ).scalars().all()
                won = set(won_rows)

            for row in rows:
                sid = str(row[0])
                if sid in won and sid not in claimed_set:
                    claimed_set.add(sid)
                    claimed.append(row)

            if len(rows) < need:
                break
    except Exception:
        if claimed_set:
            try:
                _release_remaining_leases(
                    database,
                    snapshot_ids=sorted(claimed_set),
                    cleaner_version=cleaner_version,
                    owner_id=owner_id,
                )
            except Exception as rel_exc:  # noqa: BLE001
                log.warning("failed releasing partial cleaning leases owner=%s error=%s", owner_id, rel_exc)
        raise

    return claimed


def _release_remaining_leases(
    database: db.Database,
    *,
    snapshot_ids: list[str],
    cleaner_version: str,
    owner_id: str,
) -> None:
    if not snapshot_ids:
        return
    with database.tx() as conn:
        conn.execute(
            text("""
                DELETE FROM evd_cleaning_leases
                WHERE cleaner_version = :ver
                  AND owner_id = :owner
                  AND snapshot_id = ANY(CAST(:sids AS text[]))
            """),
            {"ver": cleaner_version, "owner": owner_id, "sids": snapshot_ids},
        )


def _process_candidate(
    row: Any,
    *,
    database: db.Database,
    store: ObjectStore,
    cleaner: packs.PackCleaner,
    proposer: Callable[[Document], dict | None] | Any,
    cleaner_version: str,
    run_mode: str,
    owner_id: str,
    daily_token_budget: int | None,
    budget_lock: threading.Lock,
    budget_stop: threading.Event,
    lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    selective: bool | str = False,
    batch_reserved_count: list[int] | None = None,
) -> _ItemOutcome:
    with reqctx.use(reqctx.service(NAME)):
        snap_id, src_id, src_key, document_ref, rights_tags, rev_id, facts, rev_q, _rev_w, _prio = row[:10]
        rule_rev_id = row[10] if len(row) > 10 else rev_id
        rule_facts = row[11] if len(row) > 11 else facts
        rule_q = row[12] if len(row) > 12 else rev_q
        rule_warnings = row[14] if len(row) > 14 else _rev_w
        base_warnings = rule_warnings if rule_rev_id is not None else (_rev_w or [])
        prior_has_public_rev = (
            rev_id is not None and rev_q != "suspect" and isinstance(facts, list) and len(facts) > 0
        )
        if daily_token_budget is not None and daily_token_budget >= 0 and budget_stop.is_set():
            with database.tx() as conn:
                _release_lease(conn, snapshot_id=snap_id, cleaner_version=cleaner_version, owner_id=owner_id)
            return _ItemOutcome(status="budget_exhausted")

        # 1. Load normalized Document from immutable object store (outside DB tx, bounded read).
        try:
            raw_doc = store.get(document_ref, max_bytes=OBJECT_READ_MAX)
            doc_dict = json.loads(raw_doc.decode("utf-8"))
            doc_dict["snapshot_ref"] = snap_id
            doc = Document(doc_dict)
        except Exception as exc:  # noqa: BLE001
            with database.tx() as conn:
                _record_cleaning_run(
                    conn,
                    snapshot_id=snap_id,
                    cleaner_version=cleaner_version,
                    status="error",
                    run_mode=run_mode,
                    error=f"document_read_failed: {type(exc).__name__}",
                    owner_id=owner_id,
                )
            return _ItemOutcome(status="error")

        # 2. Load snapshot attachment receipts & base deterministic rule fact/evidence if single-fact rule revision exists.
        base_fact: dict | None = None
        base_evidence: dict[str, dict] = {}
        if rule_rev_id is not None and rule_q != "suspect" and isinstance(rule_facts, list) and len(rule_facts) > 1:
            with database.tx() as conn:
                _record_cleaning_run(
                    conn,
                    snapshot_id=snap_id,
                    cleaner_version=cleaner_version,
                    status="skipped",
                    run_mode=run_mode,
                    error="multi_fact_snapshot",
                    owner_id=owner_id,
                )
            return _ItemOutcome(status="skipped")
        with database.tx() as conn:
            attachments = _load_attachments(conn, snap_id)
            if rule_rev_id is not None and rule_q != "suspect" and isinstance(rule_facts, list) and len(rule_facts) == 1:
                base_fact = rule_facts[0]
                base_evidence = _load_snapshot_evidence(conn, snap_id)

        diagnose_fn = getattr(cleaner, "diagnose_gap", None)
        gap_diag = (
            diagnose_fn(
                doc,
                base_fact,
                base_warnings=base_warnings if isinstance(base_warnings, list) else (),
                attachments=attachments,
            )
            if callable(diagnose_fn)
            else None
        )
        focus_keywords = tuple(gap_diag.get("focus_keywords") or ()) if isinstance(gap_diag, dict) else ()
        selective_mode = _normalize_selective_mode(selective)
        diag_name = str(gap_diag.get("diagnosis") or "") if isinstance(gap_diag, dict) else ""
        should_skip = False
        if isinstance(gap_diag, dict):
            if selective_mode == "strict":
                should_skip = not gap_diag.get("should_invoke_llm", True)
            elif selective_mode == "waste-only":
                should_skip = diag_name in ("scanned_no_text", "attachment_pending")
        if should_skip:
            with database.tx() as conn:
                _record_cleaning_run(
                    conn,
                    snapshot_id=snap_id,
                    cleaner_version=cleaner_version,
                    status="skipped",
                    run_mode=run_mode,
                    error=f"selective_skip:{gap_diag.get('diagnosis')}:{gap_diag.get('action')}",
                    verification_stats={"gap_diagnosis": gap_diag},
                    owner_id=owner_id,
                )
            return _ItemOutcome(status="skipped")

        reservation_id: str | None = None
        if daily_token_budget is not None and daily_token_budget >= 0:
            doc_chars = sum(_doc_block_chars(b) for b in doc.blocks if isinstance(b, dict))
            est_tokens = max(500, min(DEFAULT_ESTIMATED_TOKENS_PER_CALL, doc_chars // 2 + 1200))
            with budget_lock:
                if budget_stop.is_set():
                    with database.tx() as conn:
                        _release_lease(conn, snapshot_id=snap_id, cleaner_version=cleaner_version, owner_id=owner_id)
                    return _ItemOutcome(status="budget_exhausted")
                allow_partial = batch_reserved_count is None or batch_reserved_count[0] == 0
                with database.tx() as conn:
                    reservation_id, _ = _reserve_daily_budget(
                        conn,
                        daily_token_budget=daily_token_budget,
                        snapshot_id=snap_id,
                        cleaner_version=cleaner_version,
                        owner_id=owner_id,
                        estimated_tokens=est_tokens,
                        ttl_seconds=lease_ttl_seconds,
                        allow_partial=allow_partial,
                    )
                    if reservation_id is None:
                        budget_stop.set()
                        _release_lease(conn, snapshot_id=snap_id, cleaner_version=cleaner_version, owner_id=owner_id)
                        return _ItemOutcome(status="budget_exhausted")
                    if batch_reserved_count is not None:
                        batch_reserved_count[0] += 1

        # 3. Call LLM proposer OUTSIDE any DB transaction (atomic reservation committed above).
        try:
            outcome = _invoke_proposer(proposer, doc, focus_keywords=focus_keywords)
            usage_kwargs = {
                "prompt_tokens": outcome.prompt_tokens,
                "completion_tokens": outcome.completion_tokens,
                "reasoning_tokens": outcome.reasoning_tokens,
                "latency_ms": outcome.latency_ms,
            }

            if outcome.status != "ok" or outcome.candidate is None:
                with database.tx() as conn:
                    _record_cleaning_run(
                        conn,
                        snapshot_id=snap_id,
                        cleaner_version=cleaner_version,
                        status="error",
                        run_mode=run_mode,
                        model=outcome.model,
                        prompt_tokens=outcome.prompt_tokens,
                        completion_tokens=outcome.completion_tokens,
                        reasoning_tokens=outcome.reasoning_tokens,
                        latency_ms=outcome.latency_ms,
                        error=outcome.error or "proposer_failed",
                        owner_id=owner_id,
                        reservation_id=reservation_id,
                    )
                reservation_id = None
                return _ItemOutcome(status="error", **usage_kwargs)

            is_non_proc = (
                outcome.candidate.get("non_procurement") is True
                or outcome.candidate.get("is_procurement_notice") is False
            )
            if is_non_proc and base_fact is None:
                with database.tx() as conn:
                    if prior_has_public_rev:
                        _persist_non_procurement_supersession(
                            conn,
                            snapshot_id=snap_id,
                            cleaner_version=cleaner_version,
                            run_mode=run_mode,
                            cleaner=cleaner,
                            outcome=outcome,
                            source_id=src_id,
                            source_key=src_key,
                            owner_id=owner_id,
                            reservation_id=reservation_id,
                        )
                    else:
                        _record_cleaning_run(
                            conn,
                            snapshot_id=snap_id,
                            cleaner_version=cleaner_version,
                            status="non_procurement",
                            run_mode=run_mode,
                            model=outcome.model,
                            prompt_tokens=outcome.prompt_tokens,
                            completion_tokens=outcome.completion_tokens,
                            reasoning_tokens=outcome.reasoning_tokens,
                            latency_ms=outcome.latency_ms,
                            owner_id=owner_id,
                            reservation_id=reservation_id,
                        )
                reservation_id = None
                return _ItemOutcome(status="non_procurement", **usage_kwargs)

            # 4. Deterministic verbatim verification & safe merge (no DB lock held).
            ectx = ExtractionContext(doc, cleaner_version, region_resolver=resolve_region)
            result = cleaner.verify(
                doc,
                ectx,
                outcome.candidate,
                base_fact=base_fact,
                base_evidence=base_evidence,
            )

            if not result.facts:
                with database.tx() as conn:
                    recorded = _record_cleaning_run(
                        conn,
                        snapshot_id=snap_id,
                        cleaner_version=cleaner_version,
                        status="unchanged",
                        run_mode=run_mode,
                        model=outcome.model,
                        prompt_tokens=outcome.prompt_tokens,
                        completion_tokens=outcome.completion_tokens,
                        reasoning_tokens=outcome.reasoning_tokens,
                        latency_ms=outcome.latency_ms,
                        owner_id=owner_id,
                        verify_base_rev=True,
                        expected_base_rev_id=rule_rev_id,
                        reservation_id=reservation_id,
                    )
                reservation_id = None
                return _ItemOutcome(status=("unchanged" if recorded else "skipped"), **usage_kwargs)

            rule_llm_diff = (
                cleaner.diff(base_fact, result.facts[0], raw_candidate=outcome.candidate)
                if callable(getattr(cleaner, "diff", None))
                else {}
            )
            tier_stats = (
                cleaner.tier_stats(result.facts[0], result.warnings)
                if callable(getattr(cleaner, "tier_stats", None))
                else {}
            )
            if isinstance(gap_diag, dict):
                tier_stats = {**tier_stats, "gap_diagnosis": gap_diag}

            if base_fact is None:
                final_fact = result.facts[0]
                final_evidence = ectx.evidence
                fields_added = sorted(
                    k for k in final_fact.keys() if k not in ("lots", "quality")
                )
                if any(isinstance(lot, dict) and lot.get("bid_results") for lot in final_fact.get("lots", [])):
                    fields_added.append("lots.bid_results")
                rev_warnings = list(result.warnings)
            else:
                final_fact, final_evidence, fields_added = cleaner.merge(
                    base_fact,
                    base_evidence,
                    result.facts[0],
                    ectx.evidence,
                    doc=doc,
                )
                if not fields_added:
                    with database.tx() as conn:
                        recorded = _record_cleaning_run(
                            conn,
                            snapshot_id=snap_id,
                            cleaner_version=cleaner_version,
                            status="unchanged",
                            run_mode=run_mode,
                            model=outcome.model,
                            prompt_tokens=outcome.prompt_tokens,
                            completion_tokens=outcome.completion_tokens,
                            reasoning_tokens=outcome.reasoning_tokens,
                            latency_ms=outcome.latency_ms,
                            rule_llm_diff=rule_llm_diff,
                            verification_stats=tier_stats,
                            owner_id=owner_id,
                            verify_base_rev=True,
                            expected_base_rev_id=rule_rev_id,
                            reservation_id=reservation_id,
                        )
                    reservation_id = None
                    return _ItemOutcome(status=("unchanged" if recorded else "skipped"), **usage_kwargs)
                rev_warnings = list((final_fact.get("quality") or {}).get("warnings") or [])

            if not cleaner.is_complete(final_fact):
                with database.tx() as conn:
                    recorded = _record_cleaning_run(
                        conn,
                        snapshot_id=snap_id,
                        cleaner_version=cleaner_version,
                        status="unchanged",
                        run_mode=run_mode,
                        model=outcome.model,
                        prompt_tokens=outcome.prompt_tokens,
                        completion_tokens=outcome.completion_tokens,
                        reasoning_tokens=outcome.reasoning_tokens,
                        latency_ms=outcome.latency_ms,
                        error="incomplete_notice_fact",
                        rule_llm_diff=rule_llm_diff,
                        verification_stats=tier_stats,
                        owner_id=owner_id,
                        verify_base_rev=True,
                        expected_base_rev_id=rule_rev_id,
                        reservation_id=reservation_id,
                    )
                reservation_id = None
                return _ItemOutcome(status=("unchanged" if recorded else "skipped"), **usage_kwargs)

            if any(part.required and part.status == "pending" for part in attachments):
                if not any(isinstance(w, dict) and w.get("code") == "REQUIRED_ATTACHMENT_PENDING" for w in rev_warnings):
                    rev_warnings.append({"code": "REQUIRED_ATTACHMENT_PENDING", "message": "来源声明的必需附件待补采"})

            errors = validate_extraction(
                doc, [final_fact], final_evidence, semantic_validator=cleaner.semantic_validator
            )
            q_status = quality_status(errors, rev_warnings, [final_fact])
            if errors or q_status == "suspect":
                with database.tx() as conn:
                    recorded = _record_cleaning_run(
                        conn,
                        snapshot_id=snap_id,
                        cleaner_version=cleaner_version,
                        status="error",
                        run_mode=run_mode,
                        model=outcome.model,
                        prompt_tokens=outcome.prompt_tokens,
                        completion_tokens=outcome.completion_tokens,
                        reasoning_tokens=outcome.reasoning_tokens,
                        latency_ms=outcome.latency_ms,
                        error="validation_failed: " + "; ".join(errors[:3]),
                        rule_llm_diff=rule_llm_diff,
                        verification_stats=tier_stats,
                        owner_id=owner_id,
                        verify_base_rev=True,
                        expected_base_rev_id=rule_rev_id,
                        reservation_id=reservation_id,
                    )
                reservation_id = None
                return _ItemOutcome(status=("error" if recorded else "skipped"), **usage_kwargs)

            # 5. Persist revision + evidence refs + outbox event + cleaning run atomically (releasing lease).
            token = otel_context.attach(tracing.context_from(root_traceparent()))
            try:
                with database.tx() as conn:
                    new_rev = _persist_cleaned_revision(
                        conn,
                        snapshot_id=snap_id,
                        source_id=src_id,
                        source_key=src_key,
                        rights_tags=list(rights_tags or []),
                        cleaner_version=cleaner_version,
                        run_mode=run_mode,
                        cleaner=cleaner,
                        final_fact=final_fact,
                        final_evidence=final_evidence,
                        q_status=q_status,
                        rev_warnings=rev_warnings,
                        fields_added=fields_added,
                        outcome=outcome,
                        rule_llm_diff=rule_llm_diff,
                        verification_stats=tier_stats,
                        owner_id=owner_id,
                        verify_base_rev=True,
                        expected_base_rev_id=rule_rev_id,
                        reservation_id=reservation_id,
                    )
                reservation_id = None
                if new_rev is None:
                    return _ItemOutcome(status="skipped", **usage_kwargs)
                return _ItemOutcome(
                    status="cleaned",
                    revision_id=new_rev,
                    fields_added=tuple(fields_added),
                    **usage_kwargs,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("clean persist failed snapshot=%s error=%s", snap_id, exc)
                try:
                    with database.tx() as err_conn:
                        _record_cleaning_run(
                            err_conn,
                            snapshot_id=snap_id,
                            cleaner_version=cleaner_version,
                            status="error",
                            run_mode=run_mode,
                            model=outcome.model,
                            prompt_tokens=outcome.prompt_tokens,
                            completion_tokens=outcome.completion_tokens,
                            reasoning_tokens=outcome.reasoning_tokens,
                            latency_ms=outcome.latency_ms,
                            error=f"persist_failed: {type(exc).__name__}",
                            rule_llm_diff=rule_llm_diff,
                            verification_stats=tier_stats,
                            owner_id=owner_id,
                            reservation_id=reservation_id,
                        )
                    reservation_id = None
                except Exception as rec_exc:  # noqa: BLE001
                    log.warning("clean error recording failed snapshot=%s error=%s", snap_id, rec_exc)
                return _ItemOutcome(status="error", **usage_kwargs)
            finally:
                otel_context.detach(token)
        finally:
            if reservation_id is not None:
                try:
                    with database.tx() as rel_conn:
                        _release_daily_budget(rel_conn, reservation_id)
                except Exception as rel_exc:  # noqa: BLE001
                    log.warning("budget reservation release failed id=%s error=%s", reservation_id, rel_exc)


def _merge_item_outcome(summary: CleaningSummary, field_counter: Counter[str], item: _ItemOutcome) -> None:
    if item.status == "budget_exhausted":
        summary.budget_exhausted = True
        return
    summary.scanned += 1
    summary.prompt_tokens += item.prompt_tokens
    summary.completion_tokens += item.completion_tokens
    summary.reasoning_tokens += item.reasoning_tokens
    summary.total_latency_ms += item.latency_ms
    if item.status == "cleaned":
        summary.cleaned += 1
        if item.revision_id is not None:
            summary.revisions.append(item.revision_id)
        for f in item.fields_added:
            field_counter[f] += 1
    elif item.status == "unchanged":
        summary.unchanged += 1
    elif item.status == "non_procurement":
        summary.non_procurement += 1
    elif item.status == "skipped":
        summary.skipped += 1
    else:
        summary.errors += 1


def clean_snapshots_with_llm(
    database: db.Database,
    store: ObjectStore,
    packs_dir: str | Path,
    proposer: Callable[[Document], dict | None] | Any,
    *,
    limit: int = 25,
    cleaner_version: str = DEFAULT_CLEANER_VERSION,
    mode: str = "dev",
    retry_errors: bool = False,
    source_id: str | None = None,
    daily_token_budget: int | None = None,
    workers: int = DEFAULT_CLEANER_WORKERS,
    lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    owner_id: str | None = None,
    selective: bool | str = False,
    snapshot_ids: Sequence[str] | None = None,
) -> CleaningSummary:
    """阶段 B：分布式租约抢占待清洗快照 → 单次全量 LLM 提取 → 逐字核验 → 安全合并 → 落库修订与计量日志。"""
    if mode not in VALID_CLEAN_MODES:
        raise ValueError(f"mode must be one of {VALID_CLEAN_MODES}, got {mode!r}")
    selective_mode = _normalize_selective_mode(selective)
    if type(workers) is not int or not (1 <= workers <= MAX_CLEANER_WORKERS):
        raise ValueError(f"workers must be an integer in 1..{MAX_CLEANER_WORKERS}")
    if type(lease_ttl_seconds) is not int or not (MIN_LEASE_TTL_SECONDS <= lease_ttl_seconds <= MAX_LEASE_TTL_SECONDS):
        raise ValueError(f"lease_ttl_seconds must be an integer in {MIN_LEASE_TTL_SECONDS}..{MAX_LEASE_TTL_SECONDS}")

    summary = CleaningSummary()
    if limit <= 0:
        return summary

    cleaner = packs.load_llm_cleaner(packs_dir)
    if cleaner is None:
        raise RuntimeError(f"未在 {packs_dir} 中发现可用的信息领域包 LLM 清洗器")

    field_counter: Counter[str] = Counter()
    lease_owner = owner_id.strip() if isinstance(owner_id, str) and owner_id.strip() else f"cleaner-{uuid.uuid4().hex[:16]}"

    with reqctx.use(reqctx.service(NAME)):
        if daily_token_budget is not None and daily_token_budget >= 0:
            with database.tx() as conn:
                inflight_res = int(
                    conn.execute(
                        text("""
                            SELECT coalesce(sum(reserved_tokens), 0)
                            FROM evd_cleaning_budget_reservations
                            WHERE budget_day = CURRENT_DATE
                              AND status = 'reserved'
                              AND expires_at > now()
                        """)
                    ).scalar_one()
                )
                if _daily_tokens_used(conn) + inflight_res >= daily_token_budget:
                    summary.budget_exhausted = True
                    return summary

        candidates = _claim_candidates(
            database,
            limit=limit,
            cleaner_version=cleaner_version,
            retry_errors=retry_errors,
            source_id=source_id,
            owner_id=lease_owner,
            lease_ttl_seconds=lease_ttl_seconds,
            snapshot_ids=snapshot_ids,
        )
        if not candidates:
            return summary

        claimed_ids = [str(r[0]) for r in candidates]
        budget_lock = threading.Lock()
        budget_stop = threading.Event()
        batch_reserved_count = [0]

        try:
            if workers == 1 or len(candidates) == 1:
                for row in candidates:
                    item = _process_candidate(
                        row,
                        database=database,
                        store=store,
                        cleaner=cleaner,
                        proposer=proposer,
                        cleaner_version=cleaner_version,
                        run_mode=mode,
                        owner_id=lease_owner,
                        daily_token_budget=daily_token_budget,
                        budget_lock=budget_lock,
                        budget_stop=budget_stop,
                        lease_ttl_seconds=lease_ttl_seconds,
                        selective=selective_mode,
                        batch_reserved_count=batch_reserved_count,
                    )
                    _merge_item_outcome(summary, field_counter, item)
                    if item.status == "budget_exhausted":
                        break
            else:
                queue = deque(candidates)
                queue_lock = threading.Lock()
                summary_lock = threading.Lock()

                def _worker_loop() -> None:
                    while not budget_stop.is_set():
                        with queue_lock:
                            if not queue:
                                return
                            row = queue.popleft()
                        item = _process_candidate(
                            row,
                            database=database,
                            store=store,
                            cleaner=cleaner,
                            proposer=proposer,
                            cleaner_version=cleaner_version,
                            run_mode=mode,
                            owner_id=lease_owner,
                            daily_token_budget=daily_token_budget,
                            budget_lock=budget_lock,
                            budget_stop=budget_stop,
                            lease_ttl_seconds=lease_ttl_seconds,
                            selective=selective_mode,
                            batch_reserved_count=batch_reserved_count,
                        )
                        with summary_lock:
                            _merge_item_outcome(summary, field_counter, item)
                        if item.status == "budget_exhausted":
                            return

                pool_workers = min(workers, len(candidates))
                with ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix="mq-clean") as executor:
                    futures = [executor.submit(_worker_loop) for _ in range(pool_workers)]
                    for fut in futures:
                        fut.result()
        finally:
            _release_remaining_leases(
                database,
                snapshot_ids=claimed_ids,
                cleaner_version=cleaner_version,
                owner_id=lease_owner,
            )
        if daily_token_budget is not None and daily_token_budget >= 0 and not summary.budget_exhausted:
            with database.tx() as conn:
                inflight_end = int(
                    conn.execute(
                        text("""
                            SELECT coalesce(sum(reserved_tokens), 0)
                            FROM evd_cleaning_budget_reservations
                            WHERE budget_day = CURRENT_DATE
                              AND status = 'reserved'
                              AND expires_at > now()
                        """)
                    ).scalar_one()
                )
                if _daily_tokens_used(conn) + inflight_end >= daily_token_budget:
                    summary.budget_exhausted = True

    summary.fields_added = dict(field_counter)
    return summary


def _next_overlay_version(conn: Connection, snap_id: str) -> str:
    """Select an unused strict-semver <name>@<major>.<minor>.<patch> tag derived from DEFAULT_CLEANER_VERSION."""
    name_part, _, ver_part = DEFAULT_CLEANER_VERSION.partition("@")
    ver_parts = ver_part.split(".")
    major_minor = f"{ver_parts[0]}.{ver_parts[1]}" if len(ver_parts) >= 2 else "0.9"
    prefix = f"{name_part}@{major_minor}."
    existing = {
        str(r[0])
        for r in conn.execute(
            text("""
                SELECT extractor FROM evd_extraction_revisions
                WHERE snapshot_id = :s AND extractor LIKE :p
                UNION
                SELECT cleaner_version FROM evd_cleaning_runs
                WHERE snapshot_id = :s AND cleaner_version LIKE :p
            """),
            {"s": snap_id, "p": f"{name_part}@%"},
        ).all()
    }
    patch = 1
    while f"{prefix}{patch}" in existing:
        patch += 1
    return f"{prefix}{patch}"


def _merge_and_persist_overlay(
    conn: Connection,
    *,
    snap_id: str,
    src_id: str,
    src_key: str,
    rights_tags: list[str],
    doc: Document,
    rule_fact: dict,
    llm_fact: dict,
    cleaner: packs.PackCleaner,
    overlay_version: str,
    attachments: tuple[Attachment, ...],
    created_at: datetime | None = None,
) -> tuple[str, str | None]:
    """Zero-token overlay build + merge + strict validation + persistence inside an open transaction."""
    import inspect

    snap_ev = _load_snapshot_evidence(conn, snap_id)
    overlay_kwargs: dict[str, Any] = {"doc": doc}
    if "llm_evidence" in inspect.signature(cleaner.overlay).parameters:
        overlay_kwargs["llm_evidence"] = snap_ev
    overlay = cleaner.overlay(llm_fact, rule_fact, **overlay_kwargs)
    if not overlay:
        _record_cleaning_run(
            conn, snapshot_id=snap_id, cleaner_version=overlay_version,
            status="unchanged", run_mode="prod", model="overlay-restore",
        )
        return "unchanged", None

    final_fact, final_evidence, fields_added = cleaner.merge(
        rule_fact,
        snap_ev,
        overlay,
        snap_ev,
        doc=doc,
    )
    if callable(cleaner.normalize_category):
        if cleaner.normalize_category(final_fact) and "procurement_category" not in fields_added:
            fields_added.append("procurement_category")

    if not fields_added:
        _record_cleaning_run(
            conn, snapshot_id=snap_id, cleaner_version=overlay_version,
            status="unchanged", run_mode="prod", model="overlay-restore",
        )
        return "unchanged", None
    if not cleaner.is_complete(final_fact):
        _record_cleaning_run(
            conn, snapshot_id=snap_id, cleaner_version=overlay_version,
            status="skipped", run_mode="prod", model="overlay-restore",
            error="incomplete_notice_fact",
        )
        return "skipped", None

    rev_warnings = list((final_fact.get("quality") or {}).get("warnings") or [])
    if any(part.required and part.status == "pending" for part in attachments):
        if not any(isinstance(w, dict) and w.get("code") == "REQUIRED_ATTACHMENT_PENDING" for w in rev_warnings):
            rev_warnings.append({"code": "REQUIRED_ATTACHMENT_PENDING", "message": "来源声明的必需附件待补采"})

    errors = validate_extraction(
        doc, [final_fact], final_evidence, semantic_validator=cleaner.semantic_validator
    )
    q_status = quality_status(errors, rev_warnings, [final_fact])
    if errors or q_status == "suspect":
        log.warning("overlay validation failed snapshot=%s errors=%s", snap_id, errors[:3])
        _record_cleaning_run(
            conn, snapshot_id=snap_id, cleaner_version=overlay_version,
            status="error", run_mode="prod", model="overlay-restore",
            error="validation_failed: " + "; ".join(errors[:3]),
        )
        return "error", None

    new_rev = _persist_cleaned_revision(
        conn,
        snapshot_id=snap_id,
        source_id=src_id,
        source_key=src_key,
        rights_tags=rights_tags,
        cleaner_version=overlay_version,
        run_mode="prod",
        cleaner=cleaner,
        final_fact=final_fact,
        final_evidence=final_evidence,
        q_status=q_status,
        rev_warnings=rev_warnings,
        fields_added=fields_added,
        outcome=ProposalOutcome(candidate=None, status="ok", model="overlay-restore"),
        created_at=created_at,
    )
    if new_rev is None:
        return "skipped", None
    return "restored", new_rev


def restore_llm_overlays(
    database: db.Database,
    store: ObjectStore,
    packs_dir: str | Path,
    *,
    limit: int = 0,
    batch_size: int = 200,
    source_id: str | None = None,
    snapshot_ids: list[str] | tuple[str, ...] | None = None,
    overlay_version: str = "proc.llm-cleaner@0.7.1",
) -> RestoreOverlaySummary:
    """零 Token 恢复被规则升级覆盖的历史 LLM 增强叠层（严格仅提取 method='model' 字段并经当前核验门）。"""
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if not str(overlay_version).startswith("proc.llm-cleaner@"):
        raise ValueError("overlay_version must start with proc.llm-cleaner@")

    summary = RestoreOverlaySummary()
    cleaner = packs.load_llm_cleaner(packs_dir)
    if cleaner is None or not callable(cleaner.overlay):
        raise RuntimeError(f"无法加载领域包 LLM overlay 函数：{packs_dir}")
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    if snapshot_ids is not None and not target_sids:
        return summary

    cursor = ""
    with reqctx.use(reqctx.service(NAME)):
        while limit == 0 or summary.scanned < limit:
            fetch = batch_size if limit == 0 else min(batch_size, limit - summary.scanned)
            with database.tx() as conn:
                rows = conn.execute(
                    text("""
                        SELECT s.id, s.source_id, s.source_key, s.document_ref, s.rights_tags,
                               lr.facts, lr.quality_status,
                               ll.facts AS llm_facts, ll.quality_status AS llm_q
                        FROM evd_snapshots s
                        CROSS JOIN LATERAL (
                            SELECT r.extractor, r.facts, r.quality_status
                            FROM evd_extraction_revisions r
                            WHERE r.snapshot_id = s.id
                            ORDER BY r.created_at DESC, r.id DESC
                            LIMIT 1
                        ) lr
                        CROSS JOIN LATERAL (
                            SELECT r.facts, r.quality_status
                            FROM evd_extraction_revisions r
                            WHERE r.snapshot_id = s.id
                              AND r.extractor LIKE 'proc.llm-cleaner@%'
                            ORDER BY r.created_at DESC, r.id DESC
                            LIMIT 1
                        ) ll
                        WHERE s.id > :after
                          AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                          AND (CAST(:sids AS text[]) IS NULL OR s.id = ANY(CAST(:sids AS text[])))
                          AND lr.extractor NOT LIKE 'proc.llm-cleaner@%'
                          AND lr.quality_status <> 'suspect'
                          AND jsonb_typeof(lr.facts) = 'array' AND jsonb_array_length(lr.facts) = 1
                          AND ll.quality_status <> 'suspect'
                          AND jsonb_typeof(ll.facts) = 'array' AND jsonb_array_length(ll.facts) = 1
                          AND NOT EXISTS (
                              SELECT 1 FROM evd_extraction_revisions rx
                              WHERE rx.snapshot_id = s.id AND rx.extractor = :overlay_ver
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM evd_cleaning_runs crx
                              WHERE crx.snapshot_id = s.id AND crx.cleaner_version = :overlay_ver
                          )
                        ORDER BY s.id
                        LIMIT :lim
                    """),
                    {
                        "after": cursor,
                        "source_id": source_id,
                        "sids": target_sids if snapshot_ids is not None else None,
                        "overlay_ver": overlay_version,
                        "lim": fetch,
                    },
                ).all()

            if not rows:
                break
            cursor = str(rows[-1][0])

            for snap_id, src_id, src_key, document_ref, rights_tags, rule_facts, _rq, llm_facts, _lq in rows:
                summary.scanned += 1
                try:
                    raw_doc = store.get(document_ref, max_bytes=OBJECT_READ_MAX)
                    doc_dict = json.loads(raw_doc.decode("utf-8"))
                    doc_dict["snapshot_ref"] = snap_id
                    doc = Document(doc_dict)
                except Exception as exc:  # noqa: BLE001
                    log.warning("overlay read failed snapshot=%s error=%s", snap_id, exc)
                    summary.errors += 1
                    continue

                token = otel_context.attach(tracing.context_from(root_traceparent()))
                try:
                    with database.tx() as conn:
                        attachments = _load_attachments(conn, snap_id)
                        o_status, new_rev = _merge_and_persist_overlay(
                            conn,
                            snap_id=snap_id,
                            src_id=src_id,
                            src_key=src_key,
                            rights_tags=list(rights_tags or []),
                            doc=doc,
                            rule_fact=rule_facts[0],
                            llm_fact=llm_facts[0],
                            cleaner=cleaner,
                            overlay_version=overlay_version,
                            attachments=attachments,
                        )
                    if o_status == "restored" and new_rev is not None:
                        summary.restored += 1
                        summary.revisions.append(new_rev)
                    elif o_status == "unchanged":
                        summary.unchanged += 1
                    elif o_status == "skipped":
                        summary.skipped += 1
                    else:
                        summary.errors += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("overlay persist failed snapshot=%s error=%s", snap_id, exc)
                    summary.errors += 1
                finally:
                    otel_context.detach(token)

    return summary


def cleaning_stats(database: db.Database, *, legacy_pipeline: str = LEGACY_PIPELINE_VERSION) -> dict[str, Any]:
    """统计清洗作业运行情况、活跃租约数与历史试点快照积压。"""
    with reqctx.use(reqctx.service(NAME)), database.tx() as conn:
        by_status_rows = conn.execute(
            text("""
                SELECT status, count(*), coalesce(sum(prompt_tokens), 0),
                       coalesce(sum(completion_tokens), 0), coalesce(sum(reasoning_tokens), 0),
                       coalesce(round(avg(latency_ms))::int, 0)
                FROM evd_cleaning_runs
                GROUP BY status
                ORDER BY status
            """)
        ).all()
        by_mode_rows = conn.execute(
            text("""
                SELECT run_mode, count(*), coalesce(sum(prompt_tokens + completion_tokens), 0)
                FROM evd_cleaning_runs
                GROUP BY run_mode
                ORDER BY run_mode
            """)
        ).all()
        audit_rows = conn.execute(
            text("""
                SELECT rule_llm_diff, verification_stats
                FROM evd_cleaning_runs
                WHERE rule_llm_diff <> '{}'::jsonb OR verification_stats <> '{}'::jsonb
            """)
        ).all()
        top_fields_rows = conn.execute(
            text("""
                SELECT f.field, count(*)
                FROM evd_cleaning_runs r
                CROSS JOIN LATERAL jsonb_array_elements_text(r.fields_added) AS f(field)
                WHERE r.status = 'cleaned'
                GROUP BY f.field
                ORDER BY count(*) DESC, f.field ASC
                LIMIT 20
            """)
        ).all()
        legacy_remaining = conn.execute(
            text("""
                WITH latest AS (
                    SELECT DISTINCT ON (source_id, source_key) id, pipeline_version
                    FROM evd_snapshots
                    ORDER BY source_id, source_key, seq DESC
                )
                SELECT count(*) FROM latest WHERE pipeline_version = :legacy
            """),
            {"legacy": legacy_pipeline},
        ).scalar_one()
        active_leases = conn.execute(
            text("SELECT count(*) FROM evd_cleaning_leases WHERE expires_at > now()")
        ).scalar_one()
        budget_res_row = conn.execute(
            text("""
                SELECT count(*), coalesce(sum(reserved_tokens), 0)
                FROM evd_cleaning_budget_reservations
                WHERE budget_day = CURRENT_DATE
                  AND status = 'reserved'
                  AND expires_at > now()
            """)
        ).one()

    by_status = {}
    total_prompt = 0
    total_completion = 0
    total_reasoning = 0
    for status, cnt, pt, ct, rt, avg_lat in by_status_rows:
        by_status[status] = {
            "count": int(cnt),
            "prompt_tokens": int(pt),
            "completion_tokens": int(ct),
            "reasoning_tokens": int(rt),
            "avg_latency_ms": int(avg_lat),
        }
        total_prompt += int(pt)
        total_completion += int(ct)
        total_reasoning += int(rt)

    audit_totals: Counter[str] = Counter()
    llm_fill_fields: Counter[str] = Counter()
    conflict_fields: Counter[str] = Counter()
    tier_totals = {
        "l1": {"accepted": 0, "rejected": 0},
        "l2": {"accepted": 0, "rejected": 0},
        "l3": {"accepted": 0, "rejected": 0},
    }
    for diff_obj, vstats_obj in audit_rows:
        if isinstance(diff_obj, dict):
            s = diff_obj.get("summary") or {}
            for k in ("agree", "conflict", "llm_fill", "rule_only"):
                audit_totals[k] += int(s.get(k, 0) or 0)
            for fname, fmeta in (diff_obj.get("fields") or {}).items():
                if not isinstance(fmeta, dict):
                    continue
                if fmeta.get("status") == "llm_fill":
                    llm_fill_fields[fname] += 1
                elif fmeta.get("status") == "conflict":
                    conflict_fields[fname] += 1
        if isinstance(vstats_obj, dict):
            for tier in ("l1", "l2", "l3"):
                tobj = vstats_obj.get(tier) or {}
                tier_totals[tier]["accepted"] += int(tobj.get("accepted", 0) or 0)
                tier_totals[tier]["rejected"] += int(tobj.get("rejected", 0) or 0)

    compared = audit_totals["agree"] + audit_totals["conflict"]
    agreement_rate = round(audit_totals["agree"] / compared, 4) if compared > 0 else None

    return {
        "by_status": by_status,
        "by_mode": {m: {"count": int(c), "total_tokens": int(tok)} for m, c, tok in by_mode_rows},
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_reasoning_tokens": total_reasoning,
        "fields_added": {field: int(cnt) for field, cnt in top_fields_rows},
        "rule_llm_audit": {
            "agree": audit_totals["agree"],
            "conflict": audit_totals["conflict"],
            "llm_fill": audit_totals["llm_fill"],
            "rule_only": audit_totals["rule_only"],
            "agreement_rate": agreement_rate,
            "top_llm_fill_fields": dict(llm_fill_fields.most_common(12)),
            "top_conflict_fields": dict(conflict_fields.most_common(12)),
        },
        "verification_tiers": tier_totals,
        "legacy_snapshots_remaining": int(legacy_remaining),
        "active_leases": int(active_leases),
        "active_budget_reservations": int(budget_res_row[0]),
        "reserved_tokens_inflight": int(budget_res_row[1]),
    }


@dataclass(frozen=True)
class _ReplayPackExtractor:
    """Thin append-only ref override for forced snapshot replay without mutating base extractors."""

    ref: str
    prov_ref: str
    extractor: Any
    pack_id: str
    pack_version: str
    semantic_validator: Any


def _next_available_cleaner_version(conn: Connection, snap_id: str, base_version: str) -> str:
    """Pick an unused strict-semver cleaner_version for forced replay on one snapshot."""
    name_part, _, ver_part = base_version.partition("@")
    parts = ver_part.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        major, minor, base_patch = parts[0], parts[1], int(parts[2])
        prefix = f"{name_part}@{major}.{minor}."
        existing = {
            str(r[0])
            for r in conn.execute(
                text("""
                    SELECT extractor FROM evd_extraction_revisions
                    WHERE snapshot_id = :s AND extractor LIKE :p
                    UNION
                    SELECT cleaner_version FROM evd_cleaning_runs
                    WHERE snapshot_id = :s AND cleaner_version LIKE :p
                """),
                {"s": snap_id, "p": f"{prefix}%"},
            ).all()
        }
        patch = base_patch
        while f"{prefix}{patch}" in existing:
            patch += 1
        return f"{prefix}{patch}"
    return base_version


def _load_snapshot_context(conn: Connection, snapshot_id: str) -> dict[str, Any]:
    snap = conn.execute(
        text("""
            SELECT id, source_id, source_key, document_ref, media_type, rights_tags, observed_at
            FROM evd_snapshots
            WHERE id = :s
        """),
        {"s": snapshot_id},
    ).first()
    if snap is None:
        raise LookupError(f"快照不存在：{snapshot_id}")

    latest_rev = conn.execute(
        text("""
            SELECT id, extractor, facts, quality_status, warnings, created_at
            FROM evd_extraction_revisions
            WHERE snapshot_id = :s
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """),
        {"s": snapshot_id},
    ).first()
    latest_rule_rev = conn.execute(
        text("""
            SELECT id, extractor, facts, quality_status, warnings, created_at
            FROM evd_extraction_revisions
            WHERE snapshot_id = :s AND extractor NOT LIKE 'proc.llm-cleaner@%'
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """),
        {"s": snapshot_id},
    ).first()
    attachments = _load_attachments(conn, snapshot_id)
    return {
        "snapshot": {
            "id": str(snap[0]),
            "source_id": str(snap[1]),
            "source_key": str(snap[2]),
            "document_ref": str(snap[3]),
            "media_type": str(snap[4]),
            "rights_tags": list(snap[5] or []),
            "observed_at": snap[6],
        },
        "latest_revision": latest_rev,
        "latest_rule_revision": latest_rule_rev,
        "attachments": attachments,
    }


def _rev_summary(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    facts = row[2] if isinstance(row[2], list) else []
    first = facts[0] if facts and isinstance(facts[0], dict) else {}
    return {
        "revision_id": str(row[0]),
        "extractor": str(row[1]),
        "quality_status": str(row[3]),
        "fact_count": len(facts),
        "notice_type": first.get("notice_type"),
        "buyer_name": (first.get("buyer") or {}).get("name_raw") if isinstance(first.get("buyer"), dict) else None,
        "lot_count": len(first.get("lots") or ()) if isinstance(first.get("lots"), list) else 0,
        "warning_codes": [w.get("code") for w in (row[4] or ()) if isinstance(w, dict) and w.get("code")],
        "created_at": row[5].isoformat() if row[5] is not None else None,
    }


def preview_snapshot(
    database: db.Database,
    store: ObjectStore,
    packs_dir: str | Path,
    *,
    snapshot_id: str,
) -> dict[str, Any]:
    """Read-only diagnostic preview: gap diagnosis, prompt block selection, and rule re-extract diff."""
    cleaner = packs.load_llm_cleaner(packs_dir)
    if cleaner is None:
        raise RuntimeError(f"未在 {packs_dir} 中发现可用的信息领域包 LLM 清洗器")
    pipeline = Pipeline(store, packs.load(packs_dir))

    with reqctx.use(reqctx.service(NAME)):
        with database.tx() as conn:
            ctx = _load_snapshot_context(conn, snapshot_id)

        snap = ctx["snapshot"]
        raw_doc = store.get(snap["document_ref"], max_bytes=OBJECT_READ_MAX)
        doc_dict = json.loads(raw_doc.decode("utf-8"))
        doc_dict["snapshot_ref"] = snap["id"]
        doc = Document(doc_dict)

        latest_rule = ctx["latest_rule_revision"]
        latest_rev = ctx["latest_revision"]
        rule_facts = latest_rule[2] if latest_rule is not None and isinstance(latest_rule[2], list) else []
        rule_warnings = latest_rule[4] if latest_rule is not None and isinstance(latest_rule[4], list) else []
        base_fact = (
            rule_facts[0]
            if latest_rule is not None and latest_rule[3] != "suspect" and len(rule_facts) == 1
            else None
        )
        base_warnings = rule_warnings if latest_rule is not None else (
            list(latest_rev[4]) if latest_rev is not None and isinstance(latest_rev[4], list) else []
        )

        diagnose_fn = getattr(cleaner, "diagnose_gap", None)
        gap_diag = (
            diagnose_fn(doc, base_fact, base_warnings=base_warnings, attachments=ctx["attachments"])
            if callable(diagnose_fn)
            else None
        )
        focus_kws = tuple(gap_diag.get("focus_keywords") or ()) if isinstance(gap_diag, dict) else ()
        rendered_prompt, prompt_sel = select_prompt_blocks(doc, focus_keywords=focus_kws)
        prompt_sel = {**prompt_sel, "rendered_chars": len(rendered_prompt)}

        source = {"source_id": snap["source_id"], "source_url": doc_dict.get("source_url")}
        applicable = [pe for pe in pipeline.extractors if pe.extractor.applies(doc, source)]
        art = Artifact(
            source_id=snap["source_id"],
            source_key=snap["source_key"],
            media_type=snap["media_type"],
            raw=b"",
            rights_tags=tuple(snap["rights_tags"]),
            observed_at=snap["observed_at"],
            source_url=doc_dict.get("source_url"),
            attachments=ctx["attachments"],
        )
        reextract_entries: list[dict[str, Any]] = []
        for pe in applicable:
            eval_res, _, eval_errs, eval_status = pipeline._evaluate(doc, art, pe)
            facts = list(eval_res.facts or ())
            first = facts[0] if facts and isinstance(facts[0], dict) else {}
            reextract_entries.append(
                {
                    "extractor": pe.ref,
                    "fact_count": len(facts),
                    "quality_status": eval_status,
                    "errors": list(eval_errs[:5]),
                    "warnings": [w.get("code") for w in (eval_res.warnings or ()) if isinstance(w, dict) and w.get("code")],
                    "notice_type": first.get("notice_type"),
                    "buyer_name": (first.get("buyer") or {}).get("name_raw") if isinstance(first.get("buyer"), dict) else None,
                    "lot_count": len(first.get("lots") or ()) if isinstance(first.get("lots"), list) else 0,
                }
            )

        current_facts = latest_rev[2] if latest_rev is not None and isinstance(latest_rev[2], list) else []
        current_complete = (
            len(current_facts) == 1
            and isinstance(current_facts[0], dict)
            and bool(cleaner.is_complete(current_facts[0]))
        )
        obs = snap["observed_at"]
        return {
            "snapshot_id": snap["id"],
            "source_id": snap["source_id"],
            "source_key": snap["source_key"],
            "observed_at": obs.isoformat() if obs is not None else None,
            "latest_revision": _rev_summary(latest_rev),
            "latest_rule_revision": _rev_summary(latest_rule),
            "current_is_complete": current_complete,
            "gap_diagnosis": gap_diag,
            "prompt_selection": prompt_sel,
            "reextract_preview": reextract_entries,
        }


def replay_snapshot(
    database: db.Database,
    store: ObjectStore,
    packs_dir: str | Path,
    *,
    snapshot_id: str,
    proposer: Any = None,
    with_llm: bool = False,
    force_replay: bool = False,
    cleaner_version: str = DEFAULT_CLEANER_VERSION,
    mode: str = "prod",
) -> dict[str, Any]:
    """Deterministically replay rule extraction on one snapshot, optionally restoring LLM cleaning."""
    if with_llm and proposer is None:
        raise ValueError("with_llm=True requires proposer")

    with reqctx.use(reqctx.service(NAME)), database.tx() as conn:
        ctx = _load_snapshot_context(conn, snapshot_id)
    snap = ctx["snapshot"]

    pipeline = Pipeline(store, packs.load(packs_dir))
    rule_summary = reextract_rule_upgrades(
        database,
        store,
        pipeline,
        limit=1,
        include_unmatched=True,
        only_if_changed=not force_replay,
        snapshot_ids=[snapshot_id],
        packs_dir=packs_dir,
    )

    forced_rule_rev_id: str | None = None
    if force_replay and rule_summary.reextracted == 0 and snap["rights_tags"]:
        raw_doc = store.get(snap["document_ref"], max_bytes=OBJECT_READ_MAX)
        doc_dict = json.loads(raw_doc.decode("utf-8"))
        doc_dict["snapshot_ref"] = snap["id"]
        doc = Document(doc_dict)
        source = {"source_id": snap["source_id"], "source_url": doc_dict.get("source_url")}
        applicable = [pe for pe in pipeline.extractors if pe.extractor.applies(doc, source)]
        if applicable:
            token = otel_context.attach(tracing.context_from(root_traceparent()))
            try:
                with reqctx.use(reqctx.service(NAME)), database.tx() as conn:
                    locked = bool(
                        conn.execute(
                            text("SELECT pg_try_advisory_xact_lock(hashtext('evd:reextract'), hashtext(:sid))"),
                            {"sid": snapshot_id},
                        ).scalar_one()
                    )
                    if locked:
                        art = Artifact(
                            source_id=snap["source_id"],
                            source_key=snap["source_key"],
                            media_type=snap["media_type"],
                            raw=b"",
                            rights_tags=tuple(snap["rights_tags"]),
                            observed_at=snap["observed_at"],
                            source_url=doc_dict.get("source_url"),
                            attachments=_load_attachments(conn, snapshot_id),
                        )
                        for pe in applicable:
                            name_part, sep, ver_part = pe.ref.partition("@")
                            replay_ref = (
                                f"{name_part}.replay.{uuid.uuid4().hex[:8]}@{ver_part}"
                                if sep and ver_part
                                else f"{pe.ref}.replay"
                            )
                            replay_pe = _ReplayPackExtractor(
                                ref=replay_ref,
                                prov_ref=pe.ref,
                                extractor=pe.extractor,
                                pack_id=pe.pack_id,
                                pack_version=pe.pack_version,
                                semantic_validator=pe.semantic_validator,
                            )
                            forced_rule_rev_id = pipeline._extract(conn, doc, art, replay_pe)
            finally:
                otel_context.detach(token)

    after_preview = preview_snapshot(database, store, packs_dir, snapshot_id=snapshot_id)

    llm_summary: dict[str, Any] | None = None
    if with_llm:
        effective_cleaner_version = cleaner_version
        if force_replay:
            with reqctx.use(reqctx.service(NAME)), database.tx() as conn:
                effective_cleaner_version = _next_available_cleaner_version(
                    conn, snapshot_id, cleaner_version
                )
        llm_res = clean_snapshots_with_llm(
            database,
            store,
            packs_dir,
            proposer,
            limit=1,
            cleaner_version=effective_cleaner_version,
            mode=mode,
            workers=1,
            snapshot_ids=[snapshot_id],
        )
        llm_summary = llm_res.to_dict()

    return {
        "snapshot_id": snapshot_id,
        "rule_reextract": rule_summary.to_dict(),
        "forced_rule_revision_id": forced_rule_rev_id,
        "gap_diagnosis": after_preview.get("gap_diagnosis"),
        "llm_cleaning": llm_summary,
    }


def retract_snapshot(
    database: db.Database,
    *,
    snapshot_id: str,
    packs_dir: str | Path,
    reason_code: str = "non_procurement",
    cleaner_version: str = DEFAULT_CLEANER_VERSION,
) -> dict[str, Any]:
    """Explicitly retract a snapshot by persisting an empty suspect revision & emitting EXTRACTION_RETRACTED."""
    reason = str(reason_code or "").strip() or "non_procurement"
    cleaner = packs.load_llm_cleaner(packs_dir)
    if cleaner is None:
        raise RuntimeError(f"未在 {packs_dir} 中发现可用的信息领域包 LLM 清洗器")

    with reqctx.use(reqctx.service(NAME)), database.tx() as conn:
        snap = conn.execute(
            text("SELECT source_id, source_key FROM evd_snapshots WHERE id = :s"),
            {"s": snapshot_id},
        ).first()
        if snap is None:
            raise LookupError(f"快照不存在：{snapshot_id}")
        source_id, source_key = str(snap[0]), str(snap[1])
        latest = conn.execute(
            text("""
                SELECT id, facts, quality_status, warnings
                FROM evd_extraction_revisions
                WHERE snapshot_id = :s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            """),
            {"s": snapshot_id},
        ).first()
        if latest is not None and latest[2] == "suspect" and (latest[1] or []) == []:
            warns = latest[3] if isinstance(latest[3], list) else []
            if any(
                isinstance(w, dict) and w.get("code") in ("NON_PROCUREMENT_DOCUMENT", "NON_PROCUREMENT_SUPERSEDED")
                for w in warns
            ):
                return {
                    "snapshot_id": snapshot_id,
                    "source_id": source_id,
                    "source_key": source_key,
                    "revision_id": str(latest[0]),
                    "reason_code": reason,
                    "retracted": True,
                    "outbox_event_emitted": False,
                }

        effective_ver = cleaner_version
        existing_for_ver = conn.execute(
            text("SELECT 1 FROM evd_extraction_revisions WHERE snapshot_id = :s AND extractor = :e"),
            {"s": snapshot_id, "e": cleaner_version},
        ).first()
        if existing_for_ver is not None:
            effective_ver = f"{cleaner_version}+retract.{uuid.uuid4().hex[:8]}"

        rev_id = _persist_non_procurement_supersession(
            conn,
            snapshot_id=snapshot_id,
            cleaner_version=effective_ver,
            run_mode="prod",
            cleaner=cleaner,
            outcome=ProposalOutcome(candidate={"non_procurement": True}, status="ok", model="manual-retract"),
            source_id=source_id,
            source_key=source_key,
            reason_code=reason,
        )
    return {
        "snapshot_id": snapshot_id,
        "source_id": source_id,
        "source_key": source_key,
        "revision_id": rev_id,
        "reason_code": reason,
        "retracted": True,
        "outbox_event_emitted": rev_id is not None,
    }
