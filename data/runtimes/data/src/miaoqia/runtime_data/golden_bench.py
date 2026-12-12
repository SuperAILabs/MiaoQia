"""200-sample Stratified Golden Benchmark Runner (`mq-golden-bench`).

Anti-overfitting dual-mode quality benchmark:
  - `--seed fixed` (default seed 20261209, default 200 samples): reproducible cross-version baseline.
  - `--seed random` (cryptographic fresh seed recorded in scorecard, default 100 samples)
    with `--exclude-ids-from baseline.json` to sample strictly unseen notices.
  - `--corpus-dir PATH`: offline scoring mode for local regression/golden corpus.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import sys
from typing import Any

from sqlalchemy import text
import yaml

from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current
from miaoqia.evidence.application.pipeline import Artifact, Attachment, Pipeline
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.kernel import ids, reqctx
from miaoqia.sdk import Document
from miaoqia.sdk.canon import normalize_procurement_category
from miaoqia.sdk.corpus import _load_document

from .quality_common import (
    NAV_TITLE_RE,
    check_brand_list_hygiene,
    check_org_list_hygiene,
    collect_ev_refs,
    is_junk_procurement_org,
    load_source_catalog_sets,
    open_pg_database,
    peak_rss_mb,
)

FIXED_SEED = 20261209
BATCH_SIZE = 500
_MIN_VALID_PUB = datetime(2010, 1, 1, tzinfo=timezone.utc)
_REGION_CODE_RE = re.compile(r"^\d{6}$")


@dataclass(frozen=True)
class CandidateMeta:
    fact_id: str
    notice_type: str
    source_id: str
    province_prefix: str
    domain_bucket: str
    has_attachment: bool


@dataclass
class BenchRecord:
    fact_id: str
    stratum: str
    source_id: str
    notice_type: str
    title: str
    procurement_category: str | None
    region_code: str | None
    buyer_name: str | None
    winner_names: tuple[str, ...]
    candidate_names: tuple[str, ...]
    agency_name: str | None
    raw_brands: tuple[str, ...]
    categories: tuple[str, ...]
    budget_cny: float | None
    award_amount_cny: float | None
    published_at: datetime | None
    observed_at: datetime
    first_observed_at: datetime
    evidence_ok: bool
    has_stage_value: bool
    cluster_id: str | None = None


def _domain_bucket(pcat: str | None, categories: list[str] | tuple[str, ...]) -> str:
    cats = set(categories or ())
    if "medical_equipment" in cats:
        return "medical_equipment"
    if "it_software" in cats or "security_weak_current" in cats:
        return "it_security"
    if pcat == "works" or "building_materials" in cats:
        return "works"
    return "general"


def stratified_select(
    pool: list[CandidateMeta],
    *,
    sample_size: int,
    seed_value: int,
    exclude_ids: set[str] | None = None,
) -> tuple[list[CandidateMeta], dict[str, int]]:
    """Allocate sample_size deterministically across (notice_type x domain_bucket x province) with attachment boost."""
    filtered = [c for c in pool if not exclude_ids or c.fact_id not in exclude_ids]
    if not filtered:
        return [], {}
    rng = random.Random(seed_value)
    strata: dict[tuple[str, str, str], list[CandidateMeta]] = defaultdict(list)
    for item in filtered:
        key = (item.notice_type, item.domain_bucket, item.province_prefix)
        strata[key].append(item)

    for items in strata.values():
        # Sort by attachment presence descending within deterministic shuffle so attachment-rich notices are prioritized cleanly
        items.sort(key=lambda x: x.fact_id)
        rng.shuffle(items)
        items.sort(key=lambda x: 0 if x.has_attachment else 1)

    keys = sorted(strata.keys())
    rng.shuffle(keys)

    target = min(sample_size, len(filtered))
    selected: list[CandidateMeta] = []
    strata_counts: dict[str, int] = defaultdict(int)
    pointers: dict[tuple[str, str, str], int] = {k: 0 for k in keys}

    # Round-robin proportional-fair draw so minority strata (medical/IT/provinces) get full representation before majority strata fill remainder
    while len(selected) < target:
        progressed = False
        for k in keys:
            if len(selected) >= target:
                break
            idx = pointers[k]
            items = strata[k]
            if idx < len(items):
                chosen = items[idx]
                pointers[k] = idx + 1
                selected.append(chosen)
                strata_counts[f"{k[0]}|{k[1]}|{k[2]}"] += 1
                progressed = True
        if not progressed:
            break

    return selected, dict(sorted(strata_counts.items()))


def _score_record(rec: BenchRecord, *, require_clusters: bool) -> tuple[dict[str, bool], list[str]]:
    reasons: list[str] = []

    pub = rec.published_at
    obs_anchor = rec.observed_at or rec.first_observed_at
    temporal_ok = pub is not None and _MIN_VALID_PUB <= pub <= obs_anchor + timedelta(hours=24)
    if not temporal_ok:
        reasons.append("temporal_invalid")

    evidence_ok = rec.evidence_ok
    if not evidence_ok:
        reasons.append("evidence_orphan")

    region_ok = bool(rec.region_code and _REGION_CODE_RE.fullmatch(rec.region_code))
    if not region_ok:
        reasons.append("region_missing")

    buyer_ok = bool(rec.buyer_name and not is_junk_procurement_org(rec.buyer_name))
    if not buyer_ok:
        reasons.append("buyer_missing_or_junk")

    exp_cat = normalize_procurement_category(rec.procurement_category, rec.title, rec.categories)
    category_ok = rec.procurement_category in ("goods", "works", "services") and rec.procurement_category == exp_cat
    if not category_ok:
        reasons.append(f"category_mismatch(got={rec.procurement_category},exp={exp_cat})")

    org_names = [o for o in (*rec.winner_names, *rec.candidate_names, rec.agency_name) if o]
    bad_orgs = check_org_list_hygiene(org_names)
    brand_hygiene = check_brand_list_hygiene(rec.raw_brands)
    entities_brands_ok = (
        not bad_orgs
        and not brand_hygiene["junk_brands"]
        and not brand_hygiene["alias_splits"]
        and not brand_hygiene["unnormalized_aliases"]
    )
    if not entities_brands_ok:
        reasons.append("entities_or_brands_dirty")

    stage_value_ok = rec.has_stage_value
    if not stage_value_ok:
        reasons.append(f"stage_value_incomplete({rec.notice_type})")

    amount_sane = (
        (rec.budget_cny is None or 0 <= rec.budget_cny <= 1e12)
        and (rec.award_amount_cny is None or 0 <= rec.award_amount_cny <= 1e12)
    )
    title_clean = bool(rec.title and not NAV_TITLE_RE.match(rec.title.strip()))
    cluster_ok = True if not require_clusters else bool(rec.cluster_id)
    title_cluster_ok = title_clean and amount_sane and cluster_ok
    if not title_cluster_ok:
        reasons.append("title_amount_or_cluster_hygiene")

    return {
        "temporal_valid": temporal_ok,
        "evidence_valid": evidence_ok,
        "region_valid": region_ok,
        "buyer_clean": buyer_ok,
        "category_accurate": category_ok,
        "entities_and_brands_clean": entities_brands_ok,
        "stage_value_complete": stage_value_ok,
        "title_and_cluster_hygiene": title_cluster_ok,
    }, reasons


def _extract_stage_value_flag(proj: dict[str, Any], content: dict[str, Any]) -> bool:
    ntype = proj.get("notice_type")
    if ntype == "tender":
        has_budget = (proj.get("budget_cny") or 0) > 0
        mp = content.get("max_price")
        has_mp = isinstance(mp, dict) and float(mp.get("value") or 0) > 0
        return bool(has_budget or has_mp)
    if ntype == "award":
        return bool(proj.get("winner_names") or content.get("result_details_pending"))
    if ntype == "candidate":
        return any(bool(lot.get("bid_results")) for lot in (content.get("lots") or ()))
    if ntype == "contract":
        c = content.get("contract") or {}
        return isinstance(c, dict) and bool(c.get("supplier")) and bool(c.get("amount"))
    if ntype in ("amendment", "clarification"):
        return isinstance(content.get("amendment"), dict)
    if ntype in ("failure", "termination", "voided"):
        return True
    return True


def _extract_candidate_names_and_brands(content: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    candidates: list[str] = []
    brands: list[str] = []
    for lot in content.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            b = br.get("bidder")
            if br.get("stage") == "candidate" and isinstance(b, dict) and b.get("name_raw"):
                candidates.append(str(b["name_raw"]))
        for item in lot.get("items") or ():
            if isinstance(item, dict) and isinstance(item.get("brand"), dict) and item["brand"].get("value"):
                brands.append(str(item["brand"]["value"]))
    return tuple(candidates), tuple(brands)


def _score_all_records(
    records: list[BenchRecord],
    *,
    seed_mode: str,
    seed_value: int,
    strata_breakdown: dict[str, int],
    require_clusters: bool,
) -> dict[str, Any]:
    axis_totals: dict[str, int] = defaultdict(int)
    failures: list[dict[str, Any]] = []
    for rec in records:
        axes, reasons = _score_record(rec, require_clusters=require_clusters)
        for ax, ok in axes.items():
            axis_totals[ax] += 1 if ok else 0
        if reasons and len(failures) < 30:
            failures.append({"fact_id": rec.fact_id, "notice_type": rec.notice_type, "reasons": reasons})

    n = len(records)
    axis_names = (
        "temporal_valid",
        "evidence_valid",
        "region_valid",
        "buyer_clean",
        "category_accurate",
        "entities_and_brands_clean",
        "stage_value_complete",
        "title_and_cluster_hygiene",
    )
    axis_scores = {ax: round(axis_totals[ax] / n, 4) if n else 0.0 for ax in axis_names}
    composite = round(100.0 * sum(axis_scores.values()) / len(axis_names), 2) if n else 0.0
    sample_ids = [r.fact_id for r in records]
    ids_digest = "sha256:" + hashlib.sha256(",".join(sorted(sample_ids)).encode("utf-8")).hexdigest()

    return {
        "seed_mode": seed_mode,
        "seed_value": seed_value,
        "sample_size": n,
        "sample_ids_sha256": ids_digest,
        "sample_ids": sample_ids,
        "composite_score": composite,
        "axis_scores": axis_scores,
        "strata_breakdown": strata_breakdown,
        "failures": failures,
        "peak_rss_mb": peak_rss_mb(),
    }


def run_db_benchmark(
    *,
    dom_dsn: str,
    evd_dsn: str | None = None,
    packs_dir: str | Path | None = None,
    acq_dsn: str | None = None,
    seed_mode: str = "fixed",
    seed_value: int | None = None,
    sample_size: int | None = None,
    exclude_ids: set[str] | None = None,
    require_clusters: bool = False,
) -> dict[str, Any]:
    if seed_value is None:
        seed_value = FIXED_SEED if seed_mode == "fixed" else secrets.randbits(32)
    if sample_size is None:
        sample_size = 200 if seed_mode == "fixed" else 100

    excluded_sources: set[str] = set()
    if packs_dir is not None and Path(packs_dir).exists():
        _active_sources, staged_sources = load_source_catalog_sets(packs_dir)
        excluded_sources.update(staged_sources)
    if acq_dsn:
        acq_db = open_pg_database(acq_dsn)
        try:
            with reqctx.use(reqctx.service("mq-golden-bench")), acq_db.tx() as aconn:
                aconn.execute(text("SET TRANSACTION READ ONLY"))
                has_state = bool(
                    aconn.execute(text("SELECT to_regclass('acq_rights.public_source_state') IS NOT NULL")).scalar_one()
                )
                if has_state:
                    excluded_sources.update(
                        r[0]
                        for r in aconn.execute(
                            text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                        ).all()
                    )
        finally:
            acq_db.close()

    dom_db = open_pg_database(dom_dsn)
    evd_db = open_pg_database(evd_dsn) if evd_dsn else None
    try:
        with reqctx.use(reqctx.service("mq-golden-bench")):
            att_snapshot_ids: set[str] = set()
            if evd_db is not None:
                att_cursor = ""
                while True:
                    with evd_db.tx() as econn:
                        econn.execute(text("SET TRANSACTION READ ONLY"))
                        arows = econn.execute(
                            text("""
                                SELECT DISTINCT snapshot_id FROM evd_snapshot_attachments
                                WHERE snapshot_id > :after
                                ORDER BY snapshot_id ASC
                                LIMIT :limit
                            """),
                            {"after": att_cursor, "limit": BATCH_SIZE},
                        ).all()
                    if not arows:
                        break
                    for sid, in arows:
                        att_snapshot_ids.add(sid)
                        att_cursor = sid

            # Stream lightweight candidate metadata in batches of 500
            pool: list[CandidateMeta] = []
            cursor = ""
            excl_list = sorted(excluded_sources)
            while True:
                with dom_db.tx() as dconn:
                    dconn.execute(text("SET TRANSACTION READ ONLY"))
                    where_sql = "c.fact_id > :after"
                    params: dict[str, Any] = {"after": cursor, "limit": BATCH_SIZE}
                    if excl_list:
                        where_sql = "c.fact_id > :after AND NOT (c.source_id = ANY(:excluded_sources))"
                        params["excluded_sources"] = excl_list
                    rows = dconn.execute(
                        text(f"""
                            SELECT c.fact_id, c.notice_type, c.source_id,
                                   COALESCE(NULLIF(substring(c.region_code from 1 for 2), ''), '00'),
                                   c.procurement_category, c.categories, dv.snapshot_ref
                            FROM dom_proc_notices_current c
                            JOIN dom_fact_versions dv
                              ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                            WHERE {where_sql}
                            ORDER BY c.fact_id ASC
                            LIMIT :limit
                        """),
                        params,
                    ).all()
                if not rows:
                    break
                for fid, ntype, sid, prov, pcat, cats, snp_ref in rows:
                    cursor = fid
                    pool.append(CandidateMeta(
                        fact_id=fid,
                        notice_type=str(ntype),
                        source_id=str(sid),
                        province_prefix=str(prov),
                        domain_bucket=_domain_bucket(pcat, cats or ()),
                        has_attachment=(snp_ref in att_snapshot_ids),
                    ))

            selected, strata_breakdown = stratified_select(
                pool, sample_size=sample_size, seed_value=seed_value, exclude_ids=exclude_ids
            )
            if not selected:
                return _score_all_records(
                    [],
                    seed_mode=seed_mode,
                    seed_value=seed_value,
                    strata_breakdown={},
                    require_clusters=require_clusters,
                )

            sel_ids = [s.fact_id for s in selected]
            stratum_by_id = {s.fact_id: f"{s.notice_type}|{s.domain_bucket}|{s.province_prefix}" for s in selected}
            with dom_db.tx() as dconn:
                dconn.execute(text("SET TRANSACTION READ ONLY"))
                has_clusters = bool(
                    dconn.execute(text("SELECT to_regclass('public.dom_project_cluster_members') IS NOT NULL")).scalar_one()
                )
                cluster_join = (
                    "LEFT JOIN dom_project_cluster_members cm ON cm.fact_id = c.fact_id"
                    if has_clusters
                    else ""
                )
                cluster_col = "cm.cluster_id" if has_clusters else "NULL::text"
                hydrated = dconn.execute(
                    text(f"""
                        SELECT c.fact_id, c.source_id, c.notice_type, c.title, c.procurement_category,
                               c.region_code, c.buyer_name, c.winner_names, c.categories,
                               c.budget_cny, c.award_amount_cny, c.published_at, c.observed_at,
                               c.first_observed_at, dv.snapshot_ref, dv.revision_ref, dv.content,
                               {cluster_col}
                        FROM dom_proc_notices_current c
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                        {cluster_join}
                        WHERE c.fact_id = ANY(:ids)
                    """),
                    {"ids": sel_ids},
                ).all()

            evd_check_evs: set[str] = set()
            evd_check_snps: set[str] = set()
            evd_check_revs: set[str] = set()
            for row in hydrated:
                evd_check_snps.add(row[14])
                evd_check_revs.add(row[15])
                if isinstance(row[16], (dict, list)):
                    evd_check_evs.update(collect_ev_refs(row[16]))

            existing_evs: set[str] = set()
            existing_snps: set[str] = set()
            existing_revs: set[str] = set()
            if evd_db is not None:
                with evd_db.tx() as econn:
                    econn.execute(text("SET TRANSACTION READ ONLY"))
                    if evd_check_evs:
                        existing_evs = {
                            r[0] for r in econn.execute(
                                text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                                {"ids": sorted(evd_check_evs)},
                            ).all()
                        }
                    if evd_check_snps:
                        existing_snps = {
                            r[0] for r in econn.execute(
                                text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                                {"ids": sorted(evd_check_snps)},
                            ).all()
                        }
                    if evd_check_revs:
                        existing_revs = {
                            r[0] for r in econn.execute(
                                text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                                {"ids": sorted(evd_check_revs)},
                            ).all()
                        }

            by_id = {row[0]: row for row in hydrated}
            records: list[BenchRecord] = []
            for fid in sel_ids:
                row = by_id.get(fid)
                if row is None:
                    continue
                content = row[16] if isinstance(row[16], dict) else {}
                cands, brands = _extract_candidate_names_and_brands(content)
                agency = (content.get("agency") or {}).get("name_raw") if isinstance(content.get("agency"), dict) else None
                if evd_db is not None:
                    used_evs = collect_ev_refs(content)
                    ev_ok = (row[14] in existing_snps) and (row[15] in existing_revs) and (used_evs <= existing_evs)
                else:
                    ev_ok = True
                proj_stub = {
                    "notice_type": row[2],
                    "budget_cny": float(row[9]) if row[9] is not None else None,
                    "award_amount_cny": float(row[10]) if row[10] is not None else None,
                    "winner_names": list(row[7] or ()),
                }
                records.append(BenchRecord(
                    fact_id=fid,
                    stratum=stratum_by_id[fid],
                    source_id=row[1],
                    notice_type=row[2],
                    title=row[3] or "",
                    procurement_category=row[4],
                    region_code=row[5],
                    buyer_name=row[6],
                    winner_names=tuple(row[7] or ()),
                    candidate_names=cands,
                    agency_name=agency,
                    raw_brands=brands,
                    categories=tuple(row[8] or ()),
                    budget_cny=float(row[9]) if row[9] is not None else None,
                    award_amount_cny=float(row[10]) if row[10] is not None else None,
                    published_at=row[11],
                    observed_at=row[12],
                    first_observed_at=row[13] or row[12],
                    evidence_ok=ev_ok,
                    has_stage_value=_extract_stage_value_flag(proj_stub, content),
                    cluster_id=row[17],
                ))

            return _score_all_records(
                records,
                seed_mode=seed_mode,
                seed_value=seed_value,
                strata_breakdown=strata_breakdown,
                require_clusters=require_clusters,
            )
    finally:
        dom_db.close()
        if evd_db is not None:
            evd_db.close()


def run_corpus_benchmark(
    *,
    corpus_dir: Path,
    packs_dir: str | Path = "packs",
    seed_mode: str = "fixed",
    seed_value: int | None = None,
    sample_size: int | None = None,
    exclude_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Offline golden benchmark scoring directly against local procurement/corpus samples."""
    if seed_value is None:
        seed_value = FIXED_SEED if seed_mode == "fixed" else secrets.randbits(32)
    if sample_size is None:
        sample_size = 200 if seed_mode == "fixed" else 100

    extractors = evd_packs.load(packs_dir)
    pipeline = Pipeline(object(), extractors)  # type: ignore[arg-type]
    sample_dirs = sorted(p for p in corpus_dir.iterdir() if p.is_dir())
    records: list[BenchRecord] = []
    strata_counts: dict[str, int] = defaultdict(int)

    for sdir in sample_dirs:
        if exclude_ids and sdir.name in exclude_ids:
            continue
        meta = yaml.safe_load((sdir / "meta.yaml").read_text(encoding="utf-8"))
        if meta.get("schema", "domains/procurement/notice.schema.json") != "domains/procurement/notice.schema.json":
            continue
        doc = _load_document(sdir, meta)
        obs_str = str(meta.get("observed_at") or meta.get("fetched_at") or "2026-12-08T00:00:00Z").replace("Z", "+00:00")
        obs_dt = datetime.fromisoformat(obs_str)
        if obs_dt.tzinfo is None:
            obs_dt = obs_dt.replace(tzinfo=timezone.utc)
        if meta.get("review_mode") == "manual":
            rev = json.loads((sdir / "reviewed.json").read_text(encoding="utf-8"))
            fact = rev["facts"][0]
            evs = rev["evidence"]
            ev_ok = collect_ev_refs(fact) <= set(evs)
        else:
            art = Artifact(
                source_id=str(meta.get("source_id") or sdir.name),
                source_key=str(meta.get("source_key") or sdir.name),
                media_type="text/html",
                raw=b"<html/>",
                rights_tags=("public:corpus",),
                observed_at=obs_dt,
            )
            chosen_fact = None
            chosen_evs: dict[str, dict] = {}
            for ex in pipeline._applicable(doc, art):
                res, evs, errs, status = pipeline._evaluate(doc, art, ex)
                if res.facts and not errs and status != "suspect":
                    chosen_fact = res.facts[0]
                    chosen_evs = evs
                    break
            if chosen_fact is None:
                continue
            fact = chosen_fact
            ev_ok = collect_ev_refs(fact) <= set(chosen_evs)

        full_fact = {
            **fact,
            "id": ids.new("ntc"),
            "version": 1,
            "info_domain": "INF-PROC",
            "object_type": "tendering.notice",
            "classification": "public",
            "snapshot_ref": doc.snapshot_ref,
            "revision_ref": ids.new("exr"),
            "observed_at": obs_dt.isoformat(),
            "recorded_at": obs_dt.isoformat(),
        }
        proj = extract_notice_current(
            full_fact,
            source_id=str(meta.get("source_id") or sdir.name),
            portal_published_on=obs_dt.date(),
            first_observed_at=obs_dt,
        )
        cands, brands = _extract_candidate_names_and_brands(full_fact)
        agency = (full_fact.get("agency") or {}).get("name_raw") if isinstance(full_fact.get("agency"), dict) else None
        prov = str(proj.get("region_code") or "00")[:2]
        stratum = f"{proj['notice_type']}|{_domain_bucket(proj.get('procurement_category'), proj.get('categories') or ())}|{prov}"
        strata_counts[stratum] += 1
        records.append(BenchRecord(
            fact_id=sdir.name,
            stratum=stratum,
            source_id=str(meta.get("source_id") or sdir.name),
            notice_type=str(proj["notice_type"]),
            title=str(proj.get("title") or ""),
            procurement_category=proj.get("procurement_category"),
            region_code=proj.get("region_code"),
            buyer_name=proj.get("buyer_name"),
            winner_names=tuple(proj.get("winner_names") or ()),
            candidate_names=cands,
            agency_name=agency,
            raw_brands=brands,
            categories=tuple(proj.get("categories") or ()),
            budget_cny=float(proj["budget_cny"]) if proj.get("budget_cny") is not None else None,
            award_amount_cny=float(proj["award_amount_cny"]) if proj.get("award_amount_cny") is not None else None,
            published_at=proj.get("published_at"),
            observed_at=obs_dt,
            first_observed_at=obs_dt,
            evidence_ok=ev_ok,
            has_stage_value=_extract_stage_value_flag(proj, full_fact),
        ))

    if len(records) > sample_size:
        rng = random.Random(seed_value)
        rng.shuffle(records)
        records = records[:sample_size]
    return _score_all_records(
        records,
        seed_mode=seed_mode,
        seed_value=seed_value,
        strata_breakdown=dict(sorted(strata_counts.items())),
        require_clusters=False,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-golden-bench", description=__doc__)
    ap.add_argument("--dom-dsn", default=os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"))
    ap.add_argument("--evd-dsn", default=os.environ.get("MIAOQIA_EVIDENCE_DB_DSN"))
    ap.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_RIGHTS_READER_DSN"))
    ap.add_argument("--corpus-dir", type=Path, help="Offline corpus directory mode")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    ap.add_argument("--seed", default="fixed", help="'fixed', 'random', or explicit integer seed")
    ap.add_argument("--sample-size", type=int, help="Default 200 for fixed, 100 for random")
    ap.add_argument("--exclude-ids-from", type=Path, help="Optional baseline JSON to exclude seen IDs")
    ap.add_argument("--compare-baseline", type=Path, help="Previous scorecard JSON for regression comparison")
    ap.add_argument("--max-regression", type=float, default=0.5)
    ap.add_argument("--min-score", type=float, help="Minimum composite score (0..100)")
    ap.add_argument("--require-clusters", action="store_true")
    ap.add_argument("--out", type=Path, help="Write JSON scorecard to PATH")
    args = ap.parse_args(argv)

    if args.seed == "fixed":
        seed_mode, seed_val = "fixed", FIXED_SEED
    elif args.seed == "random":
        seed_mode, seed_val = "random", secrets.randbits(32)
    else:
        try:
            seed_mode, seed_val = "explicit", int(args.seed)
        except ValueError:
            ap.error("--seed must be 'fixed', 'random', or an integer")

    exclude_ids: set[str] | None = None
    if args.exclude_ids_from:
        prev = json.loads(args.exclude_ids_from.read_text(encoding="utf-8"))
        exclude_ids = {str(x) for x in (prev.get("sample_ids") or ())}

    try:
        if args.corpus_dir is not None:
            card = run_corpus_benchmark(
                corpus_dir=args.corpus_dir,
                packs_dir=args.packs,
                seed_mode=seed_mode,
                seed_value=seed_val,
                sample_size=args.sample_size,
                exclude_ids=exclude_ids,
            )
        else:
            if not args.dom_dsn:
                print("--dom-dsn or --corpus-dir is required", file=sys.stderr)
                return 2
            card = run_db_benchmark(
                dom_dsn=args.dom_dsn,
                evd_dsn=args.evd_dsn,
                packs_dir=args.packs,
                acq_dsn=args.acq_dsn,
                seed_mode=seed_mode,
                seed_value=seed_val,
                sample_size=args.sample_size,
                exclude_ids=exclude_ids,
                require_clusters=args.require_clusters,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-golden-bench failed: {exc}", file=sys.stderr)
        return 2

    regression_failed = False
    if args.compare_baseline:
        base = json.loads(args.compare_baseline.read_text(encoding="utf-8"))
        base_comp = float(base.get("composite_score") or 0.0)
        delta = round(card["composite_score"] - base_comp, 2)
        base_axes = base.get("axis_scores") or {}
        axis_deltas = {
            k: round(card["axis_scores"][k] - float(base_axes.get(k, 0.0)), 4)
            for k in card["axis_scores"]
        }
        card["baseline_diff"] = {
            "baseline_score": base_comp,
            "composite_delta": delta,
            "axis_deltas": axis_deltas,
        }
        if delta < -abs(args.max_regression):
            regression_failed = True

    p0_failed = (
        card["sample_size"] == 0
        or card["axis_scores"].get("temporal_valid", 0.0) < 1.0
        or card["axis_scores"].get("evidence_valid", 0.0) < 1.0
    )
    score_failed = args.min_score is not None and card["composite_score"] < args.min_score
    card["verdict"] = "FAIL" if (p0_failed or regression_failed or score_failed) else "PASS"

    rendered = json.dumps(card, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if card["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
