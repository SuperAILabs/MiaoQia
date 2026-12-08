"""显式目标的本地项目补物化；不重放consumer inbox或改写Notice历史。"""
from __future__ import annotations

from datetime import datetime, timezone
import re

from sqlalchemy import text

from miaoqia.contracts import models

from .source import validate_source
from ..domain.notice_projection import is_junk_project_code
from ..domain.versions import META
from .current_notices import upsert_proc_notice_current
from .facts import fact_version
from .projects import (
    RULE,
    _active_round_members_for,
    _build_project_body,
    _emit,
    _member_order_dt,
    _selected_title_member,
    _sync_notices_current_project,
    _write_project,
    aggregate_notice,
    lock_identities,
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


def relink_pending_notices(
    database,
    extractions,
    *,
    batch_size: int = 250,
    limit: int = 0,
    after: str = "",
) -> dict:
    """Re-evaluate pending/unlinked notices under current RULE using append-only dom_notice_link_resolutions."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid ntc_ id")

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
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id COLLATE "C" > :after
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_notice_links nl
                          WHERE nl.notice_id = f.id AND nl.status = 'confirmed'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_notice_link_resolutions nlr
                          WHERE nlr.notice_id = f.id
                            AND (
                                nlr.status = 'confirmed'
                                OR (nlr.notice_version = f.current_version AND nlr.rule_version = :rule)
                            )
                      )
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "rule": RULE, "lim": fetch},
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
                            SELECT 1 FROM dom_notice_links WHERE notice_id = :n AND status = 'confirmed'
                            UNION ALL
                            SELECT 1 FROM dom_notice_link_resolutions
                            WHERE notice_id = :n AND (status = 'confirmed' OR (notice_version = :v AND rule_version = :rule))
                        )
                    """),
                    {"n": nid, "v": notice["version"], "rule": RULE},
                ).scalar_one()
                if already:
                    continue
                models.Notice.model_validate(notice)
                rev = revisions.get(nid) if notice["revision_ref"] == row.revision_ref else extractions.revision(notice["revision_ref"])
                validate_source(notice, row, rev)
                pending.append((notice, rev))

            lock_identities(conn, *(rev for _, rev in pending))
            for notice, rev in pending:
                aggregate_notice(conn, rev, notice, resolution_rule=RULE)
                res_row = conn.execute(
                    text("""
                        SELECT status, project_id FROM dom_notice_link_resolutions
                        WHERE notice_id = :n AND notice_version = :v AND rule_version = :rule
                    """),
                    {"n": notice["id"], "v": notice["version"], "rule": RULE},
                ).first()
                if res_row is not None:
                    processed += 1
                    st, pid = res_row
                    by_status[st] = by_status.get(st, 0) + 1
                    if st == "confirmed" and pid:
                        confirmed += 1
                        project_ids.add(pid)

    return {
        "rule": RULE,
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
) -> dict:
    """Re-project existing dom_proc_notices_current rows from current dom_fact_versions zero-token."""
    if not 1 <= batch_size <= 2000:
        raise ValueError("batch_size must be in 1..2000")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"ntc_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid ntc_ id")

    scanned = 0
    updated = 0
    cursor = after

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        with database.tx() as conn:
            rows = conn.execute(
                text("""
                    SELECT f.id, f.source_id, v.content
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.id COLLATE "C" > :after
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "lim": fetch},
            ).all()
            if not rows:
                break
            for row in rows:
                upsert_proc_notice_current(conn, row.content, source_id=row.source_id, force=True)
                updated += 1
        scanned += len(rows)
        cursor = rows[-1].id

    return {
        "scanned": scanned,
        "updated": updated,
        "last_notice_id": cursor,
    }


def _sorted_project_members(members: list[dict]) -> list[dict]:
    return sorted(
        {m["id"]: m for m in members}.values(),
        key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
    )


def _project_needs_refresh(prev: dict, members: list[dict], project_id: str) -> tuple[bool, dict | None]:
    if not members or is_junk_project_code((prev.get("project_code") or {}).get("value")):
        return False, None
    ordered = _sorted_project_members(members)
    _, round_members = _active_round_members_for(ordered)
    selected = _selected_title_member(round_members)
    rev_holder = selected if isinstance(selected.get("revision_ref"), str) else next(
        (m for m in ordered if isinstance(m.get("revision_ref"), str)),
        None,
    )
    if rev_holder is None:
        return False, None
    new_body = _build_project_body(ordered, project_id, prev=prev)
    if not (
        isinstance((new_body.get("title") or {}).get("value"), str)
        and isinstance(new_body.get("buyer"), dict)
        and isinstance(new_body.get("project_code"), dict)
    ):
        return False, None
    old_body = {k: v for k, v in prev.items() if k not in META}
    return new_body != old_body, rev_holder


def refresh_projects(
    database,
    extractions,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
) -> dict:
    """Re-evaluate existing pp_ stage/main-title/member-versions under current RULE without LLM calls."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not re.fullmatch(r"pp_[0-9A-HJKMNP-TV-Z]{26}", after):
        raise ValueError("after must be a valid pp_ id")

    scanned = 0
    updated = 0
    stage_changed = 0
    cursor = after

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        with database.tx() as conn:
            proj_rows = conn.execute(
                text("""
                    SELECT f.id, f.current_version, f.source_id, f.source_key, v.content
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.procurement_project'
                      AND f.id COLLATE "C" > :after
                    ORDER BY f.id COLLATE "C"
                    LIMIT :lim
                """),
                {"after": cursor, "lim": fetch},
            ).all()
            if not proj_rows:
                break
            pids = [r.id for r in proj_rows]
            dep_rows = conn.execute(
                text("""
                    SELECT d.project_id, d.project_version, mv.content AS member_content
                    FROM dom_project_dependencies d
                    JOIN dom_facts mf ON mf.id = d.notice_id
                    JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                    WHERE d.project_id = ANY(:pids)
                """),
                {"pids": pids},
            ).all()

        scanned += len(proj_rows)
        cursor = proj_rows[-1].id

        members_by_pv: dict[tuple[str, int], list[dict]] = {}
        for dep in dep_rows:
            members_by_pv.setdefault((dep.project_id, dep.project_version), []).append(dep.member_content)

        candidates = []
        ref_ids: set[str] = set()
        for row in proj_rows:
            changed, selected = _project_needs_refresh(row.content, members_by_pv.get((row.id, row.current_version), []), row.id)
            if changed and selected is not None:
                candidates.append(row)
                ref_ids.add(selected["revision_ref"])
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
                members_now = conn.execute(
                    text("""
                        SELECT mv.content
                        FROM dom_project_dependencies d
                        JOIN dom_facts mf ON mf.id = d.notice_id
                        JOIN dom_fact_versions mv ON mv.fact_id = mf.id AND mv.version = mf.current_version
                        WHERE d.project_id = :pid AND d.project_version = :pver
                    """),
                    {"pid": row.id, "pver": prev["version"]},
                ).scalars().all()
                changed, selected = _project_needs_refresh(prev, list(members_now), row.id)
                if not changed or selected is None:
                    continue
                rev = revisions.get(selected["revision_ref"])
                if rev is None:
                    continue
                project = _write_project(
                    conn, rev, selected, row.id, list(members_now), prev, row.source_id, row.source_key,
                )
                active_project = project or prev
                if active_project:
                    _sync_notices_current_project(conn, row.id, active_project, members=list(members_now))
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
