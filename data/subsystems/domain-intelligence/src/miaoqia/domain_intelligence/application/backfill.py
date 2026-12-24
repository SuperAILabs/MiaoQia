"""显式目标的本地项目补物化；不重放consumer inbox或改写Notice历史。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
import re

from sqlalchemy import text

from miaoqia.contracts import models
from miaoqia.kernel import ids
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    ProjectCodeEntropyAndCoherencePolicy,
    classify_project_scope,
    dice_3gram,
    extract_subproject_or_lot_token,
    is_batch_serial_project_code,
    is_ndrc_approval_code,
    normalize_core_title,
    normalize_project_code,
)

from .source import validate_source
from ..domain.clustering import (
    _SHORT_LOT_RE,
    _TITLE_CODE_RE,
    region_compatible,
)
from ..domain.lifecycle import REBID_TITLE_RE as _REBID_MARK_RE
from ..domain.notice_projection import effective_region_code, extract_search_metadata_fields
from ..domain.versions import META
from .award_line_sync import AwardLineProjectSyncService
from .clusters import _emit_fact_upserted_outbox
from .current_notices import upsert_proc_notice_current
from .facts import fact_version
from .projects import (
    RULE,
    _active_round_members_for,
    _build_project_body,
    _effective_buyer_opt,
    _emit,
    _is_project_compatible_for_stitch,
    _is_public_only_project,
    _member_order_dt,
    _next_unused_resolution_rule,
    _no_conflicting_uscc,
    _selected_title_member,
    _sync_notices_current_project,
    _synth_project_members,
    _valid_project_code_obj,
    _write_project,
    aggregate_notice,
    lock_identities,
    retract_or_shrink_project,
)


def backfill(database, extractions, notice_ids):
    """单个有界批次原子执行。服务调用上下文由本地装配提供；任一目标无效则全部回滚。"""
    selected = sorted(set(notice_ids))
    if not 1 <= len(notice_ids) <= 100 or any(not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", n) for n in selected):
        raise ValueError("必须显式指定1–100个有效ntc_公告标识")
    with database.tx() as conn:
        rows = []
        for notice_id in selected:
            row = conn.execute(text("SELECT source_id,source_key,ordinal,info_domain,object_type FROM dom_facts WHERE id=:n"),
                               {"n": notice_id}).first()
            if row is None or row.info_domain != "INF-PROC" or row.object_type != "tendering.notice":
                raise ValueError(f"目标不是已物化INF-PROC公告：{notice_id}")
            rows.append((notice_id, row))
        # 与正常物化相同的锁层次；先锁全部来源，再按稳定顺序锁全部项目，避免批次交叉死锁。
        for key in sorted({f"{r.info_domain}|{r.source_id}|{r.source_key}" for _, r in rows}):
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})
        pending, results = [], []
        for notice_id, row in rows:
            notice = fact_version(conn, notice_id)  # 持来源锁后固定当前版本
            models.Notice.model_validate(notice)
            existing = conn.execute(text("SELECT status,project_id FROM dom_notice_links WHERE notice_id=:n AND notice_version=:v"),
                                    {"n": notice_id, "v": notice["version"]}).first()
            if existing:
                results.append({"notice_id": notice_id, "notice_version": notice["version"],
                                "action": "unchanged", "status": existing.status, "project_id": existing.project_id})
                continue
            revision = extractions.revision(notice["revision_ref"])
            validate_source(notice, row, revision)
            pending.append((notice, revision))
        lock_identities(conn, *(revision for _, revision in pending))
        for notice, revision in pending:
            aggregate_notice(conn, revision, notice)
            status, project_id = conn.execute(text("SELECT status,project_id FROM dom_notice_links WHERE notice_id=:n AND notice_version=:v"),
                                             {"n": notice["id"], "v": notice["version"]}).one()
            results.append({"notice_id": notice["id"], "notice_version": notice["version"],
                            "action": "processed", "status": status, "project_id": project_id})
        return sorted(results, key=lambda r: r["notice_id"])


def _repair_confirmed_current_links(
    database,
    extractions,
    *,
    batch_size: int = 250,
    after: str = "",
) -> int:
    """Repair notices confirmed in link tables whose dom_proc_notices_current.project_id is still NULL."""
    repaired = 0
    cursor = after
    while True:
        with database.tx() as conn:
            rows = conn.execute(
                text("""
                    SELECT f.id,
                           COALESCE(
                               (
                                   SELECT nl.project_id FROM dom_notice_links nl
                                   WHERE nl.notice_id = f.id AND nl.status = 'confirmed' AND nl.project_id IS NOT NULL
                                   ORDER BY nl.notice_version DESC LIMIT 1
                               ),
                               (
                                   SELECT nlr.project_id FROM dom_notice_link_resolutions nlr
                                   WHERE nlr.notice_id = f.id AND nlr.status = 'confirmed' AND nlr.project_id IS NOT NULL
                                   ORDER BY nlr.recorded_at DESC LIMIT 1
                               )
                           ) AS confirmed_pid
                    FROM dom_facts f
                    JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id COLLATE "C" > :after
                      AND cur.project_id IS NULL
                      AND (
                          EXISTS (
                              SELECT 1 FROM dom_notice_links nl
                              WHERE nl.notice_id = f.id AND nl.status = 'confirmed' AND nl.project_id IS NOT NULL
                          )
                          OR EXISTS (
                              SELECT 1 FROM dom_notice_link_resolutions nlr
                              WHERE nlr.notice_id = f.id AND nlr.status = 'confirmed' AND nlr.project_id IS NOT NULL
                          )
                      )
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "lim": batch_size},
            ).all()
        if not rows:
            break
        cursor = rows[-1].id
        for nid, confirmed_pid in rows:
            if not confirmed_pid:
                continue
            with database.tx() as conn:
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + confirmed_pid})
                prev = fact_version(conn, confirmed_pid)
                if prev is not None and conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                    {"p": confirmed_pid, "v": prev["version"]},
                ).scalar_one_or_none() is not None:
                    prev = None
                in_confirmed_deps = False
                if prev is not None:
                    in_confirmed_deps = conn.execute(
                        text("""
                            SELECT 1 FROM dom_project_dependencies
                            WHERE project_id = :p AND project_version = :v AND notice_id = :n
                            LIMIT 1
                        """),
                        {"p": confirmed_pid, "v": prev["version"], "n": nid},
                    ).first() is not None
                if in_confirmed_deps and prev is not None:
                    members = conn.execute(
                        text("""
                            SELECT v.content FROM dom_project_dependencies d
                            JOIN dom_facts mf ON mf.id = d.notice_id
                            JOIN dom_fact_versions v ON v.fact_id = d.notice_id AND v.version = mf.current_version
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = d.notice_id
                            WHERE d.project_id = :p AND d.project_version = :v
                              AND (cur.fact_id IS NULL OR cur.project_id = :p)
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                              )
                        """),
                        {"p": confirmed_pid, "v": prev["version"]},
                    ).scalars().all()
                    _sync_notices_current_project(conn, confirmed_pid, prev, members=members)
                    _emit_fact_upserted_outbox(conn, [nid])
                    conn.execute(
                        text("""
                            UPDATE dom_notice_canonical_keys
                            SET project_id = :pid, updated_at = now()
                            WHERE fact_id = :fid AND project_id IS NULL
                        """),
                        {"pid": confirmed_pid, "fid": nid},
                    )
                    repaired += 1
                    continue

                other_pid = conn.execute(
                    text("""
                        SELECT d.project_id FROM dom_project_dependencies d
                        JOIN dom_facts pf ON pf.id = d.project_id AND pf.current_version = d.project_version
                        WHERE d.notice_id = :n
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        LIMIT 1
                    """),
                    {"n": nid},
                ).scalar_one_or_none()
                if other_pid:
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + other_pid})
                    other_prev = fact_version(conn, other_pid)
                    if other_prev is not None:
                        other_members = conn.execute(
                            text("""
                                SELECT v.content FROM dom_project_dependencies d
                                JOIN dom_facts mf ON mf.id = d.notice_id
                                JOIN dom_fact_versions v ON v.fact_id = d.notice_id AND v.version = mf.current_version
                                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = d.notice_id
                                WHERE d.project_id = :p AND d.project_version = :v
                                  AND (cur.fact_id IS NULL OR cur.project_id = :p)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_fact_retractions fr
                                      WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                                  )
                            """),
                            {"p": other_pid, "v": other_prev["version"]},
                        ).scalars().all()
                        _sync_notices_current_project(conn, other_pid, other_prev, members=other_members)
                        _emit_fact_upserted_outbox(conn, [nid])
                        conn.execute(
                            text("""
                                UPDATE dom_notice_canonical_keys
                                SET project_id = :pid, updated_at = now()
                                WHERE fact_id = :fid AND project_id IS NULL
                            """),
                            {"pid": other_pid, "fid": nid},
                        )
                        repaired += 1
                        continue

                if prev is None:
                    continue
                proj_row = conn.execute(text("SELECT source_id, source_key FROM dom_facts WHERE id = :p"), {"p": confirmed_pid}).first()
                notice = fact_version(conn, nid)
                if proj_row is None or notice is None:
                    continue
                rev = extractions.revision(notice["revision_ref"])
                if rev is None:
                    continue
                n_title = ((notice.get("title") or {}).get("value") or "").strip()
                n_raw_code = (notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value")
                n_code_norm, _, n_sub_tok, _ = normalize_project_code(n_raw_code)
                n_scope = classify_project_scope(n_title)
                n_sub = n_sub_tok or extract_subproject_or_lot_token(n_code_norm, n_title)
                if not (
                    _no_conflicting_uscc(conn, confirmed_pid, notice)
                    and _is_project_compatible_for_stitch(
                        prev,
                        notice,
                        notice_scope=n_scope,
                        notice_sub=n_sub,
                        max_days=365.0,
                        allow_cross_source_public=True,
                    )
                ):
                    continue
                members = conn.execute(
                    text("""
                        SELECT v.content FROM dom_project_dependencies d
                        JOIN dom_facts mf ON mf.id = d.notice_id
                        JOIN dom_fact_versions v ON v.fact_id = d.notice_id AND v.version = mf.current_version
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = d.notice_id
                        WHERE d.project_id = :p AND d.project_version = :v
                          AND (cur.fact_id IS NULL OR cur.project_id = :p)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                          )
                    """),
                    {"p": confirmed_pid, "v": prev["version"]},
                ).scalars().all()
                members = [m for m in members if m["id"] != notice["id"]] + [notice]
                written = _write_project(conn, rev, notice, confirmed_pid, members, prev, proj_row.source_id, proj_row.source_key)
                active = written or prev
                _sync_notices_current_project(conn, confirmed_pid, active, members=members)
                _emit_fact_upserted_outbox(conn, [nid])
                conn.execute(
                    text("""
                        UPDATE dom_notice_canonical_keys
                        SET project_id = :pid, updated_at = now()
                        WHERE fact_id = :fid AND project_id IS NULL
                    """),
                    {"pid": confirmed_pid, "fid": nid},
                )
                repaired += 1
    return repaired


def relink_pending_notices(
    database,
    extractions,
    *,
    batch_size: int = 250,
    limit: int = 0,
    after: str = "",
    force_recheck: bool = False,
    mint_singleton_optional_buyer: bool = False,
) -> dict:
    """Re-evaluate pending/unlinked notices under current RULE using append-only dom_notice_link_resolutions."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid ntc_ id")

    repaired_current_links = _repair_confirmed_current_links(
        database, extractions, batch_size=batch_size, after=after,
    )
    scanned = 0
    processed = 0
    confirmed = 0
    by_status: dict[str, int] = {}
    project_ids: set[str] = set()
    cursor = after

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        with database.tx() as conn:
            candidates = conn.execute(
                text("""
                    SELECT f.id, f.current_version, f.source_id, f.source_key,
                           f.ordinal, f.info_domain, f.object_type,
                           v.content->>'revision_ref' AS revision_ref
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id COLLATE "C" > :after
                      AND NOT (
                          (cur.fact_id IS NULL OR cur.project_id IS NOT NULL)
                          AND EXISTS (
                              SELECT 1 FROM dom_notice_links nl
                              WHERE nl.notice_id = f.id AND nl.status = 'confirmed'
                          )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_notice_link_resolutions nlr
                          WHERE nlr.notice_id = f.id
                            AND (
                                (
                                    nlr.status = 'confirmed'
                                    AND (cur.fact_id IS NULL OR cur.project_id IS NOT NULL)
                                )
                                OR (
                                    NOT :force_recheck
                                    AND nlr.notice_version = f.current_version
                                    AND nlr.rule_version = :rule
                                )
                            )
                      )
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "rule": RULE, "force_recheck": force_recheck, "lim": fetch},
            ).all()
        if not candidates:
            break

        scanned += len(candidates)
        cursor = candidates[-1].id
        revisions: dict[str, object] = {}
        for row in candidates:
            rev = extractions.revision(row.revision_ref)
            if rev is None:
                raise LookupError(f"当前事实的解析修订不存在：{row.revision_ref}")
            revisions[row.id] = rev

        with database.tx() as conn:
            for key in sorted({f"{r.info_domain}|{r.source_id}|{r.source_key}" for r in candidates}):
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})
            pending: list[tuple[dict, object]] = []
            for row in candidates:
                nid = row.id
                notice = fact_version(conn, nid)
                already = conn.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM dom_notice_links nl
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = nl.notice_id
                            WHERE nl.notice_id = :n AND nl.status = 'confirmed'
                              AND (cur.fact_id IS NULL OR cur.project_id IS NOT NULL)
                            UNION ALL
                            SELECT 1 FROM dom_notice_link_resolutions nlr
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = nlr.notice_id
                            WHERE nlr.notice_id = :n
                              AND (
                                  (nlr.status = 'confirmed' AND (cur.fact_id IS NULL OR cur.project_id IS NOT NULL))
                                  OR (NOT :force_recheck AND nlr.notice_version = :v AND nlr.rule_version = :rule)
                              )
                        )
                    """),
                    {"n": nid, "v": notice["version"], "rule": RULE, "force_recheck": force_recheck},
                ).scalar_one()
                if already:
                    continue
                models.Notice.model_validate(notice)
                rev = revisions.get(nid) if notice["revision_ref"] == row.revision_ref else extractions.revision(notice["revision_ref"])
                validate_source(notice, row, rev)
                pending.append((notice, rev))

            pending.sort(key=lambda pair: (0 if _effective_buyer_opt(pair[0]) is not None else 1, pair[0]["id"]))
            lock_identities(conn, *(rev for _, rev in pending))
            newly_confirmed_fids: list[str] = []
            for notice, rev in pending:
                already_in_tx = conn.execute(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM dom_notice_links nl
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = nl.notice_id
                            WHERE nl.notice_id = :n AND nl.status = 'confirmed'
                              AND (cur.fact_id IS NULL OR cur.project_id IS NOT NULL)
                            UNION ALL
                            SELECT 1 FROM dom_notice_link_resolutions nlr
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = nlr.notice_id
                            WHERE nlr.notice_id = :n AND nlr.status = 'confirmed'
                              AND (cur.fact_id IS NULL OR cur.project_id IS NOT NULL)
                        )
                    """),
                    {"n": notice["id"]},
                ).scalar_one()
                eff_rule = _next_unused_resolution_rule(conn, notice["id"], notice["version"], RULE) if not already_in_tx else RULE
                if not already_in_tx:
                    aggregate_notice(
                        conn,
                        rev,
                        notice,
                        resolution_rule=eff_rule,
                        allow_singleton_optional_buyer=mint_singleton_optional_buyer,
                    )
                res_row = conn.execute(
                    text("""
                        SELECT status, project_id FROM dom_notice_link_resolutions
                        WHERE notice_id = :n AND notice_version = :v
                        ORDER BY (status = 'confirmed') DESC, (rule_version = :rule) DESC, recorded_at DESC
                        LIMIT 1
                    """),
                    {"n": notice["id"], "v": notice["version"], "rule": eff_rule},
                ).first()
                if res_row is not None:
                    processed += 1
                    st, pid = res_row
                    by_status[st] = by_status.get(st, 0) + 1
                    if st == "confirmed" and pid:
                        confirmed += 1
                        project_ids.add(pid)
                        if not already_in_tx:
                            newly_confirmed_fids.append(notice["id"])
            if newly_confirmed_fids:
                _emit_fact_upserted_outbox(conn, newly_confirmed_fids)

    return {
        "rule": RULE,
        "force_recheck": force_recheck,
        "mint_singleton_optional_buyer": mint_singleton_optional_buyer,
        "repaired_current_links": repaired_current_links,
        "scanned": scanned,
        "processed": processed,
        "confirmed": confirmed,
        "distinct_projects_touched": len(project_ids),
        "by_status": by_status,
        "last_notice_id": cursor,
    }


def refresh_current_notices(
    database,
    *,
    batch_size: int = 500,
    limit: int = 0,
    after: str = "",
    categories: list[str] | tuple[str, ...] | None = None,
    fact_ids: Sequence[str] | None = None,
    emit_search_refresh: bool = False,
) -> dict:
    """Re-project existing dom_proc_notices_current rows from current dom_fact_versions zero-token."""
    if not 1 <= batch_size <= 2000:
        raise ValueError("batch_size must be in 1..2000")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid ntc_ id")
    norm_cats = [str(c).strip() for c in (categories or ()) if str(c).strip()]
    target_fids: list[str] | None = None
    if fact_ids is not None:
        target_fids = sorted({str(fid).strip() for fid in fact_ids if str(fid).strip()})
        if any(not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", fid) for fid in target_fids):
            raise ValueError("fact_ids must contain valid ntc_ ids")
        if not target_fids:
            out = {"scanned": 0, "updated": 0, "last_notice_id": ""}
            if emit_search_refresh:
                out["search_refreshed"] = 0
            return out

    scanned = 0
    updated = 0
    purged_retracted = 0
    search_refreshed = 0
    cursor = after

    cat_join = "JOIN dom_proc_notices_current c ON c.fact_id = f.id" if norm_cats else ""
    cat_where = "AND c.categories && CAST(:categories AS text[])" if norm_cats else ""
    fid_where = "AND f.id = ANY(:target_fids)" if target_fids is not None else ""

    if not after and not norm_cats and target_fids is None:
        with database.tx() as conn:
            del_res = conn.execute(
                text("""
                    DELETE FROM dom_proc_notices_current cur
                    USING dom_facts f, dom_fact_retractions fr
                    WHERE cur.fact_id = f.id
                      AND fr.fact_id = f.id
                      AND fr.fact_version >= f.current_version
                """)
            )
            purged_retracted = int(del_res.rowcount or 0)

    def _proj_sig(r) -> tuple:
        return (
            r.method,
            r.procurement_category,
            tuple(r.categories or ()),
            r.region_code,
            r.budget_cny,
            r.award_amount_cny,
            r.candidate_rank1_amount_cny,
            r.bid_submission_at,
            r.project_id,
            r.project_stage,
        )

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        params: dict[str, object] = {"after": cursor, "lim": fetch}
        if norm_cats:
            params["categories"] = norm_cats
        if target_fids is not None:
            params["target_fids"] = target_fids
        with database.tx() as conn:
            rows = conn.execute(
                text(f"""
                    SELECT f.id, f.source_id, f.source_key, v.content
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    {cat_join}
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                      AND f.id COLLATE "C" > :after
                      {cat_where}
                      {fid_where}
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                params,
            ).all()
            if not rows:
                break
            batch_ids = [str(r.id) for r in rows]
            before_sigs: dict[str, tuple] = {}
            if emit_search_refresh:
                before_sigs = {
                    str(sr.fact_id): _proj_sig(sr)
                    for sr in conn.execute(
                        text("""
                            SELECT fact_id, method, procurement_category, categories, region_code,
                                   budget_cny, award_amount_cny, candidate_rank1_amount_cny, bid_submission_at,
                                   project_id, project_stage
                            FROM dom_proc_notices_current
                            WHERE fact_id = ANY(:fids)
                        """),
                        {"fids": batch_ids},
                    ).all()
                }
            for row in rows:
                upsert_proc_notice_current(conn, row.content, source_id=row.source_id, source_key=row.source_key, force=True)
                updated += 1
            if emit_search_refresh:
                after_sigs = {
                    str(sr.fact_id): _proj_sig(sr)
                    for sr in conn.execute(
                        text("""
                            SELECT fact_id, method, procurement_category, categories, region_code,
                                   budget_cny, award_amount_cny, candidate_rank1_amount_cny, bid_submission_at,
                                   project_id, project_stage
                            FROM dom_proc_notices_current
                            WHERE fact_id = ANY(:fids)
                        """),
                        {"fids": batch_ids},
                    ).all()
                }
                changed_fids = [fid for fid in batch_ids if before_sigs.get(fid) != after_sigs.get(fid)]
                if changed_fids:
                    search_refreshed += _emit_fact_upserted_outbox(conn, changed_fids)
        scanned += len(rows)
        cursor = rows[-1].id

    out = {
        "scanned": scanned,
        "updated": updated,
        "last_notice_id": cursor,
    }
    if purged_retracted:
        out["purged_retracted"] = purged_retracted
    if emit_search_refresh:
        out["search_refreshed"] = search_refreshed
    return out


def _sorted_project_members(members: list[dict]) -> list[dict]:
    return sorted(
        {m["id"]: m for m in members}.values(),
        key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
    )


def _project_needs_refresh(prev: dict, members: list[dict], project_id: str) -> tuple[bool, dict | None]:
    if not members:
        return False, None
    ordered = _sorted_project_members(members)
    synth_members = _synth_project_members(ordered)
    _, round_members = _active_round_members_for(synth_members)
    selected = _selected_title_member(round_members)
    rev_holder = selected if isinstance(selected.get("revision_ref"), str) else next(
        (m for m in synth_members if isinstance(m.get("revision_ref"), str)),
        None,
    )
    if rev_holder is None:
        return False, None
    new_body = _build_project_body(synth_members, project_id, prev=prev)
    if not (
        isinstance((new_body.get("title") or {}).get("value"), str)
        and (isinstance(new_body.get("buyer"), dict) or not isinstance(prev.get("buyer"), dict))
    ):
        return False, None
    old_body = {k: v for k, v in prev.items() if k not in META}
    new_rights = sorted({tag for n in synth_members for tag in (n.get("rights_tags") or ()) if isinstance(tag, str)})
    old_rights = sorted(t for t in (prev.get("rights_tags") or ()) if isinstance(t, str))
    return (new_body != old_body) or (new_rights != old_rights), rev_holder


def refresh_projects(
    database,
    extractions,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    project_ids: Sequence[str] | None = None,
) -> dict:
    """Re-evaluate existing pp_ stage/main-title/member-versions under current RULE without LLM calls."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"pp_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid pp_ id")
    target_pids: list[str] | None = None
    if project_ids is not None:
        target_pids = sorted({str(pid).strip() for pid in project_ids if str(pid).strip()})
        if any(not re.fullmatch(r"pp_[0-9A-HJKMNP-TV-Z]{26}", pid) for pid in target_pids):
            raise ValueError("project_ids must contain valid pp_ ids")
        if not target_pids:
            return {
                "rule": RULE,
                "scanned": 0,
                "updated": 0,
                "stage_changed": 0,
                "last_project_id": "",
            }

    scanned = 0
    updated = 0
    stage_changed = 0
    cursor = after
    pid_where = "AND f.id = ANY(:target_pids)" if target_pids is not None else ""

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        query_params: dict[str, object] = {"after": cursor, "lim": fetch}
        if target_pids is not None:
            query_params["target_pids"] = target_pids
        with database.tx() as conn:
            proj_rows = conn.execute(
                text(f"""
                    SELECT f.id, f.current_version, f.source_id, f.source_key, v.content
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.procurement_project'
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                      AND f.id COLLATE "C" > :after
                      {pid_where}
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                query_params,
            ).all()
            if not proj_rows:
                break
            pids = [r.id for r in proj_rows]
            dep_rows = conn.execute(
                text("""
                    SELECT cur.project_id, cur.project_stage, mv.content AS member_content,
                           cur.published_at_source, cur.published_at AS cur_published_at,
                           COALESCE(m.is_content_dup, false) AS is_content_dup,
                           COALESCE(k.source_tier, 3) AS source_tier,
                           cur.source_id AS cur_source_id,
                           cur.first_observed_at AS cur_observed_at
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts mf ON mf.id = cur.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                    LEFT JOIN dom_project_cluster_members m ON m.fact_id = cur.fact_id
                    LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = cur.fact_id
                    WHERE cur.project_id = ANY(:pids)
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                      )
                """),
                {"pids": pids},
            ).all()

        scanned += len(proj_rows)
        cursor = proj_rows[-1].id

        members_by_pid: dict[str, list[dict]] = {}
        cur_stages_by_pid: dict[str, set[str | None]] = {}
        for dep in dep_rows:
            cur_stages_by_pid.setdefault(dep.project_id, set()).add(dep.project_stage)
            mc = dep.member_content
            if isinstance(mc, dict):
                extras: dict[str, object] = {
                    "_is_content_dup": bool(dep.is_content_dup),
                    "_source_tier": int(dep.source_tier or 3),
                    "_source_id": str(dep.cur_source_id or ""),
                }
                if dep.cur_observed_at is not None:
                    odt = dep.cur_observed_at
                    if isinstance(odt, datetime):
                        if odt.tzinfo is None:
                            odt = odt.replace(tzinfo=timezone.utc)
                        extras["_observed_at"] = odt.isoformat()
                    else:
                        extras["_observed_at"] = str(odt)
                if (
                    dep.published_at_source == "portal_list"
                    and isinstance(dep.cur_published_at, datetime)
                ):
                    pdt = dep.cur_published_at
                    if pdt.tzinfo is None:
                        pdt = pdt.replace(tzinfo=timezone.utc)
                    extras["_portal_published_at"] = pdt.isoformat()
                mc = {**mc, **extras}
            members_by_pid.setdefault(dep.project_id, []).append(mc)

        candidates = []
        stage_drift_only = []
        ref_ids: set[str] = set()
        for row in proj_rows:
            changed, selected = _project_needs_refresh(row.content, members_by_pid.get(row.id, []), row.id)
            if changed and selected is not None:
                candidates.append(row)
                ref_ids.add(selected["revision_ref"])
            elif isinstance(row.content, dict) and row.content.get("stage"):
                c_stages = cur_stages_by_pid.get(row.id, set())
                if c_stages and c_stages != {row.content.get("stage")}:
                    stage_drift_only.append(row)
        if stage_drift_only:
            with database.tx() as conn:
                for drow in sorted(stage_drift_only, key=lambda r: r.id):
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + drow.id})
                    _sync_notices_current_project(conn, drow.id, drow.content, members=members_by_pid.get(drow.id, []))
        if not candidates:
            continue

        revisions: dict[str, object] = {}
        for ref_id in sorted(ref_ids):
            rev = extractions.revision(ref_id)
            if rev is not None:
                revisions[ref_id] = rev

        with database.tx() as conn:
            for s_key in sorted({r.source_key for r in candidates}):
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp:" + s_key})
            for row in sorted(candidates, key=lambda r: r.id):
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + row.id})
                prev = fact_version(conn, row.id)
                if prev is None:
                    continue
                if conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                    {"p": row.id, "v": prev["version"]},
                ).scalar_one_or_none() is not None:
                    continue
                members_raw = conn.execute(
                    text("""
                        SELECT mv.content, cur.published_at_source, cur.published_at AS cur_published_at,
                               COALESCE(m.is_content_dup, false) AS is_content_dup,
                               COALESCE(k.source_tier, 3) AS source_tier,
                               cur.source_id AS cur_source_id,
                               cur.first_observed_at AS cur_observed_at
                        FROM dom_proc_notices_current cur
                        JOIN dom_facts mf ON mf.id = cur.fact_id
                        JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                        LEFT JOIN dom_project_cluster_members m ON m.fact_id = cur.fact_id
                        LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = cur.fact_id
                        WHERE cur.project_id = :pid
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                          )
                    """),
                    {"pid": row.id},
                ).all()
                members_now: list[dict] = []
                for mr in members_raw:
                    mc = mr.content
                    if isinstance(mc, dict):
                        extras = {
                            "_is_content_dup": bool(mr.is_content_dup),
                            "_source_tier": int(mr.source_tier or 3),
                            "_source_id": str(mr.cur_source_id or ""),
                        }
                        if mr.cur_observed_at is not None:
                            odt = mr.cur_observed_at
                            if isinstance(odt, datetime):
                                if odt.tzinfo is None:
                                    odt = odt.replace(tzinfo=timezone.utc)
                                extras["_observed_at"] = odt.isoformat()
                            else:
                                extras["_observed_at"] = str(odt)
                        if (
                            mr.published_at_source == "portal_list"
                            and isinstance(mr.cur_published_at, datetime)
                        ):
                            pdt = mr.cur_published_at
                            if pdt.tzinfo is None:
                                pdt = pdt.replace(tzinfo=timezone.utc)
                            extras["_portal_published_at"] = pdt.isoformat()
                        mc = {**mc, **extras}
                    members_now.append(mc)
                changed, selected = _project_needs_refresh(prev, members_now, row.id)
                if not changed or selected is None:
                    continue
                rev = revisions.get(selected["revision_ref"])
                if rev is None:
                    continue
                project = _write_project(
                    conn, rev, selected, row.id, members_now, prev, row.source_id, row.source_key,
                )
                active_project = project or prev
                if active_project:
                    _sync_notices_current_project(conn, row.id, active_project, members=members_now)
                if project:
                    updated += 1
                    if prev.get("stage") != project["stage"]:
                        stage_changed += 1
                        _emit(
                            conn, "project.stage_changed", selected, row.id, project["rights_tags"],
                            **{"from": prev.get("stage"), "to": project["stage"]},
                        )

    return {
        "rule": RULE,
        "scanned": scanned,
        "updated": updated,
        "stage_changed": stage_changed,
        "last_project_id": cursor,
    }


def _is_same_project_for_consolidation(
    target_prev: dict,
    nc: dict,
    *,
    notice_core_title: str | None,
    match_rule: str | None,
) -> bool:
    """Require same-project identity or high core-title similarity before consolidating cluster splits."""
    t_title = ((target_prev.get("title") or {}).get("value") or "").strip()
    n_title = ((nc.get("title") or {}).get("value") or "").strip()
    t_raw_code = ((target_prev.get("project_code") or {}).get("value") or (target_prev.get("notice_code") or {}).get("value") or "").strip()
    n_raw_code = ((nc.get("project_code") or {}).get("value") or (nc.get("notice_code") or {}).get("value") or "").strip()
    t_cn, t_cb, _, t_he = normalize_project_code(t_raw_code)
    n_cn, n_cb, _, n_he = normalize_project_code(n_raw_code)
    t_ct = normalize_core_title(t_title)
    n_ct = (notice_core_title or "").strip() or normalize_core_title(n_title)

    same_code = bool(t_cn and n_cn and t_cn == n_cn)
    has_titles = len(t_ct) >= 6 and len(n_ct) >= 6
    d = dice_3gram(t_ct, n_ct) if has_titles else 0.0
    contained = bool(t_ct and n_ct and min(len(t_ct), len(n_ct)) >= 10 and (t_ct in n_ct or n_ct in t_ct))

    t_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(t_title)}
    n_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(n_title)}
    rebid = bool(_REBID_MARK_RE.search(t_title) or _REBID_MARK_RE.search(n_title))
    if t_tc and n_tc and t_tc.isdisjoint(n_tc) and not (t_cb and n_cb and t_cb == n_cb and rebid):
        return False

    t_lots = {m.group(1).upper() for m in _SHORT_LOT_RE.finditer(t_title)}
    n_lots = {m.group(1).upper() for m in _SHORT_LOT_RE.finditer(n_title)}
    if len(t_lots) == 1 and len(n_lots) == 1 and t_lots != n_lots and not same_code:
        return False

    same_he_base_whole_vs_lot = bool(
        t_he
        and n_he
        and t_cb
        and n_cb
        and len(t_cb) >= 8
        and t_cb == n_cb
        and (t_cn == t_cb or n_cn == n_cb)
        and not (len(t_lots) == 1 and len(n_lots) == 1 and t_lots != n_lots)
    )
    short_contained = bool(t_ct and n_ct and min(len(t_ct), len(n_ct)) >= 4 and (t_ct in n_ct or n_ct in t_ct))
    t_raw_buyer = ((target_prev.get("buyer") or {}).get("name_raw") or "") if isinstance(target_prev.get("buyer"), dict) else ""
    n_raw_buyer = ((nc.get("buyer") or {}).get("name_raw") or "") if isinstance(nc.get("buyer"), dict) else ""
    t_clean_buyer = _canon.clean_org_name(t_raw_buyer) or t_raw_buyer
    n_clean_buyer = _canon.clean_org_name(n_raw_buyer) or n_raw_buyer
    exact_he_coherent = bool(
        same_code
        and t_he
        and n_he
        and len(t_cn) >= 8
        and ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
            t_title, n_title,
            buyer_a=t_clean_buyer, buyer_b=n_clean_buyer,
            code_a=t_raw_code, code_b=n_raw_code,
        )
    )
    if (same_code or same_he_base_whole_vs_lot) and (
        not t_ct
        or not n_ct
        or t_ct == n_ct
        or short_contained
        or (has_titles and d >= 0.40)
        or exact_he_coherent
    ):
        return True
    if has_titles and d >= 0.90:
        return True
    _DUAL_CODE_RULES = (
        "same_source_stage_dual_code",
        "award_contract_winner_amount",
        "award_contract_dual_code",
        "buyer_title_exact_dual_code",
        "same_source_body_sha256",
        "cross_portal_codeless_mirror",
    )
    if has_titles and d >= 0.85 and match_rule in (*_DUAL_CODE_RULES, "simhash_near_dup"):
        return True
    t_meta = extract_search_metadata_fields(target_prev)
    n_meta = extract_search_metadata_fields(nc)
    tw = {_canon.clean_org_name(w) for w in (t_meta.get("winners") or ()) if _canon.clean_org_name(w)}
    nw = {_canon.clean_org_name(w) for w in (n_meta.get("winners") or ()) if _canon.clean_org_name(w)}
    t_aw = t_meta.get("award_amount_cny") if t_meta.get("award_amount_cny") is not None else t_meta.get("effective_amount_cny")
    n_aw = n_meta.get("award_amount_cny") if n_meta.get("award_amount_cny") is not None else n_meta.get("effective_amount_cny")
    winner_amt_ok = bool(
        tw
        and nw
        and (tw & nw)
        and isinstance(t_aw, (int, float))
        and isinstance(n_aw, (int, float))
        and t_aw > 0
        and n_aw > 0
        and abs(t_aw - n_aw) / max(t_aw, n_aw) <= 0.01
    )
    if winner_amt_ok and (not has_titles or d >= 0.60 or contained):
        return True
    if contained and (
        not (t_he and n_he and t_cn != n_cn)
        or (t_cb and n_cb and t_cb == n_cb)
        or (t_cn and n_cn and (t_cn in n_cn or n_cn in t_cn))
        or match_rule in _DUAL_CODE_RULES
    ):
        return True
    return False


def _consolidate_group(
    database,
    extractions,
    *,
    cid: str,
    scope: str,
    rows: list,
    has_res: bool,
    dry_run: bool,
    cross_source: bool = False,
) -> tuple[bool, int, int]:
    """Elect one canonical pp_ project for a split cluster group and append-only consolidate compatible siblings."""
    distinct_pids = sorted({r["project_id"] for r in rows if r["project_id"]})
    if len(distinct_pids) < 2:
        return False, 0, 0
    if cross_source and len({r["source_id"] for r in rows if r.get("source_id")}) < 2:
        return False, 0, 0
    if cross_source and not all(_is_public_only_project(r["notice_content"]) for r in rows):
        return False, 0, 0

    with database.tx() as conn:
        row_fids = sorted({r["fact_id"] for r in rows if isinstance(r.get("fact_id"), str)})
        if len(row_fids) < 2:
            return False, 0, 0
        live_pid_map = {
            r.fact_id: r.project_id
            for r in conn.execute(
                text("""
                    SELECT cur.fact_id, cur.project_id
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts nf ON nf.id = cur.fact_id
                    WHERE cur.fact_id = ANY(:fids)
                      AND cur.project_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = nf.id AND fr.fact_version >= nf.current_version
                      )
                """),
                {"fids": row_fids},
            ).all()
        }
        pids_sorted = sorted({live_pid_map[r["fact_id"]] for r in rows if r.get("fact_id") in live_pid_map})
        if len(pids_sorted) < 2:
            return False, 0, 0
        for p in pids_sorted:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + p})
        locked_pids = set(pids_sorted)
        live_pid_map = {
            r.fact_id: r.project_id
            for r in conn.execute(
                text("""
                    SELECT cur.fact_id, cur.project_id
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts nf ON nf.id = cur.fact_id
                    WHERE cur.fact_id = ANY(:fids)
                      AND cur.project_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = nf.id AND fr.fact_version >= nf.current_version
                      )
                """),
                {"fids": row_fids},
            ).all()
        }
        live_rows = [
            {**dict(r), "project_id": live_pid_map[r["fact_id"]]}
            for r in rows
            if r.get("fact_id") in live_pid_map and live_pid_map[r["fact_id"]] in locked_pids
        ]
        if len({r["project_id"] for r in live_rows}) < 2:
            return False, 0, 0
        if cross_source and len({r["source_id"] for r in live_rows if r.get("source_id")}) < 2:
            return False, 0, 0

        pp_meta: dict[str, dict] = {}
        for p in pids_sorted:
            pf = fact_version(conn, p)
            if pf is None:
                continue
            is_ret = conn.execute(
                text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                {"p": p, "v": pf["version"]},
            ).scalar_one_or_none()
            if is_ret is not None:
                continue
            if not cross_source or _is_public_only_project(pf):
                pp_meta[p] = pf
        if len(pp_meta) < 2:
            return False, 0, 0

        active_counts = dict(
            conn.execute(
                text("""
                    SELECT cur.project_id, count(*) AS cnt
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts nf ON nf.id = cur.fact_id
                    WHERE cur.project_id = ANY(:pids)
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = nf.id AND fr.fact_version >= nf.current_version
                      )
                    GROUP BY cur.project_id
                """),
                {"pids": list(pp_meta.keys())},
            ).all()
        )
        pp_meta = {p: pf for p, pf in pp_meta.items() if active_counts.get(p, 0) > 0}
        if len(pp_meta) < 2:
            return False, 0, 0

        rows_by_pid: dict[str, list] = {}
        for r in live_rows:
            if r["project_id"] in pp_meta:
                rows_by_pid.setdefault(r["project_id"], []).append(r)
        if len(rows_by_pid) < 2:
            return False, 0, 0

        def _pid_rank(p: str) -> tuple:
            pf = pp_meta[p]
            prows = rows_by_pid[p]
            has_code = 1 if _valid_project_code_obj(pf.get("project_code")) is not None else 0
            is_agg = 1 if (cross_source and all(r["source_id"] == "national-public-resources" for r in prows)) else 0
            earliest = min(
                (r["effective_pub_at"] for r in prows if r["effective_pub_at"] is not None),
                default=datetime.max.replace(tzinfo=timezone.utc),
            )
            return (-active_counts.get(p, 0), -len(prows), -has_code, is_agg, earliest, p)

        target_pid = min(rows_by_pid.keys(), key=_pid_rank)
        target_prev = pp_meta[target_pid]
        target_proj_row = conn.execute(
            text("SELECT source_id, source_key FROM dom_facts WHERE id = :p"),
            {"p": target_pid},
        ).first()
        if target_proj_row is None:
            return True, 0, 0
        target_members = list(
            conn.execute(
                text("""
                    SELECT mv.content
                    FROM dom_proc_notices_current cur
                    JOIN dom_facts mf ON mf.id = cur.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                    WHERE cur.project_id = :pid
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                      )
                """),
                {"pid": target_pid},
            ).scalars().all()
        )
        if not target_members:
            return False, 0, 0
        target_member_ids = {m["id"] for m in target_members if isinstance(m, dict) and isinstance(m.get("id"), str)}
        target_meta = extract_search_metadata_fields(target_prev)
        t_bgt = target_meta.get("budget_cny")
        orig_target_members = [m for m in target_members if isinstance(m, dict)]
        member_budgets = [extract_search_metadata_fields(m).get("budget_cny") for m in orig_target_members]

        def _matches_anchor(anchor: dict, anchor_bgt: object, r: dict, nc: dict, n_sub: str | None, n_bgt: object) -> bool:
            a_raw_code = ((anchor.get("project_code") or {}).get("value") or (anchor.get("notice_code") or {}).get("value") or "").strip()
            n_raw_code = ((nc.get("project_code") or {}).get("value") or (nc.get("notice_code") or {}).get("value") or "").strip()
            a_cn, _, _, a_he = normalize_project_code(a_raw_code)
            n_cn, _, _, n_he = normalize_project_code(n_raw_code)
            same_exact_he = bool(a_he and n_he and a_cn and len(a_cn) >= 8 and a_cn == n_cn)
            if not _is_project_compatible_for_stitch(
                anchor,
                nc,
                notice_scope=scope,
                notice_sub=n_sub,
                max_days=365.0,
                allow_cross_source_public=cross_source,
            ):
                # Allow cross-source exact HE code unification for SOE operating unit <-> supply-chain arm
                # (e.g. 贺州供电局 <-> 南方电网供应链(广西)有限公司) when USCC does not conflict,
                # keeping scope/subproject/region/subject-coherence safety invariants intact.
                if not (cross_source and same_exact_he and _no_conflicting_uscc(conn, target_pid, nc)):
                    return False
                a_pub_tags = {t for t in (anchor.get("rights_tags") or ()) if isinstance(t, str) and t.startswith("public:")}
                n_pub_tags = {t for t in (nc.get("rights_tags") or ()) if isinstance(t, str) and t.startswith("public:")}
                if a_pub_tags and n_pub_tags and a_pub_tags == n_pub_tags:
                    return False
                if not (a_pub_tags and n_pub_tags) and r.get("source_id") == target_proj_row.source_id:
                    return False
                a_title = ((anchor.get("title") or {}).get("value") or "").strip()
                n_title = ((nc.get("title") or {}).get("value") or "").strip()
                if classify_project_scope(a_title) != scope:
                    return False
                a_sub = extract_subproject_or_lot_token(a_cn, a_title)
                if a_sub and n_sub and a_sub != n_sub:
                    return False
                if not region_compatible(
                    effective_region_code(anchor),
                    effective_region_code(nc),
                    allow_central_cross_province=True,
                ):
                    return False
                a_buyer_raw = ((anchor.get("buyer") or {}).get("name_raw") or "") if isinstance(anchor.get("buyer"), dict) else ""
                n_buyer_raw = ((nc.get("buyer") or {}).get("name_raw") or "") if isinstance(nc.get("buyer"), dict) else ""
                if not ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                    a_title,
                    n_title,
                    buyer_a=_canon.clean_org_name(a_buyer_raw) or a_buyer_raw,
                    buyer_b=_canon.clean_org_name(n_buyer_raw) or n_buyer_raw,
                    code_a=a_raw_code,
                    code_b=n_raw_code,
                ):
                    return False
                return True
            if not same_exact_he and isinstance(anchor_bgt, (int, float)) and isinstance(n_bgt, (int, float)) and anchor_bgt > 0 and n_bgt > 0:
                if max(anchor_bgt, n_bgt) / min(anchor_bgt, n_bgt) > 2.5:
                    return False
            return _is_same_project_for_consolidation(
                anchor,
                nc,
                notice_core_title=r["core_title_norm"],
                match_rule=r["match_rule"],
            )

        to_move: list[dict] = []
        moved_from_pids: set[str] = set()
        for src_pid, prows in sorted(rows_by_pid.items()):
            if src_pid == target_pid:
                continue
            for r in prows:
                nc = r["notice_content"]
                if not isinstance(nc, dict) or nc.get("id") in target_member_ids:
                    continue
                n_title = ((nc.get("title") or {}).get("value") or "").strip()
                raw_c = ((nc.get("project_code") or {}).get("value") or (nc.get("notice_code") or {}).get("value") or "").strip()
                c_norm, _, sub_tok, _ = normalize_project_code(raw_c)
                n_sub = r["subproject_token"] or sub_tok or extract_subproject_or_lot_token(c_norm, n_title)
                if not _no_conflicting_uscc(conn, target_pid, nc):
                    continue
                n_meta = extract_search_metadata_fields(nc)
                n_bgt = n_meta.get("budget_cny")
                matched = _matches_anchor(target_prev, t_bgt, r, nc, n_sub, n_bgt) or any(
                    _matches_anchor(tm, tm_bgt, r, nc, n_sub, n_bgt)
                    for tm, tm_bgt in zip(orig_target_members, member_budgets)
                )
                if not matched:
                    continue
                to_move.append(r)
                moved_from_pids.add(src_pid)

        if not to_move:
            return True, 0, 0
        if dry_run:
            return True, len(moved_from_pids), len(to_move)

        consolidated_rule = f"{RULE}:consolidate:{target_pid}"
        moved_fact_ids: list[str] = []
        for r in to_move:
            nc = r["notice_content"]
            nid = nc["id"]
            nver = int(nc["version"])
            if has_res:
                conn.execute(
                    text("""
                        INSERT INTO dom_notice_link_resolutions
                            (notice_id, notice_version, rule_version, project_id, status, reason)
                        VALUES (:n, :v, :r, :p, 'confirmed', CAST(:reason AS jsonb))
                        ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
                    """),
                    {
                        "n": nid,
                        "v": nver,
                        "r": consolidated_rule,
                        "p": target_pid,
                        "reason": json.dumps(
                            {
                                "rule": "consolidate_cross_portal_projects" if cross_source else "consolidate_split_projects",
                                "from_project_id": r["project_id"],
                                "cluster_id": cid,
                            },
                            ensure_ascii=False,
                        ),
                    },
                )
            target_members.append(nc)
            target_member_ids.add(nid)
            moved_fact_ids.append(nid)

        ordered = sorted(
            target_members,
            key=lambda m: (_member_order_dt(m) or datetime.max.replace(tzinfo=timezone.utc), m["id"]),
        )
        _, round_members = _active_round_members_for(ordered)
        selected = _selected_title_member(round_members)
        rev = None
        for cand_m in [selected, *ordered]:
            if isinstance(cand_m, dict) and isinstance(cand_m.get("revision_ref"), str):
                rev = extractions.revision(cand_m["revision_ref"])
                if rev is not None:
                    break
        active_project = target_prev
        if rev is not None and selected is not None:
            written = _write_project(
                conn, rev, selected, target_pid, target_members, target_prev,
                target_proj_row.source_id, target_proj_row.source_key,
            )
            if written is not None:
                active_project = written
        _sync_notices_current_project(conn, target_pid, active_project, members=target_members)
        former_src_dep_fids: set[str] = set()
        if moved_from_pids:
            former_src_dep_fids = {
                str(fid)
                for fid in conn.execute(
                    text("""
                        SELECT DISTINCT d.notice_id
                        FROM dom_project_dependencies d
                        JOIN dom_facts pf ON pf.id = d.project_id AND pf.current_version = d.project_version
                        JOIN dom_facts mf ON mf.id = d.notice_id
                        WHERE d.project_id = ANY(:spids)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                          )
                        UNION
                        SELECT DISTINCT cur.fact_id
                        FROM dom_proc_notices_current cur
                        JOIN dom_facts mf ON mf.id = cur.fact_id
                        WHERE cur.project_id = ANY(:spids)
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                          )
                    """),
                    {"spids": sorted(moved_from_pids)},
                ).scalars().all()
                if isinstance(fid, str) and fid
            }
        retracted_pids: list[str] = []
        for src_pid in sorted(moved_from_pids):
            outcome = retract_or_shrink_project(conn, src_pid, reason_code="project_consolidated")
            if outcome == "retracted":
                retracted_pids.append(src_pid)
        if retracted_pids:
            old_keys = conn.execute(
                text("""
                    SELECT namespace, buyer_key, project_code
                    FROM dom_project_keys
                    WHERE project_id = ANY(:spids)
                """),
                {"spids": retracted_pids},
            ).all()
            for ok_row in old_keys:
                conn.execute(
                    text("""
                        INSERT INTO dom_project_key_aliases (namespace, buyer_key, project_code, project_id, rule_version)
                        VALUES (:n, :b, :c, :p, :r)
                        ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
                    """),
                    {
                        "n": ok_row.namespace,
                        "b": ok_row.buyer_key,
                        "c": ok_row.project_code,
                        "p": target_pid,
                        "r": consolidated_rule,
                    },
                )
        conn.execute(
            text("""
                UPDATE dom_notice_canonical_keys
                SET project_id = :tpid, updated_at = now()
                WHERE fact_id = ANY(:fids)
            """),
            {"tpid": target_pid, "fids": moved_fact_ids},
        )
        all_target_fids = sorted(target_member_ids | set(moved_fact_ids))
        AwardLineProjectSyncService.sync_project_metadata_for_notices(
            conn,
            notice_ids=all_target_fids,
            project_id=target_pid,
            project_stage=active_project.get("stage") if isinstance(active_project, dict) else None,
        )
        _emit_fact_upserted_outbox(conn, sorted(set(all_target_fids) | former_src_dep_fids))
        return True, len(moved_from_pids), len(moved_fact_ids)


def consolidate_split_projects(
    database,
    extractions,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    dry_run: bool = False,
) -> dict:
    """Append-only consolidation of same-(source_id, scope) and cross-source high-entropy split pp_projects within a cluster.

    Writes new rule_version rows to dom_notice_link_resolutions / dom_project_key_aliases (never UPDATE/DELETE)
    and re-materializes the elected canonical pp_ project + dom_proc_notices_current / dom_notice_canonical_keys.
    """
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"pcl_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid pcl_ id")

    scanned_clusters = 0
    eligible_groups = 0
    consolidated_projects = 0
    moved_notices = 0
    cursor = after
    has_res = True
    from .source_catalog import load_default_excluded_sources

    excluded_list = sorted(load_default_excluded_sources())

    if not dry_run:
        while True:
            with database.tx() as conn:
                synced = conn.execute(
                    text("""
                        WITH drifted AS (
                            SELECT k.fact_id, cur.project_id
                            FROM dom_notice_canonical_keys k
                            JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                            WHERE k.project_id IS DISTINCT FROM cur.project_id
                            ORDER BY k.fact_id COLLATE "C"
                            LIMIT 500
                        )
                        UPDATE dom_notice_canonical_keys k
                        SET project_id = d.project_id, updated_at = now()
                        FROM drifted d
                        WHERE k.fact_id = d.fact_id
                    """)
                ).rowcount
                if not synced:
                    break

    while limit == 0 or scanned_clusters < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned_clusters)
        with database.tx() as conn:
            split_clusters = conn.execute(
                text("""
                    WITH split_cids AS (
                        SELECT k.source_id, k.scope, m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY k.source_id, k.scope, m.cluster_id
                        HAVING count(DISTINCT cur.project_id) >= 2
                    )
                    SELECT cluster_id
                    FROM split_cids
                    GROUP BY cluster_id
                    ORDER BY cluster_id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "lim": fetch},
            ).scalars().all()
            if not split_clusters:
                break
            scanned_clusters += len(split_clusters)
            cursor = split_clusters[-1]

            member_rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.source_id, k.scope, k.fact_id, cur.project_id AS project_id,
                           k.effective_pub_at, k.subproject_token, k.core_title_norm,
                           m.match_rule, df.current_version AS notice_version,
                           mv.content AS notice_content
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE m.cluster_id = ANY(:cids)
                      AND cur.project_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                """),
                {"cids": list(split_clusters)},
            ).mappings().all()

        groups: dict[tuple[str, str, str], list] = {}
        for mr in member_rows:
            groups.setdefault((mr["cluster_id"], mr["source_id"], mr["scope"]), []).append(mr)

        for (cid, _src_id, scope), rows in sorted(groups.items()):
            elig, c_cnt, m_cnt = _consolidate_group(
                database,
                extractions,
                cid=cid,
                scope=scope,
                rows=rows,
                has_res=has_res,
                dry_run=dry_run,
                cross_source=False,
            )
            if elig:
                eligible_groups += 1
            consolidated_projects += c_cnt
            moved_notices += m_cnt

    # Pass 1b: cross-source pure-public split consolidation within the same cluster/scope
    # (catches cross-portal splits even when one member lacks province_prefix or code_base_norm).
    p1b_cursor = after
    while limit == 0 or scanned_clusters < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned_clusters)
        with database.tx() as conn:
            p1b_clusters = conn.execute(
                text("""
                    WITH p1b_cids AS (
                        SELECT k.scope, m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND mv.content->>'classification' = 'public'
                          AND mv.rights_tags = jsonb_build_array('public:' || k.source_id)
                          AND NOT (k.source_id = ANY(:excluded_sources))
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY k.scope, m.cluster_id
                        HAVING count(DISTINCT cur.project_id) >= 2
                           AND count(DISTINCT k.source_id) >= 2
                    )
                    SELECT cluster_id
                    FROM p1b_cids
                    GROUP BY cluster_id
                    ORDER BY cluster_id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": p1b_cursor, "lim": fetch, "excluded_sources": excluded_list},
            ).scalars().all()
            if not p1b_clusters:
                break
            scanned_clusters += len(p1b_clusters)
            p1b_cursor = p1b_clusters[-1]

            p1b_rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.source_id, k.scope, k.fact_id, cur.project_id AS project_id,
                           k.effective_pub_at, k.subproject_token, k.core_title_norm,
                           m.match_rule, df.current_version AS notice_version,
                           mv.content AS notice_content
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE m.cluster_id = ANY(:cids)
                      AND cur.project_id IS NOT NULL
                      AND mv.content->>'classification' = 'public'
                      AND mv.rights_tags = jsonb_build_array('public:' || k.source_id)
                      AND NOT (k.source_id = ANY(:excluded_sources))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                """),
                {"cids": list(p1b_clusters), "excluded_sources": excluded_list},
            ).mappings().all()

        p1b_groups: dict[tuple[str, str], list] = {}
        for mr in p1b_rows:
            p1b_groups.setdefault((mr["cluster_id"], mr["scope"]), []).append(mr)

        for (cid, scope), rows in sorted(p1b_groups.items()):
            elig, c_cnt, m_cnt = _consolidate_group(
                database,
                extractions,
                cid=cid,
                scope=scope,
                rows=rows,
                has_res=has_res,
                dry_run=dry_run,
                cross_source=True,
            )
            if elig:
                eligible_groups += 1
            consolidated_projects += c_cnt
            moved_notices += m_cnt

    # Pass 2: cross-source high-entropy code_norm unification inside the same cluster/scope (public only, incl. central 100000/empty province_prefix).
    cross_cursor = after
    while limit == 0 or scanned_clusters < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned_clusters)
        with database.tx() as conn:
            cross_split_clusters = conn.execute(
                text("""
                    WITH cross_split_cids AS (
                        SELECT m.cluster_id, k.scope, k.code_norm
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND k.code_high_entropy IS TRUE
                          AND length(k.code_norm) >= 8
                          AND NOT (k.source_id = ANY(:excluded_sources))
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY m.cluster_id, k.scope, k.code_norm
                        HAVING count(DISTINCT cur.project_id) >= 2
                           AND count(DISTINCT k.source_id) >= 2
                    )
                    SELECT cluster_id
                    FROM cross_split_cids
                    GROUP BY cluster_id
                    ORDER BY cluster_id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cross_cursor, "lim": fetch, "excluded_sources": excluded_list},
            ).scalars().all()
            if not cross_split_clusters:
                break
            scanned_clusters += len(cross_split_clusters)
            cross_cursor = cross_split_clusters[-1]

            cross_rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.source_id, k.scope, k.province_prefix, k.code_norm,
                           k.fact_id, cur.project_id AS project_id, k.effective_pub_at, k.subproject_token,
                           k.core_title_norm, m.match_rule, df.current_version AS notice_version,
                           mv.content AS notice_content
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE m.cluster_id = ANY(:cids)
                      AND cur.project_id IS NOT NULL
                      AND k.code_high_entropy IS TRUE
                      AND length(k.code_norm) >= 8
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                """),
                {"cids": list(cross_split_clusters)},
            ).mappings().all()

        cross_groups: dict[tuple[str, str, str], list] = {}
        for mr in cross_rows:
            cross_groups.setdefault((mr["cluster_id"], mr["scope"], mr["code_norm"]), []).append(mr)

        for (cid, scope, _cn), rows in sorted(cross_groups.items()):
            elig, c_cnt, m_cnt = _consolidate_group(
                database,
                extractions,
                cid=cid,
                scope=scope,
                rows=rows,
                has_res=has_res,
                dry_run=dry_run,
                cross_source=True,
            )
            if elig:
                eligible_groups += 1
            consolidated_projects += c_cnt
            moved_notices += m_cnt

    # Pass 2b: cross-source high-precision unification by code_base_norm or (buyer_equiv_key, core_title_norm) / body_sha256.
    cross2b_cursor = after
    while limit == 0 or scanned_clusters < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned_clusters)
        with database.tx() as conn:
            cross2b_clusters = conn.execute(
                text("""
                    WITH base_splits AS (
                        SELECT m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND k.code_high_entropy IS TRUE
                          AND k.code_base_norm IS NOT NULL
                          AND length(k.code_base_norm) >= 8
                          AND k.province_prefix <> ''
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY m.cluster_id, k.scope, k.province_prefix, k.code_base_norm
                        HAVING count(DISTINCT cur.project_id) >= 2
                           AND count(DISTINCT k.source_id) >= 2
                    ),
                    sha_splits AS (
                        SELECT m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND k.province_prefix <> ''
                          AND k.body_sha256 <> ''
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY m.cluster_id, k.scope, k.province_prefix, k.body_sha256
                        HAVING count(DISTINCT cur.project_id) >= 2
                           AND count(DISTINCT k.source_id) >= 2
                    ),
                    buyer_title_splits AS (
                        SELECT m.cluster_id
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        JOIN dom_facts df ON df.id = k.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE m.cluster_id COLLATE "C" > :after
                          AND cur.project_id IS NOT NULL
                          AND k.province_prefix <> ''
                          AND k.buyer_equiv_key IS NOT NULL
                          AND k.buyer_equiv_key <> ''
                          AND k.core_title_norm IS NOT NULL
                          AND length(k.core_title_norm) >= 12
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY m.cluster_id, k.scope, k.province_prefix, k.buyer_equiv_key, k.core_title_norm
                        HAVING count(DISTINCT cur.project_id) >= 2
                           AND count(DISTINCT k.source_id) >= 2
                    )
                    SELECT cluster_id FROM (
                        SELECT cluster_id FROM base_splits
                        UNION
                        SELECT cluster_id FROM sha_splits
                        UNION
                        SELECT cluster_id FROM buyer_title_splits
                    ) u
                    ORDER BY cluster_id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cross2b_cursor, "lim": fetch},
            ).scalars().all()
            if not cross2b_clusters:
                break
            scanned_clusters += len(cross2b_clusters)
            cross2b_cursor = cross2b_clusters[-1]

            cross2b_rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.source_id, k.scope, k.province_prefix, k.code_base_norm,
                           k.buyer_equiv_key, k.core_title_norm, k.body_sha256, k.code_high_entropy,
                           k.fact_id, cur.project_id AS project_id, k.effective_pub_at, k.subproject_token,
                           m.match_rule, df.current_version AS notice_version,
                           mv.content AS notice_content
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE m.cluster_id = ANY(:cids)
                      AND cur.project_id IS NOT NULL
                      AND k.province_prefix <> ''
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                """),
                {"cids": list(cross2b_clusters)},
            ).mappings().all()

        cross2b_groups: dict[tuple[str, str, str, str], list] = {}
        for mr in cross2b_rows:
            if mr["code_high_entropy"] and mr["code_base_norm"] and len(mr["code_base_norm"]) >= 8:
                gkey = f"cb:{mr['code_base_norm']}"
                cross2b_groups.setdefault((mr["cluster_id"], mr["scope"], mr["province_prefix"], gkey), []).append(mr)
            if mr["body_sha256"]:
                gkey = f"sha:{mr['body_sha256']}"
                cross2b_groups.setdefault((mr["cluster_id"], mr["scope"], mr["province_prefix"], gkey), []).append(mr)
            if mr["buyer_equiv_key"] and mr["core_title_norm"] and len(mr["core_title_norm"]) >= 12:
                gkey = f"bt:{mr['buyer_equiv_key']}|{mr['core_title_norm']}"
                cross2b_groups.setdefault((mr["cluster_id"], mr["scope"], mr["province_prefix"], gkey), []).append(mr)

        for (cid, scope, _prov, _gk), rows in sorted(cross2b_groups.items()):
            elig, c_cnt, m_cnt = _consolidate_group(
                database,
                extractions,
                cid=cid,
                scope=scope,
                rows=rows,
                has_res=has_res,
                dry_run=dry_run,
                cross_source=True,
            )
            if elig:
                eligible_groups += 1
            consolidated_projects += c_cnt
            moved_notices += m_cnt

    # Pass 2c: cross-cluster pure-public high-entropy code consolidation.
    # Handles cases where notices share an exact HE project_code across >=2 sources yet landed in
    # separate clusters (e.g. missing province_prefix or buyer alias variance without USCC).
    he_splits_cursor = ""
    while limit == 0 or scanned_clusters < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned_clusters)
        with database.tx() as conn:
            he_codes = conn.execute(
                text("""
                    SELECT k.scope, k.code_norm
                    FROM dom_notice_canonical_keys k
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE k.code_high_entropy IS TRUE
                      AND k.code_norm IS NOT NULL
                      AND length(k.code_norm) >= 8
                      AND k.code_norm COLLATE "C" > :after
                      AND cur.project_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                    GROUP BY k.scope, k.code_norm
                    HAVING count(DISTINCT cur.project_id) >= 2
                       AND count(DISTINCT k.source_id) >= 2
                    ORDER BY k.code_norm COLLATE "C", k.scope COLLATE "C"
                    LIMIT :lim
                """),
                {"after": he_splits_cursor, "lim": fetch},
            ).mappings().all()
            if not he_codes:
                break
            scanned_clusters += len(he_codes)
            he_splits_cursor = str(he_codes[-1]["code_norm"])
            target_codes = sorted({
                str(r["code_norm"]) for r in he_codes
                if not is_ndrc_approval_code(str(r["code_norm"]))
                and not is_batch_serial_project_code(str(r["code_norm"]))
            })
            if not target_codes:
                continue
            p2c_rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.source_id, k.scope, k.province_prefix, k.code_norm,
                           k.code_base_norm, k.buyer_equiv_key, k.core_title_norm, k.body_sha256,
                           k.code_high_entropy, k.fact_id, cur.project_id AS project_id,
                           k.effective_pub_at, k.subproject_token, m.match_rule,
                           df.current_version AS notice_version, mv.content AS notice_content
                    FROM dom_notice_canonical_keys k
                    JOIN dom_project_cluster_members m ON m.fact_id = k.fact_id
                    JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    JOIN dom_facts df ON df.id = k.fact_id
                    JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                    JOIN dom_facts pf ON pf.id = cur.project_id
                    WHERE k.code_high_entropy IS TRUE
                      AND k.code_norm = ANY(:codes)
                      AND cur.project_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                      )
                    ORDER BY k.scope, k.code_norm, k.fact_id
                """),
                {"codes": target_codes},
            ).mappings().all()

        p2c_groups: dict[tuple[str, str], list[dict]] = {}
        for r in p2c_rows:
            mr = dict(r)
            p2c_groups.setdefault((mr["scope"], mr["code_norm"]), []).append(mr)
        for (scope, _cn), rows in sorted(p2c_groups.items()):
            distinct_pids = {str(r["project_id"]) for r in rows}
            distinct_srcs = {str(r["source_id"]) for r in rows}
            if len(distinct_pids) < 2 or len(distinct_srcs) < 2:
                continue
            usccs = {
                str(r["buyer_equiv_key"]) for r in rows
                if isinstance(r.get("buyer_equiv_key"), str) and r["buyer_equiv_key"].startswith("uscc:")
            }
            if len(usccs) >= 2:
                continue
            anchor_cid = sorted(str(r["cluster_id"]) for r in rows)[0]
            elig, c_cnt, m_cnt = _consolidate_group(
                database,
                extractions,
                cid=anchor_cid,
                scope=scope,
                rows=rows,
                has_res=has_res,
                dry_run=dry_run,
                cross_source=True,
            )
            if elig:
                eligible_groups += 1
            consolidated_projects += c_cnt
            moved_notices += m_cnt

    return {
        "rule": RULE,
        "dry_run": dry_run,
        "scanned_clusters": scanned_clusters,
        "eligible_groups": eligible_groups,
        "consolidated_projects": consolidated_projects,
        "moved_notices": moved_notices,
        "last_cluster_id": max((c for c in (cursor, p1b_cursor, cross_cursor, cross2b_cursor, he_splits_cursor) if c), default=""),
    }


def retract_orphan_projects(
    database,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    dry_run: bool = False,
) -> dict:
    """Retract non-retracted pp_ projects that have zero current active member notices."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"pp_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid pp_ id")

    scanned = 0
    retracted = 0
    skipped = 0
    cursor = after

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        with database.tx() as conn:
            orphan_pids = conn.execute(
                text("""
                    SELECT f.id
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
                      AND f.id COLLATE "C" > :after
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "lim": fetch},
            ).scalars().all()
            if not orphan_pids:
                break
            scanned += len(orphan_pids)
            cursor = orphan_pids[-1]
            if dry_run:
                continue
            for pid in sorted(orphan_pids):
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + pid})
                affected_fids = [
                    str(fid)
                    for fid in conn.execute(
                        text("""
                            SELECT DISTINCT u.nid
                            FROM (
                                SELECT d.notice_id AS nid
                                FROM dom_project_dependencies d
                                WHERE d.project_id = :p
                                UNION
                                SELECT nl.notice_id AS nid
                                FROM dom_notice_links nl
                                WHERE nl.project_id = :p
                                UNION
                                SELECT nlr.notice_id AS nid
                                FROM dom_notice_link_resolutions nlr
                                WHERE nlr.project_id = :p
                            ) u
                            JOIN dom_facts mf ON mf.id = u.nid
                            WHERE NOT EXISTS (
                                SELECT 1 FROM dom_fact_retractions fr
                                WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                            )
                        """),
                        {"p": pid},
                    ).scalars().all()
                    if isinstance(fid, str) and fid
                ]
                outcome = retract_or_shrink_project(conn, pid, reason_code="orphan_project_retracted")
                if outcome == "retracted":
                    retracted += 1
                    if affected_fids:
                        _emit_fact_upserted_outbox(conn, affected_fids)
                else:
                    skipped += 1

    return {
        "rule": RULE,
        "dry_run": dry_run,
        "scanned": scanned,
        "retracted": retracted,
        "skipped": skipped,
        "last_project_id": cursor,
    }


def split_multi_cluster_projects(
    database,
    extractions,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    dry_run: bool = False,
) -> dict:
    """Split live pp_* projects whose non-retracted notices span >= 2 distinct pcl_* clusters."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")

    scanned_projects = 0
    split_projects = 0
    new_projects_created = 0
    moved_notices = 0
    outbox_events_emitted = 0
    errors: list[dict] = []
    cursor = after

    while limit == 0 or scanned_projects < limit:
        take = batch_size if limit == 0 else min(batch_size, limit - scanned_projects)
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            target_pids = [
                str(r)
                for r in conn.execute(
                    text("""
                        SELECT cur.project_id
                        FROM dom_proc_notices_current cur
                        JOIN dom_project_cluster_members m ON m.fact_id = cur.fact_id
                        JOIN dom_facts df ON df.id = cur.fact_id
                        JOIN dom_facts pf ON pf.id = cur.project_id
                        WHERE cur.project_id IS NOT NULL
                          AND cur.project_id COLLATE "C" > :after
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                          )
                        GROUP BY cur.project_id
                        HAVING count(DISTINCT m.cluster_id) >= 2
                        ORDER BY cur.project_id COLLATE "C" ASC
                        LIMIT :lim
                    """),
                    {"after": cursor, "lim": take},
                ).scalars().all()
                if r
            ]
        if not target_pids:
            break
        cursor = target_pids[-1]
        scanned_projects += len(target_pids)

        for old_pid in target_pids:
            try:
                with database.tx() as conn:
                    conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                        {"k": f"pp-id:{old_pid}"},
                    )
                    rows = conn.execute(
                        text("""
                            SELECT m.cluster_id, cur.fact_id, cur.source_id, df.current_version,
                                   v.content AS notice_content
                            FROM dom_proc_notices_current cur
                            JOIN dom_project_cluster_members m ON m.fact_id = cur.fact_id
                            JOIN dom_facts df ON df.id = cur.fact_id
                            JOIN dom_fact_versions v ON v.fact_id = df.id AND v.version = df.current_version
                            WHERE cur.project_id = :pid
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                              )
                            ORDER BY m.cluster_id COLLATE "C" ASC, cur.fact_id COLLATE "C" ASC
                        """),
                        {"pid": old_pid},
                    ).mappings().all()
                    by_cluster: dict[str, list[dict]] = {}
                    for r in rows:
                        if isinstance(r["notice_content"], dict):
                            by_cluster.setdefault(str(r["cluster_id"]), []).append(dict(r))
                    if len(by_cluster) < 2:
                        continue
                    groups = sorted(
                        by_cluster.items(),
                        key=lambda kv: (-len(kv[1]), kv[0]),
                    )
                    if dry_run:
                        split_projects += 1
                        new_projects_created += len(groups) - 1
                        moved_notices += sum(len(g[1]) for g in groups[1:])
                        continue

                    affected_fids: set[str] = {old_pid}
                    for row in groups[0][1]:
                        affected_fids.add(str(row["fact_id"]))

                    created_any = False
                    for det_cid, det_rows in groups[1:]:
                        det_rows_sorted = sorted(
                            det_rows,
                            key=lambda x: (
                                _member_order_dt(x["notice_content"]) or datetime.max.replace(tzinfo=timezone.utc),
                                str(x["fact_id"]),
                            ),
                        )
                        cl_members = [x["notice_content"] for x in det_rows_sorted]
                        _, round_members = _active_round_members_for(cl_members)
                        selected = _selected_title_member(round_members) or cl_members[0]
                        rev = None
                        for cand_m in [selected, *cl_members]:
                            if isinstance(cand_m, dict) and isinstance(cand_m.get("revision_ref"), str):
                                rev = extractions.revision(cand_m["revision_ref"])
                                if rev is not None:
                                    break
                        if rev is None:
                            continue
                        new_pid = ids.new("pp")
                        split_rule = f"{RULE}:split_cluster:{new_pid}"
                        for x in det_rows_sorted:
                            nid = str(x["fact_id"])
                            nver = int(x["current_version"])
                            affected_fids.add(nid)
                            conn.execute(
                                text("""
                                    INSERT INTO dom_notice_link_resolutions
                                        (notice_id, notice_version, rule_version, project_id, status, reason)
                                    VALUES (:n, :v, :r, :p, 'confirmed', CAST(:reason AS jsonb))
                                    ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
                                """),
                                {
                                    "n": nid,
                                    "v": nver,
                                    "r": split_rule,
                                    "p": new_pid,
                                    "reason": json.dumps(
                                        {
                                            "rule": "split_multi_cluster_projects",
                                            "from_project_id": old_pid,
                                            "cluster_id": det_cid,
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            )
                        sel_src = next(
                            (str(x["source_id"]) for x in det_rows_sorted if str(x["fact_id"]) == str(selected["id"])),
                            str(det_rows_sorted[0]["source_id"]),
                        )
                        written = _write_project(
                            conn, rev, selected, new_pid, cl_members, None, sel_src, f"split:{new_pid}",
                        )
                        if written is None:
                            continue
                        _sync_notices_current_project(conn, new_pid, written, members=cl_members)
                        affected_fids.add(new_pid)
                        new_projects_created += 1
                        moved_notices += len(det_rows_sorted)
                        created_any = True

                    if created_any:
                        retract_or_shrink_project(conn, old_pid, reason_code="project_consolidated")
                        outbox_events_emitted += _emit_fact_upserted_outbox(conn, sorted(affected_fids))
                        split_projects += 1
            except Exception as exc:  # noqa: BLE001
                errors.append({"project_id": old_pid, "error": str(exc)[:200]})

    return {
        "rule": RULE,
        "dry_run": dry_run,
        "scanned_projects": scanned_projects,
        "split_projects": split_projects,
        "new_projects_created": new_projects_created,
        "moved_notices": moved_notices,
        "outbox_events_emitted": outbox_events_emitted,
        "error_count": len(errors),
        "errors": errors[:20],
        "last_project_id": cursor,
    }
