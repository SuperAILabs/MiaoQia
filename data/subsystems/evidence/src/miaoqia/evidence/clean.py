"""独立数据清洗与增强 CLI（mq-evidence-clean）。

用法：
  mq-evidence-clean --reextract-legacy [--limit 200] [--source-id SOURCE_ID]
  mq-evidence-clean --reextract-rules  [--limit 500] [--source-id SOURCE_ID] [--include-unmatched]
  mq-evidence-clean --clean-llm        [--limit 25]  [--workers 4] [--lease-ttl-seconds 300] [--source-id SOURCE_ID] [--retry-errors] [--daily-token-budget 2000000]
  mq-evidence-clean --stats

环境变量：
  MIAOQIA_EVIDENCE_DB_DSN               evidence 数据库连接串
  MIAOQIA_EVIDENCE_OBJECT_STORE_DIR     对象存储（文件系统目录或 S3 URL）
  MIAOQIA_PACKS_DIR                     领域包目录（默认 packs）
  MIAOQIA_LLM_CLEAN_ENABLED             启用 --clean-llm（true/1/yes）
  MIAOQIA_LLM_CLEAN_BASE_URL            OpenAI Responses API 地址（如 https://relay.example.invalid/v1）
  MIAOQIA_LLM_CLEAN_API_KEY             API Key
  MIAOQIA_LLM_CLEAN_MODEL               模型名（默认 gpt-6.1-terra）
  MIAOQIA_LLM_CLEAN_MODE                运行模式：dev（控制预算抽样）或 prod（全量正式清洗）
  MIAOQIA_LLM_CLEAN_REASONING_EFFORT    推理档位（默认 medium）
  MIAOQIA_LLM_CLEAN_TIMEOUT_SECONDS     单次请求超时秒数（默认 120）
  MIAOQIA_LLM_CLEAN_MAX_RETRIES         过载/限流重试次数（默认 3）
  MIAOQIA_LLM_CLEAN_PACING_SECONDS      请求间隔秒数（默认 1.2）
  MIAOQIA_LLM_CLEAN_WORKERS             并发清洗工作线程数（默认 4，范围 1..16）
  MIAOQIA_LLM_CLEAN_DAILY_TOKEN_BUDGET  每日 Token 硬预算上限（默认 2000000）
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from miaoqia.kernel import db, reqctx
from miaoqia.kernel.objectstore import open_object_store

from .api import NAME

from .application.cleaning import (
    DEFAULT_CLEANER_VERSION,
    DEFAULT_DAILY_TOKEN_BUDGET,
    DEFAULT_DEV_LIMIT,
    DEFAULT_DEV_WORKERS,
    DEFAULT_LEASE_TTL_SECONDS,
    DEFAULT_PROD_LIMIT,
    DEFAULT_PROD_WORKERS,
    MAX_CLEANER_WORKERS,
    MAX_LEASE_TTL_SECONDS,
    MIN_LEASE_TTL_SECONDS,
    VALID_CLEAN_MODES,
    clean_snapshots_with_llm,
    cleaning_stats,
    preview_snapshot,
    reextract_legacy_snapshots,
    reextract_rule_upgrades,
    replay_snapshot,
    retract_snapshot,
)
from .application.overlay_composer import (
    backfill_missing_body_sha256,
    bridge_legacy_llm_revisions,
    recompose_active_heads_zero_token,
    reverify_proposals_zero_token,
    run_micro_arbitration_v3,
)
from .application.pipeline import Pipeline
from .extensions import packs
from .infrastructure.llm_proposer import build_cleaner_proposer_from_env

DEFAULT_CLI_WORKERS = DEFAULT_DEV_WORKERS


def _env_clean_mode() -> str:
    raw = os.environ.get("MIAOQIA_LLM_CLEAN_MODE", "").strip().lower()
    return raw if raw in VALID_CLEAN_MODES else "dev"


def _env_daily_budget(mode: str) -> int | None:
    raw = os.environ.get("MIAOQIA_LLM_CLEAN_DAILY_TOKEN_BUDGET", "").strip()
    if raw:
        try:
            val = int(raw)
            return val if val >= 0 else (DEFAULT_DAILY_TOKEN_BUDGET if mode == "dev" else None)
        except ValueError:
            pass
    return DEFAULT_DAILY_TOKEN_BUDGET if mode == "dev" else None


def _env_workers(mode: str) -> int:
    fallback = DEFAULT_PROD_WORKERS if mode == "prod" else DEFAULT_DEV_WORKERS
    raw = os.environ.get("MIAOQIA_LLM_CLEAN_WORKERS", "").strip()
    if not raw:
        return fallback
    try:
        val = int(raw)
        return val if 1 <= val <= MAX_CLEANER_WORKERS else fallback
    except ValueError:
        return fallback


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-evidence-clean")
    ap.add_argument("--reextract-legacy", action="store_true",
                    help="Stage 0A: deterministically re-normalize and re-extract doc.html-dev@0.1.0 snapshots (0 tokens)")
    ap.add_argument("--reextract-rules", action="store_true",
                    help="Stage 0B: run newly added/updated deterministic extractors on existing snapshots (0 tokens)")
    ap.add_argument("--micro-arbitrate", action="store_true",
                    help="Stage 2 (v3): run 3-micro-schema layered overlay arbitration via OpenAI Responses API")
    ap.add_argument("--routing-mode", choices=("full", "tiered"), default="full",
                    help="With --micro-arbitrate, select 'full' (default) or 'tiered' gap-driven micro-arbiter routing")
    ap.add_argument("--backfill-body-sha256", action="store_true",
                    help="Zero-token backfill of missing evd_snapshots.body_sha256 from normalized documents")
    ap.add_argument("--bridge-legacy-llm", action="store_true",
                    help="Zero-token harvest of legacy proc.llm-cleaner@* enrichments into full_legacy_bridge overlays & heads")
    ap.add_argument("--reverify-proposals", action="store_true",
                    help="Zero-token re-verification and recomposition from stored evd_llm_raw_proposals")
    ap.add_argument("--recompose-heads", action="store_true",
                    help="Zero-token recomposition of active evd_enrichment_overlays onto latest rule revisions")
    ap.add_argument("--dry-run", action="store_true",
                    help="With --micro-arbitrate / --bridge-legacy-llm / --reverify-proposals / --recompose-heads, skip persisting writes")
    ap.add_argument("--no-propagate-mirrors", action="store_true",
                    help="With --micro-arbitrate, skip expanding body_sha256 mirror siblings for zero-token propagation")
    ap.add_argument("--kinds",
                    help="Optional comma-separated overlay kinds override for --micro-arbitrate (e.g. full_notice_enrichment)")
    ap.add_argument("--include-unmatched", action="store_true",
                    help="With --reextract-rules, also scan snapshots without prior deterministic rule revisions")
    ap.add_argument("--force-all", action="store_true",
                    help="With --reextract-rules, persist new revisions even when semantic field values did not change")
    ap.add_argument("--notice-types",
                    help="Optional comma-separated notice_type filter for --reextract-rules (e.g. award,contract)")
    ap.add_argument("--clean-llm", action="store_true",
                    help="Stage 1: run decoupled Extract-then-Verify full-field LLM cleaning via OpenAI Responses API")
    ap.add_argument("--selective", nargs="?", const="strict", default="off",
                    choices=("off", "waste-only", "strict"),
                    help="With --clean-llm, skip snapshots by gap_diagnosis mode (waste-only=scanned/attachment_pending, strict=non-invoking, bare flag=strict)")
    ap.add_argument("--preview", metavar="SNAPSHOT_ID",
                    help="Read-only preview of gap diagnosis, prompt block selection, and rule re-extract diff")
    ap.add_argument("--replay", metavar="SNAPSHOT_ID",
                    help="Deterministically replay rule extraction (and optionally LLM cleaning) for one snapshot")
    ap.add_argument("--with-llm", action="store_true",
                    help="With --replay, also run LLM cleaning if snapshot remains incomplete")
    ap.add_argument("--force-replay", action="store_true",
                    help="With --replay, persist a fresh revision even when current extractor versions already ran")
    ap.add_argument("--retract", metavar="SNAPSHOT_ID",
                    help="Explicitly retract a snapshot with an empty suspect revision and emit EXTRACTION_RETRACTED")
    ap.add_argument("--reason", default="non_procurement",
                    help="Reason code recorded when running --retract (default: non_procurement)")
    ap.add_argument("--stats", action="store_true",
                    help="Print JSON telemetry summary of evd_cleaning_runs and legacy snapshot backlog")
    ap.add_argument("--limit", type=int, help="Maximum snapshots to process in this run (0 means unlimited for --restore-overlays)")
    ap.add_argument("--source-id", help="Optional source_id filter")
    ap.add_argument("--snapshot-ids", help="Optional comma-separated snapshot_id allowlist (for targeted --reextract-legacy / --reextract-rules / --micro-arbitrate)")
    ap.add_argument("--snapshot-ids-file", help="Optional file containing one snapshot_id per line (for large targeted --micro-arbitrate runs)")
    ap.add_argument("--retry-errors", action="store_true",
                    help="With --clean-llm, also retry snapshots previously recorded with status='error'")
    ap.add_argument("--cleaner-version", default=DEFAULT_CLEANER_VERSION,
                    help=f"Extractor version tag for LLM cleaning revisions (default: {DEFAULT_CLEANER_VERSION})")
    ap.add_argument("--mode", choices=VALID_CLEAN_MODES, default=_env_clean_mode(),
                    help="LLM cleaning routing mode: dev (budget-capped sampling) or prod (full coverage)")
    ap.add_argument("--daily-token-budget", type=int, default=None,
                    help=f"Hard daily token budget cap (default: dev={DEFAULT_DAILY_TOKEN_BUDGET}, prod=unlimited)")
    ap.add_argument("--workers", type=int, default=None,
                    help=f"Concurrent LLM cleaning worker threads (1..{MAX_CLEANER_WORKERS}, default: dev={DEFAULT_DEV_WORKERS}, prod={DEFAULT_PROD_WORKERS})")
    ap.add_argument("--lease-ttl-seconds", type=int, default=DEFAULT_LEASE_TTL_SECONDS,
                    help=f"Distributed lease TTL per claimed snapshot in seconds ({MIN_LEASE_TTL_SECONDS}..{MAX_LEASE_TTL_SECONDS}, default: {DEFAULT_LEASE_TTL_SECONDS})")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    args = ap.parse_args(argv)

    modes = sum(map(bool, (
        args.reextract_legacy, args.reextract_rules, args.micro_arbitrate,
        args.backfill_body_sha256, args.bridge_legacy_llm, args.reverify_proposals, args.recompose_heads,
        args.clean_llm, args.stats, args.preview, args.replay, args.retract,
    )))
    if modes != 1:
        ap.error(
            "specify exactly one of --reextract-legacy, --reextract-rules, --micro-arbitrate, "
            "--backfill-body-sha256, --bridge-legacy-llm, --reverify-proposals, --recompose-heads, "
            "--clean-llm, --preview, --replay, --retract, or --stats"
        )

    dsn = os.environ.get("MIAOQIA_EVIDENCE_DB_DSN")
    if not dsn:
        print("未配置 MIAOQIA_EVIDENCE_DB_DSN", file=sys.stderr)
        return 2

    if args.stats:
        database = db.Database(dsn, pool_size=1)
        try:
            print(json.dumps(cleaning_stats(database), ensure_ascii=False))
        finally:
            database.close()
        return 0

    if args.retract:
        database = db.Database(dsn, pool_size=1)
        try:
            res = retract_snapshot(
                database,
                snapshot_id=args.retract,
                packs_dir=args.packs,
                reason_code=args.reason,
                cleaner_version=args.cleaner_version,
            )
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        finally:
            database.close()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    objects = os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR")
    if not objects:
        print("未配置 MIAOQIA_EVIDENCE_OBJECT_STORE_DIR", file=sys.stderr)
        return 2

    if args.reextract_legacy:
        limit = args.limit if args.limit is not None else 200
        if not 1 <= limit <= 5000:
            ap.error("--limit for --reextract-legacy must be between 1 and 5000")
        target_sids = (
            [s.strip() for s in args.snapshot_ids.split(",") if s.strip()]
            if args.snapshot_ids is not None
            else None
        )
        database = db.Database(dsn)
        try:
            store = open_object_store(objects)
            pipeline = Pipeline(store, packs.load(args.packs))
            adapters = packs.load_documents(args.packs)
            summary = reextract_legacy_snapshots(
                database, store, pipeline, adapters, limit=limit, source_id=args.source_id, snapshot_ids=target_sids,
            )
        finally:
            database.close()
        print(json.dumps(summary.to_dict(), ensure_ascii=False))
        return 0

    if args.reextract_rules:
        limit = args.limit if args.limit is not None else 500
        if not 1 <= limit <= 5000:
            ap.error("--limit for --reextract-rules must be between 1 and 5000")
        target_sids = (
            [s.strip() for s in args.snapshot_ids.split(",") if s.strip()]
            if args.snapshot_ids is not None
            else None
        )
        target_ntypes = (
            [t.strip() for t in args.notice_types.split(",") if t.strip()]
            if args.notice_types
            else None
        )
        database = db.Database(dsn)
        try:
            store = open_object_store(objects, read_only=True)
            pipeline = Pipeline(store, packs.load(args.packs))
            summary = reextract_rule_upgrades(
                database,
                store,
                pipeline,
                limit=limit,
                source_id=args.source_id,
                include_unmatched=args.include_unmatched,
                only_if_changed=not args.force_all,
                notice_types=target_ntypes,
                snapshot_ids=target_sids,
                packs_dir=args.packs,
            )
        finally:
            database.close()
        print(json.dumps(summary.to_dict(), ensure_ascii=False))
        return 0

    if args.backfill_body_sha256:
        limit = args.limit if args.limit is not None else 10000
        if not 1 <= limit <= 100000:
            ap.error("--limit for --backfill-body-sha256 must be between 1 and 100000")
        database = db.Database(dsn, pool_size=2)
        try:
            store = open_object_store(objects, read_only=True)
            summary_bf = backfill_missing_body_sha256(
                database, store, limit=limit, source_id=args.source_id,
            )
        finally:
            database.close()
        print(json.dumps(summary_bf, ensure_ascii=False))
        return 0

    if args.bridge_legacy_llm or args.reverify_proposals or args.recompose_heads:
        limit = args.limit if args.limit is not None else 5000
        if not 1 <= limit <= 100000:
            ap.error("--limit must be between 1 and 100000")
        target_sids_z = (
            [s.strip() for s in args.snapshot_ids.split(",") if s.strip()]
            if args.snapshot_ids is not None
            else None
        )
        target_kinds_z = (
            [k.strip() for k in args.kinds.split(",") if k.strip()]
            if args.kinds
            else None
        )
        database = db.Database(dsn, pool_size=2)
        try:
            store = open_object_store(objects, read_only=True)
            if args.bridge_legacy_llm:
                summary_z = bridge_legacy_llm_revisions(
                    database,
                    store,
                    args.packs,
                    limit=limit,
                    source_id=args.source_id,
                    snapshot_ids=target_sids_z,
                    dry_run=args.dry_run,
                )
            elif args.reverify_proposals:
                summary_z = reverify_proposals_zero_token(
                    database,
                    store,
                    args.packs,
                    limit=limit,
                    kinds=target_kinds_z,
                    source_id=args.source_id,
                    snapshot_ids=target_sids_z,
                    dry_run=args.dry_run,
                )
            else:
                summary_z = recompose_active_heads_zero_token(
                    database,
                    store,
                    args.packs,
                    limit=limit,
                    source_id=args.source_id,
                    snapshot_ids=target_sids_z,
                    dry_run=args.dry_run,
                )
        finally:
            database.close()
        print(json.dumps(summary_z, ensure_ascii=False))
        return 0

    if args.micro_arbitrate:
        target_sids_list: list[str] = []
        seen_sids: set[str] = set()
        if args.snapshot_ids is not None:
            for s in args.snapshot_ids.split(","):
                t = s.strip()
                if t and t not in seen_sids:
                    seen_sids.add(t)
                    target_sids_list.append(t)
        if args.snapshot_ids_file:
            from pathlib import Path
            for line in Path(args.snapshot_ids_file).read_text(encoding="utf-8").splitlines():
                t = line.strip()
                if not t or t.startswith("#") or t in seen_sids:
                    continue
                seen_sids.add(t)
                target_sids_list.append(t)
        target_sids = target_sids_list
        limit = args.limit if args.limit is not None else (len(target_sids) if target_sids else 50)
        if limit < 0:
            ap.error("--limit for --micro-arbitrate must be >= 0")
        workers = args.workers if args.workers is not None else _env_workers(args.mode)
        if not 1 <= workers <= MAX_CLEANER_WORKERS:
            ap.error(f"--workers must be between 1 and {MAX_CLEANER_WORKERS}")
        proposer = build_cleaner_proposer_from_env()
        if proposer is None:
            print(
                "未启用或未完整配置 MIAOQIA_LLM_CLEAN_ENABLED / BASE_URL / MODEL",
                file=sys.stderr,
            )
            return 2
        target_kinds = (
            [k.strip() for k in args.kinds.split(",") if k.strip()]
            if args.kinds
            else None
        )
        budget = args.daily_token_budget if args.daily_token_budget is not None else _env_daily_budget(args.mode)
        database = db.Database(dsn, pool_size=max(5, workers + 2), max_overflow=2)
        try:
            store = open_object_store(objects, read_only=True)
            with reqctx.use(reqctx.service(NAME)):
                summary = run_micro_arbitration_v3(
                    database,
                    store,
                    args.packs,
                    proposer,
                    snapshot_ids=target_sids,
                    max_snapshots=limit,
                    dry_run=args.dry_run,
                    kinds_override=target_kinds,
                    daily_token_budget=budget,
                    workers=workers,
                    source_id=args.source_id,
                    propagate_mirrors=not args.no_propagate_mirrors,
                    routing_mode=args.routing_mode,
                )
        finally:
            database.close()
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if args.preview:
        database = db.Database(dsn, pool_size=1)
        try:
            store = open_object_store(objects, read_only=True)
            res = preview_snapshot(database, store, args.packs, snapshot_id=args.preview)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        finally:
            database.close()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.replay:
        proposer = None
        if args.with_llm:
            proposer = build_cleaner_proposer_from_env()
            if proposer is None:
                print(
                    "未启用或未完整配置 MIAOQIA_LLM_CLEAN_ENABLED / BASE_URL / MODEL",
                    file=sys.stderr,
                )
                return 2
        database = db.Database(dsn, pool_size=2)
        try:
            store = open_object_store(objects, read_only=True)
            res = replay_snapshot(
                database,
                store,
                args.packs,
                snapshot_id=args.replay,
                proposer=proposer,
                with_llm=args.with_llm,
                force_replay=args.force_replay,
                cleaner_version=args.cleaner_version,
                mode=args.mode,
            )
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        finally:
            database.close()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    # --clean-llm
    mode = args.mode
    default_limit = DEFAULT_PROD_LIMIT if mode == "prod" else DEFAULT_DEV_LIMIT
    limit = args.limit if args.limit is not None else default_limit
    if not 1 <= limit <= 500:
        ap.error("--limit for --clean-llm must be between 1 and 500")
    workers = args.workers if args.workers is not None else _env_workers(mode)
    if not 1 <= workers <= MAX_CLEANER_WORKERS:
        ap.error(f"--workers must be between 1 and {MAX_CLEANER_WORKERS}")
    if not MIN_LEASE_TTL_SECONDS <= args.lease_ttl_seconds <= MAX_LEASE_TTL_SECONDS:
        ap.error(f"--lease-ttl-seconds must be between {MIN_LEASE_TTL_SECONDS} and {MAX_LEASE_TTL_SECONDS}")
    budget = args.daily_token_budget if args.daily_token_budget is not None else _env_daily_budget(mode)
    if budget is not None and budget < 0:
        ap.error("--daily-token-budget must be non-negative")
    target_sids = (
        [s.strip() for s in args.snapshot_ids.split(",") if s.strip()]
        if args.snapshot_ids is not None
        else None
    )
    proposer = build_cleaner_proposer_from_env()
    if proposer is None:
        print(
            "未启用或未完整配置 MIAOQIA_LLM_CLEAN_ENABLED / BASE_URL / MODEL",
            file=sys.stderr,
        )
        return 2

    database = db.Database(dsn, pool_size=max(5, workers + 2), max_overflow=2)
    try:
        store = open_object_store(objects, read_only=True)
        summary = clean_snapshots_with_llm(
            database,
            store,
            args.packs,
            proposer,
            limit=limit,
            cleaner_version=args.cleaner_version,
            mode=mode,
            retry_errors=args.retry_errors,
            source_id=args.source_id,
            daily_token_budget=budget,
            workers=workers,
            lease_ttl_seconds=args.lease_ttl_seconds,
            selective=args.selective,
            snapshot_ids=target_sids,
        )
    finally:
        database.close()
    print(json.dumps(summary.to_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
