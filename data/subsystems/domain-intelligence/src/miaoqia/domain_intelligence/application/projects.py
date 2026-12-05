"""冻结来源的保守采购项目聚合；公告原版本不回填，关联和依赖独立保存。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

import yaml
from sqlalchemy import text

from miaoqia.contracts import models
from miaoqia.kernel import ids, outbox, payloads

from ..domain.notice_projection import _instant_dt, is_junk_project_code, sanitize_published_at
from .facts import fact_version, write_version, writer

RULE = "procurement-project@0.3.1"
PROJECT_TYPE = "tendering.procurement_project"
MAX_PROJECT_CODE_BYTES = 160
MAX_BUYER_NAME_BYTES = 256

PROJECT_ELIGIBLE_NOTICE_TYPES = frozenset({
    "intent",
    "plan",
    "tender",
    "prequalification",
    "inquiry",
    "consultation",
    "negotiation",
    "single_source",
    "framework",
    "price_limit",
    "supplier_enrollment",
    "amendment",
    "clarification",
    "candidate",
    "award",
    "contract",
    "acceptance",
    "failure",
    "termination",
})

_FALLBACK_PROCUREMENT_SOURCE_IDS = (
    "anhui-ggzy-construction",
    "anhui-government-procurement-spa",
    "national-public-resources",
    "cncecyc-ywgg1gc",
    "crecgec-home",
    "scbid-zbxx",
    "ygcgfwpt-transaction",
    "ccgp-central-public-tenders",
    "hubei-government-procurement-homepage",
    "hunan-government-procurement",
    "hefei-ggzy-engineer",
    "henan-ggzy-homepage-direct",
    "hubei-ggzy-construction",
    "hunan-ggzy-construction",
    "jiangxi-ggzy-announcements",
    "shaanxi-ggzy-construction",
    "shaanxi-government-procurement",
    "shanxi-prec",
    "sichuan-ggzy-construction",
    "tibet-ggzy-construction",
    "xinjiang-ggzy-construction",
    "henan-government-procurement-home",
    "tibet-government-procurement-home",
    "xinjiang-government-procurement-home",
    "bfjsjt-tender",
    "chongqing-ggzy-trade-014",
    "cotenders-news",
    "crccep-bidding-mat",
    "js-218-206-153-6-trade",
    "jsjyztb-web-list",
    "luzhou-ggzy-tzgg",
    "m2-bid-list",
    "suzhou-ggzy-trade",
    "xuzhou-ggzy",
    "ymzec-trade-info",
)


def _load_registered_namespaces() -> dict[str, str]:
    namespaces = {"official-qzygjy": "qzygjy:buyer-project-code"}
    for sid in _FALLBACK_PROCUREMENT_SOURCE_IDS:
        namespaces[sid] = f"{sid}:buyer-project-code"
    candidates: list[Path] = []
    packs_env = os.environ.get("MIAOQIA_PACKS_DIR", "").strip()
    if packs_env:
        candidates.append(Path(packs_env) / "information_domains/procurement/sources.yaml")
    for parent in Path(__file__).resolve().parents:
        cand = parent / "packs/information_domains/procurement/sources.yaml"
        if cand.is_file():
            candidates.append(cand)
            break
    for path in candidates:
        if path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for src in data.get("sources") or ():
                sid = str((src or {}).get("source_id") or "").strip()
                if sid and sid not in namespaces:
                    namespaces[sid] = f"{sid}:buyer-project-code"
            break
    return namespaces


# Each registered procurement source receives a source-scoped project_code namespace;
# cross-platform codes are never merged blindly, and unknown sources stay pending_namespace.
NAMESPACES = _load_registered_namespaces()

_NOTICE_TYPE_TITLE_PRIORITY = {
    "tender": 0,
    "negotiation": 0,
    "consultation": 0,
    "inquiry": 0,
    "prequalification": 0,
    "single_source": 0,
    "framework": 0,
    "intent": 1,
    "plan": 1,
    "price_limit": 1,
    "supplier_enrollment": 1,
    "candidate": 2,
    "award": 3,
    "contract": 4,
    "acceptance": 4,
}
_ANCILLARY_SERVICE_TITLE_RE = re.compile(
    r"监理|造价|招标代理|代理服务|工程咨询|全过程咨询|检测|监测|测绘|勘察|设计|审计|评估|跟踪审计"
)
_REBID_TITLE_RE = re.compile(r"二次|三次|第[二三四五2-9]次|重新招标|重招|再次")
_ACTIVE_REOPEN_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
    "amendment", "clarification", "candidate",
})


def _valid_member_pub_dt(m: dict) -> datetime | None:
    pub_raw = (m.get("published_at") or {}).get("value") if isinstance(m.get("published_at"), dict) else None
    obs_raw = m.get("observed_at")
    return sanitize_published_at(_instant_dt({"value": pub_raw} if pub_raw else None), _instant_dt(obs_raw))


def _selected_title_member(members) -> dict:
    """Prefer main execution/works/goods notices ahead of ancillary consulting/supervision notices."""
    return min(
        members,
        key=lambda n: (
            1 if _ANCILLARY_SERVICE_TITLE_RE.search(((n.get("title") or {}).get("value") or "")) else 0,
            _NOTICE_TYPE_TITLE_PRIORITY.get(n["notice_type"], 5),
            ((n.get("published_at") or {}).get("value") or ""),
            n["id"],
        ),
    )


def compute_project_stage(members) -> str:
    """Compute order-independent canonical project stage across all linked notices."""
    types = {m.get("notice_type") for m in members}
    if "acceptance" in types:
        results = {
            ((m.get("acceptance") or {}).get("result") or "")
            for m in members if m.get("notice_type") == "acceptance"
        }
        if "failed" in results:
            return "acceptance_failed"
        if "partial" in results:
            return "partially_accepted"
        return "accepted"
    if "contract" in types:
        return "contracted"
    if "award" in types:
        return "awarded"
    if types & {"termination", "failure"}:
        term_dts = [
            dt
            for m in members
            if m.get("notice_type") in ("termination", "failure")
            and (dt := _valid_member_pub_dt(m)) is not None
        ]
        if term_dts:
            t_end = max(term_dts)
            reopened_types: set[str] = set()
            for m in members:
                nt = m.get("notice_type")
                if nt not in _ACTIVE_REOPEN_TYPES:
                    continue
                mdt = _valid_member_pub_dt(m)
                if mdt is None:
                    continue
                if mdt > t_end:
                    reopened_types.add(nt)
                elif mdt.date() == t_end.date() and _REBID_TITLE_RE.search(((m.get("title") or {}).get("value") or "")):
                    reopened_types.add(nt)
            if reopened_types:
                if "candidate" in reopened_types:
                    return "candidate_published"
                if reopened_types & {"amendment", "clarification"}:
                    return "amended"
                return "announced"
        if "termination" in types:
            return "terminated"
        return "failed"
    if "candidate" in types:
        return "candidate_published"
    if types & {"amendment", "clarification"}:
        return "amended"
    if types & {
        "tender", "prequalification", "inquiry", "consultation",
        "negotiation", "single_source", "framework", "price_limit",
    }:
        return "announced"
    return "intent"


def _emit(conn, name, notice, project_id, rights_tags, **extra):
    name = f"tendering.{name}.v1"
    data = {"project_id": project_id, "notice_id": notice["id"], "fact_version": notice["version"],
            "rights_tags": rights_tags, **extra}
    payloads.validator(name, {}).validate(data)
    writer.append(conn, outbox.Event(type=name, subject=notice["id"], partition_key=project_id or notice["id"], data=data))


def _normalize_buyer_key_name(name: str) -> str:
    """Normalize trivial whitespace and fullwidth/ASCII parentheses within one source namespace."""
    cleaned = name.strip().replace("(", "（").replace(")", "）")
    return re.sub(r"\s+", " ", cleaned)


def _identity(revision, notice):
    namespace = NAMESPACES.get(revision.source_id)
    code = notice.get("project_code", {})
    buyer = notice.get("buyer", {})
    if namespace is None:
        return None, "pending_namespace"
    if notice["notice_type"] not in PROJECT_ELIGIBLE_NOTICE_TYPES:
        return None, "pending_notice_type"
    if not code.get("value", "").strip() or not code.get("prov"):
        return None, "pending_project_code"
    if not buyer.get("name_raw", "").strip() or not buyer.get("prov"):
        return None, "pending_buyer"
    code_value = code["value"].strip()  # 不删连字符、不改大小写、不猜年份
    if is_junk_project_code(code_value) or len(code_value.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None, "pending_project_code"
    if any(lot.get("project_code", {}).get("value", code_value).strip() != code_value
           for lot in notice.get("lots", [])):
        return None, "pending_conflicting_code"
    buyer_name = buyer["name_raw"].strip()
    if not buyer.get("uscc") and len(buyer_name.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
        return None, "pending_buyer"
    # name仅在该来源命名空间内作受约束键，不宣称组织已解析。同名异体若提供USCC则分离。
    buyer_key = "uscc:" + buyer["uscc"] if buyer.get("uscc") else "name:" + _normalize_buyer_key_name(buyer_name)
    return (namespace, buyer_key, code_value), "confirmed"


def lock_identities(conn, *revisions):
    keys = set()
    for revision in revisions:
        for fact in revision.facts:
            identity, _ = _identity(revision, fact)
            if identity:
                keys.add(json.dumps(identity, ensure_ascii=False))
    for key in sorted(keys):
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp:" + key})


def _confirmed_prior_project_id(conn, notice_id: str) -> str | None:
    return conn.execute(text("""
        SELECT project_id FROM (
            SELECT project_id, 1 AS prio, notice_version AS seq
            FROM dom_notice_links
            WHERE notice_id = :n AND status = 'confirmed' AND project_id IS NOT NULL
            UNION ALL
            SELECT project_id, 0 AS prio, notice_version AS seq
            FROM dom_notice_link_resolutions
            WHERE notice_id = :n AND status = 'confirmed' AND project_id IS NOT NULL
        ) t
        ORDER BY prio ASC, seq DESC
        LIMIT 1
    """), {"n": notice_id}).scalar_one_or_none()


def _has_confirmed_prior_link(conn, notice_id: str) -> bool:
    return _confirmed_prior_project_id(conn, notice_id) is not None


def _has_any_prior_link_row(conn, notice_id: str, version: int) -> bool:
    return bool(conn.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM dom_notice_links WHERE notice_id = :n AND notice_version < :v
            UNION ALL
            SELECT 1 FROM dom_notice_link_resolutions WHERE notice_id = :n AND notice_version < :v
        )
    """), {"n": notice_id, "v": version}).scalar_one())


def _sync_notices_current_project(conn, project_id: str, project: dict) -> None:
    notice_ids = list(project.get("notice_ids") or ())
    if not notice_ids:
        return
    conn.execute(
        text("""
            UPDATE dom_proc_notices_current
            SET project_id = :pid,
                project_stage = :stage,
                project_notice_count = :cnt
            WHERE fact_id = ANY(:ids)
        """),
        {"pid": project_id, "stage": project["stage"], "cnt": len(notice_ids), "ids": notice_ids},
    )


def aggregate_notice(conn, revision, notice, *, resolution_rule: str | None = None):
    identity, status = _identity(revision, notice)
    project_id, project, active_project = None, None, None
    stage_refreshed = False
    if notice["version"] > 1:
        prior_pid = _confirmed_prior_project_id(conn, notice["id"])
        if prior_pid is not None:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + prior_pid})
            prev = fact_version(conn, prior_pid)
            proj_row = conn.execute(text("SELECT source_id, source_key FROM dom_facts WHERE id=:p"), {"p": prior_pid}).first()
            if prev and proj_row and not is_junk_project_code((prev.get("project_code") or {}).get("value")):
                members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d
                    JOIN dom_fact_versions v ON v.fact_id=d.notice_id AND v.version=d.notice_version
                    WHERE d.project_id=:p AND d.project_version=:v"""),
                    {"p": prior_pid, "v": prev["version"]}).scalars().all()
                if notice["id"] in {m["id"] for m in members}:
                    updated_members = [m for m in members if m["id"] != notice["id"]] + [notice]
                    if compute_project_stage(updated_members) != prev.get("stage"):
                        project = _write_project(conn, revision, notice, prior_pid, members, prev, proj_row.source_id, proj_row.source_key)
                        active_project = project or prev
                        project_id = prior_pid
                        identity, status = None, "confirmed"
                        stage_refreshed = True
                        if active_project:
                            _sync_notices_current_project(conn, project_id, active_project)
                        if project and prev.get("stage") != project["stage"]:
                            _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                                  **{"from": prev.get("stage"), "to": project["stage"]})
            if not stage_refreshed:
                identity, status = None, "pending_revision"
        elif resolution_rule is None and not _has_any_prior_link_row(conn, notice["id"], notice["version"]):
            # 保留已确认聚合依据不变；无前序关联行的历史v2补回填亦保守保持 pending_revision。
            identity, status = None, "pending_revision"
    if identity and not stage_refreshed:
        namespace, buyer_key, code = identity
        lock = json.dumps(identity, ensure_ascii=False)
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp:" + lock})
        project_id = conn.execute(text("""SELECT project_id FROM dom_project_keys
            WHERE namespace=:n AND buyer_key=:b AND project_code=:c"""),
            {"n": namespace, "b": buyer_key, "c": code}).scalar_one_or_none()
        if project_id is None:
            project_id = ids.new("pp")
            conn.execute(text("""INSERT INTO dom_project_keys VALUES (:n,:b,:c,:p,:r)"""),
                         {"n": namespace, "b": buyer_key, "c": code, "p": project_id, "r": RULE})
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + project_id})
        prev = fact_version(conn, project_id)
        members = []
        if prev:
            members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d
                JOIN dom_fact_versions v ON v.fact_id=d.notice_id AND v.version=d.notice_version
                WHERE d.project_id=:p AND d.project_version=:v"""),
                {"p": project_id, "v": prev["version"]}).scalars().all()
        project = _write_project(conn, revision, notice, project_id, members, prev, namespace, lock)
        active_project = project or prev
        if active_project:
            _sync_notices_current_project(conn, project_id, active_project)
        if project and (not prev or prev["stage"] != project["stage"]):
            _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                  **{"from": prev["stage"] if prev else None, "to": project["stage"]})
    reason = {"rule": resolution_rule or RULE, "source_id": revision.source_id, "identity": identity,
              "project_code": notice.get("project_code"), "buyer": notice.get("buyer"),
              "project_version": active_project["version"] if active_project else None,
              "lots": "unconfirmed: no cross-notice lot evidence"}
    if resolution_rule is not None:
        conn.execute(text("""
            INSERT INTO dom_notice_link_resolutions (notice_id, notice_version, rule_version, project_id, status, reason)
            VALUES (:n, :v, :r, :p, :s, CAST(:reason AS jsonb))
            ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
        """), {"n": notice["id"], "v": notice["version"], "r": resolution_rule,
               "p": project_id, "s": status, "reason": json.dumps(reason, ensure_ascii=False)})
        if project_id:
            _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                  method="project_code", confidence=1, status="confirmed")
            if notice["notice_type"] == "award":
                _emit(conn, "result.published", notice, project_id, active_project["rights_tags"], stage="award", lot_ids=[])
    else:
        conn.execute(text("INSERT INTO dom_notice_links VALUES (:n,:v,:p,:s,CAST(:r AS jsonb))"),
                     {"n": notice["id"], "v": notice["version"], "p": project_id, "s": status,
                      "r": json.dumps(reason, ensure_ascii=False)})
        if notice["version"] == 1:
            event_rights = active_project["rights_tags"] if active_project else notice["rights_tags"]
            _emit(conn, "notice.published", notice, project_id, event_rights, notice_type=notice["notice_type"])
            if project_id:
                _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                      method="project_code", confidence=1, status="confirmed")
            if notice["notice_type"] == "award":
                _emit(conn, "result.published", notice, project_id, event_rights, stage="award", lot_ids=[])
        elif project_id:
            _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                  method="project_code", confidence=1, status="confirmed")


def _write_project(conn, revision, notice, project_id, members, prev, source_id, source_key):
    """唯一采购投影写入原语；refs是同次写入deps的公开投影。"""
    members = sorted({m["id"]: m for m in [*members, notice]}.values(), key=lambda n: ((n.get("published_at") or {}).get("value", ""), n["id"]))
    # 主体工程/采购招标标题优先于监理/造价/代理等附属服务及中标/合同标题；相同语义输入选择稳定。
    selected = _selected_title_member(members)
    stage = compute_project_stage(members)
    body = {"stage": stage, "title": selected["title"], "buyer": selected["buyer"],
            "project_code": selected["project_code"], "notice_ids": [n["id"] for n in members],
            "notice_refs": [{"id": n["id"], "version": n["version"]} for n in members], "lots": []}
    rights = sorted({tag for n in members for tag in n["rights_tags"]})
    derivation = hashlib.sha256(json.dumps([RULE, [(n["id"], n["version"]) for n in members]],
                                          sort_keys=True).encode()).hexdigest()
    project = write_version(conn, revision, body, fact_id=project_id, version=prev["version"] if prev else 0,
                            prev=prev, object_type=PROJECT_TYPE, model=models.ProcurementProject,
                            schema_version="1.3.0", source_id=source_id, source_key=source_key,
                            derivation_key=derivation, rights_tags=rights, compare_evidence=True, defer_closure=True)
    if project:
        for member in members:
            conn.execute(text("INSERT INTO dom_project_dependencies VALUES (:p,:v,:n,:nv)"),
                         {"p": project_id, "v": project["version"], "n": member["id"], "nv": member["version"]})
        from . import requirements
        from miaoqia.evidence.api import Unbound
        try:
            closure = requirements.members(conn, members)
        except Unbound:
            pass  # Legacy members stay local-only until explicit, proven backfill.
        else:
            requirements.put(conn, project, closure)
    return project


def refresh_enriched_member(conn, revision, notice, receipt):
    """只从本事务已持久化receipt读取source-base；不接受请求传入trusted布尔值。"""
    proof = conn.execute(text("SELECT * FROM dom_enrichment_receipts WHERE run_key=:r AND notice_id=:n AND output_version=:v"),
                         {"r": receipt, "n": notice["id"], "v": notice["version"]}).mappings().one()
    base = fact_version(conn, notice["id"], proof["source_base_version"])
    root_link = conn.execute(text("SELECT * FROM dom_notice_links WHERE notice_id=:n AND notice_version=:v"),
                             {"n": notice["id"], "v": base["version"]}).mappings().one_or_none()
    if root_link is None or root_link["status"] != "confirmed":
        res_link = conn.execute(text("""
            SELECT project_id, status FROM dom_notice_link_resolutions
            WHERE notice_id=:n AND notice_version=:v AND status='confirmed'
            ORDER BY recorded_at DESC LIMIT 1
        """), {"n": notice["id"], "v": base["version"]}).mappings().first()
        if res_link is not None:
            root_link = res_link
    identity_fields = lambda n: (n["notice_type"], n.get("project_code", {}).get("value"),
                                n.get("buyer", {}).get("name_raw"), n.get("buyer", {}).get("uscc"))
    if identity_fields(base) != identity_fields(notice) or base["revision_ref"] != notice["revision_ref"]:
        raise ValueError("增强不得改变来源身份")
    project_id, project = None, None
    if root_link and root_link["status"] == "confirmed" and root_link["project_id"]:
        project_id = root_link["project_id"]
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + project_id})
        prev = fact_version(conn, project_id)
        # 正常聚合和刷新还需共用同一个身份锁，调用方已先持有source→identity锁。
        row = conn.execute(text("SELECT source_id,source_key FROM dom_facts WHERE id=:p"), {"p": project_id}).one()
        members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d JOIN dom_fact_versions v
            ON v.fact_id=d.notice_id AND v.version=d.notice_version WHERE d.project_id=:p AND d.project_version=:v"""),
            {"p": project_id, "v": prev["version"]}).scalars().all()
        if notice["id"] not in {m["id"] for m in members}:
            raise ValueError("source-base不是已接受项目成员")
        project = _write_project(conn, revision, notice, project_id, members, prev, row.source_id, row.source_key)
        active = project or prev
        if active:
            _sync_notices_current_project(conn, project_id, active)
    reason = {"rule": RULE, "enrichment_receipt": receipt, "source_base_version": base["version"],
              "project_version": project["version"] if project else None}
    conn.execute(text("INSERT INTO dom_notice_links VALUES (:n,:v,:p,:s,CAST(:r AS jsonb))"),
                 {"n": notice["id"], "v": notice["version"], "p": project_id,
                  "s": "confirmed" if project_id else "pending_revision", "r": json.dumps(reason)})
