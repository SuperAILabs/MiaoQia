"""CLI entrypoint & orchestrator for Stage 2 async idempotent BoQ attachment table parsing."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

from sqlalchemy import text

from miaoqia.acquisition.domain.attachment_policy import (
    COMMON_TEMPLATE_NOTICE_THRESHOLD,
    attachment_skip_reason,
)
from miaoqia.domain_intelligence.application.award_item_quotes import (
    recompute_cluster_quote_state,
    upsert_boq_item_quotes,
)
from miaoqia.domain_intelligence.application.source_catalog import load_default_excluded_sources
from miaoqia.domain_intelligence.domain.award_item_quotes import build_item_quote_row
from miaoqia.domain_intelligence.domain.award_lines import _valid_ev_ref, canonical_lot_key
from miaoqia.domain_intelligence.domain.notice_projection import _safe_org_names, extract_notice_current
from miaoqia.evidence.application.boq_parser import BOQ_PARSER_VERSION, parse_attachment_boq
from miaoqia.evidence.infrastructure.llm_proposer import build_cleaner_proposer_from_env
from miaoqia.kernel import reqctx
from miaoqia.kernel.objectstore import open_object_store

from .quality_common import load_source_catalog_sets, open_pg_database


def _load_env_file(path: str | Path) -> None:
    p = Path(path)
    if not p.is_file():
        return
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _extract_notice_party_context(
    fact_in: dict[str, Any],
    nt: str,
    proj: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None, str | None, str]:
    buyer_obj = fact_in.get("buyer") if isinstance(fact_in.get("buyer"), dict) else {}
    buyer_name = (buyer_obj.get("name_raw") or "").strip() or proj.get("buyer_name")
    buyer_org_id = (buyer_obj.get("org_id") or "").strip() or None
    winner_name = None
    winner_org_id = None
    winner_ev = None
    lk_norm = "1"
    if nt == "award":
        uniq_winners: list[tuple[str, str, str | None, str | None]] = []
        seen_uw: set[tuple[str, str]] = set()
        for lot in fact_in.get("lots") or ():
            if not isinstance(lot, dict):
                continue
            l_norm = canonical_lot_key(lot.get("lot_key"))
            for br in list(lot.get("bid_results") or ()) + list(lot.get("winners") or ()):
                if isinstance(br, dict) and br.get("is_winner") is True:
                    bo = br.get("bidder") if isinstance(br.get("bidder"), dict) else {}
                    wn = _safe_org_names(bo)
                    if wn and (l_norm, wn[0]) not in seen_uw:
                        seen_uw.add((l_norm, wn[0]))
                        uniq_winners.append((l_norm, wn[0], (bo.get("org_id") or "").strip() or None, _valid_ev_ref(bo)))
        if len(uniq_winners) == 1:
            lk_norm, winner_name, winner_org_id, winner_ev = uniq_winners[0]
        elif len(uniq_winners) > 1:
            lk_norm = "all"
    elif nt == "contract" and isinstance(fact_in.get("contract"), dict):
        supp = fact_in["contract"].get("supplier") or {}
        sn = _safe_org_names(supp)
        winner_name = sn[0] if sn else None
        winner_org_id = (supp.get("org_id") or "").strip() or None
        winner_ev = _valid_ev_ref(supp)
    return buyer_name, buyer_org_id, winner_name, winner_org_id, winner_ev, lk_norm


def _load_notice_meta_batch(
    dom_db,
    *,
    notice_types: list[str],
    source_id: str | None,
    categories: list[str] | None = None,
    procurement_category: str | None = None,
    excluded_sources: frozenset[str] = frozenset(),
    snapshot_refs: list[str] | None = None,
    limit: int,
) -> list[dict[str, Any]]:
    if snapshot_refs is not None and not snapshot_refs:
        return []
    rows_out: list[dict[str, Any]] = []
    with dom_db.tx() as dconn:
        dconn.execute(text("SET TRANSACTION READ ONLY"))
        sql = """
            SELECT
                c.fact_id, c.current_version, c.source_id, c.notice_type,
                c.project_id, c.published_at, c.first_observed_at,
                dv.snapshot_ref, dv.content,
                pcm.cluster_id, COALESCE(pcm.is_content_dup, false) AS is_content_dup
            FROM dom_proc_notices_current c
            JOIN dom_fact_versions dv
              ON dv.fact_id = c.fact_id AND dv.version = c.current_version
            LEFT JOIN dom_project_cluster_members pcm ON pcm.fact_id = c.fact_id
            WHERE c.notice_type = ANY(:nts)
              AND dv.snapshot_ref IS NOT NULL
        """
        params: dict[str, Any] = {"nts": notice_types, "lim": max(1, int(limit))}
        if excluded_sources:
            sql += " AND c.source_id <> ALL(CAST(:excl AS text[]))"
            params["excl"] = sorted(excluded_sources)
        if categories:
            sql += " AND c.categories && CAST(:cats AS text[])"
            params["cats"] = list(categories)
        if procurement_category:
            sql += " AND c.procurement_category = :pcat"
            params["pcat"] = procurement_category
        if snapshot_refs is not None:
            sql += " AND dv.snapshot_ref = ANY(CAST(:snp_refs AS text[]))"
            params["snp_refs"] = list(snapshot_refs)
        if source_id:
            sql += " AND c.source_id = :src"
            params["src"] = source_id
        sql += " ORDER BY CASE WHEN 'medical_equipment' = ANY(c.categories) OR 'medical_consumables' = ANY(c.categories) THEN 0 ELSE 1 END, c.published_at DESC NULLS LAST, c.fact_id DESC LIMIT :lim"
        for r in dconn.execute(text(sql), params).mappings().all():
            rows_out.append(dict(r))
    return rows_out


def run_boq_parse_batch(
    *,
    dom_db,
    evd_db,
    store,
    proposer=None,
    notice_types: tuple[str, ...] = ("award", "contract"),
    source_id: str | None = None,
    categories: list[str] | None = None,
    procurement_category: str | None = None,
    packs_dir: str | Path | None = None,
    limit: int = 600,
    allow_llm: bool = False,
    max_llm_calls: int = 50,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Scan award/contract notices with available attachments, parse BoQ tables, and persist dom_award_item_quotes."""
    excluded_sources = set(load_default_excluded_sources(packs_dir))
    if packs_dir and str(packs_dir).strip():
        _act, staged = load_source_catalog_sets(str(packs_dir).strip())
        excluded_sources.update(staged)
    nts = [str(nt).strip().lower() for nt in notice_types if str(nt).strip()]
    # Preload attachment receipts in evd first so we only load full notice facts that actually have available files.
    att_by_snp: dict[str, list[dict[str, Any]]] = {}
    rights_by_snp: dict[str, list[str]] = {}
    sha_notices: dict[tuple[str, str], set[str]] = {}
    with evd_db.tx() as econn:
        econn.execute(text("SET TRANSACTION READ ONLY"))
        for r in econn.execute(
            text("""
                SELECT a.snapshot_id, a.receipts, s.rights_tags, s.source_id, s.source_key
                FROM evd_snapshot_attachments a
                JOIN evd_snapshots s ON s.id = a.snapshot_id
                WHERE jsonb_array_length(a.receipts) > 0
            """)
        ).all():
            recs = [x for x in (r[1] or ()) if isinstance(x, dict) and x.get("status") == "available" and x.get("artifact_ref")]
            if recs:
                snp_id_str = str(r[0])
                rec_src = str(r[3] or "")
                rec_key = str(r[4] or snp_id_str)
                att_by_snp[snp_id_str] = recs
                rights_by_snp[snp_id_str] = [str(t) for t in (r[2] or ()) if isinstance(t, str)]
                for rec in recs:
                    art_ref = str(rec.get("artifact_ref") or "")
                    raw_h = str(rec.get("content_hash") or "")
                    att_sha = raw_h.removeprefix("sha256:") if raw_h.startswith("sha256:") else (
                        art_ref.removeprefix("raw/") if art_ref.startswith("raw/") else ""
                    )
                    if len(att_sha) == 64:
                        sha_notices.setdefault((rec_src, att_sha), set()).add(rec_key)
    sha_snapshot_count = {k: len(v) for k, v in sha_notices.items()}

    matched_notices = _load_notice_meta_batch(
        dom_db,
        notice_types=nts,
        source_id=source_id,
        categories=categories,
        procurement_category=procurement_category,
        excluded_sources=frozenset(excluded_sources),
        snapshot_refs=sorted(att_by_snp.keys()),
        limit=limit,
    )

    stats: dict[str, Any] = {
        "candidate_available_snapshots": len(att_by_snp),
        "notices_matched": len(matched_notices),
        "attachments_seen": 0,
        "skipped_blocked_policy": 0,
        "skipped_common_template": 0,
        "cached_hits": 0,
        "parsed_deterministic": 0,
        "parsed_llm": 0,
        "no_boq_table": 0,
        "unsupported_format": 0,
        "scanned_no_text": 0,
        "errors": 0,
        "llm_calls_used": 0,
        "quotes_written": 0,
        "dry_run": dry_run,
    }

    for ntc in matched_notices:
        snp_ref = str(ntc["snapshot_ref"])
        fid = str(ntc["fact_id"])
        fv = int(ntc["current_version"])
        src_id = str(ntc["source_id"])
        nt = str(ntc["notice_type"])
        fact_in = dict(ntc["content"]) if isinstance(ntc["content"], dict) else {}
        fact_in.setdefault("id", fid)
        if not fact_in.get("recorded_at"):
            fact_in["recorded_at"] = fact_in.get("observed_at") or datetime.now(timezone.utc).isoformat()
        proj = extract_notice_current(fact_in, source_id=src_id, first_observed_at=ntc.get("first_observed_at"))
        cats = list(proj.get("categories") or ())
        is_medical = "medical_equipment" in cats or "medical_consumables" in cats
        buyer_name, buyer_org_id, winner_name, winner_org_id, winner_ev, lk_norm = _extract_notice_party_context(
            fact_in, nt, proj,
        )
        pub_at = ntc.get("published_at") or proj.get("published_at")
        obs_at = proj.get("observed_at") or datetime.now(timezone.utc)

        for rec in att_by_snp[snp_ref]:
            stats["attachments_seen"] += 1
            art_ref = str(rec.get("artifact_ref") or "")
            raw_hash_str = str(rec.get("content_hash") or "")
            att_sha = raw_hash_str.removeprefix("sha256:") if raw_hash_str.startswith("sha256:") else (
                art_ref.removeprefix("raw/") if art_ref.startswith("raw/") else ""
            )
            if len(att_sha) != 64:
                continue
            if attachment_skip_reason(
                name=rec.get("name") or rec.get("part_key"),
                media_type=rec.get("media_type"),
            ) is not None:
                stats["skipped_blocked_policy"] += 1
                continue
            if sha_snapshot_count.get((src_id, att_sha), 0) >= COMMON_TEMPLATE_NOTICE_THRESHOLD:
                stats["skipped_common_template"] += 1
                continue
            if dry_run:
                continue

            can_llm = bool(allow_llm and proposer is not None and stats["llm_calls_used"] < max_llm_calls)
            res = parse_attachment_boq(
                evd_db,
                store,
                attachment_sha256=att_sha,
                artifact_ref=art_ref,
                media_type=rec.get("media_type"),
                filename=rec.get("name") or rec.get("part_key"),
                parent_source_id=src_id,
                parent_rights_tags=rights_by_snp.get(snp_ref) or [f"public:{src_id}"],
                proposer=proposer,
                allow_llm=can_llm,
            )
            if res.cached_hit:
                stats["cached_hits"] += 1
            if res.parse_mode == "llm_fallback" and not res.cached_hit:
                stats["llm_calls_used"] += 1
            if res.status == "llm_deferred":
                stats["llm_deferred"] = stats.get("llm_deferred", 0) + 1
                continue
            stats[res.status if res.status in stats else "errors"] += 1

            if res.extracted_items and res.attachment_snapshot_id and res.revision_id:
                quote_rows: list[dict[str, Any]] = []
                for idx_row, item_dict in enumerate(res.extracted_items):
                    qrow = build_item_quote_row(
                        fact_id=fid,
                        fact_version=fv,
                        snapshot_ref=res.attachment_snapshot_id,
                        revision_ref=res.revision_id,
                        source_id=src_id,
                        notice_type=nt,
                        project_id=str(ntc["project_id"]) if ntc.get("project_id") else None,
                        cluster_id=str(ntc["cluster_id"]) if ntc.get("cluster_id") else (str(ntc["project_id"]) if ntc.get("project_id") else fid),
                        lot_key_norm=lk_norm,
                        quote_source="boq_attachment",
                        row_ordinal=idx_row,
                        item_dict=item_dict,
                        winner_name=winner_name,
                        winner_org_id=winner_org_id,
                        winner_evidence_ref=winner_ev,
                        buyer_name=buyer_name,
                        buyer_org_id=buyer_org_id,
                        region_code=proj.get("region_code"),
                        province_code=proj.get("province_code"),
                        categories=cats,
                        published_at=pub_at,
                        observed_at=obs_at,
                        is_medical=is_medical,
                        is_content_dup=bool(ntc.get("is_content_dup")),
                        attachment_sha256=att_sha,
                        attachment_name=str(rec.get("name") or rec.get("part_key") or "")[:256] or None,
                        parser_version=BOQ_PARSER_VERSION,
                    )
                    if qrow is None:
                        stats["quotes_dropped_by_guard"] = stats.get("quotes_dropped_by_guard", 0) + 1
                    else:
                        if not qrow.get("is_comparable_unit_price"):
                            rsn = str(qrow.get("comparability_reason") or "unknown")
                            nc_map = stats.setdefault("quotes_non_comparable_by_reason", {})
                            nc_map[rsn] = nc_map.get(rsn, 0) + 1
                        quote_rows.append(qrow)
                if quote_rows:
                    try:
                        with dom_db.tx() as dconn:
                            stats["quotes_written"] += upsert_boq_item_quotes(
                                dconn, fact_id=fid, attachment_sha256=att_sha, quote_rows=quote_rows,
                            )
                            if ntc.get("cluster_id"):
                                recompute_cluster_quote_state(dconn, str(ntc["cluster_id"]))
                    except Exception:
                        stats["errors"] += 1
    return stats


def materialize_cached_boq_runs(
    *,
    dom_db,
    evd_db,
    packs_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Replay parsed evd_boq_parse_runs into dom_award_item_quotes with full drop/comparability telemetry."""
    excluded_sources = set(load_default_excluded_sources(packs_dir))
    if packs_dir and str(packs_dir).strip():
        _act, staged = load_source_catalog_sets(str(packs_dir).strip())
        excluded_sources.update(staged)
    stats: dict[str, Any] = {
        "parser_version": BOQ_PARSER_VERSION,
        "runs_loaded": 0,
        "runs_unmatched_notice": 0,
        "quotes_written": 0,
        "quotes_dropped_by_guard": 0,
        "quotes_non_comparable_by_reason": {},
        "errors": 0,
    }
    runs: list[dict[str, Any]] = []
    sha_to_parents: dict[str, list[tuple[str, str]]] = {}
    with evd_db.tx() as econn:
        econn.execute(text("SET TRANSACTION READ ONLY"))
        for r in econn.execute(
            text("""
                SELECT attachment_sha256, status, attachment_snapshot_id, revision_id, extracted_rows
                FROM evd_boq_parse_runs
                WHERE parser_version = :pv
                  AND status IN ('parsed_deterministic', 'parsed_llm')
                  AND extracted_rows IS NOT NULL
                  AND jsonb_array_length(extracted_rows) > 0
                ORDER BY attachment_sha256
            """),
            {"pv": BOQ_PARSER_VERSION},
        ).mappings().all():
            runs.append(dict(r))
        if not runs:
            return stats
        shas = [str(r["attachment_sha256"]) for r in runs]
        sha_set = set(shas)
        for ar in econn.execute(
            text("""
                SELECT a.snapshot_id, a.receipts
                FROM evd_snapshot_attachments a
            """)
        ).mappings().all():
            snp_id = str(ar["snapshot_id"])
            for rc in (ar["receipts"] or ()):
                if not isinstance(rc, dict):
                    continue
                ch = str(rc.get("content_hash") or "")
                ref = str(rc.get("artifact_ref") or "")
                sha = ch[7:] if ch.startswith("sha256:") else (ref[4:] if ref.startswith("raw/") else "")
                if sha in sha_set:
                    nm = str(rc.get("name") or rc.get("part_key") or "")[:256]
                    sha_to_parents.setdefault(sha, []).append((snp_id, nm))
    stats["runs_loaded"] = len(runs)
    all_parent_snps = sorted({snp for pairs in sha_to_parents.values() for snp, _ in pairs})
    if not all_parent_snps:
        stats["runs_unmatched_notice"] = len(runs)
        return stats
    meta_rows = _load_notice_meta_batch(
        dom_db,
        notice_types=["award", "contract"],
        source_id=None,
        excluded_sources=frozenset(excluded_sources),
        snapshot_refs=all_parent_snps,
        limit=max(100, len(all_parent_snps) * 2),
    )
    meta_by_snp: dict[str, dict[str, Any]] = {str(m["snapshot_ref"]): m for m in meta_rows}
    for run in runs:
        sha = str(run["attachment_sha256"])
        att_snp = run["attachment_snapshot_id"]
        att_rev = run["revision_id"]
        items = list(run["extracted_rows"] or [])
        parents = sha_to_parents.get(sha) or []
        matched_any = False
        for parent_snp, att_name in parents:
            ntc = meta_by_snp.get(parent_snp)
            if ntc is None or not att_snp or not att_rev:
                continue
            matched_any = True
            fid = str(ntc["fact_id"])
            fv = int(ntc["current_version"])
            src_id = str(ntc["source_id"])
            nt = str(ntc["notice_type"])
            fact_in = dict(ntc["content"]) if isinstance(ntc.get("content"), dict) else {}
            fact_in.setdefault("id", fid)
            if not fact_in.get("recorded_at"):
                fact_in["recorded_at"] = fact_in.get("observed_at") or datetime.now(timezone.utc).isoformat()
            proj = extract_notice_current(fact_in, source_id=src_id, first_observed_at=ntc.get("first_observed_at"))
            cats = list(proj.get("categories") or [])
            is_medical = bool(set(cats) & {"medical_equipment", "medical_consumables"})
            buyer_name, buyer_org_id, winner_name, winner_org_id, winner_ev, lk_norm = _extract_notice_party_context(
                fact_in, nt, proj,
            )
            pub_at = ntc.get("published_at") or proj.get("published_at")
            obs_at = proj.get("observed_at") or ntc.get("first_observed_at") or datetime.now(timezone.utc)
            quote_rows: list[dict[str, Any]] = []
            for idx_row, item_dict in enumerate(items):
                qrow = build_item_quote_row(
                    fact_id=fid,
                    fact_version=fv,
                    snapshot_ref=str(att_snp),
                    revision_ref=str(att_rev),
                    source_id=src_id,
                    notice_type=nt,
                    project_id=str(ntc["project_id"]) if ntc.get("project_id") else None,
                    cluster_id=str(ntc["cluster_id"]) if ntc.get("cluster_id") else (str(ntc["project_id"]) if ntc.get("project_id") else fid),
                    lot_key_norm=lk_norm,
                    quote_source="boq_attachment",
                    row_ordinal=idx_row,
                    item_dict=item_dict,
                    winner_name=winner_name,
                    winner_org_id=winner_org_id,
                    winner_evidence_ref=winner_ev,
                    buyer_name=buyer_name,
                    buyer_org_id=buyer_org_id,
                    region_code=proj.get("region_code"),
                    province_code=proj.get("province_code"),
                    categories=cats,
                    published_at=pub_at,
                    observed_at=obs_at,
                    is_medical=is_medical,
                    is_content_dup=bool(ntc.get("is_content_dup")),
                    attachment_sha256=sha,
                    attachment_name=att_name or None,
                    parser_version=BOQ_PARSER_VERSION,
                )
                if qrow is None:
                    stats["quotes_dropped_by_guard"] += 1
                else:
                    if not qrow.get("is_comparable_unit_price"):
                        rsn = str(qrow.get("comparability_reason") or "unknown")
                        nc_map = stats["quotes_non_comparable_by_reason"]
                        nc_map[rsn] = nc_map.get(rsn, 0) + 1
                    quote_rows.append(qrow)
            if quote_rows and not dry_run:
                try:
                    with dom_db.tx() as dconn:
                        stats["quotes_written"] += upsert_boq_item_quotes(
                            dconn, fact_id=fid, attachment_sha256=sha, quote_rows=quote_rows,
                        )
                        if ntc.get("cluster_id"):
                            recompute_cluster_quote_state(dconn, str(ntc["cluster_id"]))
                except Exception:
                    stats["errors"] += 1
        if not matched_any:
            stats["runs_unmatched_notice"] += 1
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-boq-parse", description=__doc__)
    ap.add_argument("--dom-dsn", default=os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN") or os.environ.get("MIAOQIA_DOM_OWNER_DB_DSN") or "")
    ap.add_argument("--evd-dsn", default=os.environ.get("MIAOQIA_EVIDENCE_DB_DSN") or os.environ.get("MIAOQIA_EVD_OWNER_DB_DSN") or "")
    ap.add_argument("--object-store-dir", default=os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR") or "")
    ap.add_argument("--notice-type", default="award,contract")
    ap.add_argument("--source-id", default=None)
    ap.add_argument("--categories", default="", help="Comma-separated subject category codes filter")
    ap.add_argument("--procurement-category", default=None, help="Optional goods/works/services filter")
    ap.add_argument("--materialize-cached", action="store_true", help="Replay parsed evd_boq_parse_runs into dom_award_item_quotes")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", ""), help="Path to packs directory")
    ap.add_argument("--limit", type=int, default=600)
    ap.add_argument("--allow-llm", action="store_true")
    ap.add_argument("--max-llm-calls", type=int, default=50)
    ap.add_argument("--llm-env-file", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.llm_env_file:
        _load_env_file(args.llm_env_file)
    dom_dsn = args.dom_dsn or os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN") or ""
    evd_dsn = args.evd_dsn or os.environ.get("MIAOQIA_EVIDENCE_DB_DSN") or ""
    obj_dir = args.object_store_dir or os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR") or ""
    if not dom_dsn or not evd_dsn or not obj_dir:
        print("missing --dom-dsn, --evd-dsn, or --object-store-dir", file=sys.stderr)
        return 2

    dom_db = open_pg_database(dom_dsn)
    evd_db = open_pg_database(evd_dsn)
    if args.materialize_cached:
        try:
            with reqctx.use(reqctx.service("mq-boq-parse")):
                out = materialize_cached_boq_runs(
                    dom_db=dom_db,
                    evd_db=evd_db,
                    packs_dir=args.packs or None,
                    dry_run=bool(args.dry_run),
                )
            print(json.dumps(out, ensure_ascii=False))
            return 0
        finally:
            dom_db.close()
            evd_db.close()
    store = open_object_store(obj_dir)
    proposer = build_cleaner_proposer_from_env() if args.allow_llm else None
    nts = tuple(x.strip() for x in args.notice_type.split(",") if x.strip())
    cats_arg = [x.strip() for x in args.categories.split(",") if x.strip()] or None
    try:
        with reqctx.use(reqctx.service("mq-boq-parse")):
            out = run_boq_parse_batch(
                dom_db=dom_db,
                evd_db=evd_db,
                store=store,
                proposer=proposer,
                notice_types=nts,
                source_id=args.source_id,
                categories=cats_arg,
                procurement_category=args.procurement_category,
                packs_dir=args.packs or None,
                limit=args.limit,
                allow_llm=bool(args.allow_llm),
                max_llm_calls=args.max_llm_calls,
                dry_run=bool(args.dry_run),
            )
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        dom_db.close()
        evd_db.close()


if __name__ == "__main__":
    raise SystemExit(main())
