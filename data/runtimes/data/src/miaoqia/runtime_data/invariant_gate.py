"""Automated Corpus-Wide Business Invariant Gate CLI (`mq-invariant-gate`).

Evaluates INV-01 through INV-07 in low-RAM streaming mode (< 100 MiB RSS) against
PostgreSQL (dom + evd + ent + optional acq/search) and optional live OpenSearch/Gateway
endpoints, emitting deterministic JSON and Markdown scorecards.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
import dataclasses
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import ssl
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import quote as url_quote

import yaml
from sqlalchemy import text

from miaoqia.domain_intelligence.domain.award_item_quotes import _MASS_VOLUME_CONSUMABLE_ITEM_RE
from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
from miaoqia.domain_intelligence.domain.clustering import _TITLE_CODE_RE, elect_cluster_representatives, stage_bucket_for
from miaoqia.domain_intelligence.domain.notice_projection import (
    effective_region_code,
    extract_fact_amounts_cny,
    has_junk_project_code,
    is_disqualification_reason_text,
)
from miaoqia.kernel import reqctx
from miaoqia.sdk.canon import (
    clean_org_name,
    is_bare_region_branch_stub,
    is_junk_requirement_text,
    is_non_eligibility_slot_text,
    normalize_procurement_category,
    resolve_region,
    split_consortium_orgs,
    strip_cjk_inner_spaces,
    to_halfwidth_ascii,
)
from miaoqia.sdk.canon.taxonomy import strip_agency_about_prefix
from miaoqia.sdk.fingerprint import ProjectCodeEntropyAndCoherencePolicy

from miaoqia.sdk.normalize import STRICT_HTML_TAG_RE
from miaoqia.sdk.zh import parse_strict_grouped_decimal
from .quality_common import (
    build_ssl_context,
    check_brand_list_hygiene,
    check_org_list_hygiene,
    collect_ev_refs,
    find_candidate_dup_award_fact_ids,
    find_cross_notice_mirror_award_duplicates,
    find_multilot_award_conservation_violations,
    find_project_stage_award_line_conflicts,
    find_reopened_or_terminated_winner_leaks,
    find_stuck_award_announced_projects,
    find_winner_price_over_award_violations,
    http_json,
    is_junk_procurement_org,
    load_source_catalog_sets,
    open_pg_database,
    peak_rss_mb,
    resolve_bearer,
)

BATCH_SIZE = 500
_CHINA_TZ_OFFSET_HOURS = 8
_WATCH_SMOKE_NAME = "[INV-GATE-SMOKE]"
_STRESS_SMOKE_NAME = "[STRESS-GATE-SMOKE]"
_HEADER_CODE_LABELS = frozenset({
    "项目名称", "采购项目名称", "工程名称", "标段名称", "标包名称", "项目编号",
    "招标编号", "采购编号", "采购人", "招标人", "中标人", "供应商名称",
    "采购方式", "预算金额", "中标金额", "成交金额", "最高限价",
})
_UNCHECKED_BOX_PREFIX_RE = re.compile(r"^[□☐¨£￡\s]*(?:[□☐¨£￡]|允许进口|不接受进口|接受联合体)")
_DELIVERY_CLAUSE_LOT_RE = re.compile(
    r"(?:严格按合同约定|按合同约定时间|供货期限|交货期|质保期|付款方式|满足招标文件|详见招标文件|中标供应商应|投标人应|采购人有权)"
)
_DIRTY_ORG_KV_RE = re.compile(
    r"(?:[:：=]|(?:评标|评审|综合|技术|商务)?得分\s*[:：=]?\s*\d|(?:资质等级|质量标准|投标总价|中标价格?|成交价格?|招标代理机构|采购代理机构)\s*[:：=(])"
)
_FALSE_EMPTY_EXPLICIT_HEADER_RE = re.compile(
    r"^(?:开户银行|开户行|银行账号|账号|户名|收款人|评标委员会|评审委员会|磋商小组|谈判小组|询价小组|地址|电话|联系方式|邮箱|联系人|邮编)\s*[:：=]"
)
_FALSE_EMPTY_COMMITTEE_RE = re.compile(r".*(?:评标|评审|专家)?委员会(?:成员)?$")
_FALSE_EMPTY_EXEMPT_RE = re.compile(
    r"^【测试数据】|^测试数据|测试(?:公司|单位|企业|供应商|采购人|招标人|机构)"
    r"|详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件|->"
    r"|[。；！？]|本项目|本次招标|本次采购|潜在投标人|满足招标文件|须满足|不接受联合体|具备.{0,6}(?:招标|采购)条件"
    r"|^(?:[一-龥]{1,5}(?:省|市|自治区)?|省|市|区|县|直属|本部|本级|\d+团|第?[一二三四五六七八九十0-9]+)(?:分公司|支公司|营业部|办事处|分行|支行)$"
)
_FALSE_EMPTY_REAL_ORG_RE = re.compile(
    r"(?:有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|医院|大学|学院|中学|小学|幼儿园|学校|"
    r"工程局|事务所|合作社|卫生院|疾控中心|血站|法院|检察院|公安局|财政局|教育局|卫健委|水务局|"
    r"交通局|住建局|管理局|集团|政府|分行|支行|委员会)"
)
_GLOBAL_HLL_EXACT_THRESHOLD = 40_000
_PROJECT_PARITY_SLICES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("award", {"kind": "notice", "notice_type": "award"}),
    ("works", {"kind": "notice", "procurement_category": "works"}),
    ("it_software", {"kind": "notice", "category": "it_software"}),
    ("medical_equipment", {"kind": "notice", "category": "medical_equipment"}),
)
_SLICE_FACET_BUCKETS: dict[str, tuple[str, str]] = {
    "award": ("notice_types", "award"),
    "works": ("procurement_categories", "works"),
    "it_software": ("categories", "it_software"),
    "medical_equipment": ("categories", "medical_equipment"),
}


def _is_false_emptied_real_org(raw: str) -> bool:
    """Return True if a non-exempt string with a real org suffix was cleaned to empty string."""
    s = raw.strip()
    if (
        not s
        or _FALSE_EMPTY_EXPLICIT_HEADER_RE.match(s)
        or _FALSE_EMPTY_COMMITTEE_RE.fullmatch(s)
        or _FALSE_EMPTY_EXEMPT_RE.search(s)
        or is_bare_region_branch_stub(s)
    ):
        return False
    if clean_org_name(s) != "" or split_consortium_orgs(s):
        return False
    return bool(_FALSE_EMPTY_REAL_ORG_RE.search(s))
_MULTI_LOT_CLAUSE_RE = re.compile(
    r"(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[0-9]{1,2}(?=[^\d.]))\s*[:：]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(亿元|万元|元)?"
)
_EXTREME_SLICES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("global", {}),
    ("medical_equipment", {"category": "medical_equipment"}),
    ("it_software", {"category": "it_software"}),
    ("security_weak_current", {"category": "security_weak_current"}),
    ("works", {"procurement_category": "works"}),
    ("goods", {"procurement_category": "goods"}),
    ("services", {"procurement_category": "services"}),
)


def _active_source_filter(excluded_sources: set[str], alias: str = "c") -> tuple[str, dict[str, Any]]:
    if not excluded_sources:
        return "TRUE", {}
    return f"NOT ({alias}.source_id = ANY(:excluded_sources))", {"excluded_sources": sorted(excluded_sources)}


def check_inv01_evidence_integrity(dom_db, evd_db, *, batch_size: int = BATCH_SIZE) -> dict[str, Any]:
    """INV-01 (P0): Streaming 0-orphan ev_*, snp_*, exr_* integrity across dom and evd."""
    notices_scanned = 0
    ev_refs_checked = 0
    orphan_ev_refs: list[str] = []
    orphan_snapshots: list[str] = []
    orphan_revisions: list[str] = []
    cursor = ""

    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = dom_conn.execute(
                text("""
                    SELECT f.id, dv.snapshot_ref, dv.revision_ref, dv.content
                    FROM dom_facts f
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = f.id AND dv.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id > :after
                    ORDER BY f.id ASC
                    LIMIT :limit
                """),
                {"after": cursor, "limit": batch_size},
            ).all()
        if not rows:
            break

        batch_evs: set[str] = set()
        batch_snps: set[str] = set()
        batch_revs: set[str] = set()
        for fid, snp_ref, rev_ref, content in rows:
            cursor = fid
            notices_scanned += 1
            if isinstance(snp_ref, str) and snp_ref:
                batch_snps.add(snp_ref)
            if isinstance(rev_ref, str) and rev_ref:
                batch_revs.add(rev_ref)
            if isinstance(content, (dict, list)):
                batch_evs.update(collect_ev_refs(content))

        ev_refs_checked += len(batch_evs)
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            if batch_evs:
                ev_list = sorted(batch_evs)
                found_evs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": ev_list},
                    ).all()
                }
                for missing in sorted(batch_evs - found_evs):
                    if len(orphan_ev_refs) < 20:
                        orphan_ev_refs.append(missing)
            if batch_snps:
                snp_list = sorted(batch_snps)
                found_snps = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                        {"ids": snp_list},
                    ).all()
                }
                for missing in sorted(batch_snps - found_snps):
                    if len(orphan_snapshots) < 20:
                        orphan_snapshots.append(missing)
            if batch_revs:
                rev_list = sorted(batch_revs)
                found_revs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                        {"ids": rev_list},
                    ).all()
                }
                for missing in sorted(batch_revs - found_revs):
                    if len(orphan_revisions) < 20:
                        orphan_revisions.append(missing)

    # Check evd_extraction_revisions internal consistency in batches of 500
    rev_scanned = 0
    orphan_rev_evs: list[str] = []
    rev_cursor = ""
    while True:
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            rev_rows = evd_conn.execute(
                text("""
                    SELECT id, facts
                    FROM evd_extraction_revisions
                    WHERE id > :after
                      AND jsonb_array_length(facts) > 0
                    ORDER BY id ASC
                    LIMIT :limit
                """),
                {"after": rev_cursor, "limit": batch_size},
            ).all()
            if not rev_rows:
                break
            rev_evs: set[str] = set()
            for rid, facts_json in rev_rows:
                rev_cursor = rid
                rev_scanned += 1
                rev_evs.update(collect_ev_refs(facts_json))
            if rev_evs:
                found_rev_evs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": sorted(rev_evs)},
                    ).all()
                }
                for missing in sorted(rev_evs - found_rev_evs):
                    if len(orphan_rev_evs) < 20:
                        orphan_rev_evs.append(missing)

    orphan_award_line_evs: list[str] = []
    award_lines_scanned = 0
    award_brand_lines_scanned = 0
    with dom_db.tx() as dom_conn:
        dom_conn.execute(text("SET TRANSACTION READ ONLY"))
    al_cursor = ""
    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            al_rows = dom_conn.execute(
                text("""
                    SELECT line_id, winner_evidence_ref, amount_evidence_ref, brand_evidence_ref
                    FROM dom_award_lines
                    WHERE line_id > :after
                    ORDER BY line_id ASC
                    LIMIT :limit
                """),
                {"after": al_cursor, "limit": batch_size},
            ).all()
        if not al_rows:
            break
        al_evs: set[str] = set()
        for lid, w_ev, a_ev, b_ev in al_rows:
            al_cursor = str(lid)
            award_lines_scanned += 1
            for ev in (w_ev, a_ev, b_ev):
                if isinstance(ev, str) and ev:
                    al_evs.add(ev)
        if al_evs:
            ev_refs_checked += len(al_evs)
            with evd_db.tx() as evd_conn:
                evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                found_al = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": sorted(al_evs)},
                    ).all()
                }
                for missing in sorted(al_evs - found_al):
                    if len(orphan_award_line_evs) < 20:
                        orphan_award_line_evs.append(missing)
    abl_cursor = ""
    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            abl_rows = dom_conn.execute(
                text("""
                    SELECT line_id, brand_evidence_ref
                    FROM dom_award_brand_lines
                    WHERE line_id > :after
                    ORDER BY line_id ASC
                    LIMIT :limit
                """),
                {"after": abl_cursor, "limit": batch_size},
            ).all()
        if not abl_rows:
            break
        abl_evs: set[str] = set()
        for lid, b_ev in abl_rows:
            abl_cursor = str(lid)
            award_brand_lines_scanned += 1
            if isinstance(b_ev, str) and b_ev:
                abl_evs.add(b_ev)
        if abl_evs:
            ev_refs_checked += len(abl_evs)
            with evd_db.tx() as evd_conn:
                evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                found_abl = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": sorted(abl_evs)},
                    ).all()
                }
                for missing in sorted(abl_evs - found_abl):
                    if len(orphan_award_line_evs) < 20:
                        orphan_award_line_evs.append(missing)

    search_enrichments_scanned = 0
    orphan_enrichment_evs: list[str] = []
    orphan_enrichment_revs: list[str] = []
    stale_enrichment_version_fids: list[str] = []
    se_cursor = ""
    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            se_rows = dom_conn.execute(
                text("""
                    SELECT se.fact_id, se.fact_version, f.current_version, se.revision_ref,
                           se.search_keywords, se.flexible_attributes, se.decision_brief, se.semantic_tags
                    FROM dom_notice_search_enrichments se
                    JOIN dom_facts f ON f.id = se.fact_id
                    WHERE se.fact_id > :after
                    ORDER BY se.fact_id ASC
                    LIMIT :limit
                """),
                {"after": se_cursor, "limit": batch_size},
            ).all()
        if not se_rows:
            break
        batch_se_evs: set[str] = set()
        batch_se_revs: set[str] = set()
        for fid, se_ver, cur_ver, se_rev, sk, fa, db_obj, st in se_rows:
            se_cursor = str(fid)
            search_enrichments_scanned += 1
            if int(se_ver) != int(cur_ver) and len(stale_enrichment_version_fids) < 20:
                stale_enrichment_version_fids.append(str(fid))
            if isinstance(se_rev, str) and se_rev:
                batch_se_revs.add(se_rev)
            for payload_obj in (sk, fa, db_obj, st):
                if isinstance(payload_obj, (dict, list)):
                    batch_se_evs.update(collect_ev_refs(payload_obj))
        if batch_se_evs or batch_se_revs:
            ev_refs_checked += len(batch_se_evs)
            with evd_db.tx() as evd_conn:
                evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                if batch_se_evs:
                    found_se_evs = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                            {"ids": sorted(batch_se_evs)},
                        ).all()
                    }
                    for missing in sorted(batch_se_evs - found_se_evs):
                        if len(orphan_enrichment_evs) < 20:
                            orphan_enrichment_evs.append(missing)
                if batch_se_revs:
                    found_se_revs = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                            {"ids": sorted(batch_se_revs)},
                        ).all()
                    }
                    for missing in sorted(batch_se_revs - found_se_revs):
                        if len(orphan_enrichment_revs) < 20:
                            orphan_enrichment_revs.append(missing)

    fact_retractions_scanned = 0
    orphan_retraction_revs: list[str] = []
    ret_cursor = ""
    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            ret_rows = dom_conn.execute(
                text("""
                    SELECT fact_id, revision_ref
                    FROM dom_fact_retractions
                    WHERE fact_id > :after
                    ORDER BY fact_id ASC
                    LIMIT :limit
                """),
                {"after": ret_cursor, "limit": batch_size},
            ).all()
        if not ret_rows:
            break
        batch_ret_revs: set[str] = set()
        for rfid, rref in ret_rows:
            ret_cursor = str(rfid)
            fact_retractions_scanned += 1
            if isinstance(rref, str) and rref:
                batch_ret_revs.add(rref)
        if batch_ret_revs:
            with evd_db.tx() as evd_conn:
                evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                found_ret_revs = {
                    r[0]
                    for r in evd_conn.execute(
                        text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_ret_revs)},
                    ).all()
                }
                for missing in sorted(batch_ret_revs - found_ret_revs):
                    if len(orphan_retraction_revs) < 20:
                        orphan_retraction_revs.append(missing)

    award_item_quotes_scanned = 0
    orphan_award_item_quote_evs: list[str] = []
    orphan_award_item_quote_revs: list[str] = []
    orphan_award_item_quote_snps: list[str] = []
    aiq_cursor = ""
    while True:
        with dom_db.tx() as dom_conn:
            dom_conn.execute(text("SET TRANSACTION READ ONLY"))
            aiq_rows = dom_conn.execute(
                text("""
                    SELECT quote_id, snapshot_ref, revision_ref,
                           item_evidence_ref, brand_evidence_ref, model_evidence_ref,
                           unit_price_evidence_ref, total_price_evidence_ref, winner_evidence_ref
                    FROM dom_award_item_quotes
                    WHERE quote_id > :after
                    ORDER BY quote_id ASC
                    LIMIT :limit
                """),
                {"after": aiq_cursor, "limit": batch_size},
            ).all()
        if not aiq_rows:
            break
        batch_aiq_evs: set[str] = set()
        batch_aiq_revs: set[str] = set()
        batch_aiq_snps: set[str] = set()
        for qid, sref, rref, *ev_cols in aiq_rows:
            aiq_cursor = str(qid)
            award_item_quotes_scanned += 1
            if isinstance(sref, str) and sref:
                batch_aiq_snps.add(sref)
            if isinstance(rref, str) and rref:
                batch_aiq_revs.add(rref)
            for ev_ref in ev_cols:
                if isinstance(ev_ref, str) and ev_ref:
                    batch_aiq_evs.add(ev_ref)
        if batch_aiq_evs or batch_aiq_revs or batch_aiq_snps:
            ev_refs_checked += len(batch_aiq_evs)
            with evd_db.tx() as evd_conn:
                evd_conn.execute(text("SET TRANSACTION READ ONLY"))
                if batch_aiq_evs:
                    found_aiq_evs = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                            {"ids": sorted(batch_aiq_evs)},
                        ).all()
                    }
                    for missing in sorted(batch_aiq_evs - found_aiq_evs):
                        if len(orphan_award_item_quote_evs) < 20:
                            orphan_award_item_quote_evs.append(missing)
                if batch_aiq_revs:
                    found_aiq_revs = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                            {"ids": sorted(batch_aiq_revs)},
                        ).all()
                    }
                    for missing in sorted(batch_aiq_revs - found_aiq_revs):
                        if len(orphan_award_item_quote_revs) < 20:
                            orphan_award_item_quote_revs.append(missing)
                if batch_aiq_snps:
                    found_aiq_snps = {
                        r[0]
                        for r in evd_conn.execute(
                            text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                            {"ids": sorted(batch_aiq_snps)},
                        ).all()
                    }
                    for missing in sorted(batch_aiq_snps - found_aiq_snps):
                        if len(orphan_award_item_quote_snps) < 20:
                            orphan_award_item_quote_snps.append(missing)

    with evd_db.tx() as evd_conn:
        evd_conn.execute(text("SET TRANSACTION READ ONLY"))
        total_live, with_url = evd_conn.execute(
            text("SELECT count(*), count(NULLIF(source_url, '')) FROM evd_live_observations")
        ).one()
    source_url_ratio = round((with_url / total_live), 4) if total_live else 1.0

    overlays_scanned = 0
    heads_scanned = 0
    orphan_overlay_evs: list[str] = []
    orphan_head_refs: list[str] = []
    ovl_cursor = ""
    while True:
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            ovl_rows = evd_conn.execute(
                text("""
                    SELECT overlay_id, snapshot_id, base_rule_revision_id, overlay_facts, evidence_refs
                    FROM evd_enrichment_overlays
                    WHERE status = 'active'
                      AND overlay_id > :after
                    ORDER BY overlay_id ASC
                    LIMIT :limit
                """),
                {"after": ovl_cursor, "limit": batch_size},
            ).all()
            if not ovl_rows:
                break
            batch_snps = set()
            batch_revs = set()
            batch_evs = set()
            for oid, sid, base_rev, ov_facts, ev_ref_arr in ovl_rows:
                ovl_cursor = str(oid)
                overlays_scanned += 1
                if isinstance(sid, str) and sid:
                    batch_snps.add(sid)
                if isinstance(base_rev, str) and base_rev:
                    batch_revs.add(base_rev)
                if isinstance(ov_facts, (dict, list)):
                    batch_evs.update(collect_ev_refs(ov_facts))
                if isinstance(ev_ref_arr, list):
                    for ev in ev_ref_arr:
                        if isinstance(ev, str) and ev.startswith("ev_"):
                            batch_evs.add(ev)
            ev_refs_checked += len(batch_evs)
            if batch_snps:
                found_snps = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_snps)},
                    ).all()
                }
                for m in sorted(batch_snps - found_snps):
                    if len(orphan_overlay_evs) < 20:
                        orphan_overlay_evs.append(f"snapshot:{m}")
            if batch_revs:
                found_revs = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_revs)},
                    ).all()
                }
                for m in sorted(batch_revs - found_revs):
                    if len(orphan_overlay_evs) < 20:
                        orphan_overlay_evs.append(f"revision:{m}")
            if batch_evs:
                found_evs = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT id FROM evd_evidence_refs WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_evs)},
                    ).all()
                }
                for m in sorted(batch_evs - found_evs):
                    if len(orphan_overlay_evs) < 20:
                        orphan_overlay_evs.append(m)

    head_cursor = ""
    while True:
        with evd_db.tx() as evd_conn:
            evd_conn.execute(text("SET TRANSACTION READ ONLY"))
            head_rows = evd_conn.execute(
                text("""
                    SELECT snapshot_id, rule_revision_id, overlay_id, active_overlay_ids, effective_revision_id
                    FROM evd_snapshot_heads
                    WHERE snapshot_id > :after
                    ORDER BY snapshot_id ASC
                    LIMIT :limit
                """),
                {"after": head_cursor, "limit": batch_size},
            ).all()
            if not head_rows:
                break
            batch_snps = set()
            batch_revs = set()
            batch_ovls = set()
            for sid, r_rev, oid, active_oids, eff_rev in head_rows:
                head_cursor = str(sid)
                heads_scanned += 1
                if isinstance(sid, str) and sid:
                    batch_snps.add(sid)
                if isinstance(r_rev, str) and r_rev:
                    batch_revs.add(r_rev)
                if isinstance(eff_rev, str) and eff_rev:
                    batch_revs.add(eff_rev)
                if isinstance(oid, str) and oid:
                    batch_ovls.add(oid)
                if isinstance(active_oids, list):
                    for ao in active_oids:
                        if isinstance(ao, str) and ao:
                            batch_ovls.add(ao)
            if batch_snps:
                found_snps = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT id FROM evd_snapshots WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_snps)},
                    ).all()
                }
                for m in sorted(batch_snps - found_snps):
                    if len(orphan_head_refs) < 20:
                        orphan_head_refs.append(f"snapshot:{m}")
            if batch_revs:
                found_revs = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT id FROM evd_extraction_revisions WHERE id = ANY(:ids)"),
                        {"ids": sorted(batch_revs)},
                    ).all()
                }
                for m in sorted(batch_revs - found_revs):
                    if len(orphan_head_refs) < 20:
                        orphan_head_refs.append(f"revision:{m}")
            if batch_ovls:
                found_ovls = {
                    r[0] for r in evd_conn.execute(
                        text("SELECT overlay_id FROM evd_enrichment_overlays WHERE overlay_id = ANY(:ids)"),
                        {"ids": sorted(batch_ovls)},
                    ).all()
                }
                for m in sorted(batch_ovls - found_ovls):
                    if len(orphan_head_refs) < 20:
                        orphan_head_refs.append(f"overlay:{m}")

    with dom_db.tx() as dom_conn:
        dom_conn.execute(text("SET TRANSACTION READ ONLY"))
        boq_phantom_count = int(
            dom_conn.execute(
                text("""
                    SELECT count(*)
                    FROM dom_proc_notices_current c
                    JOIN dom_facts f ON f.id = c.fact_id
                    WHERE f.source_key LIKE 'boq:%'
                """)
            ).scalar_one()
        )
        boq_phantom_notices = [
            str(r[0])
            for r in dom_conn.execute(
                text("""
                    SELECT c.fact_id
                    FROM dom_proc_notices_current c
                    JOIN dom_facts f ON f.id = c.fact_id
                    WHERE f.source_key LIKE 'boq:%'
                    ORDER BY c.fact_id ASC
                    LIMIT 25
                """)
            ).all()
        ]

    passed = (
        not orphan_ev_refs
        and not orphan_snapshots
        and not orphan_revisions
        and not orphan_rev_evs
        and not orphan_award_line_evs
        and not orphan_enrichment_evs
        and not orphan_enrichment_revs
        and not stale_enrichment_version_fids
        and not orphan_retraction_revs
        and not orphan_award_item_quote_evs
        and not orphan_award_item_quote_revs
        and not orphan_award_item_quote_snps
        and not orphan_overlay_evs
        and not orphan_head_refs
        and boq_phantom_count == 0
    )
    return {
        "id": "INV-01",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "dom_notices_scanned": notices_scanned,
            "award_lines_scanned": award_lines_scanned,
            "award_brand_lines_scanned": award_brand_lines_scanned,
            "award_item_quotes_scanned": award_item_quotes_scanned,
            "search_enrichments_scanned": search_enrichments_scanned,
            "fact_retractions_scanned": fact_retractions_scanned,
            "evd_revisions_scanned": rev_scanned,
            "overlays_scanned": overlays_scanned,
            "heads_scanned": heads_scanned,
            "orphan_overlay_ev_count": len(orphan_overlay_evs),
            "orphan_head_ref_count": len(orphan_head_refs),
            "ev_refs_checked": ev_refs_checked,
            "orphan_dom_ev_count": len(orphan_ev_refs),
            "orphan_award_line_ev_count": len(orphan_award_line_evs),
            "orphan_award_item_quote_ev_count": len(orphan_award_item_quote_evs),
            "orphan_award_item_quote_revision_count": len(orphan_award_item_quote_revs),
            "orphan_award_item_quote_snapshot_count": len(orphan_award_item_quote_snps),
            "orphan_enrichment_ev_count": len(orphan_enrichment_evs),
            "orphan_enrichment_revision_count": len(orphan_enrichment_revs),
            "orphan_retraction_revision_count": len(orphan_retraction_revs),
            "stale_enrichment_version_count": len(stale_enrichment_version_fids),
            "orphan_snapshot_count": len(orphan_snapshots),
            "orphan_revision_count": len(orphan_revisions),
            "orphan_evd_revision_ev_count": len(orphan_rev_evs),
            "live_observations": int(total_live),
            "live_source_url_ratio": source_url_ratio,
            "boq_phantom_notices_count": boq_phantom_count,
        },
        "samples": {
            "orphan_ev_refs": orphan_ev_refs,
            "orphan_award_line_evs": orphan_award_line_evs,
            "orphan_award_item_quote_evs": orphan_award_item_quote_evs,
            "orphan_award_item_quote_revs": orphan_award_item_quote_revs,
            "orphan_award_item_quote_snps": orphan_award_item_quote_snps,
            "orphan_enrichment_evs": orphan_enrichment_evs,
            "orphan_enrichment_revs": orphan_enrichment_revs,
            "orphan_retraction_revs": orphan_retraction_revs,
            "stale_enrichment_version_fids": stale_enrichment_version_fids,
            "orphan_snapshots": orphan_snapshots,
            "orphan_revisions": orphan_revisions,
            "orphan_evd_rev_evs": orphan_rev_evs,
            "orphan_overlay_evs": orphan_overlay_evs,
            "orphan_head_refs": orphan_head_refs,
            "boq_phantom_notices": boq_phantom_notices,
        },
    }


def check_inv02_clustering_hygiene(
    dom_db,
    *,
    excluded_sources: set[str],
    require_clusters: bool = False,
) -> dict[str, Any]:
    """INV-02 (P1): Project cluster completeness, 0 cross-scope merges, 0 high-entropy splits."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        active_notices = int(
            conn.execute(
                text(f"SELECT count(*) FROM dom_proc_notices_current c WHERE {filt_sql}"),
                filt_params,
            ).scalar_one()
        )
        total_clusters = int(conn.execute(text("SELECT count(*) FROM dom_project_clusters")).scalar_one())
        total_members = int(conn.execute(text("SELECT count(*) FROM dom_project_cluster_members")).scalar_one())
        if total_members == 0 and active_notices > 0 and not require_clusters:
            return {
                "id": "INV-02",
                "severity": "P1",
                "status": "SKIP",
                "reason": "cluster_tables_empty_before_backfill",
                "metrics": {"active_notices": active_notices, "total_clusters": 0, "total_members": 0},
            }

        unclustered = int(
            conn.execute(
                text(f"""
                    SELECT count(*)
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                    WHERE {filt_sql} AND m.fact_id IS NULL
                """),
                filt_params,
            ).scalar_one()
        )
        cross_scope_merges = [
            {"cluster_id": r[0], "scopes": list(r[1])}
            for r in conn.execute(
                text("""
                    SELECT m.cluster_id, array_agg(DISTINCT ck.scope ORDER BY ck.scope) AS scopes
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys ck ON ck.fact_id = m.fact_id
                    GROUP BY m.cluster_id
                    HAVING count(DISTINCT ck.scope) > 1
                    LIMIT 20
                """)
            ).all()
        ]
        he_split_rows = conn.execute(
            text("""
                SELECT ck.code_norm, ck.scope, ck.buyer_equiv_key, COALESCE(ck.subproject_token, '') AS sub_tok,
                       m.cluster_id, COALESCE(cur.title, '') AS title,
                       COALESCE(ck.buyer_name_norm, '') AS buyer_name_norm,
                       COALESCE(cur.procurement_category, '') AS procurement_category
                FROM dom_notice_canonical_keys ck
                JOIN dom_project_cluster_members m ON m.fact_id = ck.fact_id
                JOIN dom_proc_notices_current cur ON cur.fact_id = ck.fact_id
                JOIN (
                    SELECT ck2.code_norm, ck2.scope, ck2.buyer_equiv_key, COALESCE(ck2.subproject_token, '') AS sub_tok
                    FROM dom_notice_canonical_keys ck2
                    JOIN dom_project_cluster_members m2 ON m2.fact_id = ck2.fact_id
                    JOIN dom_proc_notices_current cur2 ON cur2.fact_id = ck2.fact_id
                    WHERE ck2.code_high_entropy = true
                      AND ck2.code_norm IS NOT NULL
                      AND ck2.buyer_equiv_key IS NOT NULL
                      AND ck2.is_content_dup = false
                      AND cur2.source_id <> ALL(CAST(:excl AS text[]))
                    GROUP BY ck2.code_norm, ck2.scope, ck2.buyer_equiv_key, COALESCE(ck2.subproject_token, '')
                    HAVING count(DISTINCT m2.cluster_id) > 1
                ) g
                  ON g.code_norm = ck.code_norm
                 AND g.scope = ck.scope
                 AND g.buyer_equiv_key = ck.buyer_equiv_key
                 AND g.sub_tok = COALESCE(ck.subproject_token, '')
                WHERE ck.code_high_entropy = true
                  AND ck.is_content_dup = false
                  AND cur.source_id <> ALL(CAST(:excl AS text[]))
            """),
            {"excl": sorted(excluded_sources)},
        ).all()
        he_groups: dict[tuple[str, str, str, str], list[tuple[str, str, str, str]]] = {}
        for r in he_split_rows:
            he_groups.setdefault((str(r[0]), str(r[1]), str(r[2]), str(r[3])), []).append(
                (str(r[4]), str(r[5]), str(r[6]), str(r[7]))
            )
        high_entropy_splits: list[dict[str, Any]] = []
        incoherent_batch_code_splits = 0
        for (code_n, scope_n, _buyer_k, _sub_t), g_members in sorted(he_groups.items()):
            has_coherent = False
            for i in range(len(g_members)):
                cid_a, ta, ba, ca = g_members[i]
                for j in range(i + 1, len(g_members)):
                    cid_b, tb, bb, cb = g_members[j]
                    if cid_a == cid_b:
                        continue
                    if ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                        ta, tb, buyer_a=ba, buyer_b=bb,
                        code_a=code_n, code_b=code_n, cat_a=ca, cat_b=cb,
                    ):
                        has_coherent = True
                        break
                if has_coherent:
                    break
            if has_coherent:
                if len(high_entropy_splits) < 20:
                    high_entropy_splits.append({
                        "code_norm": code_n,
                        "scope": scope_n,
                        "cluster_ids": sorted({m[0] for m in g_members}),
                    })
            else:
                incoherent_batch_code_splits += 1
        he_proj_split_rows = conn.execute(
            text("""
                SELECT ck.code_norm, ck.scope, ck.buyer_equiv_key, COALESCE(ck.subproject_token, '') AS sub_tok,
                       cur.project_id, COALESCE(cur.title, '') AS title,
                       COALESCE(ck.buyer_name_norm, '') AS buyer_name_norm,
                       COALESCE(cur.procurement_category, '') AS procurement_category
                FROM dom_notice_canonical_keys ck
                JOIN dom_proc_notices_current cur ON cur.fact_id = ck.fact_id
                JOIN dom_facts df ON df.id = ck.fact_id
                JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                JOIN (
                    SELECT ck2.code_norm, ck2.scope, ck2.buyer_equiv_key, COALESCE(ck2.subproject_token, '') AS sub_tok
                    FROM dom_notice_canonical_keys ck2
                    JOIN dom_proc_notices_current cur2 ON cur2.fact_id = ck2.fact_id
                    JOIN dom_facts df2 ON df2.id = ck2.fact_id
                    JOIN dom_fact_versions mv2 ON mv2.fact_id = df2.id AND mv2.version = df2.current_version
                    WHERE ck2.code_high_entropy = true
                      AND ck2.code_norm IS NOT NULL
                      AND length(ck2.code_norm) >= 8
                      AND ck2.buyer_equiv_key IS NOT NULL
                      AND ck2.is_content_dup = false
                      AND cur2.project_id IS NOT NULL
                      AND mv2.content->>'classification' = 'public'
                      AND mv2.rights_tags = jsonb_build_array('public:' || ck2.source_id)
                      AND cur2.source_id <> ALL(CAST(:excl AS text[]))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df2.id AND fr.fact_version >= df2.current_version
                      )
                    GROUP BY ck2.code_norm, ck2.scope, ck2.buyer_equiv_key, COALESCE(ck2.subproject_token, '')
                    HAVING count(DISTINCT cur2.project_id) > 1
                ) g
                  ON g.code_norm = ck.code_norm
                 AND g.scope = ck.scope
                 AND g.buyer_equiv_key = ck.buyer_equiv_key
                 AND g.sub_tok = COALESCE(ck.subproject_token, '')
                WHERE ck.code_high_entropy = true
                  AND ck.is_content_dup = false
                  AND cur.project_id IS NOT NULL
                  AND mv.content->>'classification' = 'public'
                  AND mv.rights_tags = jsonb_build_array('public:' || ck.source_id)
                  AND cur.source_id <> ALL(CAST(:excl AS text[]))
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                  )
            """),
            {"excl": sorted(excluded_sources)},
        ).all()
        he_proj_groups: dict[tuple[str, str, str, str], list[tuple[str, str, str, str]]] = {}
        for r in he_proj_split_rows:
            he_proj_groups.setdefault((str(r[0]), str(r[1]), str(r[2]), str(r[3])), []).append(
                (str(r[4]), str(r[5]), str(r[6]), str(r[7]))
            )
        high_entropy_project_splits: list[dict[str, Any]] = []
        for (code_n, scope_n, _buyer_k, _sub_t), g_members in sorted(he_proj_groups.items()):
            has_coherent = False
            for i in range(len(g_members)):
                pid_a, ta, ba, ca = g_members[i]
                for j in range(i + 1, len(g_members)):
                    pid_b, tb, bb, cb = g_members[j]
                    if pid_a == pid_b:
                        continue
                    ta_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(ta)}
                    tb_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(tb)}
                    if ta_tc and tb_tc and ta_tc.isdisjoint(tb_tc):
                        continue
                    if ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                        ta, tb, buyer_a=ba, buyer_b=bb,
                        code_a=code_n, code_b=code_n, cat_a=ca, cat_b=cb,
                    ):
                        has_coherent = True
                        break
                if has_coherent:
                    break
            if has_coherent and len(high_entropy_project_splits) < 20:
                high_entropy_project_splits.append({
                    "code_norm": code_n,
                    "scope": scope_n,
                    "project_ids": sorted({m[0] for m in g_members}),
                })
        content_dups = int(
            conn.execute(text("SELECT count(*) FROM dom_project_cluster_members WHERE is_content_dup = true")).scalar_one()
        )
        multi_stage_clusters = int(
            conn.execute(text("SELECT count(*) FROM dom_project_clusters WHERE member_count >= 2")).scalar_one()
        )
        orphan_active_projects = int(
            conn.execute(
                text("""
                    SELECT count(*)
                    FROM dom_facts f
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.procurement_project'
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_proc_notices_current cur
                          WHERE cur.project_id = f.id
                      )
                """)
            ).scalar_one()
        )
        stuck_award_announced = find_stuck_award_announced_projects(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        winner_leaks = find_reopened_or_terminated_winner_leaks(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        stage_al_conflicts = find_project_stage_award_line_conflicts(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        excl_arr = sorted(excluded_sources)
        active_cluster_multi_project_rows = conn.execute(
            text("""
                SELECT m.cluster_id, COUNT(DISTINCT c.project_id) AS pp_cnt
                FROM dom_project_cluster_members m
                JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                WHERE c.project_id IS NOT NULL
                  AND NOT (c.source_id = ANY(:excl))
                GROUP BY m.cluster_id
                HAVING COUNT(DISTINCT c.project_id) > 1
                ORDER BY pp_cnt DESC, m.cluster_id ASC
                LIMIT 25
            """),
            {"excl": excl_arr},
        ).all()
        active_cluster_multi_project_count = int(
            conn.execute(
                text("""
                    SELECT COUNT(*) FROM (
                        SELECT m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                        WHERE c.project_id IS NOT NULL
                          AND NOT (c.source_id = ANY(:excl))
                        GROUP BY m.cluster_id
                        HAVING COUNT(DISTINCT c.project_id) > 1
                    ) t
                """),
                {"excl": excl_arr},
            ).scalar_one()
        )
        cluster_stage_desync_notices = int(
            conn.execute(
                text("""
                    SELECT COUNT(*)
                    FROM dom_project_cluster_members m
                    JOIN dom_project_clusters pcl ON pcl.cluster_id = m.cluster_id
                    JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                    WHERE pcl.cluster_stage IS NOT NULL
                      AND NOT (c.source_id = ANY(:excl))
                      AND c.project_stage IS DISTINCT FROM pcl.cluster_stage
                """),
                {"excl": excl_arr},
            ).scalar_one()
        )
        cluster_stage_desync_lines = int(
            conn.execute(
                text("""
                    SELECT COUNT(*)
                    FROM dom_award_lines al
                    JOIN dom_project_clusters pcl ON pcl.cluster_id = al.cluster_id
                    WHERE pcl.cluster_stage IS NOT NULL
                      AND (al.is_project_active OR al.is_stage_active)
                      AND NOT (al.source_id = ANY(:excl))
                      AND al.project_stage IS DISTINCT FROM pcl.cluster_stage
                """),
                {"excl": excl_arr},
            ).scalar_one()
        )
        cluster_stage_desync_count = cluster_stage_desync_notices + cluster_stage_desync_lines

    passed = (
        unclustered == 0
        and not cross_scope_merges
        and not high_entropy_splits
        and not high_entropy_project_splits
        and orphan_active_projects == 0
        and not stuck_award_announced
        and not winner_leaks
        and not stage_al_conflicts
        and active_cluster_multi_project_count == 0
        and cluster_stage_desync_count == 0
    )
    return {
        "id": "INV-02",
        "severity": "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": active_notices,
            "total_clusters": total_clusters,
            "total_members": total_members,
            "unclustered_active_notices": unclustered,
            "cross_scope_merges": len(cross_scope_merges),
            "high_entropy_code_splits": len(high_entropy_splits),
            "high_entropy_code_project_splits": len(high_entropy_project_splits),
            "incoherent_batch_code_splits": incoherent_batch_code_splits,
            "reopened_or_terminated_winner_leaks": len(winner_leaks),
            "project_stage_award_line_conflicts": len(stage_al_conflicts),
            "content_dup_count": content_dups,
            "multi_member_clusters": multi_stage_clusters,
            "orphan_active_projects": orphan_active_projects,
            "stuck_award_announced_projects": len(stuck_award_announced),
            "active_cluster_multi_project_count": active_cluster_multi_project_count,
            "cluster_stage_desync_notices": cluster_stage_desync_notices,
            "cluster_stage_desync_lines": cluster_stage_desync_lines,
            "cluster_stage_desync_count": cluster_stage_desync_count,
        },
        "samples": {
            "cross_scope_merges": cross_scope_merges,
            "high_entropy_code_splits": high_entropy_splits,
            "high_entropy_code_project_splits": high_entropy_project_splits,
            "stuck_award_announced_projects": stuck_award_announced[:20],
            "active_cluster_multi_projects": [
                {"cluster_id": str(r[0]), "pp_count": int(r[1])}
                for r in active_cluster_multi_project_rows
            ],
        },
    }


def check_inv03_temporal_and_regions(
    dom_db,
    *,
    excluded_sources: set[str],
    # Unlocalized national-public-resources aggregator notices remain NULL under Wave 4A anti-fabrication rules (~4% live),
    # while all 39 non-aggregator regional & central-SOE portals strictly enforce 0 null regions.
    max_null_region_ratio: float = 0.05,
    gateway_url: str | None = None,
    bearer: str | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-03 (P0/P1): 0 null published_at, 0 future dates, 0 non-aggregator & <5% overall null region, published_desc sort & 100000 coverage."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        row = conn.execute(
            text(f"""
                SELECT
                    count(*) AS total,
                    count(*) FILTER (WHERE c.published_at IS NULL) AS null_pub,
                    count(*) FILTER (
                        WHERE c.published_at > COALESCE(c.observed_at, c.first_observed_at) + interval '24 hours'
                           OR c.published_at < '2010-01-01T00:00:00Z'::timestamptz
                    ) AS bad_pub,
                    count(*) FILTER (WHERE c.region_code IS NULL OR c.region_code = '') AS null_region,
                    count(*) FILTER (
                        WHERE (c.region_code IS NULL OR c.region_code = '')
                          AND c.source_id <> 'national-public-resources'
                    ) AS non_agg_null_region
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
            """),
            filt_params,
        ).one()
        total, null_pub, bad_pub, null_region, non_agg_null_region = (
            int(row[0]),
            int(row[1]),
            int(row[2]),
            int(row[3]),
            int(row[4]),
        )

        # Wave 20 INV-03 checks: bogus 140000, Beijing/Changchun Chaoyang vs Liaoning bleed, agency prefix overrides
        national_bogus_140000_count = 0
        for fid_r, skey_r, content_r in conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.fact_id, df.source_key, dv.content
                FROM dom_proc_notices_current c
                JOIN dom_facts df ON df.id = c.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                WHERE {filt_sql}
                  AND c.source_id = 'national-public-resources'
                  AND c.region_code = '140000'
            """),
            filt_params,
        ):
            if isinstance(content_r, dict):
                eff_r = effective_region_code(content_r, source_key=skey_r)
                if eff_r != "140000":
                    national_bogus_140000_count += 1

        beijing_chaoyang_misattr_count = 0
        beijing_chaoyang_liaoning_bleed_count = 0
        for fid_r, reg_r, title_r, buyer_r, skey_r, content_r in conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.fact_id, c.region_code, c.title, c.buyer_name, df.source_key, dv.content
                FROM dom_proc_notices_current c
                JOIN dom_facts df ON df.id = c.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                WHERE {filt_sql}
                  AND (c.region_code IN ('110105', '220104') OR c.region_code LIKE '2113%')
            """),
            filt_params,
        ):
            eff_r = effective_region_code(content_r, source_key=skey_r) if isinstance(content_r, dict) else ""
            if reg_r in ("110105", "220104"):
                # Allow same-province province-to-district inheritance from M4.3
                # (e.g., 110000 -> 110105 or 220000 -> 220104) while still flagging
                # cross-province or cross-district Chaoyang misattribution.
                is_same_prov_inherited = bool(
                    eff_r and eff_r.endswith("0000") and eff_r[:2] == reg_r[:2]
                )
                if eff_r and eff_r != reg_r and not is_same_prov_inherited:
                    beijing_chaoyang_misattr_count += 1
            elif isinstance(reg_r, str) and reg_r.startswith("2113"):
                tb = f"{title_r or ''} {buyer_r or ''}"
                if (eff_r and (eff_r.startswith("11") or eff_r.startswith("22"))) or "北京" in tb or "长春" in tb:
                    beijing_chaoyang_liaoning_bleed_count += 1

        agency_prefix_region_override_count = 0
        for fid_r, reg_r, title_r, skey_r, content_r in conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.fact_id, c.region_code, c.title, df.source_key, dv.content
                FROM dom_proc_notices_current c
                JOIN dom_facts df ON df.id = c.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                WHERE {filt_sql}
                  AND c.region_code IS NOT NULL
                  AND c.region_code <> ''
                  AND (
                      c.title LIKE '%代理%'
                      OR c.title LIKE '%招投标%'
                      OR dv.content->'agency'->>'name_raw' IS NOT NULL
                  )
            """),
            filt_params,
        ):
            if not isinstance(content_r, dict):
                continue
            eff_r = effective_region_code(content_r, source_key=skey_r)
            if not eff_r or eff_r == reg_r or eff_r[:2] == str(reg_r)[:2]:
                continue
            ag_name = ((content_r.get("agency") or {}).get("name_raw") or "") if isinstance(content_r.get("agency"), dict) else ""
            ag_reg = resolve_region(ag_name) if ag_name else None
            if (ag_reg and ag_reg == reg_r) or (isinstance(title_r, str) and strip_agency_about_prefix(title_r) != title_r):
                agency_prefix_region_override_count += 1

    null_region_ratio = round(null_region / total, 4) if total else 0.0
    gw_metrics: dict[str, Any] = {}
    gw_failures: list[str] = []

    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        st_sort, sort_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"kind": "notice"}, "sort": "published_desc", "page_size": 50},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_sort != 200 or not isinstance(sort_body, dict):
            gw_failures.append(f"published_desc HTTP {st_sort}")
        else:
            hits = sort_body.get("hits") or []
            gw_null_pub = 0
            saw_body_by_day: set[str] = set()
            sort_inversions = 0
            # Under valid same-day tie-break (non-estimated notice_body beats estimated fallback),
            # once an estimated hit appears on day D, NO non-estimated notice_body hit may appear later on the same day D.
            est_seen_by_day: set[str] = set()
            for hit in hits:
                s = hit.get("summary") or {}
                pub = s.get("published_at")
                if not isinstance(pub, str) or not pub:
                    gw_null_pub += 1
                    continue
                try:
                    dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                    day_cst = (dt + timedelta(hours=_CHINA_TZ_OFFSET_HOURS)).date().isoformat()
                except ValueError:
                    gw_null_pub += 1
                    continue
                est = bool(s.get("published_at_estimated"))
                if est:
                    est_seen_by_day.add(day_cst)
                else:
                    saw_body_by_day.add(day_cst)
                    if day_cst in est_seen_by_day:
                        sort_inversions += 1
            gw_metrics["published_desc_checked"] = len(hits)
            gw_metrics["published_desc_null_pub"] = gw_null_pub
            gw_metrics["published_desc_same_day_inversions"] = sort_inversions
            if gw_null_pub > 0:
                gw_failures.append(f"published_desc returned {gw_null_pub} null published_at")
            if sort_inversions > 0:
                gw_failures.append(f"published_desc had {sort_inversions} same-day estimated inversions")

        st_reg, reg_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"region": "100000"}, "page_size": 1},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_reg != 200 or not isinstance(reg_body, dict):
            gw_failures.append(f"region=100000 HTTP {st_reg}")
        else:
            reg_hits = reg_body.get("total_hits")
            gw_metrics["region_100000_total_hits"] = reg_hits
            if not isinstance(reg_hits, int) or reg_hits <= 0:
                gw_failures.append(f"region=100000 total_hits={reg_hits}")

    passed = (
        null_pub == 0
        and bad_pub == 0
        and non_agg_null_region == 0
        and null_region_ratio < max_null_region_ratio
        and national_bogus_140000_count == 0
        and beijing_chaoyang_misattr_count == 0
        and beijing_chaoyang_liaoning_bleed_count == 0
        and agency_prefix_region_override_count == 0
        and not gw_failures
    )
    return {
        "id": "INV-03",
        "severity": "P0" if (null_pub or bad_pub) else "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": total,
            "null_published_at_count": null_pub,
            "invalid_or_future_published_at_count": bad_pub,
            "null_region_code_count": null_region,
            "non_aggregator_null_region_count": non_agg_null_region,
            "null_region_code_ratio": null_region_ratio,
            "national_bogus_140000_count": national_bogus_140000_count,
            "beijing_chaoyang_misattr_count": beijing_chaoyang_misattr_count,
            "beijing_chaoyang_liaoning_bleed_count": beijing_chaoyang_liaoning_bleed_count,
            "agency_prefix_region_override_count": agency_prefix_region_override_count,
            **gw_metrics,
        },
        "failures": gw_failures,
    }


def check_inv04_canon_and_org_dossiers(
    dom_db,
    ent_db=None,
    *,
    excluded_sources: set[str],
    top_n: int = 500,
    gateway_url: str | None = None,
    bearer: str | None = None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ssl: ssl.SSLContext | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
    max_org_lookup_ms: float = 200.0,
    max_ent_lookup_ms: float = 200.0,
) -> dict[str, Any]:
    """INV-04 (P0/P1): Top-500 & 5-slice Top-30 buyer/winner/candidate/brand hygiene + org_* lookup latency/dedup & s03 health."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    params = {**filt_params, "top_n": top_n}
    bad_al_orgs: list[dict[str, str]] = []
    bad_al_orgs_total = 0
    al_orgs_checked = 0
    bad_nc_orgs: list[dict[str, str]] = []
    bad_nc_orgs_total = 0
    nc_orgs_checked = 0
    bad_os_orgs: list[dict[str, str]] = []
    bad_os_orgs_total = 0
    os_orgs_checked = 0
    emptied_real_orgs: list[dict[str, str]] = []
    emptied_real_orgs_total = 0
    emptied_real_orgs_checked = 0

    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        top_buyers = [
            r[0]
            for r in conn.execute(
                text(f"""
                    SELECT c.buyer_name, count(*) AS cnt
                    FROM dom_proc_notices_current c
                    WHERE {filt_sql} AND c.buyer_name IS NOT NULL AND c.buyer_name <> ''
                    GROUP BY c.buyer_name
                    ORDER BY cnt DESC, c.buyer_name ASC
                    LIMIT :top_n
                """),
                params,
            ).all()
        ]
        top_winners = [
            r[0]
            for r in conn.execute(
                text(f"""
                    SELECT w, count(*) AS cnt
                    FROM dom_proc_notices_current c
                    CROSS JOIN LATERAL unnest(c.winner_names) AS w
                    WHERE {filt_sql} AND w IS NOT NULL AND w <> ''
                    GROUP BY w
                    ORDER BY cnt DESC, w ASC
                    LIMIT :top_n
                """),
                params,
            ).all()
        ]
        html_tag_residue_notices_count = 0
        html_tag_residue_notices: list[dict[str, str]] = []
        html_tag_residue_org_profiles_count = 0
        nc_stream = conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.fact_id, c.project_code, c.title, c.buyer_name, c.winner_names
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
            """),
            filt_params,
        )
        for fid, pcode, ntitle, bname, wnames in nc_stream:
            for fld, val in (("project_code", pcode), ("title", ntitle), ("buyer", bname)):
                if isinstance(val, str) and val and STRICT_HTML_TAG_RE.search(val):
                    html_tag_residue_notices_count += 1
                    if len(html_tag_residue_notices) < 20:
                        html_tag_residue_notices.append({"fact_id": str(fid), "field": fld, "raw": val[:120]})
            if isinstance(bname, str) and bname:
                nc_orgs_checked += 1
                cn = clean_org_name(bname)
                if not cn or cn != bname or is_junk_procurement_org(bname) or _DIRTY_ORG_KV_RE.search(bname):
                    bad_nc_orgs_total += 1
                    if len(bad_nc_orgs) < 20:
                        bad_nc_orgs.append({"fact_id": str(fid), "role": "buyer", "raw": bname, "cleaned": cn})
            for w in wnames or ():
                if isinstance(w, str) and w:
                    if STRICT_HTML_TAG_RE.search(w):
                        html_tag_residue_notices_count += 1
                        if len(html_tag_residue_notices) < 20:
                            html_tag_residue_notices.append({"fact_id": str(fid), "field": "winner", "raw": w[:120]})
                    nc_orgs_checked += 1
                    cn = clean_org_name(w)
                    if not cn or cn != w or is_junk_procurement_org(w) or _DIRTY_ORG_KV_RE.search(w):
                        bad_nc_orgs_total += 1
                        if len(bad_nc_orgs) < 20:
                            bad_nc_orgs.append({"fact_id": str(fid), "role": "winner", "raw": w, "cleaned": cn})
        al_filt_sql, al_filt_params = _active_source_filter(excluded_sources, alias="al")
        al_stream = conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT al.fact_id, al.buyer_name, al.winner_name
                FROM dom_award_lines al
                WHERE {al_filt_sql}
            """),
            al_filt_params,
        )
        for fid, bname, wname in al_stream:
            for role, nm in (("buyer", bname), ("winner", wname)):
                if isinstance(nm, str) and nm:
                    al_orgs_checked += 1
                    cn = clean_org_name(nm)
                    if not cn or cn != nm or is_junk_procurement_org(nm) or _DIRTY_ORG_KV_RE.search(nm):
                        bad_al_orgs_total += 1
                        if len(bad_al_orgs) < 20:
                            bad_al_orgs.append({"fact_id": str(fid), "role": role, "raw": nm, "cleaned": cn})
        raw_stream = conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.fact_id,
                       v.content->'buyer'->>'name_raw' AS buyer_raw,
                       v.content->'contract'->'supplier'->>'name_raw' AS supplier_raw,
                       jsonb_path_query_array(v.content, '$.lots[*].bid_results[*].bidder.name_raw') AS br_raws,
                       jsonb_path_query_array(v.content, '$.lots[*].winners[*].bidder.name_raw') AS w_raws
                FROM dom_proc_notices_current c
                JOIN dom_facts f ON f.id = c.fact_id
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE {filt_sql}
            """),
            filt_params,
        )
        for fid, buyer_raw, supplier_raw, br_raws, w_raws in raw_stream:
            org_slots: list[tuple[str, Any]] = [("buyer", buyer_raw), ("supplier", supplier_raw)]
            for arr in (br_raws, w_raws):
                if isinstance(arr, list):
                    for item in arr:
                        org_slots.append(("bidder", item))
            for role, raw_name in org_slots:
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                emptied_real_orgs_checked += 1
                if _is_false_emptied_real_org(raw_name):
                    emptied_real_orgs_total += 1
                    if len(emptied_real_orgs) < 20:
                        emptied_real_orgs.append({"fact_id": str(fid), "role": role, "raw": raw_name.strip()})

    top_candidates: list[str] = []
    null_public_org_id = 0
    consortium_org_profiles = 0
    ent_profiles_checked = 0
    stale_mentions_count = 0
    bad_org_profiles: list[str] = []
    max_ent_lookup_ms_seen = 0.0
    ent_errors: list[str] = []
    if ent_db is not None:
        ent_filt_sql, ent_filt_params = _active_source_filter(excluded_sources, alias="m")
        with ent_db.tx() as ent_conn:
            ent_conn.execute(text("SET TRANSACTION READ ONLY"))
            stale_mentions_count = int(
                ent_conn.execute(
                    text("""
                        WITH lv AS (
                            SELECT fact_id, max(fact_version) AS mv
                            FROM ent_public_org_mentions
                            GROUP BY fact_id
                        )
                        SELECT count(*)
                        FROM ent_public_org_mentions m
                        JOIN lv
                          ON lv.fact_id = m.fact_id AND m.fact_version < lv.mv
                    """)
                ).scalar_one()
            )
            top_candidates = [
                r[0]
                for r in ent_conn.execute(
                    text(f"""
                        WITH latest_versions AS (
                            SELECT fact_id, max(fact_version) AS fv
                            FROM ent_public_org_mentions
                            GROUP BY fact_id
                        )
                        SELECT m.name_raw, count(*) AS cnt
                        FROM ent_public_org_mentions m
                        JOIN latest_versions lv
                          ON lv.fact_id = m.fact_id AND lv.fv = m.fact_version
                        WHERE {ent_filt_sql} AND m.role = 'candidate' AND m.name_raw <> ''
                        GROUP BY m.name_raw
                        ORDER BY cnt DESC, m.name_raw ASC
                        LIMIT :top_n
                    """),
                    {**ent_filt_params, "top_n": top_n},
                ).all()
            ]
            null_public_org_id = int(
                ent_conn.execute(
                    text("SELECT count(*) FROM ent_public_org_profiles WHERE public_org_id IS NULL")
                ).scalar_one()
            )
            consortium_org_profiles = int(
                ent_conn.execute(
                    text("""
                        SELECT count(*) FROM ent_public_org_profiles
                        WHERE (
                            display_name ~ '(联合体|牵头人|成员单位)'
                            AND (
                                display_name ~ '(牵头人|成员单位|[；;])'
                                OR display_name !~ '(项目经理部|工程总承包部|总承包部|项目部|指挥部|分部|经理部)$'
                            )
                        )
                           OR position(E'\n' in display_name) > 0
                    """)
                ).scalar_one()
            )
            p_after = ""
            while True:
                p_rows = ent_conn.execute(
                    text("""
                        SELECT profile_key, display_name
                        FROM ent_public_org_profiles
                        WHERE profile_key > :after
                        ORDER BY profile_key ASC
                        LIMIT 500
                    """),
                    {"after": p_after},
                ).all()
                if not p_rows:
                    break
                for pk, disp in p_rows:
                    p_after = pk
                    ent_profiles_checked += 1
                    if isinstance(disp, str) and STRICT_HTML_TAG_RE.search(disp):
                        html_tag_residue_org_profiles_count += 1
                    if not isinstance(disp, str) or is_junk_procurement_org(disp):
                        bad_org_profiles.append(str(disp))
                    else:
                        cn = clean_org_name(disp)
                        parts = split_consortium_orgs(disp)
                        if not cn or cn != disp or len(parts) != 1 or parts[0] != disp:
                            bad_org_profiles.append(disp)
            ent_probe_terms = ["华为"]
            if top_winners:
                ent_probe_terms.append(top_winners[0][:12])
            for eterm in ent_probe_terms:
                t_ent0 = time.monotonic()
                ent_conn.execute(
                    text("""
                        SELECT profile_key, public_org_id, display_name
                        FROM ent_public_org_profiles
                        WHERE name_norm LIKE :pat ESCAPE '\\'
                        ORDER BY mention_count DESC
                        LIMIT 5
                    """),
                    {"pat": f"%{eterm}%"},
                ).all()
                ent_ms = (time.monotonic() - t_ent0) * 1000.0
                if ent_ms > max_ent_lookup_ms_seen:
                    max_ent_lookup_ms_seen = ent_ms
                if ent_ms > max_ent_lookup_ms:
                    ent_errors.append(f"ent lookup '{eterm}' latency {ent_ms:.1f}ms > {max_ent_lookup_ms:.1f}ms")

    gw_errors: list[str] = []
    brand_counter: Counter[str] = Counter()
    # Stream explicit item brands from active notices if no OpenSearch agg; merge OpenSearch brands.raw when available
    if opensearch_url:
        st_agg, agg_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
            payload={
                "size": 0,
                "query": {"bool": {"filter": [{"term": {"ref.kind": "notice"}}, {"term": {"withdrawn": False}}]}},
                "aggs": {"top_brands": {"terms": {"field": "brands.raw", "size": top_n}}},
            },
            ssl_context=opensearch_ssl,
        )
        if st_agg != 200 or not isinstance(agg_body, dict):
            gw_errors.append(f"OpenSearch top_brands agg HTTP {st_agg}")
        else:
            for bucket in ((agg_body.get("aggregations") or {}).get("top_brands") or {}).get("buckets") or ():
                if bucket.get("key"):
                    brand_counter[str(bucket["key"])] += int(bucket.get("doc_count") or 1)
        for os_fld, role_lbl in (("buyer.raw", "buyer"), ("winners.raw", "winner")):
            after_key: dict[str, Any] | None = None
            while True:
                comp_spec: dict[str, Any] = {
                    "size": 1000,
                    "sources": [{"org": {"terms": {"field": os_fld}}}],
                }
                if after_key is not None:
                    comp_spec["after"] = after_key
                scan_payload: dict[str, Any] = {
                    "size": 0,
                    "query": {"bool": {"filter": [{"term": {"ref.kind": "notice"}}, {"term": {"withdrawn": False}}]}},
                    "aggs": {"orgs": {"composite": comp_spec}},
                }
                st_os_scan, os_scan_body = http_json(
                    "POST",
                    f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
                    payload=scan_payload,
                    ssl_context=opensearch_ssl,
                )
                if st_os_scan != 200 or not isinstance(os_scan_body, dict):
                    gw_errors.append(f"OpenSearch org composite scan[{os_fld}] HTTP {st_os_scan}")
                    break
                org_agg = ((os_scan_body.get("aggregations") or {}).get("orgs") or {})
                buckets = org_agg.get("buckets") or []
                if not buckets:
                    break
                for bucket in buckets:
                    nm = (bucket.get("key") or {}).get("org")
                    if isinstance(nm, str) and nm:
                        os_orgs_checked += 1
                        cn = clean_org_name(nm)
                        if not cn or cn != nm or is_junk_procurement_org(nm) or _DIRTY_ORG_KV_RE.search(nm):
                            bad_os_orgs_total += 1
                            if len(bad_os_orgs) < 20:
                                bad_os_orgs.append({
                                    "field": os_fld,
                                    "role": role_lbl,
                                    "raw": nm,
                                    "cleaned": cn,
                                    "doc_count": int(bucket.get("doc_count") or 0),
                                })
                after_key = org_agg.get("after_key")
                if not after_key or len(buckets) < 1000:
                    break
    if not brand_counter:
        bcursor = ""
        while True:
            with dom_db.tx() as dom_conn:
                dom_conn.execute(text("SET TRANSACTION READ ONLY"))
                brows = dom_conn.execute(
                    text(f"""
                        SELECT c.fact_id, dv.content
                        FROM dom_proc_notices_current c
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                        WHERE {filt_sql} AND c.fact_id > :after
                        ORDER BY c.fact_id ASC
                        LIMIT :limit
                    """),
                    {**filt_params, "after": bcursor, "limit": BATCH_SIZE},
                ).all()
            if not brows:
                break
            for fid, content in brows:
                bcursor = fid
                if not isinstance(content, dict):
                    continue
                for lot in content.get("lots") or ():
                    for item in lot.get("items") or ():
                        b = item.get("brand") if isinstance(item, dict) else None
                        if isinstance(b, dict) and isinstance(b.get("value"), str) and b["value"].strip():
                            brand_counter[b["value"].strip()] += 1
        brand_list = [b for b, _ in brand_counter.most_common(top_n)]
    else:
        brand_list = [b for b, _ in brand_counter.most_common(top_n)]

    # Wave 20 INV-04 checks: CJK spaced brands & multi-winner brand bleed
    cjk_spaced_brands_count = 0
    multi_winner_brand_bleed_count = 0
    with dom_db.tx() as b_conn:
        b_conn.execute(text("SET TRANSACTION READ ONLY"))
        distinct_cur_brands = b_conn.execute(
            text(f"""
                SELECT DISTINCT b
                FROM dom_proc_notices_current c
                CROSS JOIN LATERAL unnest(c.brands) AS b
                WHERE {filt_sql} AND b IS NOT NULL AND b <> ''
            """),
            filt_params,
        ).scalars().all()
        seen_cjk_spaced = {b for b in distinct_cur_brands if isinstance(b, str) and strip_cjk_inner_spaces(b) != b}
        abl_filt_sql, abl_filt_params = _active_source_filter(excluded_sources, alias="abl")
        distinct_abl_brands = b_conn.execute(
            text(f"""
                SELECT DISTINCT abl.brand
                FROM dom_award_brand_lines abl
                WHERE {abl_filt_sql} AND abl.brand IS NOT NULL AND abl.brand <> ''
            """),
            abl_filt_params,
        ).scalars().all()
        seen_cjk_spaced.update(b for b in distinct_abl_brands if isinstance(b, str) and strip_cjk_inner_spaces(b) != b)
        cjk_spaced_brands_count = len(seen_cjk_spaced)

        al_filt_sql, al_filt_params = _active_source_filter(excluded_sources, alias="al")
        mw_rows = b_conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                WITH multi_win AS (
                    SELECT al.fact_id
                    FROM dom_award_lines al
                    WHERE {al_filt_sql}
                      AND al.is_project_active IS TRUE
                      AND al.stage = 'award'
                      AND al.winner_name IS NOT NULL
                    GROUP BY al.fact_id, al.lot_key_norm
                    HAVING count(DISTINCT al.winner_name) >= 2
                       AND bool_or(cardinality(al.brands) > 0)
                )
                SELECT al.line_id, al.fact_id, al.source_id, al.cluster_id, al.brands,
                       dv.content
                FROM dom_award_lines al
                JOIN dom_facts df ON df.id = al.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE al.fact_id IN (SELECT fact_id FROM multi_win)
                  AND al.is_project_active IS TRUE
                  AND al.stage = 'award'
                  AND cardinality(al.brands) > 0
                ORDER BY al.fact_id ASC, al.line_id ASC
            """),
            al_filt_params,
        )
        cached_expected_by_fid: dict[str, dict[str, list[str]]] = {}
        bleeding_fids: set[str] = set()
        for line_id, fid_w, sid_w, cid_w, persisted_brands, content_w in mw_rows:
            if fid_w not in cached_expected_by_fid:
                cached_expected_by_fid.clear()
                exp_map: dict[str, list[str]] = {}
                if isinstance(content_w, dict):
                    for exp_row in extract_award_lines(
                        content_w,
                        source_id=str(sid_w),
                        cluster_id=str(cid_w or fid_w),
                    ):
                        exp_map[str(exp_row["line_id"])] = list(exp_row.get("brands") or ())
                cached_expected_by_fid[fid_w] = exp_map
            expected_brands = cached_expected_by_fid[fid_w].get(str(line_id))
            if expected_brands is not None and list(persisted_brands or ()) != expected_brands:
                bleeding_fids.add(str(fid_w))
        multi_winner_brand_bleed_count = len(bleeding_fids)

    bad_buyers = check_org_list_hygiene(top_buyers)
    bad_winners = check_org_list_hygiene(top_winners)
    bad_candidates = check_org_list_hygiene(top_candidates)
    brand_hygiene = check_brand_list_hygiene(brand_list)

    gw_org_checks = 0
    max_lookup_ms = 0.0
    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        analytics_slices = (
            ("global", {}),
            ("slice_candidate", {"notice_type": "candidate"}),
            ("slice_award", {"notice_type": "award"}),
            ("slice_security_weak_current", {"category": "security_weak_current"}),
            ("slice_medical_equipment", {"category": "medical_equipment"}),
            ("slice_works", {"procurement_category": "works"}),
            ("slice_it_software", {"category": "it_software"}),
            ("slice_office_supplies", {"category": "office_supplies"}),
            ("slice_electrical_power", {"category": "electrical_power"}),
        )
        global_analytics_tp: int | None = None
        for slice_name, extra_q in analytics_slices:
            st_an, an_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search/analytics",
                payload={"query": {"kind": "notice", **extra_q}, "top_n": 30},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_an != 200 or not isinstance(an_body, dict):
                gw_errors.append(f"/v1/search/analytics[{slice_name}] HTTP {st_an}")
                continue
            tn_val = an_body.get("total_notices")
            tp_val = an_body.get("total_projects")
            if slice_name == "global" and isinstance(tp_val, int):
                global_analytics_tp = tp_val
            if isinstance(tn_val, int) and isinstance(tp_val, int) and tp_val > tn_val:
                gw_errors.append(f"analytics[{slice_name}] total_projects ({tp_val}) > total_notices ({tn_val})")
            for key_name, checker in (
                ("top_buyers", check_org_list_hygiene),
                ("top_winners", check_org_list_hygiene),
                ("top_candidates", check_org_list_hygiene),
            ):
                vals = [b.get("value", "") for b in (an_body.get(key_name) or ()) if isinstance(b, dict)]
                bad = checker(vals)
                if bad:
                    gw_errors.append(f"analytics[{slice_name}].{key_name} junk: {bad[:5]}")
            brand_vals = [b.get("value", "") for b in (an_body.get("top_brands") or ()) if isinstance(b, dict)]
            bh = check_brand_list_hygiene(brand_vals)
            if bh["junk_brands"] or bh["alias_splits"] or bh["unnormalized_aliases"]:
                gw_errors.append(f"analytics[{slice_name}].top_brands hygiene violation: {bh}")

        if isinstance(global_analytics_tp, int) and global_analytics_tp > 0:
            st_sp, sp_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search",
                payload={"group_by": "project", "query": {"kind": "notice"}, "page_size": 5},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_sp != 200 or not isinstance(sp_body, dict):
                gw_errors.append(f"global group_by=project search HTTP {st_sp}")
            else:
                search_tp = sp_body.get("total_hits")
                if not isinstance(search_tp, int) or search_tp <= 0:
                    gw_errors.append(f"global group_by=project missing total_hits: {search_tp!r}")
                else:
                    drift = abs(search_tp - global_analytics_tp) / max(global_analytics_tp, 1)
                    if drift > 0.02:
                        gw_errors.append(
                            f"cross-endpoint project_groups drift: /v1/search(group_by=project)={search_tp} "
                            f"vs /v1/search/analytics.total_projects={global_analytics_tp} (drift={drift:.3%})"
                        )

        st_s03, s03_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={
                "group_by": "project",
                "query": {"kind": "notice", "text": "运维", "procurement_category": "services"},
                "page_size": 5,
            },
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_s03 != 200 or not isinstance(s03_body, dict) or s03_body.get("total_hits") is None or s03_body.get("facets") is None:
            gw_errors.append(f"s03_it_om_services search failed or returned null total_hits/facets: status={st_s03}")

        # Verify org_* lookup & dossier endpoints (0 x 503, 200/404 only, zero duplicate norm names, < max_org_lookup_ms)
        from urllib.parse import quote
        http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote('华为')}&limit=1",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        probe_terms = ["华为"]
        if top_winners:
            probe_terms.append(top_winners[0][:12])
        org_ids: list[str] = []
        for term in probe_terms:
            t0 = time.monotonic()
            st_lk, lk_body = http_json(
                "GET",
                f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote(term)}&limit=5",
                headers=headers,
                ssl_context=gateway_ssl,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            gw_org_checks += 1
            if st_lk != 200 or not isinstance(lk_body, dict):
                gw_errors.append(f"organizations/lookup?q={term} HTTP {st_lk}")
                continue
            if elapsed_ms > max_org_lookup_ms:
                t1 = time.monotonic()
                st_lk2, lk_body2 = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={quote(term)}&limit=5",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                elapsed2_ms = (time.monotonic() - t1) * 1000.0
                gw_org_checks += 1
                if st_lk2 != 200 or not isinstance(lk_body2, dict):
                    gw_errors.append(f"organizations/lookup?q={term} retry HTTP {st_lk2}")
                    continue
                elapsed_ms = min(elapsed_ms, elapsed2_ms)
                lk_body = lk_body2
            if elapsed_ms > max_lookup_ms:
                max_lookup_ms = elapsed_ms
            if elapsed_ms > max_org_lookup_ms:
                gw_errors.append(f"organizations/lookup?q={term} latency {elapsed_ms:.1f}ms > {max_org_lookup_ms:.1f}ms")
            seen_norm_names: set[str] = set()
            for item in lk_body.get("items") or ():
                oid = item.get("org_id")
                if isinstance(oid, str) and oid.startswith("org_") and oid not in org_ids:
                    org_ids.append(oid)
                nm = item.get("name")
                if isinstance(nm, str) and nm.strip():
                    norm_nm = (clean_org_name(nm) or nm.strip()).lower()
                    if norm_nm in seen_norm_names:
                        gw_errors.append(f"organizations/lookup?q={term} duplicate normalized profile: {norm_nm}")
                    seen_norm_names.add(norm_nm)
        for oid in org_ids[:5]:
            st_obj, obj_body = http_json(
                "GET",
                f"{gateway_url.rstrip('/')}/v1/objects/{oid}",
                headers=headers,
                ssl_context=gateway_ssl,
            )
            gw_org_checks += 1
            if st_obj != 200 or not isinstance(obj_body, dict):
                gw_errors.append(f"GET /v1/objects/{oid} HTTP {st_obj}")
            for sec_name in ("summary", "registration", "won_history"):
                st_sec, _ = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{oid}/sections/{sec_name}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                gw_org_checks += 1
                if st_sec != 200:
                    gw_errors.append(f"GET /v1/objects/{oid}/sections/{sec_name} HTTP {st_sec}")
        st_404, _ = http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/v1/objects/org_00000000000000000000000000",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        gw_org_checks += 1
        if st_404 != 404:
            gw_errors.append(f"GET unknown org_* expected 404, got {st_404}")
        # W5-1: Lookup -> Dossier 0x404 closure and agency role parity.
        for lk_q in ("迈瑞", "GE", "戴尔", "飞利浦", "中建八局", "浙大一院"):
            st_lk, lk_body = http_json(
                "GET",
                f"{gateway_url.rstrip('/')}/v1/organizations/lookup?q={url_quote(lk_q, safe='')}&limit=5",
                headers=headers,
                ssl_context=gateway_ssl,
            )
            gw_org_checks += 1
            if st_lk != 200 or not isinstance(lk_body, dict):
                gw_errors.append(f"lookup q={lk_q} HTTP {st_lk}")
                continue
            for item in (lk_body.get("items") or [])[:3]:
                if not isinstance(item, dict):
                    continue
                oid = str(item.get("org_id") or "")
                if not oid.startswith("org_"):
                    continue
                st_obj, obj_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{oid}?sections=statistics",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                gw_org_checks += 1
                if st_obj != 200:
                    gw_errors.append(f"lookup({lk_q}) -> GET /v1/objects/{oid} HTTP {st_obj}")
                    continue
                roles = item.get("roles") if isinstance(item.get("roles"), list) else []
                secs = obj_body.get("sections") if isinstance(obj_body, dict) and isinstance(obj_body.get("sections"), dict) else {}
                stats_sec = secs.get("statistics") if isinstance(secs.get("statistics"), dict) else {}
                stats_items = stats_sec.get("items") if isinstance(stats_sec.get("items"), list) else []
                ag_cnt = int((stats_items[0].get("agency_count") if stats_items and isinstance(stats_items[0], dict) else 0) or 0)
                if ("agency" in roles) != (ag_cnt > 0):
                    gw_errors.append(f"agency role mismatch on {oid} ({item.get('name')}): lookup_roles={roles} vs agency_count={ag_cnt}")

    all_errors = [*ent_errors, *gw_errors]
    passed = (
        not bad_buyers
        and not bad_winners
        and not bad_candidates
        and not bad_org_profiles
        and not bad_al_orgs
        and not bad_nc_orgs
        and not bad_os_orgs
        and html_tag_residue_notices_count == 0
        and html_tag_residue_org_profiles_count == 0
        and emptied_real_orgs_total == 0
        and null_public_org_id == 0
        and consortium_org_profiles == 0
        and stale_mentions_count == 0
        and not brand_hygiene["junk_brands"]
        and not brand_hygiene["alias_splits"]
        and not brand_hygiene["unnormalized_aliases"]
        and cjk_spaced_brands_count == 0
        and multi_winner_brand_bleed_count == 0
        and not all_errors
    )
    return {
        "id": "INV-04",
        "severity": "P0" if (all_errors or bad_al_orgs or bad_nc_orgs or bad_os_orgs or html_tag_residue_notices_count > 0 or html_tag_residue_org_profiles_count > 0 or emptied_real_orgs_total > 0) else "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "top_buyers_checked": len(top_buyers),
            "top_winners_checked": len(top_winners),
            "top_candidates_checked": len(top_candidates),
            "ent_profiles_checked": ent_profiles_checked,
            "al_orgs_checked": al_orgs_checked,
            "nc_orgs_checked": nc_orgs_checked,
            "os_orgs_checked": os_orgs_checked,
            "emptied_real_orgs_checked": emptied_real_orgs_checked,
            "emptied_real_orgs_total": emptied_real_orgs_total,
            "stale_mentions_count": stale_mentions_count,
            "top_brands_checked": brand_hygiene["checked"],
            "bad_buyers_count": len(bad_buyers),
            "bad_winners_count": len(bad_winners),
            "bad_candidates_count": len(bad_candidates),
            "bad_org_profiles_count": len(bad_org_profiles),
            "bad_al_orgs_count": bad_al_orgs_total,
            "bad_nc_orgs_count": bad_nc_orgs_total,
            "bad_os_orgs_count": bad_os_orgs_total,
            "html_tag_residue_notices_count": html_tag_residue_notices_count,
            "html_tag_residue_org_profiles_count": html_tag_residue_org_profiles_count,
            "consortium_org_profiles_count": consortium_org_profiles,
            "null_public_org_id_count": null_public_org_id,
            "max_ent_lookup_ms": round(max_ent_lookup_ms_seen, 2),
            "max_lookup_ms": round(max_lookup_ms, 2),
            "junk_brands_count": len(brand_hygiene["junk_brands"]),
            "brand_alias_splits_count": len(brand_hygiene["alias_splits"]),
            "unnormalized_brand_aliases_count": len(brand_hygiene["unnormalized_aliases"]),
            "cjk_spaced_brands_count": cjk_spaced_brands_count,
            "multi_winner_brand_bleed_count": multi_winner_brand_bleed_count,
            "gateway_org_checks": gw_org_checks,
        },
        "samples": {
            "bad_buyers": bad_buyers[:10],
            "bad_winners": bad_winners[:10],
            "bad_candidates": bad_candidates[:10],
            "bad_org_profiles": bad_org_profiles[:10],
            "bad_al_orgs": bad_al_orgs[:10],
            "bad_nc_orgs": bad_nc_orgs[:10],
            "bad_os_orgs": bad_os_orgs[:10],
            "html_tag_residue_notices": html_tag_residue_notices[:10],
            "emptied_real_orgs": emptied_real_orgs[:20],
            "brand_hygiene": brand_hygiene,
            "gateway_errors": all_errors,
        },
    }


def check_inv05_yield_and_classification(
    dom_db,
    *,
    excluded_sources: set[str],
    min_buyer_yield: float = 0.75,
    min_pcat_yield: float = 0.70,
    min_award_priced_yield: float = 0.60,
) -> dict[str, Any]:
    """INV-05 (P1): Structured yields, works/goods classification precision, and amount sanity."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        agg = conn.execute(
            text(f"""
                SELECT
                    count(*) AS total,
                    count(*) FILTER (WHERE c.buyer_name IS NOT NULL AND c.buyer_name <> '') AS with_buyer,
                    count(*) FILTER (WHERE c.procurement_category IS NOT NULL AND c.procurement_category <> '') AS with_pcat,
                    count(*) FILTER (WHERE c.notice_type = 'award') AS awards,
                    count(*) FILTER (
                        WHERE c.notice_type = 'award'
                          AND c.award_amount_cny IS NOT NULL
                          AND c.award_amount_cny > 0
                    ) AS priced_awards,
                    count(*) FILTER (
                        WHERE c.budget_cny < 0 OR c.award_amount_cny < 0
                           OR c.budget_cny > 50000000000 OR c.award_amount_cny > 50000000000
                    ) AS amount_outliers
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
            """),
            filt_params,
        ).one()
        total, with_buyer, with_pcat, awards, priced_awards, amount_outliers = [int(x) for x in agg]
        fv_filt_sql, fv_filt_params = _active_source_filter(excluded_sources, alias="f")
        fv_outlier_rows = conn.execute(
            text(rf"""
                SELECT f.id, f.object_type
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.info_domain = 'INF-PROC'
                  AND f.object_type IN ('tendering.notice', 'tendering.procurement_project')
                  AND {fv_filt_sql}
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
                  AND (
                      (COALESCE(v.content->'budget'->>'currency', 'CNY') = 'CNY'
                       AND (v.content->'budget'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                       AND (v.content->'budget'->>'value')::numeric > 50000000000)
                      OR (COALESCE(v.content->'max_price'->>'currency', 'CNY') = 'CNY'
                       AND (v.content->'max_price'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                       AND (v.content->'max_price'->>'value')::numeric > 50000000000)
                      OR (COALESCE(v.content->'award_amount'->>'currency', 'CNY') = 'CNY'
                       AND (v.content->'award_amount'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                       AND (v.content->'award_amount'->>'value')::numeric > 50000000000)
                      OR EXISTS (
                          SELECT 1 FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) l
                          WHERE (COALESCE(l->'budget'->>'currency', 'CNY') = 'CNY'
                                 AND (l->'budget'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                                 AND (l->'budget'->>'value')::numeric > 50000000000)
                             OR (COALESCE(l->'max_price'->>'currency', 'CNY') = 'CNY'
                                 AND (l->'max_price'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                                 AND (l->'max_price'->>'value')::numeric > 50000000000)
                             OR (COALESCE(l->'award_amount'->>'currency', 'CNY') = 'CNY'
                                 AND (l->'award_amount'->>'value') ~ '^[0-9]+(\.[0-9]+)?$'
                                 AND (l->'award_amount'->>'value')::numeric > 50000000000)
                      )
                  )
            """),
            fv_filt_params,
        ).all()
        fact_version_amount_outliers = len(fv_outlier_rows)
        fact_version_amount_outlier_samples = [{"id": str(r[0]), "object_type": str(r[1])} for r in fv_outlier_rows[:10]]

    works_leak_samples: list[dict[str, str]] = []
    sw_services_leak_samples: list[dict[str, str]] = []
    cursor = ""
    while True:
        with dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    SELECT c.fact_id, c.procurement_category, c.title, c.categories
                    FROM dom_proc_notices_current c
                    WHERE {filt_sql}
                      AND c.procurement_category IN ('works', 'services')
                      AND c.fact_id > :after
                    ORDER BY c.fact_id ASC
                    LIMIT :limit
                """),
                {**filt_params, "after": cursor, "limit": BATCH_SIZE},
            ).all()
        if not rows:
            break
        for fid, pcat, title, cats in rows:
            cursor = fid
            recomputed = normalize_procurement_category(pcat, title or "", list(cats or ()))
            if pcat == "works" and recomputed != "works":
                if len(works_leak_samples) < 20:
                    works_leak_samples.append({"fact_id": fid, "title": title, "expected": str(recomputed)})
            elif pcat == "services" and recomputed == "goods":
                if len(sw_services_leak_samples) < 20:
                    sw_services_leak_samples.append({"fact_id": fid, "title": title, "expected": str(recomputed)})

    buyer_yield = round(with_buyer / total, 4) if total else 1.0
    pcat_yield = round(with_pcat / total, 4) if total else 1.0
    award_priced_yield = round(priced_awards / awards, 4) if awards else 1.0

    # Wave 20 INV-05 checks: header/junk project codes & stale disqualification requirements
    header_project_code_count = 0
    stale_disqualification_req_count = 0
    junk_requirement_count = 0
    junk_requirement_samples: list[str] = []
    with dom_db.tx() as inv5_conn:
        inv5_conn.execute(text("SET TRANSACTION READ ONLY"))
        for (pcode_val,) in inv5_conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT c.project_code
                FROM dom_proc_notices_current c
                WHERE {filt_sql}
                  AND c.project_code IS NOT NULL
                  AND c.project_code <> ''
            """),
            filt_params,
        ):
            if isinstance(pcode_val, str) and (
                pcode_val.strip() in _HEADER_CODE_LABELS or has_junk_project_code({"value": pcode_val})
            ):
                header_project_code_count += 1

        for (req_texts,) in inv5_conn.execution_options(stream_results=True, yield_per=BATCH_SIZE).execute(
            text(f"""
                SELECT jsonb_path_query_array(dv.content, '$.lots[*].requirements[*].text') AS req_texts
                FROM dom_proc_notices_current c
                JOIN dom_fact_versions dv ON dv.fact_id = c.fact_id AND dv.version = c.current_version
                WHERE {filt_sql}
                  AND jsonb_path_exists(dv.content, '$.lots[*].requirements[*]')
            """),
            filt_params,
        ):
            for el in req_texts or ():
                rtext = el.get("value") if isinstance(el, dict) else el
                if not isinstance(rtext, str):
                    continue
                if is_disqualification_reason_text(rtext):
                    stale_disqualification_req_count += 1
                if is_junk_requirement_text(rtext):
                    junk_requirement_count += 1
                    if len(junk_requirement_samples) < 10:
                        junk_requirement_samples.append(rtext)

    passed = (
        amount_outliers == 0
        and fact_version_amount_outliers == 0
        and not works_leak_samples
        and not sw_services_leak_samples
        and header_project_code_count == 0
        and stale_disqualification_req_count == 0
        and junk_requirement_count == 0
        and buyer_yield >= min_buyer_yield
        and pcat_yield >= min_pcat_yield
        and award_priced_yield >= min_award_priced_yield
    )
    return {
        "id": "INV-05",
        "severity": "P1",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "active_notices": total,
            "buyer_yield": buyer_yield,
            "procurement_category_yield": pcat_yield,
            "award_count": awards,
            "award_priced_yield": award_priced_yield,
            "amount_outliers": amount_outliers,
            "fact_version_amount_outliers": fact_version_amount_outliers,
            "works_leakage_count": len(works_leak_samples),
            "packaged_software_services_leak_count": len(sw_services_leak_samples),
            "header_project_code_count": header_project_code_count,
            "stale_disqualification_req_count": stale_disqualification_req_count,
            "junk_requirement_count": junk_requirement_count,
        },
        "samples": {
            "works_leakage": works_leak_samples,
            "packaged_software_services_leak": sw_services_leak_samples,
            "junk_requirement_samples": junk_requirement_samples,
            "fact_version_amount_outlier_samples": fact_version_amount_outlier_samples,
        },
    }


def check_inv06_rights_access_and_watches(
    *,
    packs_dir: str | Path,
    dom_db=None,
    acq_db=None,
    search_db=None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ssl: ssl.SSLContext | None = None,
    gateway_url: str | None = None,
    bearer: str | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-06 (P0): Zero revoked/staged source leaks, clean deferred_access_review discovery, zero stale watches."""
    _active_sources, staged_sources = load_source_catalog_sets(packs_dir)
    revoked_sources: set[str] = set()
    if acq_db is not None:
        with acq_db.tx() as acq_conn:
            acq_conn.execute(text("SET TRANSACTION READ ONLY"))
            revoked_sources = {
                r[0]
                for r in acq_conn.execute(
                    text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                ).all()
            }
    forbidden_sources = sorted(staged_sources | revoked_sources)

    leaked_os_sources: dict[str, int] = {}
    if opensearch_url and forbidden_sources:
        st_os, os_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
            payload={
                "size": 0,
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"withdrawn": False}},
                            {"terms": {"source_ids": forbidden_sources}},
                        ]
                    }
                },
                "aggs": {"by_source": {"terms": {"field": "source_ids", "size": len(forbidden_sources)}}},
            },
            ssl_context=opensearch_ssl,
        )
        if st_os != 200 or not isinstance(os_body, dict):
            leaked_os_sources["__opensearch_error__"] = st_os
        else:
            for b in ((os_body.get("aggregations") or {}).get("by_source") or {}).get("buckets") or ():
                if int(b.get("doc_count") or 0) > 0 and b.get("key") in forbidden_sources:
                    leaked_os_sources[str(b["key"])] = int(b["doc_count"])

    leaked_aiq_sources: dict[str, int] = {}
    if dom_db is not None and forbidden_sources:
        with reqctx.use(reqctx.service("detection")), dom_db.tx() as dconn:
            dconn.execute(text("SET TRANSACTION READ ONLY"))
            for sid, cnt in dconn.execute(
                text("""
                    SELECT source_id, COUNT(*)::bigint
                    FROM dom_award_item_quotes
                    WHERE source_id = ANY(:forbidden)
                    GROUP BY source_id
                """),
                {"forbidden": forbidden_sources},
            ).all():
                if int(cnt or 0) > 0 and isinstance(sid, str):
                    leaked_aiq_sources[sid] = int(cnt)

    stale_watches: list[dict[str, str]] = []
    if search_db is not None:
        with reqctx.use(reqctx.service("detection")), search_db.tx() as sconn:
            sconn.execute(text("SET TRANSACTION READ ONLY"))
            for wid, wname in sconn.execute(
                text("""
                    SELECT id, name FROM sea_saved_watches
                    WHERE name LIKE '[R%' OR name LIKE '[INV-GATE%'
                    LIMIT 20
                """)
            ).all():
                stale_watches.append({"id": wid, "name": wname})

    discovery_violations: list[dict[str, str]] = []
    discovery_dir = Path(packs_dir) / "information_domains/procurement/discovery"
    deferred_count = 0
    if discovery_dir.is_dir():
        for yml in sorted(discovery_dir.glob("*.yaml")):
            loaded = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
            portals = loaded.get("portals") or loaded.get("entries") or ()
            for p in portals:
                if not isinstance(p, dict) or p.get("status") != "deferred_access_review":
                    continue
                deferred_count += 1
                pid = str(p.get("portal_id") or yml.name)
                tech = p.get("tech") or {}
                probes = p.get("probes") or {}
                if tech.get("access_mode") != "auth_or_challenge_gated":
                    discovery_violations.append({"portal_id": pid, "issue": "access_mode != auth_or_challenge_gated"})
                if not probes.get("blocker_reason"):
                    discovery_violations.append({"portal_id": pid, "issue": "missing blocker_reason"})
                if not probes.get("recheck_after"):
                    discovery_violations.append({"portal_id": pid, "issue": "missing recheck_after"})

    direct_read_403_leaks: list[dict[str, Any]] = []
    direct_read_probed = 0
    if gateway_url and bearer and dom_db is not None and forbidden_sources:
        gw_base = gateway_url.rstrip("/")
        gw_headers = {"Authorization": f"Bearer {bearer}"}
        samples_to_probe: list[tuple[str, str, str | None, str | None]] = []
        with reqctx.use(reqctx.service("detection")), dom_db.tx() as dconn:
            dconn.execute(text("SET TRANSACTION READ ONLY"))
            forbid_list = sorted(forbidden_sources)
            for sid in forbidden_sources:
                if len(samples_to_probe) >= 5:
                    break
                row = dconn.execute(
                    text("""
                        SELECT n.fact_id,
                               (
                                   SELECT np.project_id
                                   FROM dom_proc_notices_current np
                                   WHERE np.source_id = :sid
                                     AND np.project_id IS NOT NULL
                                     AND NOT EXISTS (
                                         SELECT 1 FROM dom_proc_notices_current n2
                                         WHERE n2.project_id = np.project_id
                                           AND n2.source_id <> ALL(:forbidden)
                                     )
                                   ORDER BY np.published_at DESC NULLS LAST
                                   LIMIT 1
                               ) AS excl_project_id,
                               v.content->'title'->'prov'->>'evidence_ref' AS title_ev
                        FROM dom_proc_notices_current n
                        JOIN dom_fact_versions v ON v.fact_id = n.fact_id AND v.version = n.current_version
                        WHERE n.source_id = :sid
                        ORDER BY n.published_at DESC NULLS LAST
                        LIMIT 1
                    """),
                    {"sid": sid, "forbidden": forbid_list},
                ).first()
                if row is not None:
                    samples_to_probe.append((sid, str(row[0]), row[1], row[2]))
        for sid, fid, pid, ev_id in samples_to_probe:
            direct_read_probed += 1
            st_n, body_n = http_json("GET", f"{gw_base}/v1/notices/{fid}", headers=gw_headers, ssl_context=gateway_ssl)
            code_n = body_n.get("code") if isinstance(body_n, dict) else None
            if st_n != 403 or code_n != "source_rights_denied":
                direct_read_403_leaks.append({"source_id": sid, "endpoint": f"/v1/notices/{fid}", "status": st_n, "code": code_n})
            if ev_id and isinstance(ev_id, str) and ev_id.startswith("ev_"):
                st_e, body_e = http_json("GET", f"{gw_base}/v1/evidence/{ev_id}", headers=gw_headers, ssl_context=gateway_ssl)
                code_e = body_e.get("code") if isinstance(body_e, dict) else None
                if st_e != 403 or code_e != "source_rights_denied":
                    direct_read_403_leaks.append({"source_id": sid, "endpoint": f"/v1/evidence/{ev_id}", "status": st_e, "code": code_e})
                st_b, body_b = http_json(
                    "POST",
                    f"{gw_base}/v1/evidence/resolve",
                    payload={"evidence_ids": [ev_id]},
                    headers=gw_headers,
                    ssl_context=gateway_ssl,
                )
                items_b = body_b.get("items") if isinstance(body_b, dict) else None
                first_b = items_b[0] if isinstance(items_b, list) and items_b else {}
                if st_b != 200 or first_b.get("status") != "forbidden" or first_b.get("reason_code") != "source_rights_denied":
                    direct_read_403_leaks.append({
                        "source_id": sid,
                        "endpoint": "/v1/evidence/resolve",
                        "status": st_b,
                        "item_status": first_b.get("status"),
                        "reason_code": first_b.get("reason_code"),
                    })
            if pid and isinstance(pid, str) and pid.startswith("pp_"):
                st_p, body_p = http_json("GET", f"{gw_base}/v1/objects/{pid}", headers=gw_headers, ssl_context=gateway_ssl)
                code_p = body_p.get("code") if isinstance(body_p, dict) else None
                if st_p != 403 or code_p != "source_rights_denied":
                    direct_read_403_leaks.append({"source_id": sid, "endpoint": f"/v1/objects/{pid}", "status": st_p, "code": code_p})

    passed = (
        not leaked_os_sources
        and not leaked_aiq_sources
        and not stale_watches
        and not discovery_violations
        and not direct_read_403_leaks
    )
    return {
        "id": "INV-06",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "revoked_sources": len(revoked_sources),
            "staged_sources": len(staged_sources),
            "opensearch_leaked_sources": len(leaked_os_sources),
            "award_item_quotes_leaked_sources": len(leaked_aiq_sources),
            "stale_test_watches": len(stale_watches),
            "deferred_access_review_portals": deferred_count,
            "discovery_violations": len(discovery_violations),
            "direct_read_probed_sources": direct_read_probed,
            "direct_read_403_leaks": len(direct_read_403_leaks),
        },
        "samples": {
            "leaked_os_sources": leaked_os_sources,
            "leaked_award_item_quotes_sources": leaked_aiq_sources,
            "stale_watches": stale_watches,
            "discovery_violations": discovery_violations[:20],
            "direct_read_403_leaks": direct_read_403_leaks[:20],
        },
    }


def _public_doc_key(kind: str, domain: str, obj_id: str) -> str:
    """Compute canonical OpenSearch document key matching Go publicKey()."""
    return hashlib.sha256(
        json.dumps([kind, domain, obj_id], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _expected_summary_effective_amount_cny(sum_item: dict[str, Any], dos_stage: str | None) -> Any:
    """Resolve summary effective amount via SSOT extract_fact_amounts_cny parity."""
    eff = sum_item.get("effective_amount_cny")
    if eff is not None:
        return eff
    norm_item = dict(sum_item)
    if dos_stage and not norm_item.get("stage"):
        norm_item["stage"] = dos_stage
    for money_key in ("budget", "max_price", "award_amount"):
        mval = norm_item.get(money_key)
        if isinstance(mval, dict):
            mc = dict(mval)
            if not mc.get("currency"):
                mc["currency"] = "CNY"
            val = mc.get("value")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                mc["value"] = str(val)
            norm_item[money_key] = mc
    derived = extract_fact_amounts_cny(norm_item).get("effective_amount_cny")
    if derived is not None:
        return derived
    if dos_stage == "candidate_published":
        cr1 = sum_item.get("candidate_rank1_amount_cny")
        if isinstance(cr1, (int, float)) and not isinstance(cr1, bool) and cr1 > 0:
            return cr1
    return None


def _check_three_way_amount_parity(
    dom_db,
    *,
    project_id: str,
    search_eff_cny: float,
    summary_eff_cny: float,
    excluded_sources: set[str],
) -> str | None:
    """Verify search == summary == sum(active dom_award_lines) for award/contract projects."""
    if not project_id.startswith("pp_") or max(search_eff_cny, summary_eff_cny) <= 0:
        return None
    excl_arr = sorted(excluded_sources)
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        al_sum_raw = conn.execute(
            text("""
                SELECT COALESCE(SUM(pro_rata_amount_cny), 0)
                FROM dom_award_lines
                WHERE project_id = :pid
                  AND is_project_active
                  AND NOT is_content_dup
                  AND stage IN ('award', 'contract')
                  AND NOT (source_id = ANY(:excl))
            """),
            {"pid": project_id, "excl": excl_arr},
        ).scalar_one()
    al_sum_f = float(al_sum_raw or 0)
    if al_sum_f <= 0:
        return None
    base = max(search_eff_cny, summary_eff_cny, al_sum_f)
    tol = max(1.0, 0.01 * base)
    if abs(al_sum_f - search_eff_cny) > tol or abs(al_sum_f - summary_eff_cny) > tol:
        return (
            f"3-way amount parity mismatch for {project_id}: "
            f"search={search_eff_cny} summary={summary_eff_cny} award_lines={al_sum_f}"
        )
    return None


def check_inv07_parity_replay_and_smoke(
    dom_db,
    *,
    excluded_sources: set[str],
    max_parity_drift: int = 0,
    cross_surface_samples: int = 100,
    replay_status_json: str | Path | None = None,
    search_db=None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    gateway_url: str | None = None,
    bearer: str | None = None,
    bearer_file: str | Path | None = None,
    opensearch_ssl: ssl.SSLContext | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """INV-07 (P0/P1): PG <-> OS <-> Gateway parity, replay conflict=0/gaps=[], 100 cross-surface checks & cold-start smoke."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    failures: list[str] = []
    award_lines_active_notices: int | None = None
    award_lines_orphan_clusters: int | None = None
    award_lines_project_id_drift: int | None = None
    award_brand_lines_project_id_drift: int | None = None
    candidate_dup_award_lines: int | None = None
    pg_active_count = 0
    pg_deduped_count = 0
    pg_stage_deduped_count = 0
    pg_effective_content_dups = 0
    global_pg_distinct_clusters = 0
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        # Mirror Commit 3B + Wave 18A.2 + dom_award_lines parity in ONE single-statement CTE
        # (guaranteed identical MVCC snapshot even under READ COMMITTED inside dom_db.tx()).
        al_filt, al_params = _active_source_filter(excluded_sources, alias="al")
        filt_params = {**filt_params, **al_params}
        abl_drift_expr = (
            f"(SELECT count(*) FROM dom_award_brand_lines abl JOIN active a ON a.fact_id = abl.fact_id WHERE abl.project_id IS DISTINCT FROM a.project_id)"
        )
        al_cte = f""",
            active_al AS (
                SELECT fact_id, cluster_id, is_content_dup, is_stage_active, is_project_active
                FROM dom_award_lines al
                WHERE {al_filt}
            ),
            orphan_cl AS (
                SELECT cluster_id
                FROM active_al
                GROUP BY cluster_id
                HAVING bool_or(NOT is_content_dup) AND count(*) FILTER (WHERE is_project_active) = 0
            ),
            al_summary AS (
                SELECT
                    (SELECT count(*) FROM dom_award_lines)::bigint AS al_total,
                    (SELECT count(DISTINCT fact_id) FROM active_al)::bigint AS al_active_ntc,
                    (SELECT count(*) FROM orphan_cl)::bigint AS al_orphan_cl,
                    (SELECT count(DISTINCT fact_id) FROM active_al WHERE is_stage_active)::bigint AS al_stage_active_ntc,
                    (SELECT count(*) FROM dom_award_lines al JOIN active a ON a.fact_id = al.fact_id WHERE al.project_id IS DISTINCT FROM a.project_id)::bigint AS al_project_id_drift,
                    {abl_drift_expr}::bigint AS abl_project_id_drift
            )"""
        al_cols_summary = """
                (SELECT al_total FROM al_summary)::bigint AS al_total,
                (SELECT al_active_ntc FROM al_summary)::bigint AS al_active_ntc,
                (SELECT al_orphan_cl FROM al_summary)::bigint AS al_orphan_cl,
                (SELECT al_stage_active_ntc FROM al_summary)::bigint AS al_stage_active_ntc,
                (SELECT al_project_id_drift FROM al_summary)::bigint AS al_project_id_drift,
                (SELECT abl_project_id_drift FROM al_summary)::bigint AS abl_project_id_drift,"""
        snap_rows = conn.execute(
            text(f"""
                WITH active AS (
                    SELECT
                        c.fact_id,
                        c.source_id,
                        c.project_id,
                        m.cluster_id,
                        COALESCE(m.is_content_dup, false) AS is_content_dup,
                        c.notice_type,
                        c.award_amount_cny,
                        c.budget_cny
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                    WHERE {filt_sql}
                ),
                cluster_counts AS (
                    SELECT cluster_id, count(*) AS cnt
                    FROM active
                    WHERE cluster_id IS NOT NULL
                    GROUP BY cluster_id
                ),
                singleton_stage AS (
                    SELECT count(*) AS cnt
                    FROM active a
                    LEFT JOIN cluster_counts cc ON cc.cluster_id = a.cluster_id
                    WHERE a.cluster_id IS NULL OR COALESCE(cc.cnt, 1) = 1
                ),
                distinct_clusters AS (
                    SELECT count(DISTINCT COALESCE(cluster_id, project_id, fact_id))::bigint AS cnt
                    FROM active
                ),
                multi_clusters AS (
                    SELECT cluster_id
                    FROM cluster_counts
                    WHERE cnt >= 2
                ){al_cte}
                SELECT
                    'summary' AS row_kind,
                    (SELECT count(*) FROM active)::bigint AS pg_active,
                    (SELECT cnt FROM singleton_stage)::bigint AS singleton_stage_cnt,
                    (SELECT cnt FROM distinct_clusters)::bigint AS global_pg_distinct_clusters,
                    {al_cols_summary}
                    NULL::text AS cluster_id,
                    NULL::text AS fact_id,
                    NULL::text AS source_id,
                    NULL::boolean AS is_content_dup,
                    NULL::text AS notice_type,
                    NULL::integer AS completeness_score,
                    NULL::integer AS source_tier,
                    NULL::timestamptz AS effective_pub_at,
                    NULL::boolean AS has_amount,
                    NULL::boolean AS has_budget,
                    NULL::boolean AS has_award,
                    NULL::text AS subproject_token,
                    NULL::text AS code_norm,
                    NULL::text AS member_title,
                    NULL::integer AS lot_count,
                    NULL::text AS lot0_key,
                    NULL::text AS lot0_name,
                    NULL::numeric AS effective_amount_cny
                UNION ALL
                SELECT
                    'member' AS row_kind,
                    NULL::bigint AS pg_active,
                    NULL::bigint AS singleton_stage_cnt,
                    NULL::bigint AS global_pg_distinct_clusters,
                    NULL::bigint AS al_total,
                    NULL::bigint AS al_active_ntc,
                    NULL::bigint AS al_orphan_cl,
                    NULL::bigint AS al_stage_active_ntc,
                    NULL::bigint AS al_project_id_drift,
                    NULL::bigint AS abl_project_id_drift,
                    a.cluster_id,
                    a.fact_id,
                    a.source_id,
                    a.is_content_dup,
                    COALESCE(k.notice_type, a.notice_type) AS notice_type,
                    COALESCE(k.completeness_score, 0) AS completeness_score,
                    COALESCE(k.source_tier, 3) AS source_tier,
                    COALESCE(k.effective_pub_at, dv.observed_at) AS effective_pub_at,
                    COALESCE(k.has_amount, a.award_amount_cny IS NOT NULL OR a.budget_cny IS NOT NULL) AS has_amount,
                    COALESCE(k.has_budget, a.budget_cny IS NOT NULL) AS has_budget,
                    COALESCE(k.has_award, a.award_amount_cny IS NOT NULL) AS has_award,
                    k.subproject_token,
                    k.code_norm,
                    COALESCE(dv.content->'title'->>'value', c_title.title) AS member_title,
                    CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN jsonb_array_length(dv.content->'lots') ELSE 0 END AS lot_count,
                    CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->>'lot_key' ELSE NULL END AS lot0_key,
                    CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->'name'->>'value' ELSE NULL END AS lot0_name,
                    COALESCE(a.award_amount_cny, a.budget_cny) AS effective_amount_cny
                FROM active a
                JOIN multi_clusters mc ON mc.cluster_id = a.cluster_id
                LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = a.fact_id
                LEFT JOIN dom_proc_notices_current c_title ON c_title.fact_id = a.fact_id
                LEFT JOIN dom_facts df ON df.id = a.fact_id
                LEFT JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
            """),
            filt_params,
        ).mappings().all()
        pg_active_count = 0
        pg_effective_content_dups = 0
        singleton_stage_cnt = 0
        total_al = 0
        al_stage_active_ntc: int | None = None
        multi_by_cluster: dict[str, list[dict]] = {}
        for sr in snap_rows:
            if sr["row_kind"] == "summary":
                pg_active_count = int(sr["pg_active"] or 0)
                singleton_stage_cnt = int(sr["singleton_stage_cnt"] or 0)
                global_pg_distinct_clusters = int(sr["global_pg_distinct_clusters"] or 0)
                total_al = int(sr["al_total"] or 0)
                if total_al > 0:
                    award_lines_active_notices = int(sr["al_active_ntc"] or 0)
                    award_lines_orphan_clusters = int(sr["al_orphan_cl"] or 0)
                    al_stage_active_ntc = int(sr["al_stage_active_ntc"] or 0)
                    award_lines_project_id_drift = int(sr["al_project_id_drift"] or 0)
                    award_brand_lines_project_id_drift = int(sr["abl_project_id_drift"] or 0)
            else:
                multi_by_cluster.setdefault(sr["cluster_id"], []).append(dict(sr))
        for c_members in multi_by_cluster.values():
            by_sb: dict[str, list[bool]] = {}
            for m in c_members:
                by_sb.setdefault(stage_bucket_for(m.get("notice_type")), []).append(bool(m.get("is_content_dup")))
            for dup_flags in by_sb.values():
                dup_cnt = sum(1 for d in dup_flags if d)
                if dup_cnt:
                    has_non_dup = any(not d for d in dup_flags)
                    pg_effective_content_dups += dup_cnt if has_non_dup else max(dup_cnt - 1, 0)
        if al_stage_active_ntc is not None:
            pg_stage_deduped_count = al_stage_active_ntc
        else:
            multi_stage_rep_cnt = 0
            for c_members in multi_by_cluster.values():
                approved_src = frozenset(str(m["source_id"]) for m in c_members if m.get("source_id"))
                elected = elect_cluster_representatives(c_members, approved_src)
                multi_stage_rep_cnt += sum(
                    1 for info in (elected.get("by_fact") or {}).values() if "stage_rep" in (info.get("dedup_roles") or ())
                )
            pg_stage_deduped_count = singleton_stage_cnt + multi_stage_rep_cnt
        if award_lines_active_notices is not None and award_lines_active_notices != pg_active_count:
            failures.append(
                f"dom_award_lines active notices ({award_lines_active_notices}) != pg_active ({pg_active_count})"
            )
        if award_lines_orphan_clusters is not None and award_lines_orphan_clusters > 0:
            failures.append(f"dom_award_lines orphan_clusters={award_lines_orphan_clusters}")
        if award_lines_project_id_drift is not None and award_lines_project_id_drift > 0:
            failures.append(f"dom_award_lines project_id_drift={award_lines_project_id_drift}")
        if award_brand_lines_project_id_drift is not None and award_brand_lines_project_id_drift > 0:
            failures.append(f"dom_award_brand_lines project_id_drift={award_brand_lines_project_id_drift}")
        candidate_dup_award_lines = len(
            find_candidate_dup_award_fact_ids(conn, excluded_sources=excluded_sources)
        )
        if candidate_dup_award_lines > 0:
            failures.append(f"dom_award_lines candidate_dup_award_lines={candidate_dup_award_lines}")
        aiq_chk = conn.execute(
            text(f"""
                SELECT
                    (
                        SELECT count(*)
                        FROM dom_award_item_quotes q
                        JOIN dom_proc_notices_current c ON c.fact_id = q.fact_id
                        WHERE {filt_sql}
                          AND q.project_id IS DISTINCT FROM c.project_id
                    )::bigint AS aiq_project_id_drift,
                    (
                        SELECT count(*)
                        FROM dom_award_item_quotes
                        WHERE is_comparable_unit_price
                          AND (
                              unit_price_cny IS NULL
                              OR unit_price_cny <= 0
                              OR unit_price_unit_norm = 'unknown'
                              OR unit_price_unit_norm LIKE 'svc:%'
                          )
                    )::bigint AS aiq_invalid_comparable,
                    (
                        SELECT count(*)
                        FROM dom_award_item_quotes
                        WHERE is_comparable_unit_price
                          AND unit_price_unit_norm IN ('克', '千克', '吨', '升', '毫升')
                          AND categories && ARRAY['medical_equipment', 'it_software', 'security_weak_current', 'office_equipment', 'industrial_equipment']::text[]
                          AND item_name !~ :consumable_pat
                    )::bigint AS aiq_implausible_equipment_unit,
                    (
                        SELECT count(*)
                        FROM dom_award_lines
                        WHERE notice_type IN ('termination', 'failure')
                          AND superseded_reason = 'higher_stage'
                    )::bigint AS terminated_suppressed_higher_stage,
                    (
                        SELECT count(*)
                        FROM dom_award_item_quotes q
                        JOIN dom_facts pf ON pf.id = q.project_id
                        JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                        WHERE q.is_project_active
                          AND pv.content->>'stage' IN ('terminated', 'failed')
                    )::bigint AS aiq_active_on_terminated_project
            """),
            {**filt_params, "consumable_pat": f"({_MASS_VOLUME_CONSUMABLE_ITEM_RE.pattern})"},
        ).one()
        if int(aiq_chk[0] or 0) > 0:
            failures.append(f"dom_award_item_quotes project_id_drift={int(aiq_chk[0])}")
        if int(aiq_chk[1] or 0) > 0:
            failures.append(f"dom_award_item_quotes invalid_comparable={int(aiq_chk[1])}")
        if int(aiq_chk[2] or 0) > 0:
            failures.append(f"dom_award_item_quotes implausible_equipment_unit={int(aiq_chk[2])}")
        if int(aiq_chk[3] or 0) > 0:
            failures.append(f"dom_award_lines terminated_suppressed_higher_stage={int(aiq_chk[3])}")
        if int(aiq_chk[4] or 0) > 0:
            failures.append(f"dom_award_item_quotes active_on_terminated_project={int(aiq_chk[4])}")
    pg_deduped_count = pg_active_count - pg_effective_content_dups

    os_active_count: int | None = None
    os_stage_rep_count: int | None = None
    os_retracted_pp_active: int | None = None
    os_stale_project_id_drift: int | None = None
    os_rights_withheld_project_id_count: int | None = None
    os_stale_project_id_samples: list[dict[str, Any]] = []
    gw_active_count: int | None = None
    gw_stage_deduped_count: int | None = None
    gw_auto_total_notices: int | None = None
    replay_conflicts: int | None = None
    historical_replay_conflicts: int | None = None
    replay_gaps: int | None = None
    replay_start: dict[str, dict[str, int]] = {}

    if replay_status_json:
        rstat = json.loads(Path(replay_status_json).read_text(encoding="utf-8"))
        gaps = rstat.get("gaps") or []
        replay_gaps = len(gaps)
        replay_conflicts = sum(1 for g in gaps if isinstance(g, dict) and g.get("outcome") == "conflict")
        raw_rs = rstat.get("replay_start")
        if isinstance(raw_rs, dict):
            replay_start = {
                str(topic): {str(p): int(off) for p, off in parts.items()}
                for topic, parts in raw_rs.items()
                if isinstance(parts, dict)
            }
        if gaps:
            failures.append(f"replay-status reported {len(gaps)} gap(s): {gaps[:3]}")

    if search_db is not None:
        with search_db.tx() as sconn:
            sconn.execute(text("SET TRANSACTION READ ONLY"))
            if not replay_start:
                basis = sconn.execute(
                    text("""
                        SELECT basis
                        FROM sea_public_generation
                        ORDER BY (COALESCE(final_batch_digest, '') <> '') DESC,
                                 COALESCE(basis->>'as_of', '') DESC,
                                 applied_seq DESC
                        LIMIT 1
                    """)
                ).scalar_one_or_none()
                if isinstance(basis, dict) and isinstance(basis.get("replay_start"), dict):
                    replay_start = {
                        str(topic): {str(p): int(off) for p, off in parts.items()}
                        for topic, parts in basis["replay_start"].items()
                        if isinstance(parts, dict)
                    }
            conflict_rows = sconn.execute(
                text("SELECT topic, kafka_partition, kafka_offset FROM sea_public_delivery WHERE outcome = 'conflict'")
            ).all()
            total_conflicts = len(conflict_rows)
            if replay_start:
                active_conflicts = sum(
                    1
                    for topic, part, offset in conflict_rows
                    if int(offset) >= int((replay_start.get(str(topic)) or {}).get(str(part), 0))
                )
            else:
                active_conflicts = total_conflicts
            historical_replay_conflicts = total_conflicts - active_conflicts
            replay_conflicts = max(replay_conflicts or 0, active_conflicts)
            if active_conflicts > 0:
                failures.append(f"sea_public_delivery has {active_conflicts} conflict rows in active generation")

    if opensearch_url:
        st_os, os_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
            payload={"query": {"bool": {"filter": [{"term": {"ref.kind": "notice"}}, {"term": {"withdrawn": False}}]}}},
            ssl_context=opensearch_ssl,
        )
        if st_os != 200 or not isinstance(os_body, dict) or "count" not in os_body:
            failures.append(f"OpenSearch _count HTTP {st_os}")
        else:
            os_active_count = int(os_body["count"])
            if abs(os_active_count - pg_active_count) > max_parity_drift:
                failures.append(f"PG ({pg_active_count}) != OpenSearch ({os_active_count})")

        st_os_stage, os_stage_body = http_json(
            "POST",
            f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
            payload={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"ref.kind": "notice"}},
                            {"term": {"withdrawn": False}},
                            {"term": {"dedup_roles": "stage_rep"}},
                        ]
                    }
                }
            },
            ssl_context=opensearch_ssl,
        )
        if st_os_stage != 200 or not isinstance(os_stage_body, dict) or "count" not in os_stage_body:
            failures.append(f"OpenSearch stage_rep _count HTTP {st_os_stage}")
        else:
            os_stage_rep_count = int(os_stage_body["count"])
            if abs(os_stage_rep_count - pg_stage_deduped_count) > max_parity_drift:
                failures.append(f"PG stage_deduped ({pg_stage_deduped_count}) != OpenSearch stage_rep ({os_stage_rep_count})")

        # Low-RAM checks (BATCH_SIZE=500): retracted pp_* references and active notice project_id drift in OS
        os_retracted_pp_active = 0
        pp_cursor = ""
        retracted_pp_http_err = False
        while True:
            with dom_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                pp_chunk = [
                    str(pid)
                    for pid in conn.execute(
                        text("""
                            SELECT f.id
                            FROM dom_facts f
                            JOIN dom_fact_retractions fr
                              ON fr.fact_id = f.id AND fr.fact_version >= f.current_version
                            WHERE f.info_domain = 'INF-PROC'
                              AND f.object_type = 'tendering.procurement_project'
                              AND f.id COLLATE "C" > :after
                            ORDER BY f.id COLLATE "C"
                            LIMIT 500
                        """),
                        {"after": pp_cursor},
                    ).scalars().all()
                ]
            if not pp_chunk:
                break
            pp_cursor = pp_chunk[-1]
            st_rn, rn_body = http_json(
                "POST",
                f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
                payload={
                    "query": {
                        "bool": {
                            "filter": [
                                {"term": {"ref.kind": "notice"}},
                                {"term": {"withdrawn": False}},
                                {"terms": {"project_id": pp_chunk}},
                            ]
                        }
                    }
                },
                ssl_context=opensearch_ssl,
            )
            st_rf, rf_body = http_json(
                "POST",
                f"{opensearch_url.rstrip('/')}/{opensearch_index}/_count",
                payload={
                    "query": {
                        "bool": {
                            "filter": [
                                {"term": {"ref.kind": "fact"}},
                                {"term": {"withdrawn": False}},
                                {"terms": {"key": [_public_doc_key("fact", "INF-PROC", pid) for pid in pp_chunk]}},
                            ]
                        }
                    }
                },
                ssl_context=opensearch_ssl,
            )
            if st_rn != 200 or not isinstance(rn_body, dict) or "count" not in rn_body:
                failures.append(f"OpenSearch retracted_pp notice _count HTTP {st_rn}")
                retracted_pp_http_err = True
                break
            if st_rf != 200 or not isinstance(rf_body, dict) or "count" not in rf_body:
                failures.append(f"OpenSearch retracted_pp fact _count HTTP {st_rf}")
                retracted_pp_http_err = True
                break
            os_retracted_pp_active += int(rn_body["count"]) + int(rf_body["count"])
        if not retracted_pp_http_err and os_retracted_pp_active > 0:
            failures.append(f"OpenSearch retracted pp_ active references ({os_retracted_pp_active})")

        os_stale_project_id_drift = 0
        os_rights_withheld_project_id_count = 0
        ntc_cursor = ""
        drift_http_err = False
        while True:
            with dom_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                ntc_chunk = [
                    (str(r[0]), str(r[1]) if isinstance(r[1], str) and r[1] else None)
                    for r in conn.execute(
                        text(f"""
                            SELECT c.fact_id, c.project_id
                            FROM dom_proc_notices_current c
                            JOIN dom_facts f ON f.id = c.fact_id
                            WHERE {filt_sql}
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                              )
                              AND c.fact_id COLLATE "C" > :after
                            ORDER BY c.fact_id COLLATE "C"
                            LIMIT 500
                        """),
                        {**filt_params, "after": ntc_cursor},
                    ).all()
                ]
            if not ntc_chunk:
                break
            ntc_cursor = ntc_chunk[-1][0]
            pg_pid_by_fid = dict(ntc_chunk)
            batch_keys = [_public_doc_key("notice", "INF-PROC", fid) for fid, _ in ntc_chunk]
            st_dr, dr_body = http_json(
                "POST",
                f"{opensearch_url.rstrip('/')}/{opensearch_index}/_search",
                payload={
                    "size": len(ntc_chunk),
                    "_source": ["ref"],
                    "docvalue_fields": ["project_id"],
                    "query": {
                        "bool": {
                            "filter": [
                                {"term": {"ref.kind": "notice"}},
                                {"term": {"withdrawn": False}},
                                {"terms": {"key": batch_keys}},
                            ]
                        }
                    },
                },
                ssl_context=opensearch_ssl,
            )
            if st_dr != 200 or not isinstance(dr_body, dict):
                failures.append(f"OpenSearch project_id drift _search HTTP {st_dr}")
                drift_http_err = True
                break
            mismatched: list[tuple[str, str | None, str | None]] = []
            for hit in ((dr_body.get("hits") or {}).get("hits") or ()):
                if not isinstance(hit, dict):
                    continue
                ref_id = str(((hit.get("_source") or {}).get("ref") or {}).get("id") or "")
                if not ref_id or ref_id not in pg_pid_by_fid:
                    continue
                os_pids = (hit.get("fields") or {}).get("project_id") or ()
                os_pid = str(os_pids[0]) if os_pids and isinstance(os_pids[0], str) and os_pids[0] else None
                pg_pid = pg_pid_by_fid[ref_id]
                if os_pid != pg_pid:
                    mismatched.append((ref_id, pg_pid, os_pid))

            withheld_pg_pids: set[str] = set()
            if mismatched:
                cand_pg_pids = sorted({pg_pid for _, pg_pid, os_pid in mismatched if pg_pid and not os_pid})
                if cand_pg_pids:
                    with dom_db.tx() as conn:
                        conn.execute(text("SET TRANSACTION READ ONLY"))
                        for p_fid, r_tags, is_ret in conn.execute(
                            text("""
                                SELECT f.id,
                                       v.rights_tags,
                                       EXISTS(
                                           SELECT 1 FROM dom_fact_retractions fr
                                           WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                                       ) AS is_ret
                                FROM dom_facts f
                                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                                WHERE f.id = ANY(:pids)
                            """),
                            {"pids": cand_pg_pids},
                        ).all():
                            if is_ret:
                                continue
                            p_srcs = {
                                t.split(":", 1)[1]
                                for t in (r_tags or ())
                                if isinstance(t, str) and t.startswith("public:")
                            }
                            if excluded_sources and (p_srcs & excluded_sources):
                                withheld_pg_pids.add(str(p_fid))

            for ref_id, pg_pid, os_pid in mismatched:
                if pg_pid and not os_pid and pg_pid in withheld_pg_pids:
                    os_rights_withheld_project_id_count += 1
                else:
                    os_stale_project_id_drift += 1
                    if len(os_stale_project_id_samples) < 20:
                        os_stale_project_id_samples.append({
                            "fact_id": ref_id,
                            "pg_project_id": pg_pid,
                            "os_project_id": os_pid,
                        })
        if not drift_http_err and os_stale_project_id_drift > 0:
            failures.append(f"OpenSearch stale project_id drift ({os_stale_project_id_drift})")

    cross_checked = 0
    null_total_hits = 0
    global_analytics_total_projects: int | None = None
    global_project_drift_pct: float | None = None
    capabilities_total_notices: int | None = None
    capabilities_by_category_count: int | None = None
    project_parity_slices: dict[str, dict[str, Any]] = {}
    if gateway_url and bearer:
        headers = {"Authorization": f"Bearer {bearer}"}
        bf_str = str(bearer_file) if bearer_file else None
        st_cap, cap_body = _gw_http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/v1/capabilities",
            headers=headers,
            bearer_file=bf_str,
            ssl_context=gateway_ssl,
        )
        if st_cap != 200 or not isinstance(cap_body, dict) or not isinstance(cap_body.get("coverage"), dict):
            failures.append(f"GET /v1/capabilities HTTP {st_cap}")
        else:
            cap_cov = cap_body["coverage"]
            if cap_cov.get("total_notices") is None:
                failures.append("/v1/capabilities coverage.total_notices missing")
            else:
                capabilities_total_notices = int(cap_cov["total_notices"])
                if os_active_count is not None and abs(capabilities_total_notices - os_active_count) > max_parity_drift:
                    failures.append(
                        f"/v1/capabilities total_notices ({capabilities_total_notices}) != OpenSearch active ({os_active_count})"
                    )
            by_cat = cap_cov.get("by_category")
            if isinstance(by_cat, list):
                capabilities_by_category_count = len(by_cat)
            if (capabilities_total_notices or 0) > 0 and (not isinstance(by_cat, list) or len(by_cat) == 0):
                failures.append("/v1/capabilities coverage.by_category empty with non-zero notices")

        st_stage, stage_body = _gw_http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "dedup_mode": "stage", "top_n": 10},
            headers=headers,
            bearer_file=bf_str,
            ssl_context=gateway_ssl,
        )
        if st_stage != 200 or not isinstance(stage_body, dict):
            failures.append(f"/v1/search/analytics dedup_mode=stage HTTP {st_stage}")
        else:
            gw_stage_deduped_count = int(stage_body.get("total_notices") or 0)
            if abs(gw_stage_deduped_count - pg_stage_deduped_count) > max_parity_drift:
                failures.append(
                    f"PG stage_deduped ({pg_stage_deduped_count}) != Gateway analytics stage ({gw_stage_deduped_count})"
                )

        st_an, an_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "top_n": 10},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_an != 200 or not isinstance(an_body, dict):
            failures.append(f"/v1/search/analytics HTTP {st_an}")
        else:
            gw_auto_total_notices = int(an_body.get("total_notices") or 0)
            if abs(gw_auto_total_notices - pg_stage_deduped_count) > max_parity_drift:
                failures.append(
                    f"PG stage_deduped ({pg_stage_deduped_count}) != Gateway analytics auto ({gw_auto_total_notices})"
                )
            if an_body.get("total_projects") is not None:
                global_analytics_total_projects = int(an_body["total_projects"])
                if global_pg_distinct_clusters > 0:
                    diff_gp = abs(global_analytics_total_projects - global_pg_distinct_clusters)
                    global_project_drift_pct = round(diff_gp / global_pg_distinct_clusters * 100.0, 2)
                    if global_pg_distinct_clusters <= _GLOBAL_HLL_EXACT_THRESHOLD:
                        if diff_gp > max_parity_drift:
                            failures.append(
                                f"global analytics total_projects ({global_analytics_total_projects}) != "
                                f"PG distinct_clusters ({global_pg_distinct_clusters}) below {_GLOBAL_HLL_EXACT_THRESHOLD} threshold"
                            )
                    elif global_project_drift_pct > 2.0:
                        failures.append(
                            f"global analytics total_projects ({global_analytics_total_projects}) drifted "
                            f"{global_project_drift_pct}% from PG distinct_clusters ({global_pg_distinct_clusters})"
                        )

        unfiltered_facets: dict[str, dict[str, int]] = {}
        st_uf, uf_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"group_by": "project", "query": {"kind": "notice"}, "page_size": 1},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_uf != 200 or not isinstance(uf_body, dict) or not isinstance(uf_body.get("facets"), dict):
            failures.append(f"unfiltered search(group_by=project) facets HTTP {st_uf}")
        else:
            for dim_name, buckets in uf_body["facets"].items():
                if not isinstance(buckets, list):
                    continue
                dim_map: dict[str, int] = {}
                for bucket in buckets:
                    if not isinstance(bucket, dict):
                        continue
                    bval = bucket.get("value")
                    bcnt = bucket.get("count")
                    if isinstance(bval, str) and isinstance(bcnt, int):
                        dim_map[bval] = bcnt
                unfiltered_facets[dim_name] = dim_map

        for slice_name, slice_q in _PROJECT_PARITY_SLICES:
            st_ps, ps_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search",
                payload={"group_by": "project", "query": slice_q, "page_size": 1},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            st_pa, pa_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search/analytics",
                payload={"query": slice_q, "top_n": 1},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_ps != 200 or not isinstance(ps_body, dict) or ps_body.get("total_hits") is None:
                failures.append(f"project parity slice {slice_name} search(group_by=project) HTTP {st_ps}")
                continue
            if st_pa != 200 or not isinstance(pa_body, dict) or pa_body.get("total_projects") is None:
                failures.append(f"project parity slice {slice_name} analytics HTTP {st_pa}")
                continue
            sh = int(ps_body["total_hits"])
            ap = int(pa_body["total_projects"])
            exact_mode = ap < _GLOBAL_HLL_EXACT_THRESHOLD
            diff_val = sh - ap
            dim_key = _SLICE_FACET_BUCKETS.get(slice_name)
            uf_cnt: int | None = None
            facet_diff: int | None = None
            if dim_key is not None and unfiltered_facets:
                dim_name, bucket_key = dim_key
                uf_cnt = (unfiltered_facets.get(dim_name) or {}).get(bucket_key)
                if uf_cnt is not None:
                    facet_diff = uf_cnt - sh
            project_parity_slices[slice_name] = {
                "search_total_hits": sh,
                "analytics_total_projects": ap,
                "unfiltered_facet_count": uf_cnt,
                "exact_mode": exact_mode,
                "diff": diff_val,
                "facet_diff": facet_diff,
            }
            if exact_mode:
                if sh != ap:
                    failures.append(
                        f"project parity slice {slice_name} (<{_GLOBAL_HLL_EXACT_THRESHOLD}): "
                        f"search(group_by=project).total_hits ({sh}) != analytics.total_projects ({ap})"
                    )
                if dim_key is not None and unfiltered_facets:
                    if uf_cnt is None:
                        failures.append(
                            f"project parity slice {slice_name} (<{_GLOBAL_HLL_EXACT_THRESHOLD}): "
                            f"missing unfiltered facet {dim_key[0]}[{dim_key[1]!r}]"
                        )
                    elif facet_diff != 0:
                        failures.append(
                            f"project parity slice {slice_name} (<{_GLOBAL_HLL_EXACT_THRESHOLD}): "
                            f"unfiltered facet count ({uf_cnt}) != filtered search.total_hits ({sh})"
                        )
            elif ap > 0 and (abs(diff_val) / ap) > 0.02:
                failures.append(
                    f"project parity slice {slice_name} (>={_GLOBAL_HLL_EXACT_THRESHOLD}): "
                    f"drift {abs(diff_val) / ap * 100.0:.2f}% exceeds 2%"
                )

        st_an_raw, an_raw_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "dedup_mode": "raw", "top_n": 10},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_an_raw != 200 or not isinstance(an_raw_body, dict):
            failures.append(f"/v1/search/analytics dedup_mode=raw HTTP {st_an_raw}")
        else:
            gw_active_count = int(an_raw_body.get("total_notices") or 0)
            if abs(gw_active_count - pg_deduped_count) > max_parity_drift:
                failures.append(f"PG deduped ({pg_deduped_count}) != Gateway analytics raw ({gw_active_count})")

        # Wave 20 INV-07 check: rank_by=count top_winners buckets must be monotonic non-increasing by notice_count
        st_tw, tw_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search/analytics",
            payload={"query": {"kind": "notice"}, "rank_by": "count", "top_n": 30},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_tw != 200 or not isinstance(tw_body, dict):
            failures.append(f"/v1/search/analytics rank_by=count HTTP {st_tw}")
        else:
            tw_buckets = [b for b in (tw_body.get("top_winners") or ()) if isinstance(b, dict)]
            for idx in range(len(tw_buckets) - 1):
                cur_cnt = int(tw_buckets[idx].get("notice_count") or 0)
                nxt_cnt = int(tw_buckets[idx + 1].get("notice_count") or 0)
                if cur_cnt < nxt_cnt:
                    failures.append(
                        f"top_winners rank_by=count non-monotonic at [{idx}]->[{idx + 1}]: "
                        f"{cur_cnt} < {nxt_cnt} ({tw_buckets[idx].get('value')!r} vs {tw_buckets[idx + 1].get('value')!r})"
                    )
                    break

        # 1) Cross-surface consistency on up to cross_surface_samples hits (0 total_hits: null)
        cursor_tok: str | None = None
        sampled_hits: list[dict[str, Any]] = []
        while len(sampled_hits) < cross_surface_samples:
            req_body: dict[str, Any] = {"query": {"kind": "notice"}, "page_size": 50}
            if cursor_tok:
                req_body["cursor"] = cursor_tok
            st_s, s_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search",
                payload=req_body,
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_s != 200 or not isinstance(s_body, dict):
                failures.append(f"POST /v1/search HTTP {st_s}")
                break
            # Page 2+ of collapsed project search intentionally omits uncollapsed total_hits; only require it on page 1.
            if cursor_tok is None and s_body.get("total_hits") is None:
                null_total_hits += 1
            batch_hits = s_body.get("hits") or []
            if not batch_hits:
                break
            sampled_hits.extend(batch_hits)
            cursor_tok = s_body.get("next_cursor")
            if not cursor_tok:
                break

        for hit in sampled_hits[:cross_surface_samples]:
            ref = hit.get("ref") or {}
            ntc_id = ref.get("id")
            summary = hit.get("summary") or {}
            pp_id = summary.get("project_id")
            ev_id = summary.get("primary_evidence_id") or hit.get("evidence_ref")
            cross_checked += 1
            sum_body_dict: dict[str, Any] | None = None
            lots_body_dict: dict[str, Any] | None = None
            if isinstance(pp_id, str) and pp_id.startswith("pp_"):
                st_sum, sum_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{pp_id}/sections/summary",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_sum != 200 or not isinstance(sum_body, dict):
                    failures.append(f"GET /v1/objects/{pp_id}/sections/summary HTTP {st_sum}")
                    break
                sum_body_dict = sum_body
                st_lots, lots_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/objects/{pp_id}/sections/lots",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_lots != 200 or not isinstance(lots_body, dict):
                    failures.append(f"GET /v1/objects/{pp_id}/sections/lots HTTP {st_lots}")
                    break
                lots_body_dict = lots_body
            n_body_dict: dict[str, Any] | None = None
            if isinstance(ntc_id, str) and ntc_id.startswith("ntc_"):
                st_n, n_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/notices/{ntc_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                if st_n != 200 or not isinstance(n_body, dict) or n_body.get("notice_id") != ntc_id:
                    failures.append(f"GET /v1/notices/{ntc_id} HTTP {st_n}")
                    break
                n_body_dict = n_body

            # Cross-surface value equality assertions (Wave A: never just HTTP 200)
            if isinstance(pp_id, str) and pp_id.startswith("pp_") and isinstance(n_body_dict, dict):
                n_pid = n_body_dict.get("project_id")
                if isinstance(n_pid, str) and n_pid.startswith("pp_") and n_pid != pp_id:
                    failures.append(f"cross-surface project_id mismatch for {ntc_id}: search={pp_id} notice={n_pid}")
                    break
            if isinstance(sum_body_dict, dict):
                sum_items = sum_body_dict.get("items") or []
                sum_item = sum_items[0] if sum_items and isinstance(sum_items[0], dict) else {}
                hit_stage = summary.get("project_stage")
                dos_stage = sum_item.get("stage")
                if isinstance(hit_stage, str) and hit_stage and isinstance(dos_stage, str) and dos_stage and hit_stage != dos_stage:
                    failures.append(f"cross-surface project_stage mismatch for {pp_id}: search={hit_stage} summary={dos_stage}")
                    break
                hit_eff = summary.get("project_effective_amount_cny")
                dos_eff_raw = _expected_summary_effective_amount_cny(sum_item, dos_stage)
                try:
                    hit_eff_f = float(hit_eff) if hit_eff is not None else 0.0
                    dos_eff_f = float(dos_eff_raw) if dos_eff_raw is not None else 0.0
                except (TypeError, ValueError):
                    hit_eff_f, dos_eff_f = 0.0, 0.0
                if (hit_eff_f > 0) != (dos_eff_f > 0):
                    failures.append(f"cross-surface one-sided amount mismatch for {pp_id}: search={hit_eff_f} summary={dos_eff_f}")
                    break
                if hit_eff_f > 0 and dos_eff_f > 0:
                    tol = max(1.0, 0.01 * max(hit_eff_f, dos_eff_f))
                    if abs(hit_eff_f - dos_eff_f) > tol:
                        failures.append(f"cross-surface amount mismatch for {pp_id}: search={hit_eff_f} summary={dos_eff_f}")
                        break
                    eff_stage = dos_stage or hit_stage
                    if eff_stage in {"awarded", "contracted"} and isinstance(pp_id, str):
                        parity_err = _check_three_way_amount_parity(
                            dom_db,
                            project_id=pp_id,
                            search_eff_cny=hit_eff_f,
                            summary_eff_cny=dos_eff_f,
                            excluded_sources=excluded_sources,
                        )
                        if parity_err:
                            failures.append(parity_err)
                            break
                eff_stage = dos_stage or hit_stage
                if (
                    eff_stage in {"awarded", "contracted"}
                    and max(hit_eff_f, dos_eff_f) > 0
                    and isinstance(lots_body_dict, dict)
                    and len(lots_body_dict.get("items") or []) < 1
                ):
                    failures.append(f"cross-surface empty lots for priced {eff_stage} project {pp_id}")
                    break
            if isinstance(ev_id, str) and ev_id.startswith("ev_"):
                st_e, e_body = http_json(
                    "GET",
                    f"{gateway_url.rstrip('/')}/v1/evidence/{ev_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                src = (e_body.get("source") or {}) if isinstance(e_body, dict) else {}
                if st_e != 200 or not isinstance(src.get("url"), str) or not src["url"].strip():
                    failures.append(f"GET /v1/evidence/{ev_id} HTTP {st_e} source.url={src.get('url')!r}")
                    break
        if null_total_hits > 0:
            failures.append(f"observed {null_total_hits} responses with total_hits: null")

        # 2) Cold-start contract smoke suite
        st_oa, oa_body = http_json(
            "GET",
            f"{gateway_url.rstrip('/')}/openapi.json",
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_oa != 200 or not isinstance(oa_body, dict) or "/v1/search" not in (oa_body.get("paths") or {}):
            failures.append(f"GET /openapi.json failed ({st_oa})")

        st_bool, bool_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"text": "(公安部 OR 财政部) AND 服务器"}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_bool != 200 or not isinstance(bool_body, dict) or bool_body.get("total_hits") is None:
            failures.append(f"boolean AST search failed ({st_bool})")

        st_kw1, kw1_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"keywords_any": ["CT OR 核磁"]}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        st_kw2, kw2_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"keywords_any": ["CT", "核磁"]}, "page_size": 5},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_kw1 != 200 or st_kw2 != 200 or (kw1_body or {}).get("total_hits") != (kw2_body or {}).get("total_hits"):
            failures.append("keywords_any ['CT OR 核磁'] diverged from ['CT', '核磁']")

        st_sme, sme_body = http_json(
            "POST",
            f"{gateway_url.rstrip('/')}/v1/search",
            payload={"query": {"sme_reserved": False}, "page_size": 20},
            headers=headers,
            ssl_context=gateway_ssl,
        )
        if st_sme != 200 or not isinstance(sme_body, dict):
            failures.append(f"sme_reserved:false HTTP {st_sme}")
        else:
            null_sme = sum(1 for h in (sme_body.get("hits") or ()) if (h.get("summary") or {}).get("sme_reserved") is not False)
            if null_sme > 0:
                failures.append(f"sme_reserved:false leaked {null_sme} null/true hits")

        # 3) SavedSearchWatch create -> PATCH merge -> DELETE cleanup
        watch_id: str | None = None
        try:
            st_wc, wc_body = http_json(
                "POST",
                f"{gateway_url.rstrip('/')}/v1/search/watches",
                payload={"name": _WATCH_SMOKE_NAME, "query": {"regions": ["330000"], "keywords_any": ["CT"]}},
                headers=headers,
                ssl_context=gateway_ssl,
            )
            if st_wc != 201 or not isinstance(wc_body, dict) or not wc_body.get("id"):
                failures.append(f"POST /v1/search/watches failed ({st_wc})")
            else:
                watch_id = str(wc_body["id"])
                st_wp, wp_body = http_json(
                    "PATCH",
                    f"{gateway_url.rstrip('/')}/v1/search/watches/{watch_id}",
                    payload={"query": {"min_amount_cny": 100000}},
                    headers=headers,
                    ssl_context=gateway_ssl,
                )
                pq = (wp_body or {}).get("query") or {} if isinstance(wp_body, dict) else {}
                if st_wp != 200 or pq.get("regions") != ["330000"] or pq.get("keywords_any") != ["CT"] or pq.get("min_amount_cny") != 100000:
                    failures.append(f"PATCH /v1/search/watches did not preserve omitted fields: status={st_wp} query={pq}")
        finally:
            if watch_id:
                http_json(
                    "DELETE",
                    f"{gateway_url.rstrip('/')}/v1/search/watches/{watch_id}",
                    headers=headers,
                    ssl_context=gateway_ssl,
                )

    return {
        "id": "INV-07",
        "severity": "P0" if failures else "P1",
        "status": "PASS" if not failures else "FAIL",
        "metrics": {
            "pg_active_notices": pg_active_count,
            "pg_effective_content_dups": pg_effective_content_dups,
            "pg_deduped_notices": pg_deduped_count,
            "pg_stage_deduped_notices": pg_stage_deduped_count,
            "award_lines_active_notices": award_lines_active_notices,
            "award_lines_orphan_clusters": award_lines_orphan_clusters,
            "award_lines_project_id_drift": award_lines_project_id_drift,
            "award_brand_lines_project_id_drift": award_brand_lines_project_id_drift,
            "candidate_dup_award_lines": candidate_dup_award_lines,
            "opensearch_active_notices": os_active_count,
            "opensearch_stage_rep_notices": os_stage_rep_count,
            "os_retracted_pp_active": os_retracted_pp_active,
            "os_stale_project_id_drift": os_stale_project_id_drift,
            "os_rights_withheld_project_id_count": os_rights_withheld_project_id_count,
            "gateway_active_notices": gw_active_count,
            "gateway_stage_deduped_notices": gw_stage_deduped_count,
            "gateway_auto_total_notices": gw_auto_total_notices,
            "capabilities_total_notices": capabilities_total_notices,
            "capabilities_by_category_count": capabilities_by_category_count,
            "global_pg_distinct_clusters": global_pg_distinct_clusters,
            "global_analytics_total_projects": global_analytics_total_projects,
            "global_hll_precision_threshold": _GLOBAL_HLL_EXACT_THRESHOLD,
            "global_project_drift_pct": global_project_drift_pct,
            "project_parity_slices": project_parity_slices,
            "replay_conflicts": replay_conflicts,
            "historical_replay_conflicts": historical_replay_conflicts,
            "replay_gaps": replay_gaps,
            "cross_surface_checked": cross_checked,
            "null_total_hits": null_total_hits,
        },
        "samples": {
            "os_stale_project_id_drift": os_stale_project_id_samples,
        },
        "failures": failures,
    }


def check_inv08_regional_balance(
    dom_db,
    *,
    excluded_sources: set[str],
    max_province_award_share: float = 0.18,
    min_awards_for_share_gate: int = 20,
) -> dict[str, Any]:
    """INV-08 (P1): Max single-province share of non-content-dup awards (raw & stage-deduped) must stay <= threshold."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = conn.execute(
            text(f"""
                SELECT
                    COALESCE(NULLIF(LEFT(c.region_code, 2), ''), 'unknown') AS prov,
                    count(*) AS raw_cnt,
                    count(DISTINCT COALESCE(m.cluster_id, c.project_id, c.fact_id)) AS stage_dedup_cnt
                FROM dom_proc_notices_current c
                LEFT JOIN dom_project_cluster_members m ON m.fact_id = c.fact_id
                WHERE {filt_sql}
                  AND c.notice_type = 'award'
                  AND NOT COALESCE(m.is_content_dup, false)
                GROUP BY 1
                ORDER BY raw_cnt DESC, prov ASC
            """),
            filt_params,
        ).all()
    raw_total = sum(int(r[1]) for r in rows)
    dedup_total = sum(int(r[2]) for r in rows)
    top_raw_prov = str(rows[0][0]) if rows else ""
    top_raw_cnt = int(rows[0][1]) if rows else 0
    max_raw_share = round(top_raw_cnt / raw_total, 4) if raw_total > 0 else 0.0

    dedup_sorted = sorted(rows, key=lambda r: (-int(r[2]), str(r[0])))
    top_dedup_prov = str(dedup_sorted[0][0]) if dedup_sorted else ""
    top_dedup_cnt = int(dedup_sorted[0][2]) if dedup_sorted else 0
    max_dedup_share = round(top_dedup_cnt / dedup_total, 4) if dedup_total > 0 else 0.0

    gated = raw_total >= min_awards_for_share_gate
    failures: list[str] = []
    if gated and max_raw_share > max_province_award_share:
        failures.append(f"raw province {top_raw_prov} award share {max_raw_share:.4f} > {max_province_award_share:.4f}")
    if gated and max_dedup_share > max_province_award_share:
        failures.append(f"stage-dedup province {top_dedup_prov} award share {max_dedup_share:.4f} > {max_province_award_share:.4f}")

    return {
        "id": "INV-08",
        "severity": "P1",
        "status": "FAIL" if failures else "PASS",
        "metrics": {
            "raw_awards": raw_total,
            "stage_dedup_awards": dedup_total,
            "top_raw_province": top_raw_prov,
            "max_raw_province_share": max_raw_share,
            "top_stage_dedup_province": top_dedup_prov,
            "max_stage_dedup_province_share": max_dedup_share,
            "gated": gated,
        },
        "samples": {
            "top_provinces": [
                {
                    "province": str(r[0]),
                    "raw_awards": int(r[1]),
                    "raw_share": round(int(r[1]) / raw_total, 4) if raw_total else 0.0,
                    "stage_dedup_awards": int(r[2]),
                    "stage_dedup_share": round(int(r[2]) / dedup_total, 4) if dedup_total else 0.0,
                }
                for r in rows[:10]
            ],
            "failures": failures,
        },
    }


def _parse_cny_float(obj: Any) -> float | None:
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return float(obj)
    if isinstance(obj, dict):
        v = obj.get("value")
        d = parse_strict_grouped_decimal(v)
        return float(d) if d is not None else None
    d = parse_strict_grouped_decimal(obj)
    return float(d) if d is not None else None


def _text_of(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        v = obj.get("value")
        if isinstance(v, str):
            return v.strip()
    return ""


def _multi_lot_clause_sum(raw_text: str) -> tuple[int, float | None]:
    matches = list(_MULTI_LOT_CLAUSE_RE.finditer(raw_text or ""))
    if len(matches) < 2:
        return len(matches), None
    default_unit = "万元" if "万元" in raw_text else ("亿元" if "亿元" in raw_text else "元")
    total = 0.0
    for m in matches:
        d = parse_strict_grouped_decimal(m.group(1))
        if d is None:
            continue
        num = float(d)
        unit = m.group(2) or default_unit
        mult = 1e8 if unit == "亿元" else (1e4 if unit == "万元" else 1.0)
        total += num * mult
    return len(matches), total


def _current_bearer(bearer_token: str | None, bearer_file: str | None) -> str | None:
    if bearer_file:
        try:
            txt = Path(bearer_file).read_text(encoding="utf-8").strip()
            if txt:
                return txt
        except OSError:
            pass
    return bearer_token


def _gw_http_json(
    method: str,
    url: str,
    *,
    payload: Any = None,
    headers: dict[str, str],
    bearer_file: str | None = None,
    ssl_context: ssl.SSLContext | None = None,
    timeout: float = 8.0,
) -> tuple[int, Any]:
    cur_tok = headers.get("Authorization", "").removeprefix("Bearer ").strip() or None
    latest_tok = _current_bearer(cur_tok, bearer_file)
    if latest_tok and latest_tok != cur_tok:
        headers["Authorization"] = f"Bearer {latest_tok}"
        cur_tok = latest_tok
    st, body = http_json(method, url, payload=payload, headers=headers, timeout=timeout, ssl_context=ssl_context)
    if st == 401 and bearer_file:
        rotated_tok = _current_bearer(None, bearer_file)
        if rotated_tok and rotated_tok != cur_tok:
            headers["Authorization"] = f"Bearer {rotated_tok}"
            return http_json(method, url, payload=payload, headers=headers, timeout=timeout, ssl_context=ssl_context)
    return st, body


def check_inv09_extreme_values(
    dom_db,
    *,
    excluded_sources: set[str],
    gateway_url: str | None = None,
    bearer: str | None = None,
    bearer_file: str | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
    top_n: int = 50,
    slices: tuple[tuple[str, dict[str, Any]], ...] = _EXTREME_SLICES,
) -> dict[str, Any]:
    """INV-09 (P0): Top-50 extreme-value audit across 6 slices x (award_desc, budget_desc)."""
    bearer = _current_bearer(bearer, bearer_file)
    if not gateway_url or not bearer:
        return {
            "id": "INV-09",
            "severity": "P0",
            "status": "SKIP",
            "metrics": {"slices_checked": 0, "unique_notices_audited": 0, "violations_count": 0},
            "samples": {"reason": "gateway_url or bearer_token omitted"},
        }

    headers = {"Authorization": f"Bearer {bearer}"}
    base_url = gateway_url.rstrip("/")
    collected: dict[str, dict[str, Any]] = {}
    gw_errors: list[str] = []

    for slice_name, extra_q in slices:
        for sort_mode in ("high_value", "budget_desc"):
            st, body = _gw_http_json(
                "POST",
                f"{base_url}/v1/search",
                payload={"query": {"kind": "notice", **extra_q}, "sort": sort_mode, "page_size": top_n},
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            if st != 200 or not isinstance(body, dict):
                gw_errors.append(f"POST /v1/search[{slice_name},{sort_mode}] HTTP {st}")
                continue
            for rank, h in enumerate(body.get("hits") or (), start=1):
                if not isinstance(h, dict):
                    continue
                ref = h.get("ref") or {}
                ntc_id = ref.get("id")
                if not isinstance(ntc_id, str) or not ntc_id.startswith("ntc_"):
                    continue
                summary = h.get("summary") or {}
                rec = collected.setdefault(
                    ntc_id,
                    {
                        "fact_id": ntc_id,
                        "project_id": summary.get("project_id"),
                        "search_budget_cny": _parse_cny_float(summary.get("budget_cny")),
                        "search_max_price_cny": _parse_cny_float(summary.get("max_price_cny")),
                        "search_award_cny": _parse_cny_float(summary.get("award_amount_cny")),
                        "search_effective_cny": _parse_cny_float(summary.get("effective_amount_cny")),
                        "slices": [],
                    },
                )
                rec["slices"].append(f"{slice_name}:{sort_mode}#{rank}")

    violations: list[dict[str, Any]] = []
    violation_counts: Counter[str] = Counter()

    def _add_violation(kind: str, fact_id: str, detail: str, rec: dict[str, Any]) -> None:
        violation_counts[kind] += 1
        if len(violations) < 60:
            violations.append({
                "kind": kind,
                "fact_id": fact_id,
                "project_id": rec.get("project_id"),
                "slices": rec.get("slices", [])[:4],
                "detail": detail,
            })

    # Preload dom_award_lines rows for all unique sampled notices in one read-only tx
    al_by_fact: dict[str, list[tuple[Any, ...]]] = {}
    if collected:
        with dom_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    SELECT fact_id, lot_key_norm, stage, winner_name, winner_uscc,
                           item_name, full_lot_award_cny, is_stage_active, is_project_active
                    FROM dom_award_lines
                    WHERE fact_id = ANY(:fids)
                """),
                {"fids": sorted(collected)},
            ).all()
            for row in rows:
                al_by_fact.setdefault(str(row[0]), []).append(row)

    pp_cache: dict[str, tuple[dict[str, Any] | None, list[dict[str, Any]]]] = {}
    for ntc_id, rec in collected.items():
        st_n, n_body = _gw_http_json("GET", f"{base_url}/v1/notices/{ntc_id}", headers=headers, bearer_file=bearer_file, ssl_context=gateway_ssl)
        if st_n != 200 or not isinstance(n_body, dict):
            gw_errors.append(f"GET /v1/notices/{ntc_id} HTTP {st_n}")
            continue

        # (c) Structural slots: project_code & lot.name
        pcode = _text_of(n_body.get("project_code"))
        if pcode in _HEADER_CODE_LABELS:
            _add_violation("header_project_code", ntc_id, f"project_code={pcode!r}", rec)

        lots = n_body.get("lots") or []
        is_unit_or_rate = False
        lot_budget_sum = 0.0
        lot_award_sum = 0.0
        for idx, lot in enumerate(lots):
            if not isinstance(lot, dict):
                continue
            lname = _text_of(lot.get("name"))
            if lname and (_UNCHECKED_BOX_PREFIX_RE.match(lname) or _DELIVERY_CLAUSE_LOT_RE.search(lname)):
                _add_violation("noisy_lot_name", ntc_id, f"lot[{idx}].name={lname[:60]!r}", rec)
            lb = _parse_cny_float(lot.get("budget"))
            lm = _parse_cny_float(lot.get("max_price"))
            la = _parse_cny_float(lot.get("award_amount"))
            if lm is not None and lm > 0:
                lot_budget_sum += lm
            elif lb is not None and lb > 0:
                lot_budget_sum += lb
            if la is not None and la > 0:
                lot_award_sum += la

            # (a1) Same-lot same-winner duplicate is_winner=true in notice detail
            lkey = str(lot.get("lot_key") or idx + 1)
            seen_win_keys: set[tuple[str, str]] = set()
            for br in lot.get("bid_results") or ():
                if not isinstance(br, dict):
                    continue
                if br.get("price_kind") == "unit" or br.get("unit_rate"):
                    is_unit_or_rate = True
                if br.get("is_winner") is not True:
                    continue
                bidder = br.get("bidder") or {}
                braw = str(bidder.get("name_raw") or "").strip() if isinstance(bidder, dict) else ""
                buscc = str(bidder.get("uscc") or "").strip() if isinstance(bidder, dict) else ""
                bkey = (clean_org_name(braw) or braw or buscc).lower()
                st_br = str(br.get("stage") or "award")
                if bkey and not br.get("awarded_items"):
                    wkey = (st_br, bkey)
                    if wkey in seen_win_keys:
                        _add_violation("duplicate_lot_winner", ntc_id, f"lot={lkey} stage={st_br} winner={bkey}", rec)
                    seen_win_keys.add(wkey)

            # (b2) Lot-level multi-lot ceiling concatenation check
            for mf_name in ("budget", "max_price"):
                mf_obj = lot.get(mf_name)
                if isinstance(mf_obj, dict) and isinstance(mf_obj.get("raw"), str):
                    n_cl, cl_sum = _multi_lot_clause_sum(mf_obj["raw"])
                    parsed_m = _parse_cny_float(mf_obj)
                    if n_cl >= 2 and cl_sum and cl_sum > 0 and parsed_m is not None:
                        if parsed_m > cl_sum * 1.25 or parsed_m < cl_sum * 0.75:
                            _add_violation(
                                "multilot_parse_inflation",
                                ntc_id,
                                f"lot.{mf_name} parsed={parsed_m:.2f} vs clauses={cl_sum:.2f}",
                                rec,
                            )

        # (a2) Same-lot same-winner duplicate active lines in dom_award_lines
        seen_al_keys: set[tuple[str, str, str, str, str]] = set()
        for _, lkn, st_al, wnm, wuscc, inm, fl_amt, act_s, act_p in al_by_fact.get(ntc_id, []):
            if not (act_s or act_p) or not wnm:
                continue
            cw = (clean_org_name(str(wnm)) or str(wuscc or "") or str(wnm)).lower()
            ak = (str(lkn or ""), str(st_al or ""), cw, str(inm or ""), str(fl_amt or ""))
            if ak in seen_al_keys:
                _add_violation("duplicate_award_line", ntc_id, f"lot={lkn} winner={cw} amt={fl_amt}", rec)
                break
            seen_al_keys.add(ak)

        # (b1) Notice-level multi-lot ceiling parse inflation + award/budget ratio <= 1.2
        for mf_name in ("budget", "max_price", "award_amount"):
            mf_obj = n_body.get(mf_name)
            if isinstance(mf_obj, dict) and isinstance(mf_obj.get("raw"), str):
                n_cl, cl_sum = _multi_lot_clause_sum(mf_obj["raw"])
                parsed_m = _parse_cny_float(mf_obj)
                if n_cl >= 2 and cl_sum and cl_sum > 0 and parsed_m is not None:
                    if parsed_m > cl_sum * 1.25 or parsed_m < cl_sum * 0.75:
                        _add_violation(
                            "multilot_parse_inflation",
                            ntc_id,
                            f"notice.{mf_name} parsed={parsed_m:.2f} vs clauses={cl_sum:.2f}",
                            rec,
                        )
        ntc_bud = _parse_cny_float(n_body.get("budget")) or _parse_cny_float(n_body.get("max_price")) or lot_budget_sum
        ntc_awd = _parse_cny_float(n_body.get("award_amount")) or rec.get("search_award_cny") or lot_award_sum
        if not is_unit_or_rate and ntc_bud and ntc_bud > 0 and ntc_awd and ntc_awd > ntc_bud * 1.2:
            _add_violation(
                "award_exceeds_budget",
                ntc_id,
                f"award={ntc_awd:.2f} > 1.2 * ceiling={ntc_bud:.2f}",
                rec,
            )

        # (d) Search vs Dossier summary/lots budget parity
        pp_id = rec.get("project_id")
        s_bud = rec.get("search_budget_cny")
        if isinstance(pp_id, str) and pp_id.startswith("pp_") and s_bud is not None and s_bud > 0:
            if pp_id not in pp_cache:
                st_ps, ps_body = _gw_http_json("GET", f"{base_url}/v1/objects/{pp_id}/sections/summary", headers=headers, bearer_file=bearer_file, ssl_context=gateway_ssl)
                st_pl, pl_body = _gw_http_json("GET", f"{base_url}/v1/objects/{pp_id}/sections/lots", headers=headers, bearer_file=bearer_file, ssl_context=gateway_ssl)
                if st_ps != 200 or not isinstance(ps_body, dict):
                    gw_errors.append(f"GET /v1/objects/{pp_id}/sections/summary HTTP {st_ps}")
                    continue
                if st_pl != 200 or not isinstance(pl_body, dict):
                    gw_errors.append(f"GET /v1/objects/{pp_id}/sections/lots HTTP {st_pl}")
                    continue
                if ps_body.get("status") == "unavailable":
                    gw_errors.append(
                        f"GET /v1/objects/{pp_id}/sections/summary status=unavailable reason={ps_body.get('reason_code')}"
                    )
                    continue
                if pl_body.get("status") == "unavailable":
                    gw_errors.append(
                        f"GET /v1/objects/{pp_id}/sections/lots status=unavailable reason={pl_body.get('reason_code')}"
                    )
                    continue
                sum_item = (ps_body.get("items") or [{}])[0] if (ps_body.get("items") or []) else {}
                pp_cache[pp_id] = (sum_item if isinstance(sum_item, dict) else {}, list(pl_body.get("items") or []))
            sum_item, dossier_lots = pp_cache[pp_id]
            d_bud = _parse_cny_float(sum_item.get("budget"))
            d_max = _parse_cny_float(sum_item.get("max_price"))
            d_lot_buds = [v for l in dossier_lots if isinstance(l, dict) for v in (_parse_cny_float(l.get("budget")), _parse_cny_float(l.get("max_price"))) if v and v > 0]
            if d_bud is None and d_max is None and not d_lot_buds and ("budget" in sum_item or "status" not in sum_item or "id" in sum_item):
                _add_violation(
                    "search_vs_dossier_budget_suppressed",
                    ntc_id,
                    f"search budget_cny={s_bud:.2f} while dossier summary/lots suppressed budget to None",
                    rec,
                )
            elif d_bud is not None and d_bud > 0 and int(sum_item.get("notice_count") or 1) == 1:
                if abs(s_bud - d_bud) / max(s_bud, d_bud) > 0.25:
                    _add_violation(
                        "search_vs_dossier_budget_mismatch",
                        ntc_id,
                        f"search budget_cny={s_bud:.2f} != dossier budget={d_bud:.2f}",
                        rec,
                    )

    # (e) Structural lifecycle & project-level invariants (WS-R32-3)
    al_filter_sql, al_filter_params = _active_source_filter(excluded_sources, alias="al")
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        dup_active_rows = conn.execute(
            text(f"""
                SELECT al.project_id, al.lot_key_norm, al.winner_name, al.effective_amount_cny,
                       count(DISTINCT al.fact_id)::bigint AS fid_cnt
                FROM dom_award_lines al
                WHERE al.is_project_active = true
                  AND al.stage IN ('award', 'contract')
                  AND al.project_id IS NOT NULL
                  AND al.winner_name IS NOT NULL AND al.winner_name <> ''
                  AND al.effective_amount_cny IS NOT NULL
                  AND {al_filter_sql}
                GROUP BY al.project_id, al.lot_key_norm, al.winner_name, al.effective_amount_cny
                HAVING count(DISTINCT al.fact_id) > 1
                LIMIT 20
            """),
            al_filter_params,
        ).all()
        for pid, lk, wname, amt, fcnt in dup_active_rows:
            _add_violation(
                "dup_active_winner",
                str(pid),
                f"lot={lk} winner={wname} amt={amt} fids={fcnt}",
                {"project_id": pid, "lot_key_norm": lk, "winner_name": wname, "effective_amount_cny": str(amt), "fid_cnt": fcnt},
            )

        dual_other_rows = conn.execute(
            text(f"""
                SELECT al.project_id, count(DISTINCT al.fact_id)::bigint AS fid_cnt
                FROM dom_award_lines al
                WHERE al.is_project_active = true
                  AND al.stage = 'other'
                  AND al.notice_type NOT IN ('termination', 'failure')
                  AND al.project_id IS NOT NULL
                  AND {al_filter_sql}
                GROUP BY al.project_id
                HAVING count(DISTINCT al.fact_id) > 1
                LIMIT 20
            """),
            al_filter_params,
        ).all()
        for pid, fcnt in dual_other_rows:
            _add_violation(
                "dual_other_stage_active",
                str(pid),
                f"project has {fcnt} active non-terminal stage='other' notices",
                {"project_id": pid, "fid_cnt": fcnt},
            )

        mirror_dups = find_cross_notice_mirror_award_duplicates(conn, excluded_sources=excluded_sources, limit=20)
        for md in mirror_dups:
            _add_violation(
                "cross_notice_mirror_award_dup",
                str(md.get("project_id") or md.get("scope_id")),
                f"fids={md['fid_cnt']} lots={md['lot_keys']} sig={md['sig'][:80]}",
                md,
            )

        excl_tags = sorted(f"public:{s}" for s in (excluded_sources or ()) if s)
        proj_excl_sql = (
            "AND NOT EXISTS ("
            "  SELECT 1 FROM jsonb_array_elements_text("
            "    CASE WHEN jsonb_typeof(v.content->'rights_tags') = 'array'"
            "         THEN v.content->'rights_tags' ELSE '[]'::jsonb END"
            "  ) AS rt(tag)"
            "  WHERE rt.tag = ANY(CAST(:excl_tags AS text[]))"
            ")"
            if excl_tags
            else ""
        )
        proj_params = {"excl_tags": excl_tags} if excl_tags else {}
        disq_cand_rows = conn.execute(
            text(f"""
                SELECT f.id AS project_id
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.object_type = 'tendering.procurement_project'
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
                  {proj_excl_sql}
                  AND jsonb_typeof(v.content->'lots') = 'array'
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(v.content->'lots') AS l,
                           jsonb_array_elements(COALESCE(l->'candidates', '[]'::jsonb)) AS c
                      WHERE jsonb_typeof(c) = 'object'
                        AND COALESCE((c->>'is_disqualified')::boolean, false) = true
                  )
                LIMIT 20
            """),
            proj_params,
        ).all()
        for (pid,) in disq_cand_rows:
            _add_violation(
                "active_disqualified_candidate",
                str(pid),
                "disqualified candidate surfaced in active project lot candidates",
                {"project_id": pid},
            )

        lot_overlap_rows = conn.execute(
            text(f"""
                WITH lot_amts AS (
                    SELECT f.id AS project_id,
                           lower(trim(COALESCE(l->>'lot_key', ''))) AS lk,
                           CASE
                               WHEN (l->'award_amount'->>'value') ~ '^[0-9]+(\\.[0-9]+)?$'
                               THEN (l->'award_amount'->>'value')::numeric
                               ELSE 0::numeric
                           END AS aw_val
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version,
                         jsonb_array_elements(
                             CASE WHEN jsonb_typeof(v.content->'lots') = 'array'
                                  THEN v.content->'lots' ELSE '[]'::jsonb END
                         ) AS l
                    WHERE f.object_type = 'tendering.procurement_project'
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                      {proj_excl_sql}
                      AND COALESCE(l->'award_amount'->>'currency', 'CNY') IN ('', 'CNY')
                ),
                agg AS (
                    SELECT project_id,
                           sum(aw_val) FILTER (WHERE lk = 'all') AS all_val,
                           sum(aw_val) FILTER (WHERE lk <> 'all') AS named_sum,
                           count(*) FILTER (WHERE lk <> 'all' AND aw_val > 0) AS named_cnt
                    FROM lot_amts
                    WHERE aw_val > 0
                    GROUP BY project_id
                )
                SELECT project_id, all_val, named_sum, named_cnt
                FROM agg
                WHERE all_val > 0
                  AND named_cnt >= 1
                  AND abs(all_val - named_sum) <= GREATEST(1.0, named_sum * 0.01)
                LIMIT 20
            """),
            proj_params,
        ).all()
        for pid, all_val, named_sum, named_cnt in lot_overlap_rows:
            if int(named_cnt) == 1:
                lots_json = conn.execute(
                    text("""
                        SELECT v.content->'lots'
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.id = :pid
                    """),
                    {"pid": str(pid)},
                ).scalar_one_or_none()
                all_wins: set[str] = set()
                named_wins: set[str] = set()
                if isinstance(lots_json, list):
                    for l in lots_json:
                        if not isinstance(l, dict):
                            continue
                        la = l.get("award_amount")
                        if not isinstance(la, dict) or la.get("value") is None:
                            continue
                        if la.get("currency", "CNY") not in ("", "CNY"):
                            continue
                        lot_w: set[str] = set()
                        for w in l.get("winners") or ():
                            if not isinstance(w, dict) or w.get("is_winner") is False:
                                continue
                            b = w.get("bidder") if isinstance(w.get("bidder"), dict) else {}
                            nm_raw = str(b.get("name_raw") or "").strip()
                            if nm_raw:
                                cleaned_nm = clean_org_name(nm_raw) or re.sub(
                                    r"\s+", " ", to_halfwidth_ascii(nm_raw).strip()
                                )
                                if cleaned_nm:
                                    lot_w.add(cleaned_nm)
                        if str(l.get("lot_key") or "").strip().lower() == "all":
                            all_wins.update(lot_w)
                        else:
                            named_wins.update(lot_w)
                if all_wins and named_wins and not (all_wins & named_wins):
                    continue
            _add_violation(
                "lot1_all_double_count",
                str(pid),
                f"lot=all ({all_val}) overlaps named lot sum ({named_sum})",
                {"project_id": pid, "all_val": str(all_val), "named_sum": str(named_sum)},
            )

        cons_excl = sorted(excluded_sources) if excluded_sources else []
        al_excl_clause = "AND al.source_id <> ALL(:excl)" if cons_excl else ""
        cons_params: dict[str, Any] = {"excl": cons_excl} if cons_excl else {}
        cons_rows = conn.execute(
            text(f"""
                WITH ref AS (
                    SELECT f.id AS fact_id,
                           v.content->>'notice_type' AS notice_type,
                           CASE
                               WHEN v.content->>'notice_type' = 'contract'
                                    AND COALESCE(v.content->'contract'->>'amount_kind', '') NOT IN ('ceiling', 'estimated')
                                    AND COALESCE(v.content->'contract'->'amount'->>'currency', 'CNY') IN ('', 'CNY')
                                    AND (v.content->'contract'->'amount'->>'value') ~ '^[0-9]+(\\.[0-9]+)?$'
                               THEN (v.content->'contract'->'amount'->>'value')::numeric
                               WHEN COALESCE(v.content->'award_amount'->>'currency', 'CNY') IN ('', 'CNY')
                                    AND (v.content->'award_amount'->>'value') ~ '^[0-9]+(\\.[0-9]+)?$'
                               THEN (v.content->'award_amount'->>'value')::numeric
                               ELSE NULL
                           END AS notice_ref_cny
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND v.content->>'notice_type' IN ('award', 'contract')
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                ),
                al_sum AS (
                    SELECT al.fact_id,
                           SUM(al.effective_amount_cny) AS sum_active_cny,
                           COUNT(*) AS active_rows
                    FROM dom_award_lines al
                    WHERE al.is_project_active = true
                      AND al.stage IN ('award', 'contract')
                      AND al.allocation_method <> 'unallocated'
                      AND al.effective_amount_cny IS NOT NULL
                      {al_excl_clause}
                    GROUP BY al.fact_id
                )
                SELECT r.fact_id, r.notice_type, r.notice_ref_cny, a.sum_active_cny, a.active_rows
                FROM ref r
                JOIN al_sum a ON a.fact_id = r.fact_id
                WHERE r.notice_ref_cny IS NOT NULL
                  AND r.notice_ref_cny > 0
                  AND a.sum_active_cny > r.notice_ref_cny * 1.05 + 1.00
                ORDER BY (a.sum_active_cny - r.notice_ref_cny) DESC
                LIMIT 50
            """),
            cons_params,
        ).all()
        for fid, ntype, ref_cny, sum_cny, active_rows in cons_rows:
            _add_violation(
                "same_notice_award_conservation",
                str(fid),
                f"{ntype} sum(active effective_amount_cny)={sum_cny} > ref={ref_cny}*1.05+1 ({active_rows} rows)",
                {
                    "fact_id": str(fid),
                    "notice_type": str(ntype),
                    "notice_ref_cny": str(ref_cny),
                    "sum_active_cny": str(sum_cny),
                    "active_rows": int(active_rows),
                },
            )

        mp_bgt_rows = conn.execute(
            text(f"""
                SELECT al.fact_id,
                       al.budget_cny,
                       al.max_price_cny,
                       ROUND((al.max_price_cny / al.budget_cny)::numeric, 2) AS ratio
                FROM dom_award_lines al
                JOIN dom_facts df ON df.id = al.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE al.budget_cny > 0
                  AND al.max_price_cny > al.budget_cny * 1.2
                  AND NOT al.is_content_dup
                  AND (al.is_project_active OR al.is_budget_active OR al.is_stage_active)
                  {al_excl_clause}
                  AND NOT (
                      COALESCE(dv.content->'_invariants'->'origin_typo_fields', '[]'::jsonb) ? 'max_price'
                  )
                ORDER BY (al.max_price_cny / al.budget_cny) DESC
                LIMIT 25
            """),
            cons_params,
        ).all()
        for fid, bgt_cny, mp_cny, ratio in mp_bgt_rows:
            _add_violation(
                "max_price_exceeds_budget_1_2x",
                str(fid),
                f"max_price_cny ({mp_cny}) > budget_cny ({bgt_cny}) * 1.2 (ratio={ratio})",
                {
                    "fact_id": str(fid),
                    "budget_cny": str(bgt_cny),
                    "max_price_cny": str(mp_cny),
                    "ratio": str(ratio),
                },
            )

    passed = not gw_errors and not violations
    return {
        "id": "INV-09",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "slices_checked": len(slices),
            "unique_notices_audited": len(collected),
            "unique_projects_audited": len(pp_cache),
            "violations_count": sum(violation_counts.values()),
            "gateway_errors_count": len(gw_errors),
            "violation_breakdown": dict(violation_counts),
        },
        "samples": {
            "violations": violations,
            "gateway_errors": gw_errors[:20],
        },
    }


def _analytics_breakdown_sum(buckets: Any) -> int:
    if not isinstance(buckets, list):
        return 0
    return sum(int(b.get("notice_count") or 0) for b in buckets if isinstance(b, dict))


def _notice_requirement_items(ntc_lots: Any) -> list[Any]:
    return [
        req
        for lot in (ntc_lots or ())
        if isinstance(lot, dict)
        for req in (lot.get("requirements") or ())
    ]


def _iter_eligibility_texts(node: Any) -> list[str]:
    texts: list[str] = []
    if isinstance(node, dict):
        for k in ("text", "text_raw", "value", "label", "requirement", "requirement_text", "name"):
            v = node.get(k)
            if isinstance(v, str) and v.strip():
                texts.append(v.strip())
            elif isinstance(v, (dict, list)):
                texts.extend(_iter_eligibility_texts(v))
        for rk in ("requirements", "items", "lots", "children"):
            rv = node.get(rk)
            if isinstance(rv, (dict, list)):
                texts.extend(_iter_eligibility_texts(rv))
    elif isinstance(node, list):
        for el in node:
            texts.extend(_iter_eligibility_texts(el))
    elif isinstance(node, str) and node.strip():
        texts.append(node.strip())
    return texts


def _analytics_amount_sum(buckets: Any) -> float:
    if not isinstance(buckets, list):
        return 0.0
    return round(sum(float(b.get("amount_sum_cny") or 0.0) for b in buckets if isinstance(b, dict)), 2)


def _fetch_section_pages(
    base_url: str,
    object_id: str,
    section: str,
    *,
    headers: dict[str, str],
    ssl_context: ssl.SSLContext | None,
    bearer_file: str | None = None,
    limit: int = 20,
    max_pages: int = 10,
) -> tuple[int, list[dict[str, Any]], bool]:
    """Fetch up to max_pages of a Gateway object section respecting limit<=20 and cursor pagination."""
    items: list[dict[str, Any]] = []
    cursor = ""
    capped = False
    last_status = 200
    for _ in range(max_pages):
        url = f"{base_url}/v1/objects/{object_id}/sections/{section}?limit={limit}"
        if cursor:
            url = f"{url}&cursor={url_quote(cursor, safe='')}"
        st, body = _gw_http_json("GET", url, headers=headers, bearer_file=bearer_file, ssl_context=ssl_context)
        last_status = st
        if st != 200 or not isinstance(body, dict):
            return st, items, capped
        page_items = body.get("items")
        if isinstance(page_items, list):
            items.extend(it for it in page_items if isinstance(it, dict))
        capped = bool(body.get("capped"))
        next_cursor = str(body.get("next_cursor") or "").strip()
        if not next_cursor:
            break
        cursor = next_cursor
    return last_status, items, capped


def check_inv10_metamorphic_cross_surface(
    dom_db,
    *,
    excluded_sources: set[str],
    gateway_url: str | None = None,
    bearer: str | None = None,
    bearer_file: str | None = None,
    gateway_ssl: ssl.SSLContext | None = None,
    require_180d_depth: bool = False,
    min_monthly_medical_count: int = 25,
) -> dict[str, Any]:
    """INV-10 (P0): Cross-surface metamorphic consistency across analytics, detail sections, eligibility, and 180d depth."""
    filt_sql, filt_params = _active_source_filter(excluded_sources, alias="c")
    failures: list[str] = []
    analytics_modes: dict[str, Any] = {}
    tender_rows: list[tuple[str, str]] = []
    proj_rows: list[tuple[str, bool]] = []
    monthly_medical_counts: dict[str, dict[str, int]] = {"medical_equipment": {}, "medical_consumables": {}}
    eligibility_leaks: list[dict[str, Any]] = []
    project_section_failures: list[dict[str, Any]] = []
    sme_true_latency_ms: float | None = None
    sme_true_leaks = 0
    stuck_projects_count = 0
    cand_dup_count = 0
    multilot_conservation_count = 0
    pg_published_desc_top100_null_project_id = 0
    gw_published_desc_top100_null_project_id: int | None = None
    null_project_samples: list[dict[str, Any]] = []

    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        stuck_list = find_stuck_award_announced_projects(conn, excluded_sources=excluded_sources, limit=25)
        stuck_projects_count = len(stuck_list)
        if stuck_projects_count > 0:
            failures.append(f"stuck_award_announced_projects={stuck_projects_count}")

        cand_dup_count = len(find_candidate_dup_award_fact_ids(conn, excluded_sources=excluded_sources))
        if cand_dup_count > 0:
            failures.append(f"candidate_dup_award_lines={cand_dup_count}")

        multilot_violations = find_multilot_award_conservation_violations(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        multilot_conservation_count = len(multilot_violations)
        if multilot_conservation_count > 0:
            failures.append(f"multilot_award_conservation_violations={multilot_conservation_count}")

        winner_over_award = find_winner_price_over_award_violations(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        if winner_over_award:
            failures.append(f"winner_price_over_award_violations={len(winner_over_award)}")

        stage_al_conflicts = find_project_stage_award_line_conflicts(
            conn, excluded_sources=excluded_sources, limit=25,
        )
        if stage_al_conflicts:
            failures.append(f"project_stage_award_line_conflicts={len(stage_al_conflicts)}")

        mirror_award_dups = find_cross_notice_mirror_award_duplicates(
            conn, excluded_sources=excluded_sources, limit=20,
        )
        if mirror_award_dups:
            failures.append(f"cross_notice_mirror_award_duplicates={len(mirror_award_dups)}")

        top100_pg = conn.execute(
            text(f"""
                SELECT c.fact_id, c.project_id
                FROM dom_proc_notices_current c
                JOIN dom_facts f ON f.id = c.fact_id
                WHERE {filt_sql}
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
                ORDER BY c.published_at DESC NULLS LAST, c.fact_id DESC
                LIMIT 100
            """),
            filt_params,
        ).all()
        for r in top100_pg:
            pid_s = str(r[1]) if isinstance(r[1], str) else ""
            if not pid_s.startswith("pp_"):
                pg_published_desc_top100_null_project_id += 1
                if len(null_project_samples) < 20:
                    null_project_samples.append({"surface": "pg", "fact_id": str(r[0]), "project_id": r[1]})
        if pg_published_desc_top100_null_project_id > 0:
            failures.append(f"pg_published_desc_top100_null_project_id={pg_published_desc_top100_null_project_id}")

        if gateway_url and bearer:
            tender_rows = [
                (str(r[0]), str(r[1]))
                for r in conn.execute(
                    text(f"""
                        SELECT c.fact_id, c.project_id
                        FROM dom_proc_notices_current c
                        JOIN dom_facts f ON f.id = c.fact_id
                        WHERE {filt_sql}
                          AND c.notice_type IN ('tender', 'prequalification', 'negotiation', 'consultation')
                          AND c.project_id IS NOT NULL
                          AND c.project_id LIKE 'pp_%'
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                        ORDER BY c.published_at DESC NULLS LAST, c.fact_id DESC
                        LIMIT 20
                    """),
                    filt_params,
                ).all()
            ]
            proj_rows = [
                (str(r[0]), bool(r[1]))
                for r in conn.execute(
                    text(f"""
                        SELECT f.id,
                               EXISTS (
                                   SELECT 1
                                   FROM dom_proc_notices_current c
                                   WHERE {filt_sql}
                                     AND c.project_id = f.id
                                     AND c.award_amount_cny IS NOT NULL
                                     AND c.award_amount_cny > 0
                               ) AS has_member_award
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.procurement_project'
                          AND v.content->>'stage' IN ('awarded', 'contracted')
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                          AND EXISTS (
                              SELECT 1 FROM dom_proc_notices_current c
                              WHERE {filt_sql}
                                AND c.project_id = f.id
                          )
                          AND (
                              jsonb_array_length(COALESCE(v.content->'lots', '[]'::jsonb)) > 0
                              OR EXISTS (
                                  SELECT 1 FROM dom_proc_notices_current c
                                  WHERE {filt_sql}
                                    AND c.project_id = f.id
                                    AND c.award_amount_cny IS NOT NULL
                                    AND c.award_amount_cny > 0
                              )
                          )
                        ORDER BY f.id DESC
                        LIMIT 30
                    """),
                    filt_params,
                ).all()
            ]

        if require_180d_depth:
            target_months = ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12")
            for cat in ("medical_equipment", "medical_consumables"):
                rows_m = conn.execute(
                    text(f"""
                        SELECT to_char(c.published_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM') AS ym,
                               count(*)::bigint AS cnt
                        FROM dom_proc_notices_current c
                        JOIN dom_facts f ON f.id = c.fact_id
                        WHERE {filt_sql}
                          AND c.categories @> ARRAY[:cat]::text[]
                          AND c.published_at >= '2026-05-31 16:00:00+00'::timestamptz
                          AND c.published_at < '2027-01-01 00:00:00+00'::timestamptz
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                          )
                        GROUP BY 1
                    """),
                    {**filt_params, "cat": cat},
                ).all()
                counts_map = {str(r[0]): int(r[1] or 0) for r in rows_m if r[0]}
                for ym in target_months:
                    cnt = counts_map.get(ym, 0)
                    monthly_medical_counts[cat][ym] = cnt
                    if cnt < min_monthly_medical_count:
                        failures.append(f"{cat} month {ym} count={cnt} < {min_monthly_medical_count}")

    bearer = _current_bearer(bearer, bearer_file)
    if gateway_url and bearer:
        base_url = gateway_url.rstrip("/")
        headers = {"Authorization": f"Bearer {bearer}"}

        # (a) 4-mode analytics identity & zero duplicate top_cities labels
        for mode in ("auto", "project", "stage", "raw"):
            st_m, body_m = _gw_http_json(
                "POST",
                f"{base_url}/v1/search/analytics",
                payload={"query": {"kind": "notice"}, "dedup_mode": mode, "interval": "month", "top_n": 30},
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            if st_m != 200 or not isinstance(body_m, dict):
                failures.append(f"analytics dedup_mode={mode} HTTP {st_m}")
                continue
            tot_n = int(body_m.get("total_notices") or 0)
            nt_sum = _analytics_breakdown_sum(body_m.get("notice_type_breakdown"))
            st_sum = _analytics_breakdown_sum(body_m.get("stage_breakdown"))
            trend_buckets = body_m.get("trend")
            tr_sum = _analytics_breakdown_sum(trend_buckets)
            stats_sum = round(float(((body_m.get("amount_stats") or {}).get("sum_cny")) or 0.0), 2)
            nt_amt = _analytics_amount_sum(body_m.get("notice_type_breakdown"))
            st_amt = _analytics_amount_sum(body_m.get("stage_breakdown"))
            tr_amt = _analytics_amount_sum(trend_buckets)
            city_labels = [
                str(b.get("label") or b.get("value") or "").strip()
                for b in (body_m.get("top_cities") or ())
                if isinstance(b, dict)
            ]
            dup_labels = sorted({lbl for lbl in city_labels if lbl and city_labels.count(lbl) > 1})
            analytics_modes[mode] = {
                "total_notices": tot_n,
                "notice_type_sum": nt_sum,
                "stage_sum": st_sum,
                "trend_sum": tr_sum,
                "amount_stats_sum_cny": stats_sum,
                "notice_type_amount_sum_cny": nt_amt,
                "stage_amount_sum_cny": st_amt,
                "trend_amount_sum_cny": tr_amt,
                "duplicate_top_city_labels": dup_labels,
            }
            if tot_n != nt_sum or tot_n != st_sum or (isinstance(trend_buckets, list) and len(trend_buckets) > 0 and tot_n != tr_sum):
                failures.append(
                    f"analytics dedup_mode={mode} breakdown mismatch: total={tot_n} notice_type_sum={nt_sum} stage_sum={st_sum} trend_sum={tr_sum}"
                )
            if stats_sum > 0 and (
                (body_m.get("notice_type_breakdown") and abs(nt_amt - stats_sum) > 1.0)
                or (body_m.get("stage_breakdown") and abs(st_amt - stats_sum) > 1.0)
                or (isinstance(trend_buckets, list) and len(trend_buckets) > 0 and abs(tr_amt - stats_sum) > 1.0)
            ):
                failures.append(
                    f"analytics dedup_mode={mode} amount mismatch: stats={stats_sum} nt={nt_amt} st={st_amt} trend={tr_amt}"
                )
            if dup_labels:
                failures.append(f"analytics dedup_mode={mode} duplicate top_cities labels: {dup_labels}")

        # (b) 20 sampled tenders /sections/eligibility (via parent pp_) + /v1/notices/{ntc_id} slot hygiene
        checked_elig_pps: set[str] = set()
        for ntc_id, pp_id in tender_rows:
            if pp_id not in checked_elig_pps:
                checked_elig_pps.add(pp_id)
                st_el, el_items, _ = _fetch_section_pages(
                    base_url,
                    pp_id,
                    "eligibility",
                    headers=headers,
                    bearer_file=bearer_file,
                    ssl_context=gateway_ssl,
                    limit=20,
                    max_pages=3,
                )
                if st_el != 200:
                    failures.append(f"GET /v1/objects/{pp_id}/sections/eligibility HTTP {st_el}")
                else:
                    for item in el_items:
                        for txt in _iter_eligibility_texts(item):
                            if is_non_eligibility_slot_text(txt):
                                eligibility_leaks.append({"project_id": pp_id, "notice_id": ntc_id, "text": txt[:120]})

            st_n, n_body = _gw_http_json(
                "GET",
                f"{base_url}/v1/notices/{ntc_id}",
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            if st_n != 200 or not isinstance(n_body, dict):
                failures.append(f"GET /v1/notices/{ntc_id} HTTP {st_n}")
                continue
            ntc_lots = ((n_body.get("notice") or {}).get("lots")) or ()
            ntc_reqs = _notice_requirement_items(ntc_lots)
            for txt in _iter_eligibility_texts(ntc_reqs):
                if is_non_eligibility_slot_text(txt):
                    eligibility_leaks.append({"notice_id": ntc_id, "text": txt[:120]})
        if eligibility_leaks:
            failures.append(f"eligibility non-eligibility slot leaks={len(eligibility_leaks)}")

        # (c) 30 awarded/contracted pp_ projects 3-way check
        for pp_id, has_member_award in proj_rows:
            st_l, lots_items, _ = _fetch_section_pages(
                base_url,
                pp_id,
                "lots",
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
                limit=20,
                max_pages=5,
            )
            st_s, s_body = _gw_http_json(
                "GET",
                f"{base_url}/v1/objects/{pp_id}/sections/summary",
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            st_t, tl_items, tl_capped = _fetch_section_pages(
                base_url,
                pp_id,
                "notice_timeline",
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
                limit=20,
                max_pages=10,
            )
            sum_items = s_body.get("items") if (st_s == 200 and isinstance(s_body, dict)) else None
            sum_item = sum_items[0] if isinstance(sum_items, list) and sum_items and isinstance(sum_items[0], dict) else None
            if st_l != 200 or len(lots_items) == 0:
                project_section_failures.append({"project_id": pp_id, "issue": f"lots_empty_or_http_{st_l}"})
                continue
            if not isinstance(sum_item, dict):
                project_section_failures.append({"project_id": pp_id, "issue": f"summary_http_{st_s}"})
                continue
            if st_t != 200:
                project_section_failures.append({"project_id": pp_id, "issue": f"timeline_http_{st_t}"})
                continue
            ncnt = int(sum_item.get("notice_count") or 0)
            tl_mismatch = (ncnt < len(tl_items) or len(tl_items) != 200) if tl_capped else (ncnt != len(tl_items))
            if tl_mismatch:
                project_section_failures.append({
                    "project_id": pp_id,
                    "issue": "notice_count_mismatch",
                    "summary_notice_count": ncnt,
                    "timeline_len": len(tl_items),
                    "capped": tl_capped,
                })
            if has_member_award:
                sum_winners = [w for w in (sum_item.get("winners") or ()) if isinstance(w, dict)]
                lot_winners = [
                    w
                    for lot in lots_items
                    if isinstance(lot, dict)
                    for w in (lot.get("winners") or ())
                    if isinstance(w, dict)
                ]
                sum_priced = any(isinstance((w.get("price") or {}).get("value"), str) and (w.get("price") or {}).get("value") for w in sum_winners)
                lot_priced = any(isinstance((w.get("price") or {}).get("value"), str) and (w.get("price") or {}).get("value") for w in lot_winners)
                if sum_winners and not sum_priced and lot_priced:
                    project_section_failures.append({"project_id": pp_id, "issue": "summary_winner_price_lost"})
                elif lot_winners and not lot_priced and sum_priced:
                    project_section_failures.append({"project_id": pp_id, "issue": "lots_winner_price_lost"})
        if project_section_failures:
            failures.append(f"project_section_failures={len(project_section_failures)}")

        # (e) sme_reserved: true latency & purity
        t0 = time.monotonic()
        st_sme, sme_body = _gw_http_json(
            "POST",
            f"{base_url}/v1/search",
            payload={"query": {"sme_reserved": True}, "page_size": 20},
            headers=headers,
            bearer_file=bearer_file,
            ssl_context=gateway_ssl,
        )
        sme_true_latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if st_sme != 200 or not isinstance(sme_body, dict):
            failures.append(f"sme_reserved:true HTTP {st_sme}")
        else:
            sme_true_leaks = sum(
                1 for h in (sme_body.get("hits") or ())
                if (h.get("summary") or {}).get("sme_reserved") is not True
            )
            if sme_true_leaks > 0:
                failures.append(f"sme_reserved:true leaked {sme_true_leaks} non-true hits")
            if sme_true_latency_ms >= 1000.0:
                failures.append(f"sme_reserved:true latency {sme_true_latency_ms}ms >= 1000ms")

        # (f) published_desc top-100 Gateway zero-NULL project_id parity
        gw_published_desc_top100_null_project_id = 0
        gw_cursor: str | None = None
        gw_checked_hits = 0
        for _ in range(2):
            payload_top: dict[str, Any] = {
                "query": {"kind": "notice"},
                "sort": "published_desc",
                "page_size": 50,
            }
            if gw_cursor:
                payload_top["cursor"] = gw_cursor
            st_top, top_body = _gw_http_json(
                "POST",
                f"{base_url}/v1/search",
                payload=payload_top,
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            if st_top != 200 or not isinstance(top_body, dict):
                failures.append(f"published_desc top100 HTTP {st_top}")
                break
            page_hits = [h for h in (top_body.get("hits") or ()) if isinstance(h, dict)]
            for h in page_hits:
                if gw_checked_hits >= 100:
                    break
                gw_checked_hits += 1
                sum_pid = str(((h.get("summary") or {}).get("project_id")) or "")
                if not sum_pid.startswith("pp_"):
                    gw_published_desc_top100_null_project_id += 1
                    if len(null_project_samples) < 20:
                        null_project_samples.append({
                            "surface": "gateway",
                            "fact_id": ((h.get("ref") or {}).get("id")),
                            "project_id": ((h.get("summary") or {}).get("project_id")),
                        })
            gw_cursor = str(top_body.get("next_cursor") or "").strip() or None
            if not gw_cursor or not page_hits or gw_checked_hits >= 100:
                break
        if gw_published_desc_top100_null_project_id > 0:
            failures.append(f"gw_published_desc_top100_null_project_id={gw_published_desc_top100_null_project_id}")

        # W5-2: Single-stage tender analytics dedup_mode=project must match auto/stage amount_sum_cny.
        tender_mode_sums: dict[str, float] = {}
        for dm in ("auto", "stage", "project"):
            st_tm, tm_body = _gw_http_json(
                "POST",
                f"{base_url}/v1/search/analytics",
                payload={
                    "query": {"kind": "notice", "region": "330000", "category": "medical_equipment", "notice_type": "tender"},
                    "amount_field": "effective",
                    "dedup_mode": dm,
                },
                headers=headers,
                bearer_file=bearer_file,
                ssl_context=gateway_ssl,
            )
            if st_tm == 200 and isinstance(tm_body, dict):
                tender_mode_sums[dm] = float(((tm_body.get("amount_stats") or {}).get("sum_cny")) or 0.0)
        if len(tender_mode_sums) == 3:
            ref_auto = tender_mode_sums["auto"]
            if ref_auto > 0 and (
                abs(tender_mode_sums["project"] - ref_auto) > max(1.0, ref_auto * 0.01)
                or abs(tender_mode_sums["stage"] - ref_auto) > max(1.0, ref_auto * 0.01)
            ):
                failures.append(f"tender_dedup_mode_amount_drift={tender_mode_sums}")

    # W5-2: No active stage='award' award_lines on clusters poisoned to project_stage='failed'.
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        failed_active_awards = int(
            conn.execute(
                text(f"""
                    SELECT COUNT(*)
                    FROM dom_award_lines al
                    WHERE al.is_project_active = true
                      AND al.stage = 'award'
                      AND al.project_stage = 'failed'
                      AND {_active_source_filter(excluded_sources, alias="al")[0]}
                """),
                _active_source_filter(excluded_sources, alias="al")[1],
            ).scalar()
            or 0
        )
    if failed_active_awards > 0:
        failures.append(f"failed_cluster_active_award_lines={failed_active_awards}")

    passed = not failures
    return {
        "id": "INV-10",
        "severity": "P0",
        "status": "PASS" if passed else "FAIL",
        "metrics": {
            "stuck_award_announced_projects": stuck_projects_count,
            "candidate_dup_award_lines": cand_dup_count,
            "multilot_award_conservation_violations": multilot_conservation_count,
            "tenders_eligibility_checked": len(tender_rows),
            "eligibility_leaks_count": len(eligibility_leaks),
            "projects_checked": len(proj_rows),
            "project_section_failures_count": len(project_section_failures),
            "sme_true_latency_ms": sme_true_latency_ms,
            "sme_true_leaks": sme_true_leaks,
            "pg_published_desc_top100_null_project_id": pg_published_desc_top100_null_project_id,
            "gw_published_desc_top100_null_project_id": gw_published_desc_top100_null_project_id,
            "analytics_modes": analytics_modes,
            "monthly_medical_counts": monthly_medical_counts,
        },
        "samples": {
            "eligibility_leaks": eligibility_leaks[:20],
            "project_section_failures": project_section_failures[:20],
            "null_project_id_top100": null_project_samples[:20],
        },
        "failures": failures,
    }


def _resolve_linux_service_rss_mb(service_names: tuple[str, ...] = ("miaoqia-dev-data@data-api.service", "miaoqia-data-api.service")) -> float | None:
    """Return RSS (MiB) of a systemd service or data-api process on Linux, else None."""
    if not sys.platform.startswith("linux"):
        return None
    pid: int | None = None
    for service_name in service_names:
        try:
            res = subprocess.run(
                ["systemctl", "show", "-p", "MainPID", "--value", service_name],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            txt = res.stdout.strip()
            if txt.isdigit() and int(txt) > 0:
                pid = int(txt)
                break
        except Exception:  # noqa: BLE001
            pid = None

    if pid is None:
        proc_dir = Path("/proc")
        if proc_dir.is_dir():
            for p in proc_dir.iterdir():
                if not p.name.isdigit():
                    continue
                try:
                    cmd = (p / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore")
                except OSError:
                    continue
                if ("mq-data" in cmd and ("api" in cmd or "serve-read" in cmd)) or (
                    "--role data-api" in cmd or "--role=data-api" in cmd
                ):
                    pid = int(p.name)
                    break

    if pid is None:
        return None
    try:
        status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in status_text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024.0, 2)
    return None


def _read_linux_meminfo_mb() -> tuple[float | None, float | None]:
    """Return (MemAvailable_MiB, SwapFree_MiB) from /proc/meminfo on Linux, else (None, None)."""
    meminfo = Path("/proc/meminfo")
    if not sys.platform.startswith("linux") or not meminfo.is_file():
        return None, None
    avail_kb: int | None = None
    swap_kb: int | None = None
    try:
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    avail_kb = int(parts[1])
            elif line.startswith("SwapFree:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    swap_kb = int(parts[1])
    except OSError:
        return None, None
    return (
        round(avail_kb / 1024.0, 2) if avail_kb is not None else None,
        round(swap_kb / 1024.0, 2) if swap_kb is not None else None,
    )


def _sample_stress_resources(
    *,
    dom_db=None,
    opensearch_url: str | None = None,
    opensearch_ssl: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    if dom_db is not None:
        try:
            with reqctx.use(reqctx.service("mq-invariant-gate")), dom_db.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                row = conn.execute(
                    text("SELECT count(*)::int, current_setting('max_connections')::int FROM pg_stat_activity")
                ).one()
                snap["pg_connections"] = int(row[0])
                snap["pg_max_connections"] = int(row[1])
        except Exception:  # noqa: BLE001
            pass

    rss_mb = _resolve_linux_service_rss_mb()
    if rss_mb is not None:
        snap["data_api_rss_mb"] = rss_mb

    if opensearch_url:
        try:
            st_jvm, jvm_body = http_json(
                "GET",
                f"{opensearch_url.rstrip('/')}/_nodes/stats/jvm",
                timeout=2.0,
                ssl_context=opensearch_ssl,
            )
            if st_jvm == 200 and isinstance(jvm_body, dict):
                nodes = jvm_body.get("nodes") or {}
                heap_used_max = 0.0
                heap_pct_max = 0.0
                old_used_max = 0.0
                old_pct_max = 0.0
                found = False
                for node in nodes.values():
                    if not isinstance(node, dict):
                        continue
                    jvm = node.get("jvm") or {}
                    mem = jvm.get("mem") or {}
                    pools = mem.get("pools") or {}
                    old = pools.get("old") or {}
                    hu = float(mem.get("heap_used_in_bytes") or 0) / (1024.0 * 1024.0)
                    hp = float(mem.get("heap_used_percent") or 0)
                    ou = float(old.get("used_in_bytes") or 0) / (1024.0 * 1024.0)
                    omax = float(old.get("max_in_bytes") or 0) / (1024.0 * 1024.0)
                    op = (ou / omax * 100.0) if omax > 0 else 0.0
                    found = True
                    heap_used_max = max(heap_used_max, hu)
                    heap_pct_max = max(heap_pct_max, hp)
                    old_used_max = max(old_used_max, ou)
                    old_pct_max = max(old_pct_max, op)
                if found:
                    snap["opensearch_heap_mb"] = round(heap_used_max, 2)
                    snap["opensearch_heap_pct"] = round(heap_pct_max, 2)
                    snap["opensearch_oldgen_mb"] = round(old_used_max, 2)
                    snap["opensearch_oldgen_pct"] = round(old_pct_max, 2)
            else:
                snap["opensearch_jvm_http_status"] = st_jvm
        except Exception:  # noqa: BLE001
            pass

    avail_mb, swap_mb = _read_linux_meminfo_mb()
    if avail_mb is not None:
        snap["mem_available_mb"] = avail_mb
    if swap_mb is not None:
        snap["swap_free_mb"] = swap_mb
    return snap


def run_stress_gate(
    *,
    gateway_url: str,
    bearer_token: str,
    gateway_ca: str | None = None,
    dom_db=None,
    opensearch_url: str | None = None,
    opensearch_ssl: ssl.SSLContext | None = None,
    sample_interval_s: float = 0.25,
    workers: int = 4,
    total_requests: int = 80,
    max_search_p95_ms: float = 1000.0,
    max_project_ms: float = 500.0,
    require_resource_peaks: bool = False,
) -> dict[str, Any]:
    """P0 #3/#4: 4-concurrent x 80-request heavy mixed Gateway stress gate with resource peak sampling."""
    ssl_ctx = build_ssl_context(gateway_ca)
    headers = {"Authorization": f"Bearer {bearer_token}"}
    base = gateway_url.rstrip("/")
    from urllib.parse import quote

    schedule_ops: list[tuple[str, str, str, dict[str, Any] | None]] = [
        ("search", "POST", "/v1/search", {"query": {"kind": "notice", "category": "medical_equipment"}, "sort": "budget_desc", "page_size": 30}),
        ("search", "POST", "/v1/search", {"query": {"kind": "notice", "procurement_category": "works"}, "sort": "high_value", "page_size": 50}),
        ("search", "POST", "/v1/search", {"query": {"kind": "notice", "text": "服务器"}, "page_size": 30}),
        ("analytics", "POST", "/v1/search/analytics", {"query": {"kind": "notice", "category": "medical_equipment"}, "top_n": 20}),
        ("analytics", "POST", "/v1/search/analytics", {"query": {"kind": "notice", "procurement_categories": ["works"]}, "rank_by": "projects", "top_n": 20}),
        ("large_project", "GET", "/v1/objects/pp_01M9BWW9D5VA0QRTGTXX0YA8DJ", None),
        ("parent_projects", "GET", "/v1/objects/pp_01M9BWW9D5VA0QRTGTXX0YA8DJ/sections/parent_projects", None),
        ("lookup", "GET", f"/v1/organizations/lookup?q={quote('华为')}&limit=5", None),
        ("watch", "POST", "/v1/search/watches", {"name": _STRESS_SMOKE_NAME, "query": {"keywords_any": ["CT"], "regions": ["330000"]}}),
    ]
    tasks = [schedule_ops[i % len(schedule_ops)] for i in range(total_requests)]
    created_watches: list[str] = []
    status_counts: Counter[int] = Counter()
    latencies_by_op: dict[str, list[float]] = {"search": [], "analytics": [], "large_project": [], "parent_projects": [], "lookup": [], "watch": []}
    errors: list[str] = []

    def _run_one(idx_op: tuple[int, tuple[str, str, str, dict[str, Any] | None]]) -> tuple[str, int, float, str | None, str | None]:
        idx, (op_kind, method, path, payload) = idx_op
        url = f"{base}{path}"
        if op_kind == "watch":
            payload = {"name": f"{_STRESS_SMOKE_NAME}-{idx}", "query": {"keywords_any": ["CT"], "regions": ["330000"]}}
        t0 = time.monotonic()
        try:
            st, body = http_json(method, url, payload=payload, headers=headers, timeout=8.0, ssl_context=ssl_ctx)
        except Exception as exc:  # noqa: BLE001
            return op_kind, 599, (time.monotonic() - t0) * 1000.0, None, str(exc)
        ms = (time.monotonic() - t0) * 1000.0
        wid = None
        if op_kind == "watch" and st in (200, 201) and isinstance(body, dict) and body.get("id"):
            wid = str(body["id"])
        err = None if 200 <= st < 300 else f"{method} {path} HTTP {st}"
        return op_kind, st, ms, wid, err

    samples: list[dict[str, Any]] = []
    samples_lock = threading.Lock()
    stop_evt = threading.Event()

    def _record_sample() -> None:
        s = _sample_stress_resources(
            dom_db=dom_db,
            opensearch_url=opensearch_url,
            opensearch_ssl=opensearch_ssl,
        )
        if s:
            with samples_lock:
                samples.append(s)

    def _sampler_loop() -> None:
        while not stop_evt.wait(sample_interval_s):
            _record_sample()

    _record_sample()
    sampler_thread = threading.Thread(target=_sampler_loop, name="stress-resource-sampler", daemon=True)
    sampler_thread.start()

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one, (i, op)) for i, op in enumerate(tasks)]
            for fut in as_completed(futs):
                op_kind, st, ms, wid, err = fut.result()
                status_counts[st] += 1
                latencies_by_op.setdefault(op_kind, []).append(ms)
                if wid:
                    created_watches.append(wid)
                if err and len(errors) < 30:
                    errors.append(err)
    finally:
        stop_evt.set()
        sampler_thread.join(timeout=2.0)
        _record_sample()
        for wid in created_watches:
            http_json("DELETE", f"{base}/v1/search/watches/{wid}", headers=headers, ssl_context=ssl_ctx)

    smoke_residue = 0
    st_wl, wl_body = http_json("GET", f"{base}/v1/search/watches", headers=headers, ssl_context=ssl_ctx)
    if st_wl == 200 and isinstance(wl_body, dict):
        for w in wl_body.get("items") or ():
            if isinstance(w, dict) and str(w.get("name") or "").startswith(_STRESS_SMOKE_NAME):
                smoke_residue += 1
                if w.get("id"):
                    http_json("DELETE", f"{base}/v1/search/watches/{w['id']}", headers=headers, ssl_context=ssl_ctx)

    def _pct(vals: list[float], p: float) -> float:
        if not vals:
            return 0.0
        svals = sorted(vals)
        k = min(len(svals) - 1, max(0, int((len(svals) - 1) * p)))
        return round(svals[k], 2)

    def _max_metric(key: str) -> float | int | None:
        vals = [s[key] for s in samples if key in s and s[key] is not None]
        return max(vals) if vals else None

    def _min_metric(key: str) -> float | int | None:
        vals = [s[key] for s in samples if key in s and s[key] is not None]
        return min(vals) if vals else None

    resource_peaks = {
        "samples_collected": len(samples),
        "pg_peak_connections": _max_metric("pg_connections"),
        "pg_max_connections": _max_metric("pg_max_connections"),
        "data_api_peak_rss_mb": _max_metric("data_api_rss_mb"),
        "opensearch_heap_peak_mb": _max_metric("opensearch_heap_mb"),
        "opensearch_heap_peak_pct": _max_metric("opensearch_heap_pct"),
        "opensearch_oldgen_peak_mb": _max_metric("opensearch_oldgen_mb"),
        "opensearch_oldgen_peak_pct": _max_metric("opensearch_oldgen_pct"),
        "host_min_mem_available_mb": _min_metric("mem_available_mb"),
        "host_min_swap_free_mb": _min_metric("swap_free_mb"),
    }

    search_p50 = _pct(latencies_by_op["search"], 0.50)
    search_p95 = _pct(latencies_by_op["search"], 0.95)
    lp_p95 = _pct(latencies_by_op["large_project"], 0.95)
    pp_p95 = _pct(latencies_by_op["parent_projects"], 0.95)
    http_503 = int(status_counts.get(503, 0))
    passed = (
        http_503 == 0
        and not errors
        and smoke_residue == 0
        and search_p95 <= max_search_p95_ms
        and lp_p95 <= max_project_ms
        and pp_p95 <= max_project_ms
    )
    if require_resource_peaks and sys.platform.startswith("linux"):
        if resource_peaks.get("data_api_peak_rss_mb") is None:
            passed = False
            errors.append("resource_peaks.data_api_peak_rss_mb is None")
        if opensearch_url and resource_peaks.get("opensearch_heap_peak_mb") is None:
            passed = False
            errors.append("resource_peaks.opensearch_heap_peak_mb is None")
    return {
        "verdict": "PASS" if passed else "FAIL",
        "workers": workers,
        "total_requests": len(tasks),
        "status_counts": {str(k): v for k, v in sorted(status_counts.items())},
        "http_503_count": http_503,
        "search_p50_ms": search_p50,
        "search_p95_ms": search_p95,
        "analytics_p95_ms": _pct(latencies_by_op["analytics"], 0.95),
        "large_project_p95_ms": lp_p95,
        "parent_projects_p95_ms": pp_p95,
        "lookup_p95_ms": _pct(latencies_by_op["lookup"], 0.95),
        "watch_p95_ms": _pct(latencies_by_op["watch"], 0.95),
        "watch_smoke_residue": smoke_residue,
        "resource_peaks": resource_peaks,
        "errors": errors,
    }


def _law_result(law_id: str, title: str, violations: int, *, samples: list[dict[str, Any]] | None = None, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    metrics: dict[str, Any] = {"violations": int(violations)}
    if detail:
        metrics.update(detail)
    return {
        "id": law_id,
        "title": title,
        "severity": "P0",
        "status": "PASS" if int(violations) == 0 else "FAIL",
        "metrics": metrics,
        "samples": (samples or [])[:10],
    }


def check_conservation_laws(
    dom_db: db.Database,
    *,
    excluded_sources: set[str] | frozenset[str] = frozenset(),
    evd_db: db.Database | None = None,
) -> list[dict[str, Any]]:
    """Run pure-SQL declarative Universal Conservation Laws (LAW-01..14) inside SET TRANSACTION READ ONLY.

    Zero calls to ProjectLedgerReducer or any write-side projection functions.
    """
    excl = sorted(str(s) for s in excluded_sources if s)
    with dom_db.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))

        # LAW-01: Cross-lot (cluster_id, winner_key) simultaneous is_project_active in award AND contract
        # (matching winner via org_id OR lower(btrim(name)) on overlapping lot_key_norm or matching amount/full_lot_award_cny,
        # OR same (cluster_id, lot_key_norm) with matching full_lot_award_cny to catch consortium member-vs-lead overlaps).
        law01_rows = conn.execute(
            text("""
                WITH active_aw AS (
                    SELECT cluster_id, fact_id, lot_key_norm, stage,
                           COALESCE(NULLIF(winner_org_id, ''), lower(btrim(winner_name))) AS wk_oid,
                           translate(lower(btrim(COALESCE(winner_name, ''))), '（） 　', '()') AS wk_name,
                           COALESCE(pro_rata_amount_cny, effective_amount_cny) AS amt,
                           full_lot_award_cny AS full_amt
                    FROM dom_award_lines
                    WHERE is_project_active = true
                      AND NOT is_content_dup
                      AND stage IN ('award', 'contract')
                )
                SELECT DISTINCT a.cluster_id, a.wk_oid AS wk, a.lot_key_norm AS aw_lot, c.lot_key_norm AS ctr_lot,
                       a.amt AS aw_amt, c.amt AS ctr_amt, a.full_amt AS aw_full_amt, c.full_amt AS ctr_full_amt
                FROM active_aw a
                JOIN active_aw c
                  ON c.cluster_id = a.cluster_id
                 AND a.stage = 'award'
                 AND c.stage = 'contract'
                 AND (
                     (
                         ((a.wk_oid <> '' AND a.wk_oid = c.wk_oid) OR (a.wk_name <> '' AND a.wk_name = c.wk_name))
                         AND (
                             a.lot_key_norm = c.lot_key_norm
                             OR (a.amt IS NOT NULL AND c.amt IS NOT NULL AND a.amt > 0 AND c.amt > 0
                                 AND abs(a.amt - c.amt) <= greatest(1.0, greatest(a.amt, c.amt) * 0.005))
                             OR (a.full_amt IS NOT NULL AND c.amt IS NOT NULL AND a.full_amt > 0 AND c.amt > 0
                                 AND abs(a.full_amt - c.amt) <= greatest(1.0, greatest(a.full_amt, c.amt) * 0.005))
                             OR (a.full_amt IS NOT NULL AND c.full_amt IS NOT NULL AND a.full_amt > 0 AND c.full_amt > 0
                                 AND abs(a.full_amt - c.full_amt) <= greatest(1.0, greatest(a.full_amt, c.full_amt) * 0.005))
                         )
                     )
                     OR (
                         a.lot_key_norm = c.lot_key_norm
                         AND a.full_amt IS NOT NULL AND c.full_amt IS NOT NULL AND a.full_amt > 0 AND c.full_amt > 0
                         AND abs(a.full_amt - c.full_amt) <= greatest(1.0, greatest(a.full_amt, c.full_amt) * 0.005)
                     )
                 )
                LIMIT 20
            """)
        ).mappings().all()
        law01_cnt = int(
            conn.execute(
                text("""
                    WITH active_aw AS (
                        SELECT cluster_id, fact_id, lot_key_norm, stage,
                               COALESCE(NULLIF(winner_org_id, ''), lower(btrim(winner_name))) AS wk_oid,
                               translate(lower(btrim(COALESCE(winner_name, ''))), '（） 　', '()') AS wk_name,
                               COALESCE(pro_rata_amount_cny, effective_amount_cny) AS amt,
                               full_lot_award_cny AS full_amt
                        FROM dom_award_lines
                        WHERE is_project_active = true
                          AND NOT is_content_dup
                          AND stage IN ('award', 'contract')
                    )
                    SELECT count(*)::int
                    FROM (
                        SELECT DISTINCT a.cluster_id, a.fact_id, a.lot_key_norm, c.fact_id AS cfid, c.lot_key_norm AS clot
                        FROM active_aw a
                        JOIN active_aw c
                          ON c.cluster_id = a.cluster_id
                         AND a.stage = 'award'
                         AND c.stage = 'contract'
                         AND (
                             (
                                 ((a.wk_oid <> '' AND a.wk_oid = c.wk_oid) OR (a.wk_name <> '' AND a.wk_name = c.wk_name))
                                 AND (
                                     a.lot_key_norm = c.lot_key_norm
                                     OR (a.amt IS NOT NULL AND c.amt IS NOT NULL AND a.amt > 0 AND c.amt > 0
                                         AND abs(a.amt - c.amt) <= greatest(1.0, greatest(a.amt, c.amt) * 0.005))
                                     OR (a.full_amt IS NOT NULL AND c.amt IS NOT NULL AND a.full_amt > 0 AND c.amt > 0
                                         AND abs(a.full_amt - c.amt) <= greatest(1.0, greatest(a.full_amt, c.amt) * 0.005))
                                     OR (a.full_amt IS NOT NULL AND c.full_amt IS NOT NULL AND a.full_amt > 0 AND c.full_amt > 0
                                         AND abs(a.full_amt - c.full_amt) <= greatest(1.0, greatest(a.full_amt, c.full_amt) * 0.005))
                                 )
                             )
                             OR (
                                 a.lot_key_norm = c.lot_key_norm
                                 AND a.full_amt IS NOT NULL AND c.full_amt IS NOT NULL AND a.full_amt > 0 AND c.full_amt > 0
                                 AND abs(a.full_amt - c.full_amt) <= greatest(1.0, greatest(a.full_amt, c.full_amt) * 0.005)
                             )
                         )
                    ) t
                """)
            ).scalar_one()
        )

        # LAW-02: Cross-lot (cluster_id, winner_key) stage='award' same-amount / duplicate 2x overlap.
        law02_cnt = int(
            conn.execute(
                text("""
                    WITH aw AS (
                        SELECT cluster_id, fact_id, lot_key_norm,
                               COALESCE(NULLIF(winner_org_id, ''), lower(btrim(winner_name))) AS wk_oid,
                               translate(lower(btrim(COALESCE(winner_name, ''))), '（） 　', '()') AS wk_name,
                               COALESCE(pro_rata_amount_cny, effective_amount_cny) AS amt
                        FROM dom_award_lines
                        WHERE is_project_active = true
                          AND NOT is_content_dup
                          AND stage = 'award'
                          AND COALESCE(pro_rata_amount_cny, effective_amount_cny) > 0
                    )
                    SELECT count(*)::int
                    FROM (
                        SELECT DISTINCT a.cluster_id, a.fact_id, a.lot_key_norm, b.fact_id AS bfid, b.lot_key_norm AS blot
                        FROM aw a
                        JOIN aw b
                          ON b.cluster_id = a.cluster_id
                         AND a.fact_id <> b.fact_id
                         AND (a.fact_id, a.lot_key_norm) < (b.fact_id, b.lot_key_norm)
                         AND (
                             (a.wk_oid <> '' AND a.wk_oid = b.wk_oid)
                             OR (a.wk_name <> '' AND a.wk_name = b.wk_name)
                         )
                         AND (
                             a.lot_key_norm = b.lot_key_norm
                             OR abs(a.amt - b.amt) <= greatest(1.0, greatest(a.amt, b.amt) * 0.005)
                         )
                    ) t
                """)
            ).scalar_one()
        )

        # LAW-03: Zero winner-encoded synthetic lot_key_norm ('::w:', '::d:', '*:(name|uscc):*') in active dom_award_lines.
        law03_cnt = int(
            conn.execute(
                text("""
                    SELECT count(*)::int
                    FROM dom_award_lines
                    WHERE (is_project_active = true OR is_stage_active = true)
                      AND (
                          lot_key_norm LIKE '%::w:%'
                          OR lot_key_norm LIKE '%::d:%'
                          OR lot_key_norm ~* '(^|:)(name|uscc):'
                          OR lot_key_norm ~* '^A:L[0-9]+:'
                      )
                """)
            ).scalar_one()
        )

        # LAW-04: Intra-(fact_id, lot_key_norm) conservation (4a pro_rata <= 1.05*full_lot, 4b single allocation_method,
        # 4c unique winner, 4d consortium missing_lead, 4e active unallocated with >0 CNY, 4f full_lot_award_cny < 0.95*lot_amount_cny).
        law04_row = conn.execute(
            text("""
                WITH active_flk AS (
                    SELECT fact_id, lot_key_norm,
                           COALESCE(NULLIF(winner_org_id, ''), lower(btrim(winner_name))) AS wk,
                           allocation_method, full_lot_award_cny, pro_rata_amount_cny,
                           consortium_size, is_lead
                    FROM dom_award_lines
                    WHERE is_project_active = true
                      AND NOT is_content_dup
                      AND stage IN ('award', 'contract')
                ),
                grp AS (
                    SELECT fact_id, lot_key_norm,
                           sum(COALESCE(pro_rata_amount_cny, 0)) AS sum_pr,
                           max(COALESCE(full_lot_award_cny, 0)) AS max_fl,
                           count(DISTINCT allocation_method) FILTER (WHERE pro_rata_amount_cny IS NOT NULL) AS am_cnt
                    FROM active_flk
                    GROUP BY fact_id, lot_key_norm
                ),
                dup_w AS (
                    SELECT fact_id, lot_key_norm, wk
                    FROM active_flk
                    WHERE COALESCE(wk, '') <> ''
                    GROUP BY fact_id, lot_key_norm, wk
                    HAVING count(*) > 1
                ),
                missing_lead_grp AS (
                    SELECT a.fact_id, a.lot_key_norm
                    FROM active_flk a
                    WHERE a.consortium_size >= 2
                      AND EXISTS (
                          SELECT 1 FROM dom_award_lines l
                          WHERE l.fact_id = a.fact_id AND l.is_lead = true
                      )
                    GROUP BY a.fact_id, a.lot_key_norm
                    HAVING count(*) FILTER (WHERE a.is_lead = true) = 0
                ),
                bad_consortium_grp AS (
                    SELECT fact_id, lot_key_norm
                    FROM active_flk
                    GROUP BY fact_id, lot_key_norm
                    HAVING bool_or(allocation_method = 'consortium_pro_rata')
                       AND (
                           count(DISTINCT consortium_size) > 1
                           OR count(*) FILTER (WHERE is_lead = true) <> 1
                           OR min(consortium_size) <> count(*)
                       )
                )
                SELECT
                    (SELECT count(*)::int FROM grp WHERE max_fl > 0 AND sum_pr > max_fl * 1.05) AS over_fl,
                    (SELECT count(*)::int FROM grp WHERE am_cnt > 1) AS multi_am,
                    (SELECT count(*)::int FROM dup_w) AS dup_winner,
                    (SELECT count(*)::int FROM missing_lead_grp) AS missing_lead,
                    (SELECT count(*)::int FROM bad_consortium_grp) AS bad_consortium_grp,
                    (SELECT count(*)::int FROM dom_award_lines
                     WHERE is_project_active = true AND NOT is_content_dup
                       AND allocation_method = 'unallocated'
                       AND COALESCE(effective_amount_cny, 0) > 0) AS active_unallocated_priced,
                    (SELECT count(*)::int FROM dom_award_lines
                     WHERE is_project_active = true AND NOT is_content_dup
                       AND stage IN ('award', 'contract')
                       AND lot_amount_cny > 0 AND full_lot_award_cny > 0
                       AND full_lot_award_cny < lot_amount_cny * 0.95) AS full_lot_lt_lot_amt
            """)
        ).mappings().one()
        law04_cnt = (
            int(law04_row["over_fl"])
            + int(law04_row["multi_am"])
            + int(law04_row["dup_winner"])
            + int(law04_row["missing_lead"])
            + int(law04_row["bad_consortium_grp"])
            + int(law04_row["active_unallocated_priced"])
            + int(law04_row["full_lot_lt_lot_amt"])
        )

        # LAW-05: Monotonic stage lattice — (5a) no member_count >= 2 cluster stuck at 'announced'/'candidate_published'
        # with active non-rejection award/contract without a strictly later tender/re-tender/failure/termination notice;
        # (5b) no active pp_* in ('announced','amended','intent','failed','terminated') carrying award_amount > 0;
        # (5c) no active award/contract line on a pure non-award rejection notice (未入围/未中标/未成交/否决投标).
        law05_row = conn.execute(
            text("""
                WITH stuck AS (
                    SELECT c.cluster_id,
                           max(a.published_at) AS max_aw_pub
                    FROM dom_project_clusters c
                    JOIN dom_award_lines a ON a.cluster_id = c.cluster_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = a.fact_id
                    WHERE c.member_count >= 2
                      AND c.cluster_stage IN ('announced', 'candidate_published')
                      AND a.is_project_active = true
                      AND NOT a.is_content_dup
                      AND a.stage IN ('award', 'contract')
                      AND (
                          COALESCE(a.pro_rata_amount_cny, a.effective_amount_cny) > 0
                          OR COALESCE(NULLIF(a.winner_name, ''), '') <> ''
                      )
                      AND COALESCE(cur.title, '') !~ '(未入围|未中标|未成交|否决投标|废标|流标)'
                    GROUP BY c.cluster_id
                ),
                stuck_unreopened AS (
                    SELECT s.cluster_id
                    FROM stuck s
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM dom_project_cluster_members m
                        JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                        WHERE m.cluster_id = s.cluster_id
                          AND cur.notice_type IN ('tender', 'inquiry', 'consultation', 'negotiation', 'failure', 'termination')
                          AND cur.published_at > s.max_aw_pub
                    )
                ),
                pp_open_aw AS (
                    SELECT DISTINCT cur.project_id
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                    WHERE cur.project_id IS NOT NULL
                      AND NOT (cur.source_id = ANY(:excl))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                      AND pv.content->>'stage' IN ('announced', 'amended', 'intent', 'failed', 'terminated')
                      AND COALESCE(pv.content->'award_amount'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$'
                      AND (pv.content->'award_amount'->>'value')::numeric > 0
                ),
                non_award_rej AS (
                    SELECT count(*)::int AS cnt
                    FROM dom_award_lines a
                    JOIN dom_proc_notices_current cur ON cur.fact_id = a.fact_id
                    WHERE a.is_project_active = true
                      AND NOT a.is_content_dup
                      AND a.stage IN ('award', 'contract')
                      AND COALESCE(cur.title, '') ~ '(未入围|未中标|未成交|否决投标)'
                      AND COALESCE(cur.title, '') !~ '(中标.*及未中标|入围.*及未入围|成交.*及未成交)'
                )
                SELECT
                    (SELECT count(*)::int FROM stuck_unreopened) AS stuck_announced,
                    (SELECT count(*)::int FROM pp_open_aw) AS pp_open_or_terminal_with_award,
                    (SELECT cnt FROM non_award_rej) AS non_award_rejection_active
            """),
            {"excl": excl},
        ).mappings().one()
        law05_cnt = (
            int(law05_row["stuck_announced"])
            + int(law05_row["pp_open_or_terminal_with_award"])
            + int(law05_row["non_award_rejection_active"])
        )

        # LAW-06: Statutory tender code non-collision — no cluster merging >=2 distinct HE code_base_norm
        # not justified by a per-(cluster, c1, c2) witness (orig_ref_code, body_sha256, wrapper-XOR subject,
        # exact-title mirror), symmetric code/notice/GGZY-18 bridge, or shared dom_project_approval_codes.
        law06_cnt = int(
            conn.execute(
                text("""
                    WITH he AS (
                        SELECT DISTINCT m.cluster_id, k.code_base_norm, k.orig_ref_code, k.project_id,
                               k.buyer_equiv_key, k.buyer_name_norm, k.core_title_norm, k.stage_bucket,
                               k.source_id, k.body_sha256
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        WHERE k.code_high_entropy = true
                          AND k.code_base_norm IS NOT NULL
                          AND btrim(k.code_base_norm) <> ''
                    ),
                    pair_rows AS (
                        SELECT a.cluster_id,
                               a.code_base_norm AS c1,
                               b.code_base_norm AS c2,
                               COALESCE(a.project_id, b.project_id) AS project_id,
                               (
                                   COALESCE(a.orig_ref_code, '') = b.code_base_norm
                                   OR COALESCE(b.orig_ref_code, '') = a.code_base_norm
                                   OR (
                                       a.body_sha256 IS NOT NULL
                                       AND length(a.body_sha256) >= 16
                                       AND a.body_sha256 = b.body_sha256
                                   )
                                   OR (
                                       a.core_title_norm IS NOT NULL AND b.core_title_norm IS NOT NULL
                                       AND (
                                           a.buyer_equiv_key IS NULL OR b.buyer_equiv_key IS NULL
                                           OR a.buyer_equiv_key = b.buyer_equiv_key
                                       )
                                       AND (
                                           (
                                               a.code_base_norm ~ '^[0-9]{15}'
                                               OR a.code_base_norm ~ '^[A-Z]{2}20[0-9]{14}$'
                                               OR a.code_base_norm ~ '^CGXM20[0-9]{14}$'
                                               OR a.code_base_norm ~ '^[A-Z][0-9]{6}[A-Z0-9]{10,18}$'
                                           )
                                           <>
                                           (
                                               b.code_base_norm ~ '^[0-9]{15}'
                                               OR b.code_base_norm ~ '^[A-Z]{2}20[0-9]{14}$'
                                               OR b.code_base_norm ~ '^CGXM20[0-9]{14}$'
                                               OR b.code_base_norm ~ '^[A-Z][0-9]{6}[A-Z0-9]{10,18}$'
                                           )
                                       )
                                       AND (
                                           length(replace(replace(regexp_replace(a.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')) >= 8
                                           AND length(replace(replace(regexp_replace(b.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')) >= 8
                                           AND (
                                               position(
                                                   replace(replace(regexp_replace(a.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')
                                                   in replace(replace(regexp_replace(b.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')
                                               ) > 0
                                               OR position(
                                                   replace(replace(regexp_replace(b.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')
                                                   in replace(replace(regexp_replace(a.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')
                                               ) > 0
                                               OR (
                                                   length(replace(replace(regexp_replace(a.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')) >= 10
                                                   AND length(replace(replace(regexp_replace(b.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', '')) >= 10
                                                   AND left(replace(replace(regexp_replace(a.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', ''), 10)
                                                       = left(replace(replace(regexp_replace(b.core_title_norm, '^[a-z0-9]+', ''), COALESCE(NULLIF(COALESCE(a.buyer_name_norm, b.buyer_name_norm), ''), '___NONE___'), ''), '本级', ''), 10)
                                               )
                                           )
                                       )
                                   )
                                   OR (
                                       a.core_title_norm IS NOT NULL
                                       AND a.core_title_norm = b.core_title_norm
                                       AND (
                                           (
                                               (
                                                   (a.buyer_equiv_key IS NOT NULL AND a.buyer_equiv_key = b.buyer_equiv_key AND length(a.core_title_norm) >= 10)
                                                   OR ((a.buyer_equiv_key IS NULL OR b.buyer_equiv_key IS NULL) AND length(a.core_title_norm) >= 14)
                                               )
                                               AND (
                                                   a.stage_bucket <> b.stage_bucket
                                                   OR EXISTS (
                                                       SELECT 1
                                                       FROM dom_project_cluster_members mf
                                                       JOIN dom_notice_canonical_keys kf ON kf.fact_id = mf.fact_id
                                                       WHERE mf.cluster_id = a.cluster_id
                                                         AND kf.notice_type IN ('failure', 'termination')
                                                   )
                                               )
                                           )
                                           OR (
                                               a.buyer_equiv_key IS NOT NULL
                                               AND a.buyer_equiv_key = b.buyer_equiv_key
                                               AND length(a.core_title_norm) >= 10
                                               AND (
                                                   COALESCE(a.source_id, '') <> COALESCE(b.source_id, '')
                                                   OR (
                                                       (
                                                           a.code_base_norm ~ '^[0-9]{15}'
                                                           OR a.code_base_norm ~ '^[A-Z]{2}20[0-9]{14}$'
                                                           OR a.code_base_norm ~ '^CGXM20[0-9]{14}$'
                                                           OR a.code_base_norm ~ '^[A-Z][0-9]{6}[A-Z0-9]{10,18}$'
                                                       )
                                                       <>
                                                       (
                                                           b.code_base_norm ~ '^[0-9]{15}'
                                                           OR b.code_base_norm ~ '^[A-Z]{2}20[0-9]{14}$'
                                                           OR b.code_base_norm ~ '^CGXM20[0-9]{14}$'
                                                           OR b.code_base_norm ~ '^[A-Z][0-9]{6}[A-Z0-9]{10,18}$'
                                                       )
                                                   )
                                               )
                                           )
                                       )
                                   )
                               ) AS row_justified
                        FROM he a
                        JOIN he b
                          ON b.cluster_id = a.cluster_id
                         AND a.code_base_norm < b.code_base_norm
                        WHERE NOT (
                              length(a.code_base_norm) >= 10 AND length(b.code_base_norm) = length(a.code_base_norm) + 2
                              AND starts_with(b.code_base_norm, a.code_base_norm)
                              AND right(b.code_base_norm, 2) ~ '^[0-9]{2}$'
                          )
                          AND NOT (
                              length(b.code_base_norm) >= 10 AND length(a.code_base_norm) = length(b.code_base_norm) + 2
                              AND starts_with(a.code_base_norm, b.code_base_norm)
                              AND right(a.code_base_norm, 2) ~ '^[0-9]{2}$'
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 18 AND length(b.code_base_norm) = length(a.code_base_norm) + 3
                              AND starts_with(b.code_base_norm, a.code_base_norm)
                              AND right(b.code_base_norm, 3) ~ '^[0-9]{3}$'
                          )
                          AND NOT (
                              length(b.code_base_norm) >= 18 AND length(a.code_base_norm) = length(b.code_base_norm) + 3
                              AND starts_with(a.code_base_norm, b.code_base_norm)
                              AND right(a.code_base_norm, 3) ~ '^[0-9]{3}$'
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 12 AND length(b.code_base_norm) = length(a.code_base_norm) + 6
                              AND starts_with(b.code_base_norm, a.code_base_norm)
                              AND right(b.code_base_norm, 6) ~ '^[0-9]{6}$'
                          )
                          AND NOT (
                              length(b.code_base_norm) >= 12 AND length(a.code_base_norm) = length(b.code_base_norm) + 6
                              AND starts_with(a.code_base_norm, b.code_base_norm)
                              AND right(a.code_base_norm, 6) ~ '^[0-9]{6}$'
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 15
                              AND length(b.code_base_norm) <= length(a.code_base_norm) + 8
                              AND starts_with(b.code_base_norm, a.code_base_norm)
                          )
                          AND NOT (
                              length(b.code_base_norm) >= 15
                              AND length(a.code_base_norm) <= length(b.code_base_norm) + 8
                              AND starts_with(a.code_base_norm, b.code_base_norm)
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 16 AND length(a.code_base_norm) = length(b.code_base_norm)
                              AND left(a.code_base_norm, length(a.code_base_norm) - 2) = left(b.code_base_norm, length(b.code_base_norm) - 2)
                              AND right(a.code_base_norm, 2) ~ '^[0-9]{2}$'
                              AND right(b.code_base_norm, 2) ~ '^[0-9]{2}$'
                          )
                          AND NOT (
                              a.code_base_norm LIKE '%/' || b.code_base_norm
                              OR a.code_base_norm LIKE b.code_base_norm || '/%'
                              OR b.code_base_norm LIKE '%/' || a.code_base_norm
                              OR b.code_base_norm LIKE a.code_base_norm || '/%'
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 20 AND length(b.code_base_norm) >= 20
                              AND a.code_base_norm ~ '^[A-Z][0-9]{17}' AND b.code_base_norm ~ '^[A-Z][0-9]{17}'
                              AND left(a.code_base_norm, 18) = left(b.code_base_norm, 18)
                          )
                          AND NOT (
                              (length(a.code_base_norm) = length(b.code_base_norm) + 4 AND left(a.code_base_norm, 4) ~ '^20[0-9]{2}$' AND right(a.code_base_norm, length(b.code_base_norm)) = b.code_base_norm)
                              OR (length(b.code_base_norm) = length(a.code_base_norm) + 4 AND left(b.code_base_norm, 4) ~ '^20[0-9]{2}$' AND right(b.code_base_norm, length(a.code_base_norm)) = a.code_base_norm)
                          )
                          AND NOT (
                              length(a.code_base_norm) = 15 AND length(b.code_base_norm) = 15
                              AND a.code_base_norm ~ '[A-Z]' AND b.code_base_norm ~ '[A-Z]'
                              AND left(a.code_base_norm, 13) = left(b.code_base_norm, 13)
                              AND right(a.code_base_norm, 2) ~ '^[0-9]{2}$' AND right(b.code_base_norm, 2) ~ '^[0-9]{2}$'
                          )
                          AND NOT (
                              length(a.code_base_norm) >= 24 AND length(a.code_base_norm) = length(b.code_base_norm)
                              AND left(a.code_base_norm, 16) = left(b.code_base_norm, 16)
                              AND right(a.code_base_norm, 15) = right(b.code_base_norm, 15)
                          )
                    ),
                    unresolved AS (
                        SELECT cluster_id, c1, c2, max(project_id) AS project_id
                        FROM pair_rows
                        GROUP BY cluster_id, c1, c2
                        HAVING NOT bool_or(row_justified)
                    )
                    SELECT count(DISTINCT u.cluster_id)::int
                    FROM unresolved u
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM dom_project_cluster_members mb
                        JOIN dom_facts dfb ON dfb.id = mb.fact_id
                        JOIN dom_fact_versions dvb ON dvb.fact_id = dfb.id AND dvb.version = dfb.current_version
                        WHERE mb.cluster_id = u.cluster_id
                          AND (
                              (position(upper(u.c1) in upper(COALESCE(dvb.content->'project_code'->>'value', ''))) > 0
                               AND position(upper(u.c2) in upper(COALESCE(dvb.content->'notice_code'->>'value', ''))) > 0)
                              OR (position(upper(u.c2) in upper(COALESCE(dvb.content->'project_code'->>'value', ''))) > 0
                                  AND position(upper(u.c1) in upper(COALESCE(dvb.content->'notice_code'->>'value', ''))) > 0)
                          )
                    )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM dom_project_cluster_members m1
                          JOIN dom_facts f1 ON f1.id = m1.fact_id
                          JOIN dom_fact_versions v1 ON v1.fact_id = f1.id AND v1.version = f1.current_version
                          JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
                          JOIN dom_facts f2 ON f2.id = m2.fact_id
                          JOIN dom_fact_versions v2 ON v2.fact_id = f2.id AND v2.version = f2.current_version
                          WHERE m1.cluster_id = u.cluster_id
                            AND (
                                (
                                    length(btrim(COALESCE(v1.content->'project_code'->>'value', ''))) >= 8
                                    AND upper(btrim(COALESCE(v1.content->'project_code'->>'value', ''))) = upper(btrim(COALESCE(v2.content->'project_code'->>'value', '')))
                                )
                                OR (
                                    length(btrim(COALESCE(v1.content->'notice_code'->>'value', ''))) >= 8
                                    AND upper(btrim(COALESCE(v1.content->'notice_code'->>'value', ''))) = upper(btrim(COALESCE(v2.content->'notice_code'->>'value', '')))
                                )
                                OR (
                                    length(btrim(COALESCE(v1.content->'notice_code'->>'value', ''))) >= 20
                                    AND length(btrim(COALESCE(v2.content->'notice_code'->>'value', ''))) >= 20
                                    AND upper(btrim(COALESCE(v1.content->'notice_code'->>'value', ''))) ~ '^[A-Z][0-9]{17}'
                                    AND upper(btrim(COALESCE(v2.content->'notice_code'->>'value', ''))) ~ '^[A-Z][0-9]{17}'
                                    AND left(upper(btrim(COALESCE(v1.content->'notice_code'->>'value', ''))), 18)
                                        = left(upper(btrim(COALESCE(v2.content->'notice_code'->>'value', ''))), 18)
                                )
                            )
                            AND (
                                position(upper(u.c1) in upper(COALESCE(v1.content->'notice_code'->>'value', '') || ' ' || COALESCE(v1.content->'project_code'->>'value', ''))) > 0
                                OR (length(u.c1) >= 16 AND right(u.c1, 2) ~ '^[0-9]{2}$'
                                    AND position(upper(left(u.c1, length(u.c1) - 2)) in upper(COALESCE(v1.content->'notice_code'->>'value', '') || ' ' || COALESCE(v1.content->'project_code'->>'value', ''))) > 0)
                            )
                            AND (
                                position(upper(u.c2) in upper(COALESCE(v2.content->'notice_code'->>'value', '') || ' ' || COALESCE(v2.content->'project_code'->>'value', ''))) > 0
                                OR (length(u.c2) >= 16 AND right(u.c2, 2) ~ '^[0-9]{2}$'
                                    AND position(upper(left(u.c2, length(u.c2) - 2)) in upper(COALESCE(v2.content->'notice_code'->>'value', '') || ' ' || COALESCE(v2.content->'project_code'->>'value', ''))) > 0)
                            )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_project_approval_codes ac
                          WHERE ac.project_id = u.project_id AND u.project_id IS NOT NULL
                      )
                """)
            ).scalar_one()
        )

        # LAW-07: Zero active award/contract/candidate lines on failed/terminated clusters.
        law07_cnt = int(
            conn.execute(
                text("""
                    SELECT count(*)::int
                    FROM dom_award_lines a
                    JOIN dom_project_clusters c ON c.cluster_id = a.cluster_id
                    WHERE c.cluster_stage IN ('failed', 'terminated')
                      AND a.is_project_active = true
                      AND NOT a.is_content_dup
                      AND a.stage IN ('award', 'contract', 'candidate')
                """)
            ).scalar_one()
        )

        # LAW-08: Budget conservation — (8a) no umbrella + >=2 sublots both is_budget_active;
        # (8b) no duplicate is_budget_active on same (cluster_id, lot_key_norm).
        law08_row = conn.execute(
            text("""
                WITH b_act AS (
                    SELECT cluster_id, fact_id, lot_key_norm, attribution_scope,
                           COALESCE(budget_cny, max_price_cny) AS amt
                    FROM dom_award_lines
                    WHERE is_budget_active = true
                      AND NOT is_content_dup
                ),
                dup_lot AS (
                    SELECT cluster_id, lot_key_norm
                    FROM b_act
                    GROUP BY cluster_id, lot_key_norm
                    HAVING count(*) > 1
                ),
                umb_plus AS (
                    SELECT a.cluster_id
                    FROM b_act a
                    WHERE a.attribution_scope = 'project_envelope'
                      AND (
                          EXISTS (
                              SELECT 1 FROM b_act s
                              WHERE s.cluster_id = a.cluster_id
                                AND s.attribution_scope = 'lot_exact'
                                AND s.lot_key_norm = ANY(string_to_array(a.lot_key_norm, '+'))
                          )
                          OR (
                              a.lot_key_norm = '1'
                              AND (SELECT count(*) FROM b_act s WHERE s.cluster_id = a.cluster_id AND s.attribution_scope = 'lot_exact') >= 2
                          )
                      )
                )
                SELECT
                    (SELECT count(*)::int FROM umb_plus) AS umb_sub,
                    (SELECT count(*)::int FROM dup_lot) AS dup_lot
            """)
        ).mappings().one()
        law08_cnt = int(law08_row["umb_sub"]) + int(law08_row["dup_lot"])

        # LAW-09: Cross-surface parity — (9a) member_count drift, (9b) unclustered active notices,
        # (9c) dom_award_lines cluster_id/project_id drift, (9d) project_stage vs cluster_stage drift,
        # (9e) pp_* stage vs cluster_stage drift, (9f) pp_* award_amount vs active dom_award_lines sum drift.
        law09_row = conn.execute(
            text("""
                WITH cid_pid AS (
                    SELECT DISTINCT m.cluster_id, cur.project_id
                    FROM dom_project_cluster_members m
                    JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE cur.project_id IS NOT NULL
                      AND NOT (cur.source_id = ANY(:excl))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                ),
                active_aw AS (
                    SELECT a.cluster_id,
                           sum(COALESCE(a.pro_rata_amount_cny, a.effective_amount_cny, 0)) AS active_sum
                    FROM dom_award_lines a
                    WHERE a.is_project_active = true
                      AND NOT a.is_content_dup
                      AND a.stage IN ('award', 'contract')
                      AND a.cluster_id IS NOT NULL
                    GROUP BY a.cluster_id
                )
                SELECT
                    (SELECT count(*)::int
                     FROM dom_project_clusters c
                     WHERE c.member_count <> (SELECT count(*) FROM dom_project_cluster_members m WHERE m.cluster_id = c.cluster_id)
                    ) AS mc_drift,
                    (SELECT count(*)::int
                     FROM dom_proc_notices_current cur
                     JOIN dom_facts df ON df.id = cur.fact_id
                     WHERE NOT (cur.source_id = ANY(:excl))
                       AND NOT EXISTS (
                           SELECT 1 FROM dom_fact_retractions fr
                           WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM dom_project_cluster_members m WHERE m.fact_id = cur.fact_id
                       )
                    ) AS unclustered,
                    (SELECT count(*)::int
                     FROM dom_award_lines a
                     JOIN dom_project_cluster_members m ON m.fact_id = a.fact_id
                     WHERE a.cluster_id IS DISTINCT FROM m.cluster_id
                    ) AS al_cid_drift,
                    (SELECT count(*)::int
                     FROM dom_proc_notices_current cur
                     JOIN dom_project_cluster_members m ON m.fact_id = cur.fact_id
                     JOIN dom_project_clusters c ON c.cluster_id = m.cluster_id
                     WHERE c.cluster_stage IS NOT NULL
                       AND cur.project_stage IS DISTINCT FROM c.cluster_stage
                    ) AS stage_drift,
                    (SELECT count(*)::int
                     FROM cid_pid cp
                     JOIN dom_project_clusters c ON c.cluster_id = cp.cluster_id
                     JOIN dom_facts pf ON pf.id = cp.project_id
                     JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                     WHERE c.cluster_stage IS NOT NULL
                       AND pv.content->>'stage' IS DISTINCT FROM c.cluster_stage
                    ) AS pp_stage_drift,
                    (SELECT count(*)::int
                     FROM cid_pid cp
                     JOIN active_aw aa ON aa.cluster_id = cp.cluster_id
                     JOIN dom_facts pf ON pf.id = cp.project_id
                     JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                     WHERE aa.active_sum > 0
                       AND pv.content->>'stage' IN ('awarded', 'contracted', 'candidate_published')
                       AND (
                           pv.content->'award_amount' IS NULL
                           OR NOT (COALESCE(pv.content->'award_amount'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$')
                           OR abs((pv.content->'award_amount'->>'value')::numeric - aa.active_sum) > greatest(1, aa.active_sum * 0.01)
                       )
                    ) AS pp_award_drift
            """),
            {"excl": excl},
        ).mappings().one()
        law09_cnt = (
            int(law09_row["mc_drift"])
            + int(law09_row["unclustered"])
            + int(law09_row["al_cid_drift"])
            + int(law09_row["stage_drift"])
            + int(law09_row["pp_stage_drift"])
            + int(law09_row["pp_award_drift"])
        )

        # LAW-10: Zero boq:* phantom lines/quotes + zero active lines/quotes from excluded_sources.
        law10_row = conn.execute(
            text("""
                SELECT
                    (SELECT count(*)::int FROM dom_award_lines WHERE starts_with(source_id, 'boq:')) AS boq_al,
                    (SELECT count(*)::int FROM dom_award_item_quotes WHERE starts_with(source_id, 'boq:')) AS boq_q,
                    (SELECT count(*)::int FROM dom_award_lines WHERE is_project_active = true AND source_id = ANY(:excl)) AS excl_al,
                    (SELECT count(*)::int FROM dom_award_brand_lines WHERE is_project_active = true AND source_id = ANY(:excl)) AS excl_abl,
                    (SELECT count(*)::int FROM dom_award_item_quotes WHERE NOT is_content_dup AND source_id = ANY(:excl)) AS excl_q
            """),
            {"excl": excl},
        ).mappings().one()
        law10_cnt = (
            int(law10_row["boq_al"])
            + int(law10_row["boq_q"])
            + int(law10_row["excl_al"])
            + int(law10_row["excl_abl"])
            + int(law10_row["excl_q"])
        )

        # LAW-11: MoneySanityPolicy cross-table reject parity — zero active priced award/contract rows on notices
        # whose sanitized dom_proc_notices_current.award_amount_cny was rejected to NULL despite raw JSON carrying
        # a positive top-level award_amount or non-ceiling/non-estimated contract.amount.
        law11_reject_cnt = int(
            conn.execute(
                text("""
                    SELECT count(*)::int
                    FROM dom_award_lines a
                    JOIN dom_proc_notices_current cur ON cur.fact_id = a.fact_id
                    JOIN dom_facts df ON df.id = a.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    WHERE a.is_project_active = true
                      AND NOT a.is_content_dup
                      AND NOT (a.source_id = ANY(:excl))
                      AND a.stage IN ('award', 'contract')
                      AND COALESCE(a.pro_rata_amount_cny, a.effective_amount_cny, a.full_lot_award_cny, 0) > 0
                      AND cur.award_amount_cny IS NULL
                      AND (
                          (
                              COALESCE(dv.content->'award_amount'->>'currency', 'CNY') = 'CNY'
                              AND COALESCE(dv.content->'award_amount'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$'
                              AND (dv.content->'award_amount'->>'value')::numeric > 0
                          )
                          OR (
                              cur.notice_type = 'contract'
                              AND COALESCE(dv.content->'contract'->>'amount_kind', '') NOT IN ('ceiling', 'estimated')
                              AND COALESCE(dv.content->'contract'->'amount'->>'currency', 'CNY') = 'CNY'
                              AND COALESCE(dv.content->'contract'->'amount'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$'
                              AND (dv.content->'contract'->'amount'->>'value')::numeric > 0
                          )
                      )
                """),
                {"excl": excl},
            ).scalar_one()
        )
        law11_cand_dup_cnt = int(
            conn.execute(
                text("""
                    SELECT count(*)::int
                    FROM (
                        SELECT cluster_id, lot_key_norm
                        FROM dom_award_lines
                        WHERE stage = 'candidate'
                          AND is_stage_active = true
                          AND NOT is_content_dup
                          AND cluster_id IS NOT NULL
                          AND NOT (source_id = ANY(:excl))
                        GROUP BY cluster_id, lot_key_norm
                        HAVING count(DISTINCT fact_id) > 1
                    ) cand_dup
                """),
                {"excl": excl},
            ).scalar_one()
        )
        law11_cnt = law11_reject_cnt + law11_cand_dup_cnt
        law11_detail = {
            "money_sanity_reject_parity": law11_reject_cnt,
            "candidate_multi_fact_lot_dups": law11_cand_dup_cnt,
        }

        # LAW-12: 3-Band Umbrella Award vs Sub-Contract conservation — zero clusters where the same winner has BOTH
        # an active award row (A) and active partial sub-contract row(s) (sum(C_i) < 0.95 * A) on overlapping lots
        # or title-residual sub-contract scopes (1::* / k:D:* / k:L1:D:*), and zero active rows carrying
        # superseded_reason = 'sub_contract_of_umbrella_award'.
        law12_row = conn.execute(
            text("""
                WITH active_res AS (
                    SELECT cluster_id, stage, lot_key_norm,
                           COALESCE(NULLIF(winner_org_id, ''), translate(lower(btrim(COALESCE(winner_name, ''))), '（） 　', '()')) AS wk,
                           COALESCE(pro_rata_amount_cny, effective_amount_cny, 0) AS amt
                    FROM dom_award_lines
                    WHERE is_project_active = true
                      AND NOT is_content_dup
                      AND stage IN ('award', 'contract')
                      AND cluster_id IS NOT NULL
                      AND NOT (source_id = ANY(:excl))
                ),
                by_wk AS (
                    SELECT cluster_id, wk,
                           sum(amt) FILTER (WHERE stage = 'award') AS aw_sum,
                           sum(amt) FILTER (WHERE stage = 'contract') AS ctr_sum,
                           count(*) FILTER (WHERE stage = 'award' AND amt > 0) AS aw_cnt,
                           count(*) FILTER (WHERE stage = 'contract' AND amt > 0) AS ctr_cnt,
                           count(DISTINCT lot_key_norm) FILTER (WHERE amt > 0) AS distinct_lots,
                           bool_or(
                               lot_key_norm LIKE '1::%'
                               OR lot_key_norm LIKE 'k:D:%'
                               OR lot_key_norm LIKE 'k:L1:D:%'
                           ) AS has_residual_scope
                    FROM active_res
                    WHERE wk <> ''
                    GROUP BY cluster_id, wk
                )
                SELECT
                    (SELECT count(*)::int FROM by_wk
                     WHERE aw_cnt >= 1 AND ctr_cnt >= 1
                       AND aw_sum > 0 AND ctr_sum > 0
                       AND ctr_sum < aw_sum * 0.95
                       AND (has_residual_scope OR distinct_lots < (aw_cnt + ctr_cnt))) AS umbrella_plus_partial_sub,
                    (SELECT count(*)::int FROM dom_award_lines
                     WHERE is_project_active = true
                       AND superseded_reason = 'sub_contract_of_umbrella_award'
                       AND NOT (source_id = ANY(:excl))) AS active_suppressed_sub
            """),
            {"excl": excl},
        ).mappings().one()
        law12_cnt = int(law12_row["umbrella_plus_partial_sub"]) + int(law12_row["active_suppressed_sub"])

        # LAW-13: Non-tautological Organization solo_award_cny vs pro_rata share conservation —
        # (13a) zero active multi-winner rows missing pro_rata_amount_cny when full_lot_award_cny > effective_amount_cny;
        # (13b) live read-model get_organization_dossier statistics.solo_award_cny on multi-winner orgs equals true pro_rata sum
        #       (never inflated by full_lot_award_cny, e.g. Guangxi centralized CT +58.2% bug).
        law13_missing_pr = int(
            conn.execute(
                text("""
                    SELECT count(*)::int
                    FROM dom_award_lines
                    WHERE is_project_active = true
                      AND NOT is_content_dup
                      AND NOT (source_id = ANY(:excl))
                      AND stage IN ('award', 'contract')
                      AND full_lot_award_cny > 0
                      AND pro_rata_amount_cny IS NULL
                      AND COALESCE(effective_amount_cny, 0) > 0
                """),
                {"excl": excl},
            ).scalar_one()
        )
        multi_win_orgs = conn.execute(
            text("""
                WITH won_lots AS (
                    SELECT DISTINCT ON (winner_org_id, COALESCE(cluster_id, fact_id), lot_key_norm)
                        winner_org_id,
                        consortium_size,
                        full_lot_award_cny,
                        pro_rata_amount_cny,
                        effective_amount_cny
                    FROM dom_award_lines
                    WHERE is_project_active = true
                      AND NOT is_content_dup
                      AND stage IN ('award', 'contract')
                      AND winner_role IN ('winner', 'consortium_member', 'supplier')
                      AND winner_org_id IS NOT NULL
                      AND NOT (source_id = ANY(:excl))
                    ORDER BY
                        winner_org_id,
                        COALESCE(cluster_id, fact_id),
                        lot_key_norm,
                        stage_rank DESC,
                        is_lead DESC,
                        full_lot_award_cny DESC NULLS LAST,
                        published_at DESC,
                        fact_id DESC,
                        line_id ASC
                )
                SELECT winner_org_id,
                       COALESCE(SUM(COALESCE(pro_rata_amount_cny, effective_amount_cny, full_lot_award_cny)) FILTER (WHERE consortium_size = 1), 0) AS expected_solo_cny,
                       COALESCE(SUM(COALESCE(full_lot_award_cny, effective_amount_cny)) FILTER (WHERE consortium_size = 1), 0) AS raw_full_solo_cny
                FROM won_lots
                GROUP BY winner_org_id
                HAVING COALESCE(SUM(COALESCE(full_lot_award_cny, effective_amount_cny)) FILTER (WHERE consortium_size = 1), 0)
                     > COALESCE(SUM(COALESCE(pro_rata_amount_cny, effective_amount_cny, full_lot_award_cny)) FILTER (WHERE consortium_size = 1), 0) + 1.0
                ORDER BY raw_full_solo_cny DESC
                LIMIT 25
            """),
            {"excl": excl},
        ).mappings().all()
        allowed_srcs_law13 = frozenset(
            str(r[0])
            for r in conn.execute(
                text("SELECT DISTINCT source_id FROM dom_award_lines WHERE source_id IS NOT NULL AND NOT (source_id = ANY(:excl))"),
                {"excl": excl},
            ).all()
            if r[0]
        )

    law13_dossier_drift = 0
    if multi_win_orgs and allowed_srcs_law13:
        from miaoqia.domain_intelligence.application.queries import Queries as _DomQueries
        dom_q = _DomQueries(dom_db)
        with reqctx.use(dataclasses.replace(reqctx.service("mq-invariant-gate"), purpose="quality-gate")):
            for mw_row in multi_win_orgs:
                oid = str(mw_row["winner_org_id"])
                exp_solo = float(mw_row["expected_solo_cny"])
                stats_res = dom_q.org_statistics_from_award_lines([oid], allowed_sources=allowed_srcs_law13)
                got_solo = float((stats_res or {}).get("solo_award_cny") or 0.0)
                if abs(got_solo - exp_solo) > max(1.0, exp_solo * 0.001):
                    law13_dossier_drift += 1
    law13_cnt = law13_missing_pr + law13_dossier_drift

    laws_out = [
        _law_result("LAW-01", "Cross-lot winner award+contract mutual exclusion", law01_cnt, samples=[dict(r) for r in law01_rows]),
        _law_result("LAW-02", "Cross-lot award same-amount 2x zero overlap", law02_cnt),
        _law_result("LAW-03", "Zero synthetic ::w: lot_key_norm on active lines", law03_cnt),
        _law_result("LAW-04", "Intra-(fact, lot) share/method/winner conservation", law04_cnt, detail=dict(law04_row)),
        _law_result("LAW-05", "Monotonic stage lattice (no stuck announced)", law05_cnt, detail=dict(law05_row)),
        _law_result("LAW-06", "Statutory tender code non-collision", law06_cnt),
        _law_result("LAW-07", "Zero active award/contract/candidate on terminal clusters", law07_cnt),
        _law_result("LAW-08", "Disjoint budget/max_price cover conservation", law08_cnt, detail=dict(law08_row)),
        _law_result("LAW-09", "Cross-surface cluster/stage/line parity", law09_cnt, detail=dict(law09_row)),
        _law_result("LAW-10", "Zero boq:* phantom or excluded_sources active rows", law10_cnt, detail=dict(law10_row)),
        _law_result("LAW-11", "MoneySanityPolicy notice vs line reject parity", law11_cnt, detail=law11_detail),
        _law_result("LAW-12", "3-Band umbrella award vs sub-contract conservation", law12_cnt, detail=dict(law12_row)),
        _law_result("LAW-13", "Organization solo+consortium award sum conservation", law13_cnt),
    ]
    if evd_db is not None:
        laws_out.append(_check_law14_overlay_dom_parity(dom_db, evd_db, excluded_sources=excluded_sources))
    return laws_out


def _check_law14_overlay_dom_parity(
    dom_db: db.Database,
    evd_db: db.Database,
    *,
    excluded_sources: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """LAW-14: Active full_notice_enrichment overlays materialized losslessly into DOM (zero stale heads/drops).

    Streams in 1,000-snapshot batches so peak RSS stays bounded even on large corpora.
    """
    from miaoqia.domain_intelligence.application.search_enrichments import split_search_enrichments
    from miaoqia.domain_intelligence.domain.versions import value_hash
    from miaoqia.sdk.canon import clean_org_name, is_valid_org
    from miaoqia.sdk.fingerprint import is_footnote_or_junk_lot_key

    excl = sorted(str(s) for s in excluded_sources if s)
    with evd_db.tx() as econn:
        econn.execute(text("SET TRANSACTION READ ONLY"))
        snap_ids = [
            str(r[0])
            for r in econn.execute(
                text("""
                    SELECT DISTINCT o.snapshot_id
                    FROM public.evd_enrichment_overlays o
                    WHERE o.micro_schema_kind = 'full_notice_enrichment'
                      AND o.status = 'active'
                    ORDER BY o.snapshot_id
                """)
            ).all()
        ]

    overlays_checked = 0
    matched_active_dom = 0
    stale_heads = 0
    multilot_drops = 0
    awarded_item_drops = 0
    winner_drops = 0
    samples: list[dict[str, Any]] = []

    def _valid_lot_list(lots: Any, nt: str) -> list[dict]:
        out: list[dict] = []
        seen_k: set[str] = set()
        for lt in lots or ():
            if not isinstance(lt, dict):
                continue
            lk = str(lt.get("lot_key") or "").strip()
            if not lk or is_footnote_or_junk_lot_key(lk) or lk in seen_k:
                continue
            if nt in ("award", "candidate"):
                is_sub = bool(lt.get("bid_results") or lt.get("ending") or (lt.get("name") and (lt.get("budget") or lt.get("max_price"))))
            else:
                is_sub = any(lt.get(k) for k in ("name", "budget", "max_price", "items", "bid_bond", "document_fee", "estimated_contract_amount", "deadlines", "requirements", "conditions", "bid_results", "ending"))
            if not is_sub:
                continue
            seen_k.add(lk)
            out.append(lt)
        return out

    def _norm_sku_name(ai: Any) -> str:
        if not isinstance(ai, dict):
            return ""
        raw = ai.get("name")
        val = raw.get("value") if isinstance(raw, dict) else raw
        if not isinstance(val, str):
            return ""
        return "".join(ch.lower() for ch in val if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    def _has_common_substr(a: str, b: str, k: int) -> bool:
        if len(a) < k or len(b) < k:
            return False
        grams = {a[i : i + k] for i in range(len(a) - k + 1)}
        return any(b[j : j + k] in grams for j in range(len(b) - k + 1))

    def _sku_items(lots: list[dict], *, winners_only: bool, allowed_winners: set[str] | None = None) -> tuple[set[str], set[str]]:
        names: set[str] = set()
        unit_prices: set[str] = set()
        for lt in lots:
            for br in lt.get("bid_results") or ():
                if not isinstance(br, dict):
                    continue
                if winners_only:
                    if (
                        br.get("is_winner") is not True
                        or br.get("stage") != "award"
                        or br.get("result_kind") == "framework_shortlist"
                    ):
                        continue
                    if allowed_winners is not None:
                        bd = br.get("bidder")
                        wn = clean_org_name(str(bd.get("name_raw") or "")) if isinstance(bd, dict) else ""
                        if wn and not _winner_covered(wn, allowed_winners):
                            continue
                for ai in br.get("awarded_items") or ():
                    nm = _norm_sku_name(ai)
                    if nm:
                        names.add(nm)
                    if isinstance(ai, dict) and isinstance(ai.get("unit_price"), dict):
                        upv = str(ai["unit_price"].get("value") or "").strip()
                        if upv:
                            unit_prices.add(upv)
        return names, unit_prices

    def _winner_covered(ow: str, dom_ws: set[str]) -> bool:
        return ow in dom_ws or any(len(ow) >= 4 and ow in dw for dw in dom_ws)

    def _valid_winners(lots: list[dict], *, include_members: bool) -> set[str]:
        out: set[str] = set()
        for lt in lots:
            if lt.get("ending"):
                continue
            for br in lt.get("bid_results") or ():
                if not isinstance(br, dict):
                    continue
                if br.get("is_winner") is not True or br.get("stage") != "award" or br.get("result_kind") == "framework_shortlist":
                    continue
                bidder = br.get("bidder")
                if isinstance(bidder, dict):
                    nm = str(bidder.get("name_raw") or "").strip()
                    if nm and is_valid_org(nm, uscc=bidder.get("uscc")):
                        out.add(clean_org_name(nm) or nm)
                if include_members:
                    for mem in br.get("consortium_members") or ():
                        if isinstance(mem, dict):
                            mn = str(mem.get("name_raw") or "").strip()
                            if mn:
                                out.add(clean_org_name(mn) or mn)
        return out

    for i in range(0, len(snap_ids), 1000):
        batch = snap_ids[i : i + 1000]
        dom_map: dict[str, tuple[str, str, dict, str]] = {}
        with dom_db.tx() as dconn:
            dconn.execute(text("SET TRANSACTION READ ONLY"))
            rows = dconn.execute(
                text("""
                    SELECT v.snapshot_ref, df.id, v.revision_ref, COALESCE(e.revision_ref, ''), COALESCE(e.enrichment_hash, ''), v.content
                    FROM dom_fact_versions v
                    JOIN dom_facts df ON df.id = v.fact_id AND df.current_version = v.version
                    LEFT JOIN dom_notice_search_enrichments e ON e.fact_id = df.id AND e.fact_version = df.current_version
                    WHERE v.snapshot_ref = ANY(:sids)
                      AND df.info_domain = 'INF-PROC'
                      AND df.object_type = 'tendering.notice'
                      AND df.source_key NOT LIKE 'boq:%'
                      AND NOT (df.source_id = ANY(:excl))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                """),
                {"sids": batch, "excl": excl},
            ).all()
            for sref, fid, drev, erev, ehash, content in rows:
                dom_map[str(sref)] = (
                    str(fid),
                    str(drev or ""),
                    content if isinstance(content, dict) else {},
                    str(erev or ""),
                    str(ehash or ""),
                )

        with evd_db.tx() as econn:
            econn.execute(text("SET TRANSACTION READ ONLY"))
            ovl_rows = econn.execute(
                text("""
                    SELECT o.snapshot_id, o.overlay_facts, h.effective_revision_id, er.extractor
                    FROM public.evd_enrichment_overlays o
                    LEFT JOIN public.evd_snapshot_heads h ON h.snapshot_id = o.snapshot_id
                    LEFT JOIN public.evd_extraction_revisions er ON er.id = h.effective_revision_id
                    WHERE o.snapshot_id = ANY(:sids)
                      AND o.micro_schema_kind = 'full_notice_enrichment'
                      AND o.status = 'active'
                """),
                {"sids": batch},
            ).all()

        overlays_checked += len(ovl_rows)
        # Pre-fetch candidate revision pairs where both head & dom are proc.overlay-v3.* but IDs differ
        # so content-identical (core value_hash + live sidecar enrichment_hash) no-op recomposes are not falsely flagged.
        cand_rev_ids: set[str] = set()
        for snap_id, _ovl_raw, head_eff_rev, head_ext in ovl_rows:
            drow = dom_map.get(str(snap_id))
            if drow is None:
                continue
            _fid, dom_rev, _dc, enrich_rev, _enrich_hash = drow
            heff = str(head_eff_rev or "")
            hext = str(head_ext or "")
            if heff and hext.startswith("proc.overlay-v3.") and dom_rev and heff != dom_rev and heff != enrich_rev:
                cand_rev_ids.add(heff)
                cand_rev_ids.add(dom_rev)
        rev_sig_map: dict[str, tuple[str, str, str]] = {}
        if cand_rev_ids:
            with evd_db.tx() as econn:
                econn.execute(text("SET TRANSACTION READ ONLY"))
                rev_rows = econn.execute(
                    text("""
                        SELECT id, extractor, facts
                        FROM public.evd_extraction_revisions
                        WHERE id = ANY(:rids)
                    """),
                    {"rids": sorted(cand_rev_ids)},
                ).all()
            for rid, rext, rfacts in rev_rows:
                rext_s = str(rext or "")
                if rext_s.startswith(("proc.overlay-v3.", "proc.llm-cleaner@")) and isinstance(rfacts, list) and rfacts and isinstance(rfacts[0], dict):
                    core_f, _enr, e_hash = split_search_enrichments(rfacts[0])
                    rev_sig_map[str(rid)] = (rext_s, value_hash(core_f), str(e_hash or ""))
                else:
                    rev_sig_map[str(rid)] = (rext_s, "", "")

        for snap_id, ovl_raw, head_eff_rev, head_ext in ovl_rows:
            sid = str(snap_id)
            drow = dom_map.get(sid)
            if drow is None:
                continue
            matched_active_dom += 1
            fid, dom_rev, dom_content, enrich_rev, enrich_hash = drow
            heff = str(head_eff_rev or "")
            hext = str(head_ext or "")
            is_noop_v3_eq = False
            if heff and hext.startswith("proc.overlay-v3.") and dom_rev and heff != dom_rev and heff != enrich_rev:
                hs = rev_sig_map.get(heff)
                ds = rev_sig_map.get(dom_rev)
                eff_dom_eh = enrich_hash if enrich_hash else split_search_enrichments(dom_content)[2]
                if hs and ds and hs[0].startswith("proc.overlay-v3.") and ds[0].startswith(("proc.overlay-v3.", "proc.llm-cleaner@")) and hs[1] and hs[1] == ds[1] and hs[2] == eff_dom_eh:
                    is_noop_v3_eq = True
            if not heff or not hext.startswith("proc.overlay-v3.") or (heff != dom_rev and heff != enrich_rev and not is_noop_v3_eq):
                stale_heads += 1
                if len(samples) < 10:
                    samples.append({"kind": "stale_head", "fact_id": fid, "snapshot_id": sid, "head_ext": hext, "head_rev": heff, "dom_rev": dom_rev})
            ovl_dict = ovl_raw if isinstance(ovl_raw, dict) else {}
            fn = ovl_dict.get("full_notice_fact") if isinstance(ovl_dict.get("full_notice_fact"), dict) else ovl_dict
            if not isinstance(fn, dict):
                continue
            ovl_nt = str(fn.get("notice_type") or "")
            dom_nt = str(dom_content.get("notice_type") or "")
            if not ovl_nt or ovl_nt != dom_nt:
                continue
            ovl_lots = _valid_lot_list(fn.get("lots"), ovl_nt)
            dom_lots = [lt for lt in (dom_content.get("lots") or ()) if isinstance(lt, dict)]
            ovl_w = _valid_winners(ovl_lots, include_members=False) if dom_nt == "award" else set()
            dom_w = _valid_winners(dom_lots, include_members=True) if dom_nt == "award" else set()
            all_aw_winners_covered = (
                dom_nt == "award"
                and bool(ovl_w)
                and all(_winner_covered(ow, dom_w) for ow in ovl_w)
                and not any(lt.get("ending") for lt in ovl_lots)
            )
            if len(ovl_lots) >= 2 and len(dom_lots) < len(ovl_lots) and not all_aw_winners_covered:
                multilot_drops += 1
                if len(samples) < 10:
                    samples.append({"kind": "multilot_drop", "fact_id": fid, "nt": dom_nt, "ovl_lots": len(ovl_lots), "dom_lots": len(dom_lots)})
            if dom_nt == "award":
                ovl_ai_names, ovl_ups = _sku_items(
                    ovl_lots,
                    winners_only=True,
                    allowed_winners=dom_w if dom_w else None,
                )
                dom_ai_names, dom_ups = _sku_items(dom_lots, winners_only=False)
                def _sku_covered(on: str) -> bool:
                    if on in dom_ai_names:
                        return True
                    if len(on) >= 2 and any(dn.startswith(on) for dn in dom_ai_names):
                        return True
                    if any(min(len(on), len(dn)) >= 4 and (on in dn or dn in on) for dn in dom_ai_names):
                        return True
                    if len(on) >= 6 and any(_has_common_substr(on, dn, 6) for dn in dom_ai_names):
                        return True
                    return False

                price_parity_ok = bool(ovl_ups and ovl_ups <= dom_ups and len(dom_ai_names) >= len(ovl_ai_names))
                missing_ai = [] if price_parity_ok else sorted(on for on in ovl_ai_names if not _sku_covered(on))
                if missing_ai:
                    awarded_item_drops += 1
                    if len(samples) < 10:
                        samples.append({"kind": "awarded_items_drop", "fact_id": fid, "ovl_ai": len(ovl_ai_names), "dom_ai": len(dom_ai_names), "missing": missing_ai[:5]})
                winner_missing = False
                missing_w: list[str] = []
                if ovl_w:
                    if not dom_w:
                        winner_missing = True
                        missing_w = sorted(ovl_w)[:5]
                    elif len(ovl_lots) > len(dom_lots) and any(not _winner_covered(ow, dom_w) for ow in ovl_w):
                        winner_missing = True
                        missing_w = sorted(ow for ow in ovl_w if not _winner_covered(ow, dom_w))[:5]
                    else:
                        dom_by_key = {str(lt.get("lot_key") or "").strip(): lt for lt in dom_lots}
                        for olt in ovl_lots:
                            if olt.get("ending"):
                                continue
                            olk = str(olt.get("lot_key") or "").strip()
                            dlt = dom_by_key.get(olk) or (dom_lots[0] if len(dom_lots) == 1 and len(ovl_lots) == 1 else None)
                            if dlt is None or dlt.get("ending"):
                                continue
                            o_lot_w = _valid_winners([olt], include_members=False)
                            d_lot_w = _valid_winners([dlt], include_members=True)
                            if o_lot_w and not d_lot_w:
                                winner_missing = True
                                missing_w = sorted(o_lot_w)[:5]
                                break
                if winner_missing:
                    winner_drops += 1
                    if len(samples) < 10:
                        samples.append({"kind": "award_winner_drop", "fact_id": fid, "missing": missing_w})
        dom_map.clear()
        del ovl_rows

    total = stale_heads + multilot_drops + awarded_item_drops + winner_drops
    return _law_result(
        "LAW-14",
        "Overlay-to-DOM lossless materialization parity",
        total,
        detail={
            "overlays_checked": overlays_checked,
            "matched_active_dom": matched_active_dom,
            "stale_overlay_head_count": stale_heads,
            "silent_multilot_drop_count": multilot_drops,
            "silent_awarded_items_drop_count": awarded_item_drops,
            "silent_award_winner_drop_count": winner_drops,
        },
        samples=samples,
    )


def run_invariant_gate(
    *,
    dom_dsn: str,
    evd_dsn: str,
    ent_dsn: str | None = None,
    acq_dsn: str | None = None,
    search_dsn: str | None = None,
    public_search_dsn: str | None = None,
    opensearch_url: str | None = None,
    opensearch_index: str = "mq-public-procurement-current",
    opensearch_ca: str | None = None,
    opensearch_cert: str | None = None,
    opensearch_key: str | None = None,
    gateway_url: str | None = None,
    gateway_ca: str | None = None,
    bearer_token: str | None = None,
    bearer_file: str | None = None,
    replay_status_json: str | Path | None = None,
    packs_dir: str | Path = "packs",
    cross_surface_samples: int = 100,
    top_n_hygiene: int = 500,
    max_null_region_ratio: float = 0.05,
    max_parity_drift: int = 0,
    max_province_award_share: float = 0.18,
    max_org_lookup_ms: float = 200.0,
    max_ent_lookup_ms: float = 200.0,
    require_clusters: bool = False,
    strict_all: bool = False,
    include_extreme_values: bool | None = None,
    include_metamorphic: bool | None = None,
    include_laws: bool | None = None,
    include_stress: bool | None = None,
    stress_workers: int = 4,
    stress_requests: int = 80,
    stress_max_search_p95_ms: float = 1000.0,
    stress_max_project_ms: float = 500.0,
) -> dict[str, Any]:
    """Run INV-01..INV-08 (plus INV-09 & stress gate when enabled) and return a structured scorecard dict."""
    dom_db = open_pg_database(dom_dsn)
    evd_db = open_pg_database(evd_dsn)
    ent_db = open_pg_database(ent_dsn) if ent_dsn else None
    acq_db = open_pg_database(acq_dsn) if acq_dsn else None
    search_db = open_pg_database(search_dsn) if search_dsn else None
    public_search_db = open_pg_database(public_search_dsn) if public_search_dsn else None
    opensearch_ssl = build_ssl_context(opensearch_ca, opensearch_cert, opensearch_key)
    gateway_ssl = build_ssl_context(gateway_ca)

    try:
        with reqctx.use(dataclasses.replace(reqctx.service("mq-invariant-gate"), purpose="quality-gate")):
            _active, staged_sources = load_source_catalog_sets(packs_dir)
            revoked_sources: set[str] = set()
            if acq_db is not None:
                with acq_db.tx() as acq_conn:
                    acq_conn.execute(text("SET TRANSACTION READ ONLY"))
                    revoked_sources = {
                        r[0]
                        for r in acq_conn.execute(
                            text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                        ).all()
                    }
            excluded = staged_sources | revoked_sources

            def _fresh_bearer() -> str | None:
                return _current_bearer(bearer_token, bearer_file)

            results = [
                check_inv01_evidence_integrity(dom_db, evd_db),
                check_inv02_clustering_hygiene(dom_db, excluded_sources=excluded, require_clusters=require_clusters),
                check_inv03_temporal_and_regions(
                    dom_db,
                    excluded_sources=excluded,
                    max_null_region_ratio=max_null_region_ratio,
                    gateway_url=gateway_url,
                    bearer=_fresh_bearer(),
                    gateway_ssl=gateway_ssl,
                ),
                check_inv04_canon_and_org_dossiers(
                    dom_db,
                    ent_db,
                    excluded_sources=excluded,
                    top_n=top_n_hygiene,
                    gateway_url=gateway_url,
                    bearer=_fresh_bearer(),
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    opensearch_ssl=opensearch_ssl,
                    gateway_ssl=gateway_ssl,
                    max_org_lookup_ms=max_org_lookup_ms,
                    max_ent_lookup_ms=max_ent_lookup_ms,
                ),
                check_inv05_yield_and_classification(dom_db, excluded_sources=excluded),
                check_inv06_rights_access_and_watches(
                    packs_dir=packs_dir,
                    dom_db=dom_db,
                    acq_db=acq_db,
                    search_db=search_db,
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    opensearch_ssl=opensearch_ssl,
                    gateway_url=gateway_url,
                    bearer=_fresh_bearer(),
                    gateway_ssl=gateway_ssl,
                ),
                check_inv07_parity_replay_and_smoke(
                    dom_db,
                    excluded_sources=excluded,
                    max_parity_drift=max_parity_drift,
                    cross_surface_samples=cross_surface_samples,
                    replay_status_json=replay_status_json,
                    search_db=public_search_db or search_db,
                    opensearch_url=opensearch_url,
                    opensearch_index=opensearch_index,
                    gateway_url=gateway_url,
                    bearer=_fresh_bearer(),
                    bearer_file=bearer_file,
                    opensearch_ssl=opensearch_ssl,
                    gateway_ssl=gateway_ssl,
                ),
                check_inv08_regional_balance(
                    dom_db,
                    excluded_sources=excluded,
                    max_province_award_share=max_province_award_share,
                ),
            ]
            if include_extreme_values if include_extreme_values is not None else strict_all:
                results.append(
                    check_inv09_extreme_values(
                        dom_db,
                        excluded_sources=excluded,
                        gateway_url=gateway_url,
                        bearer=_fresh_bearer(),
                        bearer_file=bearer_file,
                        gateway_ssl=gateway_ssl,
                    )
                )
            if include_metamorphic if include_metamorphic is not None else strict_all:
                results.append(
                    check_inv10_metamorphic_cross_surface(
                        dom_db,
                        excluded_sources=excluded,
                        gateway_url=gateway_url,
                        bearer=_fresh_bearer(),
                        bearer_file=bearer_file,
                        gateway_ssl=gateway_ssl,
                        require_180d_depth=bool(strict_all),
                    )
                )
            law_results: list[dict[str, Any]] | None = None
            if include_laws if include_laws is not None else strict_all:
                law_results = check_conservation_laws(dom_db, excluded_sources=excluded, evd_db=evd_db)
            stress_report: dict[str, Any] | None = None
            should_run_stress = include_stress if include_stress is not None else strict_all
            stress_bearer = _fresh_bearer()
            if should_run_stress and gateway_url and stress_bearer:
                stress_report = run_stress_gate(
                    gateway_url=gateway_url,
                    bearer_token=stress_bearer,
                    gateway_ca=gateway_ca,
                    dom_db=dom_db,
                    opensearch_url=opensearch_url,
                    opensearch_ssl=opensearch_ssl,
                    workers=stress_workers,
                    total_requests=stress_requests,
                    max_search_p95_ms=stress_max_search_p95_ms,
                    max_project_ms=stress_max_project_ms,
                    require_resource_peaks=strict_all,
                )
    finally:
        for d in (dom_db, evd_db, ent_db, acq_db, search_db, public_search_db):
            if d is not None:
                d.close()

    failed = [r["id"] for r in results if r["status"] == "FAIL"]
    if law_results is not None:
        failed.extend(r["id"] for r in law_results if r["status"] == "FAIL")
    if stress_report is not None and stress_report.get("verdict") != "PASS":
        failed.append("STRESS-TEST")
    skipped = [r["id"] for r in results if r["status"] == "SKIP"]
    if strict_all and (not opensearch_url or not gateway_url or not bearer_token or skipped or stress_report is None):
        verdict = "FAIL"
    elif failed:
        verdict = "FAIL"
    else:
        verdict = "PASS"

    out: dict[str, Any] = {
        "verdict": verdict,
        "peak_rss_mb": peak_rss_mb(),
        "failed_invariants": failed,
        "skipped_invariants": skipped,
        "invariants": results,
    }
    if law_results is not None:
        out["conservation_laws"] = law_results
    if stress_report is not None:
        out["stress_test"] = stress_report
    return out


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# MiaoQia Corpus Invariant Gate Report — `{report['verdict']}`",
        "",
        f"- **Peak RSS**: `{report['peak_rss_mb']} MiB`",
        f"- **Failed Invariants**: `{report['failed_invariants'] or 'none'}`",
        f"- **Skipped Invariants**: `{report['skipped_invariants'] or 'none'}`",
        "",
        "| ID | Severity | Status | Key Metrics |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for inv in report.get("invariants") or ():
        metrics_str = ", ".join(f"{k}={v}" for k, v in list((inv.get("metrics") or {}).items())[:6])
        lines.append(f"| `{inv['id']}` | {inv['severity']} | **{inv['status']}** | {metrics_str} |")
    if report.get("conservation_laws"):
        lines.extend([
            "",
            "## Conservation Laws (LAW-01..10)",
            "",
            "| ID | Title | Status | Metrics |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for lw in report["conservation_laws"]:
            m_str = ", ".join(f"{k}={v}" for k, v in list((lw.get("metrics") or {}).items())[:6])
            lines.append(f"| `{lw['id']}` | {lw['title']} | **{lw['status']}** | {m_str} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    import os

    ap = argparse.ArgumentParser(prog="mq-invariant-gate", description=__doc__)
    ap.add_argument("--dom-dsn", default=os.environ.get("MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN"))
    ap.add_argument("--evd-dsn", default=os.environ.get("MIAOQIA_EVIDENCE_DB_DSN"))
    ap.add_argument("--ent-dsn", default=os.environ.get("MIAOQIA_ENTITY_GRAPH_DB_DSN"))
    ap.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_DB_DSN"))
    ap.add_argument("--search-dsn", default=os.environ.get("MIAOQIA_SEARCH_DB_DSN"))
    ap.add_argument("--public-search-dsn", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_DB_DSN"))
    ap.add_argument("--opensearch-url", default=os.environ.get("MIAOQIA_OPENSEARCH_URL"))
    ap.add_argument("--opensearch-index", default="mq-public-procurement-current")
    ap.add_argument("--opensearch-ca", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_CA"))
    ap.add_argument("--opensearch-cert", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_CERT"))
    ap.add_argument("--opensearch-key", default=os.environ.get("MIAOQIA_PUBLIC_SEARCH_OPENSEARCH_TLS_KEY"))
    ap.add_argument("--gateway-url", default=os.environ.get("MIAOQIA_GATEWAY_URL"))
    ap.add_argument("--gateway-ca")
    ap.add_argument("--bearer-token")
    ap.add_argument("--bearer-file")
    ap.add_argument("--replay-status-json", type=Path)
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    ap.add_argument("--cross-surface-samples", type=int, default=100)
    ap.add_argument("--top-n-hygiene", type=int, default=500)
    ap.add_argument("--max-null-region-ratio", type=float, default=0.05)
    ap.add_argument("--max-parity-drift", type=int, default=0)
    ap.add_argument("--max-province-award-share", type=float, default=0.18)
    ap.add_argument("--max-org-lookup-ms", type=float, default=200.0)
    ap.add_argument("--max-ent-lookup-ms", type=float, default=200.0)
    ap.add_argument("--require-clusters", action="store_true")
    ap.add_argument("--strict-all", action="store_true")
    ap.add_argument("--extreme-values", action="store_true")
    ap.add_argument("--include-metamorphic", action="store_true")
    ap.add_argument("--include-laws", action="store_true")
    ap.add_argument("--laws-only", action="store_true")
    ap.add_argument("--stress-test", action="store_true")
    ap.add_argument("--stress-workers", type=int, default=4)
    ap.add_argument("--stress-requests", type=int, default=80)
    ap.add_argument("--stress-max-search-p95-ms", type=float, default=1000.0)
    ap.add_argument("--stress-max-project-ms", type=float, default=500.0)
    ap.add_argument("--json-out", type=Path)
    ap.add_argument("--markdown-out", type=Path)
    args = ap.parse_args(argv)

    bearer = resolve_bearer(args.bearer_token, args.bearer_file)
    if args.stress_test:
        if not args.gateway_url or not bearer:
            print("--gateway-url and --bearer-token/--bearer-file are required for --stress-test", file=sys.stderr)
            return 2
        stress_dom_db = open_pg_database(args.dom_dsn) if args.dom_dsn else None
        stress_os_ssl = build_ssl_context(args.opensearch_ca, args.opensearch_cert, args.opensearch_key)
        try:
            rep = run_stress_gate(
                gateway_url=args.gateway_url,
                bearer_token=bearer,
                gateway_ca=args.gateway_ca,
                dom_db=stress_dom_db,
                opensearch_url=args.opensearch_url,
                opensearch_ssl=stress_os_ssl,
                workers=args.stress_workers,
                total_requests=args.stress_requests,
                max_search_p95_ms=args.stress_max_search_p95_ms,
                max_project_ms=args.stress_max_project_ms,
                require_resource_peaks=True,
            )
        finally:
            if stress_dom_db is not None:
                stress_dom_db.close()
        rendered = json.dumps(rep, ensure_ascii=False, indent=2)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0 if rep["verdict"] == "PASS" else 1

    if args.laws_only:
        if not args.dom_dsn:
            print("--dom-dsn (or MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN) is required for --laws-only", file=sys.stderr)
            return 2
        laws_dom_db = open_pg_database(args.dom_dsn)
        laws_evd_db = open_pg_database(args.evd_dsn) if args.evd_dsn else None
        laws_acq_db = open_pg_database(args.acq_dsn) if args.acq_dsn else None
        try:
            with reqctx.use(dataclasses.replace(reqctx.service("mq-invariant-gate"), purpose="quality-gate")):
                _active, staged_sources = load_source_catalog_sets(args.packs)
                revoked_sources: set[str] = set()
                if laws_acq_db is not None:
                    with laws_acq_db.tx() as acq_conn:
                        acq_conn.execute(text("SET TRANSACTION READ ONLY"))
                        revoked_sources = {
                            r[0]
                            for r in acq_conn.execute(
                                text("SELECT source_id FROM acq_rights.public_source_state WHERE revoked = true")
                            ).all()
                        }
                laws = check_conservation_laws(
                    laws_dom_db,
                    excluded_sources=staged_sources | revoked_sources,
                    evd_db=laws_evd_db,
                )
        finally:
            laws_dom_db.close()
            if laws_evd_db is not None:
                laws_evd_db.close()
            if laws_acq_db is not None:
                laws_acq_db.close()
        failed_laws = [r["id"] for r in laws if r["status"] == "FAIL"]
        rep = {
            "verdict": "PASS" if not failed_laws else "FAIL",
            "peak_rss_mb": peak_rss_mb(),
            "failed_invariants": failed_laws,
            "skipped_invariants": [],
            "invariants": [],
            "conservation_laws": laws,
        }
        rendered = json.dumps(rep, ensure_ascii=False, indent=2, default=str)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(rendered + "\n", encoding="utf-8")
        if args.markdown_out:
            args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
            args.markdown_out.write_text(render_markdown(rep), encoding="utf-8")
        print(rendered)
        return 0 if rep["verdict"] == "PASS" else 1

    if not args.dom_dsn or not args.evd_dsn:
        print("--dom-dsn and --evd-dsn (or env vars) are required", file=sys.stderr)
        return 2
    try:
        report = run_invariant_gate(
            dom_dsn=args.dom_dsn,
            evd_dsn=args.evd_dsn,
            ent_dsn=args.ent_dsn,
            acq_dsn=args.acq_dsn,
            search_dsn=args.search_dsn,
            public_search_dsn=args.public_search_dsn,
            opensearch_url=args.opensearch_url,
            opensearch_index=args.opensearch_index,
            opensearch_ca=args.opensearch_ca,
            opensearch_cert=args.opensearch_cert,
            opensearch_key=args.opensearch_key,
            gateway_url=args.gateway_url,
            gateway_ca=args.gateway_ca,
            bearer_token=bearer,
            bearer_file=args.bearer_file,
            replay_status_json=args.replay_status_json,
            packs_dir=args.packs,
            cross_surface_samples=args.cross_surface_samples,
            top_n_hygiene=args.top_n_hygiene,
            max_null_region_ratio=args.max_null_region_ratio,
            max_parity_drift=args.max_parity_drift,
            max_province_award_share=args.max_province_award_share,
            max_org_lookup_ms=args.max_org_lookup_ms,
            max_ent_lookup_ms=args.max_ent_lookup_ms,
            require_clusters=args.require_clusters,
            strict_all=args.strict_all,
            include_extreme_values=True if args.extreme_values else None,
            include_metamorphic=True if args.include_metamorphic else None,
            include_laws=True if args.include_laws else None,
            stress_workers=args.stress_workers,
            stress_requests=args.stress_requests,
            stress_max_search_p95_ms=args.stress_max_search_p95_ms,
            stress_max_project_ms=args.stress_max_project_ms,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-invariant-gate failed: {exc}", file=sys.stderr)
        return 2

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(render_markdown(report), encoding="utf-8")
    print(rendered)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
