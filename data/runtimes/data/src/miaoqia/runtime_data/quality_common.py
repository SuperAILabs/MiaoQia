"""Shared low-RAM helpers for Phase 4 quality gates, admission checks, and golden benchmarks."""
from __future__ import annotations

import json
import os
import re
import resource
import ssl
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterable, Set as AbstractSet
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url

from miaoqia.acquisition.application import sources as acq_sources
from miaoqia.domain_intelligence.domain.lifecycle import (
    ProjectLifecycleRoundResolver,
    compute_project_stage,
)
from miaoqia.kernel import db
from miaoqia.sdk.fingerprint import extract_explicit_lot_key
from miaoqia.sdk.canon import (
    classify_brand,
    clean_org_name,
    is_bare_generic_org_suffix,
    is_junk_org,
    is_valid_org,
    to_halfwidth_ascii,
)

EV_REF_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
HEADER_OR_EXPERT_NOISE_RE = re.compile(
    r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+|综合评估得分|综合评标得分|职务|岗位|姓名|投标人名称|中标人名称|中标候选人名称)$"
)
NAV_TITLE_RE = re.compile(
    r"^(?:首页(?:\s*[-/>→]+\s*\S+)+|交易信息|采购公告|中标公告|系统首页|信息公开|通知公告|返回首页)$"
)


def peak_rss_mb() -> float:
    """Return current process peak RSS in MiB (normalized across Linux KiB and macOS bytes)."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(rss / (1024 * 1024), 2)
    return round(rss / 1024.0, 2)


def open_pg_database(dsn: str, *, pool_size: int = 1) -> db.Database:
    url = make_url(dsn).update_query_dict({"connect_timeout": "5"})
    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
        raise ValueError("DSN must use a PostgreSQL driver")
    return db.Database(url.render_as_string(hide_password=False), pool_size=pool_size, pool_timeout=2.0)


def collect_ev_refs(node: Any, out: set[str] | None = None) -> set[str]:
    """Recursively collect all ev_* evidence IDs inside an extraction fact dict/list."""
    if out is None:
        out = set()
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "evidence_ref" and isinstance(v, str) and EV_REF_RE.fullmatch(v):
                out.add(v)
            else:
                collect_ev_refs(v, out)
    elif isinstance(node, list):
        for item in node:
            collect_ev_refs(item, out)
    elif isinstance(node, str) and EV_REF_RE.fullmatch(node):
        out.add(node)
    return out


def load_source_catalog_sets(packs_dir: str | Path) -> tuple[set[str], set[str]]:
    """Return (active_sources, non_active_sources) using acquisition's shared catalog rules."""
    packs_path = Path(packs_dir)
    proc_dir = packs_path / "information_domains/procurement"
    sources_path = proc_dir / "sources.yaml"
    if not sources_path.is_file():
        return set(), set()
    if (proc_dir / "source-inventory.yaml").is_file():
        cat = acq_sources.catalog(packs_path)
        active = {sid for sid, entry in cat.items() if entry.admission == "active"}
        staged = {sid for sid, entry in cat.items() if entry.admission != "active"}
        return active, staged
    data = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
    active = set()
    staged = set()
    for entry in data.get("sources") or ():
        sid = entry.get("source_id")
        if not isinstance(sid, str) or not sid:
            continue
        admission = entry.get("admission", "active")
        access_mode = entry.get("reference_access_mode", "public")
        if admission == "active" and access_mode == "public":
            active.add(sid)
        else:
            staged.add(sid)
    return active, staged


def check_brand_list_hygiene(items: Iterable[str]) -> dict[str, Any]:
    """Validate a list of brand buckets against miaoqia.sdk.canon Tier A/B rules."""
    junk: list[str] = []
    unnormalized_aliases: list[dict[str, str]] = []
    by_canonical: dict[str, list[str]] = defaultdict(list)
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw in items:
        if not isinstance(raw, str) or not raw.strip() or raw in seen_set:
            continue
        seen_set.add(raw)
        seen.append(raw)
        c_gen = classify_brand(raw, is_medical=False)
        c_med = classify_brand(raw, is_medical=True)
        if c_gen.tier == "B" and c_med.tier == "B":
            junk.append(raw)
        elif c_gen.tier == "A" and c_gen.canonical is not None:
            by_canonical[c_gen.canonical].append(raw)
            if c_gen.canonical != raw:
                unnormalized_aliases.append({"raw": raw, "canonical": c_gen.canonical})
    splits = {can: vals for can, vals in by_canonical.items() if len(vals) > 1}
    return {
        "checked": len(seen),
        "junk_brands": junk,
        "unnormalized_aliases": unnormalized_aliases,
        "alias_splits": splits,
    }


def is_junk_procurement_org(raw: str | None) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return True
    s = raw.strip()
    return bool(is_junk_org(s) or is_bare_generic_org_suffix(s) or not is_valid_org(s) or HEADER_OR_EXPERT_NOISE_RE.match(s))


def check_org_list_hygiene(items: Iterable[str]) -> list[str]:
    bad: list[str] = []
    for raw in items:
        if not isinstance(raw, str) or is_junk_procurement_org(raw):
            bad.append(str(raw))
    return bad


def resolve_bearer(token: str | None, bearer_file: str | None) -> str | None:
    if token and token.strip():
        return token.strip()
    if bearer_file:
        p = Path(bearer_file)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip() or None
    env_tok = os.environ.get("MIAOQIA_GATEWAY_BEARER", "").strip()
    return env_tok or None


def build_ssl_context(
    cafile: str | None = None,
    certfile: str | None = None,
    keyfile: str | None = None,
) -> ssl.SSLContext | None:
    """Build an SSLContext when a custom CA and/or mTLS client certificate is supplied."""
    if not cafile and not certfile and not keyfile:
        return None
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    if certfile:
        ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return ctx


def http_json(
    method: str,
    url: str,
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            return resp.status, json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", errors="replace")[:300]
        return exc.code, parsed


_TERMINAL_LOT_STATUSES = frozenset({"awarded", "contracted", "failed", "terminated"})


def find_stuck_award_announced_projects(
    conn: Connection,
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
    limit: int = 0,
) -> list[dict[str, Any]]:
    """Return active announced/amended pp_ projects whose active members warrant awarded/contracted."""
    excl = sorted(str(s) for s in excluded_sources if str(s).strip())
    excl_clause = "AND cur.source_id <> ALL(:excl)" if excl else ""
    stuck: list[dict[str, Any]] = []
    last_id = ""
    chunk_size = 200
    while True:
        params: dict[str, Any] = {"last_id": last_id, "lim": chunk_size}
        if excl:
            params["excl"] = excl
        proj_rows = conn.execute(
            text(f"""
                SELECT f.id,
                       v.content->>'stage' AS stage,
                       v.content->'title' AS title,
                       v.content->'lots' AS lots
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.info_domain = 'INF-PROC'
                  AND f.object_type = 'tendering.procurement_project'
                  AND f.id COLLATE "C" > :last_id
                  AND v.content->>'stage' IN ('announced', 'amended', 'candidate_published')
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
                  AND EXISTS (
                      SELECT 1
                      FROM dom_proc_notices_current cur
                      JOIN dom_facts mf ON mf.id = cur.fact_id
                      WHERE cur.project_id = f.id
                        AND cur.notice_type IN ('award', 'contract')
                        AND NOT EXISTS (
                            SELECT 1 FROM dom_fact_retractions fr2
                            WHERE fr2.fact_id = mf.id AND fr2.fact_version >= mf.current_version
                        )
                        {excl_clause}
                  )
                ORDER BY f.id COLLATE "C" ASC
                LIMIT :lim
            """),
            params,
        ).all()
        if not proj_rows:
            break
        last_id = str(proj_rows[-1].id)

        pids = [str(r.id) for r in proj_rows]
        mem_rows = conn.execute(
            text("""
                SELECT cur.fact_id,
                       cur.project_id,
                       mv.content->>'notice_type' AS notice_type,
                       cur.published_at_source,
                       cur.published_at AS cur_published_at,
                       mv.content->'title' AS title,
                       mv.content->'lots' AS lots,
                       mv.content->'winners' AS winners,
                       mv.content->'award_amount' AS award_amount,
                       mv.content->'published_at' AS published_at,
                       mv.content->'observed_at' AS observed_at,
                       mv.content->'acceptance' AS acceptance
                FROM dom_proc_notices_current cur
                JOIN dom_facts mf ON mf.id = cur.fact_id
                JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                WHERE cur.project_id = ANY(:pids)
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr2
                      WHERE fr2.fact_id = mf.id AND fr2.fact_version >= mf.current_version
                  )
            """),
            {"pids": pids},
        ).all()
        members_by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for mr in mem_rows:
            mem_entry = {
                "id": str(mr.fact_id),
                "notice_type": mr.notice_type,
                "title": mr.title if isinstance(mr.title, dict) else {},
                "lots": mr.lots if isinstance(mr.lots, list) else [],
                "winners": mr.winners if isinstance(mr.winners, list) else [],
                "award_amount": mr.award_amount if isinstance(mr.award_amount, dict) else None,
                "published_at": mr.published_at if isinstance(mr.published_at, dict) else None,
                "observed_at": mr.observed_at,
                "acceptance": mr.acceptance if isinstance(mr.acceptance, dict) else None,
            }
            if mr.published_at_source == "portal_list" and isinstance(mr.cur_published_at, datetime):
                pdt = mr.cur_published_at
                if pdt.tzinfo is None:
                    pdt = pdt.replace(tzinfo=timezone.utc)
                mem_entry["_portal_published_at"] = pdt.isoformat()
            members_by_pid[str(mr.project_id)].append(mem_entry)

        for pr in proj_rows:
            pid = str(pr.id)
            members = members_by_pid.get(pid, [])
            if not members:
                continue
            raw_lots = [l for l in (pr.lots if isinstance(pr.lots, list) else ()) if isinstance(l, dict)]
            named_terminal = [
                l for l in raw_lots
                if l.get("lot_key") not in ("1", "all") and l.get("status") in _TERMINAL_LOT_STATUSES
            ]
            cleaned_lots = (
                [l for l in raw_lots if not (l.get("lot_key") == "1" and l.get("status") in ("open", "candidate_published"))]
                if len(named_terminal) >= 2
                else raw_lots
            )
            _, round_members = ProjectLifecycleRoundResolver.split_active_round_for(
                members,
                extract_lot_disc=lambda m: extract_explicit_lot_key(
                    ((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else None,
                    None,
                    None,
                ),
            )
            computed = compute_project_stage(round_members, merged_lots=cleaned_lots)
            if computed in ("awarded", "contracted"):
                title_obj = pr.title if isinstance(pr.title, dict) else {}
                stuck.append({
                    "project_id": pid,
                    "stored_stage": pr.stage,
                    "computed_stage": computed,
                    "title": str(title_obj.get("value") or "")[:120],
                })
                if limit and len(stuck) >= limit:
                    return stuck
        if len(proj_rows) < chunk_size:
            break
    return stuck


def find_candidate_dup_award_fact_ids(
    conn: Connection,
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
) -> list[str]:
    """Return notice fact_ids that contain duplicate candidate rows on the same (fact_id, lot_key_norm, winner_name)."""
    excl = sorted(str(s) for s in excluded_sources if str(s).strip())
    excl_clause = "AND source_id <> ALL(:excl)" if excl else ""
    params: dict[str, Any] = {"excl": excl} if excl else {}
    rows = conn.execute(
        text(f"""
            SELECT DISTINCT fact_id
            FROM (
                SELECT fact_id
                FROM dom_award_lines
                WHERE stage = 'candidate'
                  AND is_lead
                  AND winner_name IS NOT NULL
                  {excl_clause}
                GROUP BY fact_id, lot_key_norm, winner_name
                HAVING count(*) > 1
            ) dup
            ORDER BY fact_id ASC
        """),
        params,
    ).scalars().all()
    return [str(r) for r in rows if r]


def find_multilot_award_conservation_violations(
    conn: Connection,
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Keyset-scan active pp_* facts for multi-lot broadcast winners and award_amount conservation drift."""
    from decimal import Decimal, InvalidOperation

    excl = sorted(str(s) for s in excluded_sources if str(s).strip())
    excl_tags = [f"public:{s}" for s in excl]
    violations: list[dict[str, Any]] = []
    last_id = ""
    chunk_size = 500
    while len(violations) < limit:
        rows = conn.execute(
            text("""
                SELECT f.id, v.content
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.object_type = 'tendering.procurement_project'
                  AND f.id COLLATE "C" > :last_id
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                  )
                  AND (:has_excl = false OR NOT (
                      EXISTS (
                          SELECT 1 FROM jsonb_array_elements_text(
                              CASE WHEN jsonb_typeof(v.content->'rights_tags') = 'array'
                                   THEN v.content->'rights_tags' ELSE '[]'::jsonb END
                          ) AS rt(tag)
                          WHERE rt.tag = ANY(CAST(:excl_tags AS text[]))
                      )
                  ))
                ORDER BY f.id COLLATE "C" ASC
                LIMIT :chunk
            """),
            {"last_id": last_id, "has_excl": bool(excl_tags), "excl_tags": excl_tags, "chunk": chunk_size},
        ).all()
        if not rows:
            break
        last_id = str(rows[-1][0])
        for pid, content in rows:
            if not isinstance(content, dict):
                continue
            lots = [l for l in (content.get("lots") or ()) if isinstance(l, dict)]
            non_all_lots = [l for l in lots if str(l.get("lot_key") or "").strip().lower() != "all"]
            if len(lots) < 2:
                continue
            # 1. Check identical multi-winner broadcast signature across >=2 distinct lots.
            if len(non_all_lots) >= 2:
                sig_to_lots: dict[frozenset[tuple[str, str]], list[str]] = defaultdict(list)
                for l in non_all_lots:
                    lk = str(l.get("lot_key") or "1").strip()
                    pairs: set[tuple[str, str]] = set()
                    for w in l.get("winners") or ():
                        if not isinstance(w, dict) or w.get("is_winner") is False:
                            continue
                        b = w.get("bidder") if isinstance(w.get("bidder"), dict) else {}
                        nm = str(b.get("name_raw") or "").strip()
                        p_obj = w.get("price") if isinstance(w.get("price"), dict) else {}
                        pv = str(p_obj.get("value") or "").strip()
                        if nm:
                            pairs.add((nm, pv))
                    if len(pairs) >= 2:
                        sig_to_lots[frozenset(pairs)].append(lk)
                bcast = [lks for lks in sig_to_lots.values() if len(lks) >= 2]
                if bcast:
                    violations.append({"project_id": str(pid), "kind": "broadcast_multi_lot_winners", "lots": bcast[0]})
                    if len(violations) >= limit:
                        break
                    continue
            # 2. Check award_amount conservation across ALL priced CNY lots[] (matching projects.py:_pick_project_award_amount),
            #    and verify any priced lot_key='all' does NOT duplicate the sum of >=2 named non_all lots.
            pp_aw = content.get("award_amount") if isinstance(content.get("award_amount"), dict) else None
            if pp_aw and pp_aw.get("currency", "CNY") == "CNY" and pp_aw.get("value") is not None:
                all_lot_sum = Decimal(0)
                non_all_sum = Decimal(0)
                all_key_val = Decimal(0)
                non_all_priced_cnt = 0
                priced_cnt = 0
                all_win_names: set[str] = set()
                named_win_names: set[str] = set()
                all_cny = True
                for l in lots:
                    la = l.get("award_amount")
                    if not isinstance(la, dict) or la.get("value") is None:
                        continue
                    if la.get("currency", "CNY") != "CNY":
                        all_cny = False
                        break
                    try:
                        dv = Decimal(str(la["value"]))
                    except (InvalidOperation, ValueError):
                        continue
                    if dv > 0:
                        all_lot_sum += dv
                        priced_cnt += 1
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
                            all_key_val += dv
                            all_win_names.update(lot_w)
                        else:
                            non_all_sum += dv
                            non_all_priced_cnt += 1
                            named_win_names.update(lot_w)
                if all_cny and non_all_priced_cnt >= 1 and all_key_val > 0 and non_all_sum > 0:
                    dup_tol = max(Decimal("1.0"), non_all_sum * Decimal("0.01"))
                    has_dup_signal = (
                        non_all_priced_cnt >= 2
                        or not all_win_names
                        or not named_win_names
                        or bool(all_win_names & named_win_names)
                    )
                    if has_dup_signal and abs(all_key_val - non_all_sum) <= dup_tol:
                        violations.append({
                            "project_id": str(pid),
                            "kind": "all_lot_duplicates_named_lots",
                            "all_lot_amount": str(all_key_val),
                            "non_all_lot_sum": str(non_all_sum),
                        })
                        if len(violations) >= limit:
                            break
                        continue
                if all_cny and priced_cnt >= 2:
                    try:
                        pp_val = Decimal(str(pp_aw["value"]))
                    except (InvalidOperation, ValueError):
                        pp_val = Decimal(0)
                    if pp_val > 0 and abs(pp_val - all_lot_sum) > Decimal("1.0"):
                        violations.append({
                            "project_id": str(pid),
                            "kind": "award_amount_conservation",
                            "pp_award_amount": str(pp_val),
                            "lot_sum": str(all_lot_sum),
                        })
                        if len(violations) >= limit:
                            break
    return violations


def find_reopened_or_terminated_winner_leaks(
    conn,
    *,
    excluded_sources: frozenset[str] = frozenset(),
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Detect reopened announced/amended/intent projects or terminated/failed lots leaking winners or award_amount."""
    excl = sorted(excluded_sources) if excluded_sources else []
    excl_sql = "AND NOT (f.source_id = ANY(CAST(:excl AS text[])))" if excl else ""
    params: dict[str, Any] = {"lim": max(1, limit)}
    if excl:
        params["excl"] = excl
    rows = conn.execute(
        text(f"""
            SELECT f.id, v.content->>'stage' AS stage, v.content->'lots' AS lots
            FROM dom_facts f
            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
            WHERE f.info_domain = 'INF-PROC'
              AND f.object_type = 'tendering.procurement_project'
              AND v.content->>'classification' = 'public'
              {excl_sql}
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
              )
              AND (
                  (
                      v.content->>'stage' = 'intent'
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) l
                          WHERE jsonb_array_length(COALESCE(l->'winners', '[]'::jsonb)) > 0
                      )
                  )
                  OR (
                      v.content->>'stage' IN ('announced', 'amended')
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) l
                          WHERE jsonb_array_length(COALESCE(l->'winners', '[]'::jsonb)) > 0
                            AND (
                                COALESCE(l->>'status', '') NOT IN ('awarded', 'contracted')
                                OR (
                                    SELECT count(*)
                                    FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) rl
                                    WHERE COALESCE(rl->>'lot_key', '') <> 'all'
                                ) < 2
                                OR NOT EXISTS (
                                    SELECT 1
                                    FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) ol
                                    WHERE COALESCE(ol->>'lot_key', '') <> 'all'
                                      AND ol->>'status' IN ('open', 'candidate_published')
                                )
                            )
                      )
                  )
                  OR EXISTS (
                      SELECT 1 FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) l
                      WHERE l->>'status' IN ('terminated', 'failed')
                        AND (
                            jsonb_array_length(COALESCE(l->'winners', '[]'::jsonb)) > 0
                            OR (l ? 'award_amount' AND l->'award_amount' IS NOT NULL)
                        )
                  )
              )
            ORDER BY f.id ASC
            LIMIT :lim
        """),
        params,
    ).all()
    return [
        {"project_id": str(r[0]), "stage": str(r[1] or ""), "kind": "reopened_or_terminated_winner_leak"}
        for r in rows
    ]


def find_winner_price_over_award_violations(
    conn,
    *,
    excluded_sources: frozenset[str] = frozenset(),
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Detect single-lot or multi-lot projects where sum(lot.winners[].price) > lot.award_amount * 1.01."""
    from decimal import Decimal, InvalidOperation

    excl = sorted(excluded_sources) if excluded_sources else []
    excl_sql = "AND NOT (f.source_id = ANY(CAST(:excl AS text[])))" if excl else ""
    params: dict[str, Any] = {}
    if excl:
        params["excl"] = excl
    rows = conn.execute(
        text(f"""
            SELECT f.id, v.content->'lots' AS lots
            FROM dom_facts f
            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
            WHERE f.info_domain = 'INF-PROC'
              AND f.object_type = 'tendering.procurement_project'
              AND v.content->>'classification' = 'public'
              AND v.content->>'stage' IN ('awarded', 'contracted')
              {excl_sql}
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
              )
              AND jsonb_array_length(COALESCE(v.content->'lots', '[]'::jsonb)) > 0
        """),
        params,
    ).all()
    violations: list[dict[str, Any]] = []
    for pid, lots in rows:
        for lot in (lots if isinstance(lots, list) else ()):
            if not isinstance(lot, dict):
                continue
            aw = lot.get("award_amount")
            wins = lot.get("winners")
            if not isinstance(aw, dict) or aw.get("currency") != "CNY" or not isinstance(wins, list) or not wins:
                continue
            try:
                aw_val = Decimal(str(aw["value"]))
            except (InvalidOperation, KeyError, TypeError):
                continue
            if aw_val <= 0:
                continue
            w_sum = Decimal(0)
            w_priced = 0
            for w in wins:
                if not isinstance(w, dict):
                    continue
                pr = w.get("price")
                if not isinstance(pr, dict) or pr.get("currency") != "CNY":
                    continue
                if w.get("price_kind") not in (None, "", "total"):
                    continue
                try:
                    wv = Decimal(str(pr["value"]))
                except (InvalidOperation, KeyError, TypeError):
                    continue
                if wv > 0:
                    w_sum += wv
                    w_priced += 1
            if w_priced >= 1 and w_sum > aw_val * Decimal("1.01") + Decimal("1.0"):
                violations.append({
                    "project_id": str(pid),
                    "lot_key": str(lot.get("lot_key") or ""),
                    "lot_award_amount": str(aw_val),
                    "winner_price_sum": str(w_sum),
                })
                if len(violations) >= limit:
                    return violations
    return violations


def find_project_stage_award_line_conflicts(
    conn: Connection,
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Return active pp_ projects whose stage contradicts active dom_award_lines rows."""
    excl = sorted(str(s) for s in excluded_sources if str(s).strip())
    al_excl = "AND al.source_id <> ALL(:excl)" if excl else ""
    pp_rights_excl = """AND NOT EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements_text(v.rights_tags) AS rt(tag)
                  WHERE rt.tag = ANY(CAST(:excl_tags AS text[]))
              )""" if excl else ""
    params: dict[str, Any] = {"lim": max(1, int(limit))}
    if excl:
        params["excl"] = excl
        params["excl_tags"] = [f"public:{s}" for s in excl]
    rows = conn.execute(
        text(f"""
            WITH al_agg AS (
                SELECT al.project_id,
                       count(*) FILTER (WHERE al.stage IN ('award', 'contract')) AS ac_cnt,
                       count(*) FILTER (WHERE al.stage = 'other' AND al.notice_type IN ('termination', 'failure')) AS term_cnt,
                       count(*) FILTER (WHERE al.stage IN ('tender', 'candidate')) AS tc_cnt,
                       count(*) FILTER (WHERE al.stage = 'other' AND al.notice_type = 'amendment') AS amend_cnt,
                       count(*) FILTER (WHERE al.stage = 'other' AND al.notice_type NOT IN ('termination', 'failure')) AS non_term_other
                FROM dom_award_lines al
                WHERE al.is_project_active = true
                  AND al.project_id IS NOT NULL
                  {al_excl}
                GROUP BY al.project_id
                HAVING count(*) > 0
            )
            SELECT f.id, v.content->>'stage' AS pp_stage, a.ac_cnt, a.term_cnt, a.tc_cnt, a.amend_cnt, a.non_term_other
            FROM dom_facts f
            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
            JOIN al_agg a ON a.project_id = f.id
            WHERE f.info_domain = 'INF-PROC'
              AND f.object_type = 'tendering.procurement_project'
              {pp_rights_excl}
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
              )
              AND (
                  (v.content->>'stage' IN ('awarded', 'contracted') AND a.ac_cnt = 0 AND (a.term_cnt > 0 OR a.amend_cnt = 0))
                  OR (v.content->>'stage' IN ('terminated', 'failed') AND (a.ac_cnt > 0 OR a.tc_cnt > 0))
                  OR (v.content->>'stage' = 'intent' AND a.ac_cnt > 0)
                  OR (
                      v.content->>'stage' IN ('announced', 'amended', 'candidate_published')
                      AND a.ac_cnt > 0
                      AND (
                          jsonb_array_length(COALESCE(v.content->'lots', '[]'::jsonb)) = 0
                          OR (
                              a.tc_cnt = 0
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM jsonb_array_elements(COALESCE(v.content->'lots', '[]'::jsonb)) l
                                  WHERE l->>'status' IN ('open', 'candidate_published')
                              )
                          )
                      )
                  )
                  OR (v.content->>'stage' IN ('announced', 'amended', 'intent', 'candidate_published') AND a.term_cnt > 0 AND a.ac_cnt = 0 AND a.tc_cnt = 0 AND a.non_term_other = 0)
              )
            ORDER BY f.id
            LIMIT :lim
        """),
        params,
    ).all()
    return [
        {
            "project_id": str(r[0]),
            "pp_stage": str(r[1] or ""),
            "award_contract_cnt": int(r[2] or 0),
            "terminal_cnt": int(r[3] or 0),
            "tender_cand_cnt": int(r[4] or 0),
            "amendment_cnt": int(r[5] or 0),
            "non_term_other_cnt": int(r[6] or 0),
        }
        for r in rows
    ]


def find_cross_notice_mirror_award_duplicates(
    conn: Connection,
    *,
    excluded_sources: AbstractSet[str] = frozenset(),
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return active stage='award' projects with identical multi-winner/multi-amount lead signatures across distinct fact_ids."""
    excl = sorted(str(s) for s in excluded_sources if str(s).strip())
    al_excl = "AND al.source_id <> ALL(:excl)" if excl else ""
    params: dict[str, Any] = {"lim": max(1, int(limit))}
    if excl:
        params["excl"] = excl
    rows = conn.execute(
        text(f"""
            WITH per_fact_lot AS (
                SELECT COALESCE(al.project_id, al.cluster_id) AS scope_id,
                       min(al.project_id) AS project_id,
                       min(al.cluster_id) AS cluster_id,
                       al.fact_id,
                       al.lot_key_norm,
                       string_agg(
                           al.winner_name || '=' || to_char(round(al.effective_amount_cny, 2), 'FM9999999999999990.00'),
                           '|' ORDER BY al.winner_name, round(al.effective_amount_cny, 2)
                       ) AS sig
                FROM dom_award_lines al
                WHERE al.is_project_active = true
                  AND al.stage = 'award'
                  AND al.is_lead = true
                  AND al.winner_name IS NOT NULL AND al.winner_name <> ''
                  AND al.effective_amount_cny IS NOT NULL AND al.effective_amount_cny > 0
                  {al_excl}
                GROUP BY COALESCE(al.project_id, al.cluster_id), al.fact_id, al.lot_key_norm
                HAVING count(*) >= 2
                   AND count(DISTINCT (al.winner_name, round(al.effective_amount_cny, 2))) >= 2
            )
            SELECT scope_id,
                   min(project_id) AS project_id,
                   min(cluster_id) AS cluster_id,
                   sig,
                   count(DISTINCT fact_id)::bigint AS fid_cnt,
                   array_agg(DISTINCT lot_key_norm ORDER BY lot_key_norm) AS lot_keys
            FROM per_fact_lot
            GROUP BY scope_id, sig
            HAVING count(DISTINCT fact_id) > 1
            ORDER BY scope_id
            LIMIT :lim
        """),
        params,
    ).all()
    return [
        {
            "scope_id": str(r[0]),
            "project_id": str(r[1]) if r[1] is not None else None,
            "cluster_id": str(r[2]) if r[2] is not None else None,
            "sig": str(r[3]),
            "fid_cnt": int(r[4] or 0),
            "lot_keys": list(r[5] or ()),
        }
        for r in rows
    ]
