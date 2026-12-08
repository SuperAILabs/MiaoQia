"""Reconcile current owner versions into a minimal public discovery DTO."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import re
import time

from sqlalchemy import bindparam, text

from miaoqia.acquisition.api import ID as SOURCE_ID
from miaoqia.evidence.api import ProvenanceIntegrityError, Unbound
from miaoqia.kernel import outbox, payloads
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.derivation import fingerprint

from ..api import FACT_UPSERTED
from ..api.search_projection import DiscoveryDecision, InvalidProjectionEvent, ProjectionUnavailable
from ..domain.notice_projection import (
    _EPC_TAIL_SERVICE_RE,
    _JOINT_WORKS_SUP_RE,
    _WORKS_CONSTRUCTION_EXEMPT_RE,
    TERMINAL_DEADLINE_NOTICE_TYPES,
    TERMINAL_PROJECT_STAGES,
    _instant_dt,
    _safe_org_name,
    derive_fallback_project_stage,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_search_metadata_fields,
    is_junk_project_code,
    resolve_effective_published_at,
    sanitize_published_at,
)
from . import requirements

DOMAIN = "INF-PROC"
KINDS = {"tendering.notice": ("notice", "ntc"), "tendering.procurement_project": ("fact", "pp")}
RIGHTS_CHANGED = "acquisition.source.rights_changed.v1"
EVENT_SOURCES = {
    FACT_UPSERTED: "domain-intelligence",
    RIGHTS_CHANGED: "acquisition",
    "evidence.snapshot.created.v1": "evidence",
    "evidence.extraction.revised.v1": "evidence",
    "evidence.enrichment.completed.v1": "evidence",
    "evidence.enricher.promoted.v1": "evidence",
    "entity.entity.created.v1": "entity-graph",
    "entity.entity.updated.v1": "entity-graph",
    "entity.merge.applied.v1": "entity-graph",
    "entity.merge.reverted.v1": "entity-graph",
}
MAX_BATCH = 32
_FACT_ID = re.compile(r"(ntc|pp)_[0-9A-HJKMNP-TV-Z]{26}")
_PROVINCIAL_MIRROR_GROUPS = {
    "anhui-ggzy-construction": "anhui-ggzy",
    "hefei-ggzy-engineer": "anhui-ggzy",
}
_MIRROR_PARTNERS = {
    "anhui-ggzy-construction": "hefei-ggzy-engineer",
    "hefei-ggzy-engineer": "anhui-ggzy-construction",
}
_NATIONAL_MIRROR_SOURCE = "national-public-resources"
_REGIONAL_GGZY_MIRROR_SOURCES = (
    "sichuan-ggzy-construction",
    "anhui-ggzy-construction",
    "hefei-ggzy-engineer",
    "beijing-ggzy",
    "jiangsu-ggzy-construction",
    "changzhou-ggzy",
    "suzhou-ggzy-trade",
    "xuzhou-ggzy",
    "henan-ggzy-homepage-direct",
    "hubei-ggzy-construction",
    "hunan-ggzy-construction",
    "jiangxi-ggzy-announcements",
    "shaanxi-ggzy-construction",
    "shijiazhuang-ggzy-construction",
    "chongqing-ggzy-trade-014",
    "luzhou-ggzy-tzgg",
    "tibet-ggzy-construction",
    "xinjiang-ggzy-construction",
    "shanxi-prec",
    "shenzhen-ggzy",
    "zhejiang-ggzy",
    "nanjing-ggzy",
)
_REGIONAL_GGZY_MIRROR_SET = frozenset(_REGIONAL_GGZY_MIRROR_SOURCES)
_MIRROR_ANCILLARY_RE = re.compile(
    r"监理|造价|招标代理|代理服务|工程咨询|全过程咨询|检测|监测|测绘|勘察|设计|审计|评估|跟踪审计"
)
_MIRROR_BRACKET_RE = re.compile(r"【[^】]*】|\[[^\]]*\]|[（(]\s*第?[一二三四五六七八九十0-9]+次\s*[）)]")
_MIRROR_STAGE_SUFFIX_RE = re.compile(
    r"(?:的)?(?:非政府采购|政府采购)?(?:公开|邀请)?(?:竞争性磋商|竞争性谈判|单一来源|资格预审|中标候选人|成交候选人|中标结果|成交结果|结果|招标|采购|询价|磋商|谈判|更正|变更|澄清|补遗|答疑|中标|成交|合同|终止|废标|流标|验收)"
    r"(?:结果)?(?:公告|公示|通知|函)?$|的$"
)
_MIRROR_PUNCT_SPACE_RE = re.compile(r"[\s\-—_（）()【】\[\]、，,。.：:;；/／]+")
_MIRROR_STAGE_RANK = {
    "intent": 1,
    "announced": 2,
    "amended": 3,
    "candidate_published": 4,
    "awarded": 5,
    "terminated": 5,
    "failed": 5,
    "contracted": 6,
    "partially_accepted": 7,
    "acceptance_failed": 7,
    "accepted": 7,
}


def _mirror_title_scope(title: str) -> str:
    t = title or ""
    if not _MIRROR_ANCILLARY_RE.search(t):
        return "main"
    if not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t) or (_EPC_TAIL_SERVICE_RE.search(t) and not _JOINT_WORKS_SUP_RE.search(t)):
        return "ancillary"
    return "main"


def _mirror_core_title(title: str) -> str:
    s = _MIRROR_BRACKET_RE.sub("", (title or "").strip())
    for _ in range(2):
        nxt = _MIRROR_STAGE_SUFFIX_RE.sub("", s).strip()
        if nxt == s or not nxt:
            break
        s = nxt
    core = _MIRROR_PUNCT_SPACE_RE.sub("", s)
    return core if len(core) >= 8 else ""


def _mirror_buyer_key(buyer: object) -> str | None:
    if not isinstance(buyer, dict):
        return None
    if isinstance(buyer.get("uscc"), str) and buyer["uscc"].strip():
        return "uscc:" + buyer["uscc"].strip()
    raw = buyer.get("name_raw")
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = _canon.clean_org_name(raw)
    if not cleaned:
        cleaned = re.sub(r"\s+", " ", _canon.to_halfwidth_ascii(raw.strip()))
    return ("name:" + cleaned) if cleaned else None
_CURRENT = """
SELECT f.id, f.object_type, f.current_version, v.content
FROM dom_facts f JOIN dom_fact_versions v ON (v.fact_id,v.version) = (f.id,f.current_version)
"""
_TYPES = tuple(KINDS)


@lru_cache
def _validator(name):
    return payloads.validator(name, {})


def _event(value):
    try:
        outbox.validate(value)
    except outbox.InvalidEnvelope as exc:
        raise InvalidProjectionEvent("invalid CloudEvent envelope") from exc
    name = value["type"]
    producer = EVENT_SOURCES.get(name)
    if producer is None or value["miaoqiazone"] != "public" or value["source"] != f"miaoqia/{producer}":
        raise InvalidProjectionEvent("unexpected projection event producer or scope")
    data = value["data"]
    if not _validator(name).is_valid(data):
        raise InvalidProjectionEvent("invalid projection event payload")
    subject_field = {FACT_UPSERTED: "fact_id", RIGHTS_CHANGED: "source_id"}.get(name)
    if subject_field and value.get("subject") != data[subject_field]:
        raise InvalidProjectionEvent("owner event subject mismatch")
    return name, data


def _kind(object_type, fact_id):
    kind, prefix = KINDS[object_type]
    match = _FACT_ID.fullmatch(fact_id)
    if match is None or match[1] != prefix:
        raise InvalidProjectionEvent("fact type and identity mismatch")
    return kind


def _sources(conn, fact):
    if fact["classification"] != "public":
        return frozenset()
    try:
        closure = requirements.read(conn, fact)
    except Unbound:
        return frozenset()
    # Pure public source input only. References and derivations with special tags
    # require a separately reviewed discovery contract.
    if closure.references or not 1 <= len(closure.sources) <= 64 or not closure.dependencies:
        return frozenset()
    if any(not SOURCE_ID.fullmatch(g.source_id) or g.tags != (f"public:{g.source_id}",) for g in closure.sources):
        return frozenset()
    sources = frozenset(g.source_id for g in closure.sources)
    if sorted(fact["rights_tags"]) != sorted(f"public:{source}" for source in sources):
        raise ProjectionUnavailable("fact metadata disagrees with its source closure")
    return sources


def _wrapped(fact, field, key="value"):
    return fact.get(field, {}).get(key)


def _chunk_metadata(fact, *, current_notice: dict | None = None):
    """Minimal metadata matching contracts/apis/data-api/openapi.yaml NoticeChunkReadMetadata."""
    fields = {}
    identifiers = [fact["id"]]
    for value in (_wrapped(fact, "notice_code"), _wrapped(fact, "project_code")):
        if value and value not in identifiers:
            identifiers.append(value)
    fields["identifiers"] = identifiers
    for key, value in (
        ("title", _wrapped(fact, "title")),
        ("notice_type", fact.get("notice_type")),
        ("region", effective_region_code(fact)),
    ):
        if value:
            fields[key] = value
    # The project's first_published_at is a different field from the notice's publication.
    obs_raw = fact.get("observed_at")
    obs_dt = None
    if isinstance(obs_raw, str) and obs_raw.strip():
        obs_dt = datetime.fromisoformat(obs_raw.strip().replace("Z", "+00:00"))
        if obs_dt.tzinfo is None:
            raise ProjectionUnavailable("stored observation time lacks timezone")
    published = _wrapped(fact, "published_at")
    body_pub_dt = None
    if published:
        body_pub_dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
        if body_pub_dt.tzinfo is None:
            raise ProjectionUnavailable("stored publication time lacks timezone")
    if isinstance(fact.get("id"), str) and fact["id"].startswith("ntc_"):
        cn_pub = current_notice.get("published_at") if isinstance(current_notice, dict) else None
        cn_src = current_notice.get("published_at_source") if isinstance(current_notice, dict) else None
        cn_est = current_notice.get("published_at_estimated") if isinstance(current_notice, dict) else None
        cn_first_obs = current_notice.get("first_observed_at") if isinstance(current_notice, dict) else None
        if isinstance(cn_pub, datetime) and cn_pub.tzinfo is not None and isinstance(cn_src, str) and cn_src:
            eff_pub_dt, pub_source, pub_est = cn_pub, cn_src, bool(cn_est)
        else:
            eff_pub_dt, pub_source, pub_est = resolve_effective_published_at(body_pub_dt, None, cn_first_obs, obs_dt)
        if eff_pub_dt is not None:
            fields["published_at"] = eff_pub_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            fields["_published_at_source"] = pub_source
            fields["_published_at_estimated"] = pub_est
    elif body_pub_dt is not None:
        dt = sanitize_published_at(body_pub_dt, obs_dt)
        if dt is not None:
            fields["published_at"] = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return fields


def _metadata(fact, *, current_notice: dict | None = None):
    fields = _chunk_metadata(fact, current_notice=current_notice)
    pub_source = fields.pop("_published_at_source", None)
    pub_est = fields.pop("_published_at_estimated", None)
    if isinstance(pub_source, str) and pub_source:
        fields["published_at_source"] = pub_source
    if isinstance(pub_est, bool):
        fields["published_at_estimated"] = pub_est
    obs = fact.get("observed_at")
    if isinstance(obs, str) and obs.strip():
        dt = datetime.fromisoformat(obs.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ProjectionUnavailable("stored observation time lacks timezone")
        fields["observed_at"] = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    extracted = extract_search_metadata_fields(fact)
    identifiers = list(fields["identifiers"])
    for value in extracted.pop("extra_identifiers", ()):
        if value and value not in identifiers:
            identifiers.append(value)
    fields["identifiers"] = identifiers[:65]
    for ts_key in ("bid_submission_at", "doc_obtain_end_at"):
        ts_val = extracted.pop(ts_key, None)
        if ts_val is not None:
            fields[ts_key] = ts_val.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    fields.update(extracted)
    return fields


def _budget(conn, deadline):
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise ProjectionUnavailable("projection deadline")
    conn.execute(
        text("SELECT set_config('statement_timeout', :ms, true), "
             "set_config('idle_in_transaction_session_timeout', :ms, true)"),
        {"ms": str(remaining)},
    )


@dataclass
class Prepared:
    mutations: list[dict]
    owner: "Projection"
    versions: dict
    revisions: dict
    source_ids: frozenset[str]
    decision: DiscoveryDecision | None
    next_after: str | None = None

    def confirm(self, *, deadline):
        if self.decision is not None:
            self.owner.confirm(self, deadline=deadline)


class Projection:
    def __init__(self, database, policy, *, notice_chunks=None):
        self.database = database
        self.policy = policy
        self.notice_chunks = notice_chunks

    @property
    def page_size(self):
        # Opening one normalized notice can expand a fact into twelve chunks.
        return 1 if self.notice_chunks is not None else MAX_BATCH

    def _decide(self, source_ids, deadline):
        decision = self.policy.resolve(source_ids, deadline=deadline)
        if (
            not isinstance(decision, DiscoveryDecision)
            or type(decision.epoch) is not int or decision.epoch < 0
            or not isinstance(decision.approved, frozenset)
            or not decision.approved <= source_ids
        ):
            raise ProjectionUnavailable("invalid discovery policy decision")
        return decision

    def prepare(self, event, *, deadline, after=""):
        name, data = _event(event)
        if after and not (
            (name == RIGHTS_CHANGED or (name == FACT_UPSERTED and data.get("object_type") == "tendering.procurement_project"))
            and _FACT_ID.fullmatch(after)
        ):
            raise InvalidProjectionEvent("invalid source refresh continuation")
        if name not in (FACT_UPSERTED, RIGHTS_CHANGED):
            # These registered event families do not own notice/project revisions.
            return Prepared([], self, {}, {}, frozenset(), None)
        with self.database.tx() as conn:
            if name == FACT_UPSERTED:
                fact_id = data["fact_id"]
                if not isinstance(fact_id, str) or not _FACT_ID.fullmatch(fact_id):
                    # Unsupported object types may have other prefixes; validate via _for_fact after shared lock.
                    self._lock_facts(conn, (), deadline)
                    return self._prepare(conn, self._for_fact(conn, data), deadline)
                if fact_id.startswith("pp_") and data.get("object_type") == "tendering.procurement_project":
                    return self._prepare_project_upsert(conn, data, after, deadline)
                self._lock_facts(conn, (fact_id,), deadline)
                return self._prepare(conn, self._for_fact(conn, data), deadline)
            self._lock_global(conn, deadline)
            source_id = data["source_id"]
            trigger = self._decide(frozenset({source_id}), deadline)
            if trigger.epoch < data["rights_version"]:
                raise ProjectionUnavailable("current rights have not caught up with the event")
            page_size = self.page_size
            rows = self._for_source(conn, source_id, after=after, include_new=source_id in trigger.approved)
            prepared = self._prepare(conn, rows[:page_size], deadline, trigger=(source_id, trigger))
            if len(rows) > page_size:
                prepared.next_after = rows[page_size - 1]["id"]
            return prepared

    def prepare_snapshot_page(self, handles, *, deadline):
        if not isinstance(handles, list) or not 1 <= len(handles) <= self.page_size:
            raise ValueError("snapshot page requires a bounded list of fixed handles")
        expected = {}
        for handle in handles:
            if not isinstance(handle, dict) or set(handle) != {"id", "version"}:
                raise ValueError("invalid snapshot handle")
            fact_id, version = handle["id"], handle["version"]
            if (not isinstance(fact_id, str) or not _FACT_ID.fullmatch(fact_id)
                    or type(version) is not int or not 1 <= version < 2**31 or fact_id in expected):
                raise ValueError("invalid or repeated snapshot handle")
            expected[fact_id] = version
        with self.database.tx() as conn:
            self._lock_facts(conn, sorted(expected), deadline)
            rows = conn.execute(
                text(_CURRENT + " WHERE f.id=ANY(:ids) AND f.info_domain=:domain "
                     'AND f.object_type=ANY(:types) ORDER BY f.id COLLATE "C"'),
                {"ids": sorted(expected), "domain": DOMAIN, "types": list(_TYPES)},
            ).mappings().all()
            if {r["id"]: r["current_version"] for r in rows} != expected:
                raise ProjectionUnavailable("snapshot page no longer matches the current fixed versions")
            return self._prepare(conn, rows, deadline)

    def _lock_global(self, conn, deadline):
        _budget(conn, deadline)
        # Exclusive global lock for source-wide RIGHTS_CHANGED sweeps so no concurrent
        # per-fact export can commit stale rights revisions across the transition.
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('dom.public-search-projection'), 0)"))
        _budget(conn, deadline)

    def _lock_facts(self, conn, fact_ids, deadline):
        _budget(conn, deadline)
        # Lock-order DAG: shared global lock FIRST (blocks only against exclusive RIGHTS_CHANGED),
        # then exclusive per-fact lock(s) in ascending integer hash order (DISTINCT k ORDER BY k),
        # guaranteeing deadlock freedom even under 32-bit hashtext collisions and using 1 round-trip.
        conn.execute(text("SELECT pg_advisory_xact_lock_shared(hashtext('dom.public-search-projection'), 0)"))
        unique_ids = sorted(set(fact_ids))
        if unique_ids:
            _budget(conn, deadline)
            conn.execute(
                text("""
                    SELECT pg_advisory_xact_lock(hashtext('dom.public-search-projection:fact'), k)
                    FROM (
                        SELECT DISTINCT hashtext(id) AS k
                        FROM unnest(CAST(:ids AS text[])) AS id
                        ORDER BY k
                    ) AS keys
                """),
                {"ids": unique_ids},
            )
        _budget(conn, deadline)

    def _prepare_project_upsert(self, conn, data, after, deadline):
        fact_id = data["fact_id"]
        fact_version = data["fact_version"]
        dep_ids = conn.execute(
            text("""SELECT notice_id FROM dom_project_dependencies
                    WHERE project_id = :pid AND project_version = :ver"""),
            {"pid": fact_id, "ver": fact_version},
        ).scalars().all()
        if after == "" and fact_version == 1 and len(dep_ids) <= 1:
            self._lock_facts(conn, (fact_id,), deadline)
            return self._prepare(conn, self._for_fact(conn, data), deadline)

        all_ids = sorted({fact_id, *(nid for nid in dep_ids if isinstance(nid, str) and _FACT_ID.fullmatch(nid))})
        remaining = [fid for fid in all_ids if fid > after]
        page_size = self.page_size
        page_ids = remaining[:page_size]
        next_after = page_ids[-1] if len(remaining) > page_size else None

        self._lock_facts(conn, sorted({fact_id, *page_ids}), deadline)
        pp_rows = self._for_fact(conn, data)
        if not pp_rows:
            return self._prepare(conn, [], deadline)
        pp_fact = pp_rows[0]["content"]
        try:
            pp_sources = _sources(conn, pp_fact)
        except ProvenanceIntegrityError as exc:
            raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
        pp_live = bool(pp_sources and pp_sources <= self._decide(pp_sources, deadline).approved)
        if not pp_live:
            if after == "":
                return self._prepare(conn, pp_rows, deadline)
            return self._prepare(conn, [], deadline)

        rows = conn.execute(
            text(_CURRENT + ' WHERE f.id=ANY(:ids) AND f.info_domain=:domain '
                 'AND f.object_type=ANY(:types) ORDER BY f.id COLLATE "C"'),
            {"ids": page_ids, "domain": DOMAIN, "types": list(_TYPES)},
        ).mappings().all()
        prepared = self._prepare(conn, rows, deadline)
        if next_after is not None:
            prepared.next_after = next_after
        return prepared

    def _for_fact(self, conn, data):
        fact_id = data["fact_id"]
        supported = data["info_domain"] == DOMAIN and data["object_type"] in KINDS
        if supported:
            _kind(data["object_type"], fact_id)
        fixed = conn.execute(
            text("""SELECT v.snapshot_ref,v.revision_ref,v.schema_version,v.changed_fields,v.rights_tags
                    FROM dom_fact_versions v WHERE v.fact_id=:id AND v.version=:version"""),
            {"id": fact_id, "version": data["fact_version"]},
        ).mappings().one_or_none()
        row = conn.execute(
            text(_CURRENT + " WHERE f.id=:id AND f.info_domain=:domain AND f.object_type=:type"),
            {"id": fact_id, "domain": data["info_domain"], "type": data["object_type"]},
        ).mappings().one_or_none()
        if row is None or fixed is None:
            raise ProjectionUnavailable("fact referenced by event is not available")
        if any(data[key] != value for key, value in fixed.items()):
            raise InvalidProjectionEvent("event does not match the fixed fact")
        if row["current_version"] > data["fact_version"]:
            return []
        if row["current_version"] != data["fact_version"]:
            raise ProjectionUnavailable("current version has not caught up with the event")
        return [row] if supported else []

    def _for_source(self, conn, source_id, *, after, include_new):
        return conn.execute(text(_CURRENT + """
          WHERE f.id IN (
              SELECT fact_id FROM dom_search_projection WHERE source_ids @> ARRAY[:source]::text[]
              UNION
              SELECT r.fact_id FROM dom_version_requirements r
              JOIN dom_facts cf ON (cf.id,cf.current_version)=(r.fact_id,r.version)
              WHERE :include_new AND (r.closure->'sources') @> jsonb_build_array(jsonb_build_object('source_id', :source))
          )
          AND f.info_domain=:domain AND f.object_type=ANY(:types)
          AND f.id COLLATE "C" > :after
          ORDER BY f.id COLLATE "C" LIMIT :limit
        """), {"source": source_id, "include_new": include_new, "domain": DOMAIN,
               "after": after, "types": list(_TYPES), "limit": self.page_size + 1}).mappings().all()

    def _prepare(self, conn, rows, deadline, *, trigger=None):
        versions, candidates = {}, []
        for row in rows:
            fact = row["content"]
            fact_id, version = row["id"], row["current_version"]
            if fact["id"] != fact_id or fact["version"] != version or fact["info_domain"] != DOMAIN:
                raise ProjectionUnavailable("fixed fact identity mismatch")
            kind = _kind(row["object_type"], fact_id)
            versions[fact_id] = version
            try:
                sources = _sources(conn, fact)
            except ProvenanceIntegrityError as exc:
                raise ProjectionUnavailable("fixed source closure is inconsistent") from exc
            candidates.append((fact, kind, sources))
        source_ids = frozenset().union(*(groups for _, _, groups in candidates))
        for mirror_src, partner_src in _MIRROR_PARTNERS.items():
            if mirror_src in source_ids:
                source_ids |= {partner_src}
        if _NATIONAL_MIRROR_SOURCE in source_ids:
            source_ids |= _REGIONAL_GGZY_MIRROR_SET
        if source_ids & _REGIONAL_GGZY_MIRROR_SET:
            source_ids |= {_NATIONAL_MIRROR_SOURCE}
        if trigger is not None:
            source_id, previous = trigger
            source_ids |= {source_id}
        decision = self._decide(source_ids, deadline) if rows or trigger is not None else None
        if trigger is not None and (
            decision.epoch != previous.epoch or decision.approved & {source_id} != previous.approved
        ):
            raise ProjectionUnavailable("source rights changed during source refresh")
        mutations, revisions = [], {}
        approved = decision.approved if decision is not None else frozenset()
        for fact, kind, sources in candidates:
            live = bool(sources and sources <= decision.approved)
            projected = self._record(conn, fact, kind, sources, live, deadline, approved_sources=approved)
            if projected:
                mutations.extend(projected)
                revisions[fact["id"]] = projected[0]["revision"]
        _budget(conn, deadline)
        return Prepared(mutations, self, versions, revisions, source_ids, decision)

    def _resolve_notice_project(self, conn, fact, approved_sources):
        fact_id = fact["id"]
        version = fact["version"]
        has_res = conn.execute(text("SELECT to_regclass('public.dom_notice_link_resolutions')")).scalar_one() is not None
        has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
        res_expr = (
            "(SELECT r.project_id FROM dom_notice_link_resolutions r "
            "WHERE r.notice_id = :nid AND r.notice_version = :ver AND r.status = 'confirmed' "
            "ORDER BY r.recorded_at DESC LIMIT 1)"
            if has_res else "CAST(NULL AS text)"
        )
        curr_expr = (
            "(SELECT c.project_id FROM dom_proc_notices_current c "
            "WHERE c.fact_id = :nid AND c.project_id IS NOT NULL LIMIT 1)"
            if has_curr else "CAST(NULL AS text)"
        )
        project_id = conn.execute(
            text(f"""
                SELECT COALESCE(
                    {res_expr},
                    (SELECT l.project_id FROM dom_notice_links l
                     WHERE l.notice_id = :nid AND l.notice_version = :ver AND l.status = 'confirmed' LIMIT 1),
                    {curr_expr}
                )
            """),
            {"nid": fact_id, "ver": version},
        ).scalar_one_or_none()
        if not project_id:
            return None
        proj_content = conn.execute(
            text("""SELECT v.content FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.id = :pid"""),
            {"pid": project_id},
        ).scalar_one_or_none()
        if not isinstance(proj_content, dict):
            return None
        if is_junk_project_code((proj_content.get("project_code") or {}).get("value")):
            return None
        try:
            proj_sources = _sources(conn, proj_content)
        except ProvenanceIntegrityError:
            return None
        if not proj_sources or not proj_sources <= approved_sources:
            return None
        out = {"project_id": project_id, "project_group_key": project_id}
        stage = proj_content.get("stage")
        if isinstance(stage, str) and stage:
            out["project_stage"] = stage
        notice_ids = proj_content.get("notice_ids")
        out["project_notice_count"] = max(1, len(notice_ids) if isinstance(notice_ids, list) else 1)
        if isinstance(stage, str) and stage not in TERMINAL_PROJECT_STAGES:
            refs = [
                (ref["id"], ref["version"])
                for ref in (proj_content.get("notice_refs") or ())
                if isinstance(ref, dict) and isinstance(ref.get("id"), str) and isinstance(ref.get("version"), int)
            ]
            if refs:
                m_contents = [
                    c for c in conn.execute(
                        text("""
                            SELECT v.content
                            FROM unnest(CAST(:mids AS text[]), CAST(:mvers AS integer[])) AS req(fid, ver)
                            JOIN dom_fact_versions v ON v.fact_id = req.fid AND v.version = req.ver
                        """),
                        {"mids": [r[0] for r in refs], "mvers": [r[1] for r in refs]},
                    ).scalars().all()
                    if isinstance(c, dict)
                ]
                eff_deadlines = derive_project_effective_deadlines(stage, m_contents)
                for ts_key, ts_val in eff_deadlines.items():
                    out[f"_effective_{ts_key}"] = ts_val
        return out

    def _resolve_mirror_group(self, conn, fact, sources, approved_sources, current_stage):
        if len(sources) != 1:
            return None, None
        src = next(iter(sources))
        buyer_key = _mirror_buyer_key(fact.get("buyer"))
        if buyer_key is None:
            return None, None
        raw_title = _wrapped(fact, "title") or ""
        scope = _mirror_title_scope(raw_title)
        core_title = _mirror_core_title(raw_title)
        code = ((fact.get("project_code") or {}).get("value") or "").strip()
        has_valid_code = bool(code and not is_junk_project_code(code))
        has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
        buyer_name = _safe_org_name(fact.get("buyer"))
        fact_obs_dt = _instant_dt(fact.get("observed_at"))

        def _within_window(row_obs: object) -> bool:
            if fact_obs_dt is None:
                return True
            row_dt = _instant_dt(row_obs) if not isinstance(row_obs, datetime) else row_obs
            if row_dt is None or row_dt.tzinfo is None:
                return True
            return abs(row_dt - fact_obs_dt) <= timedelta(days=90)

        def _matching_rows(rows: list[dict]) -> list[dict]:
            matched: list[dict] = []
            for row in rows:
                row_title = row.get("title") or ""
                if _mirror_title_scope(row_title) != scope or not _within_window(row.get("observed_at")):
                    continue
                rc = (row.get("project_code") or "").strip() if isinstance(row.get("project_code"), str) else ""
                if has_valid_code and rc and rc == code:
                    matched.append(row)
                elif core_title and _mirror_core_title(row_title) == core_title:
                    matched.append(row)
            return matched

        def _query_partner_rows(psrcs: list[str]) -> list[dict]:
            if not (has_curr and buyer_name and len(buyer_name.encode("utf-8")) <= 1024 and psrcs):
                return []
            bnames = [buyer_name]
            if "(" in buyer_name or ")" in buyer_name:
                bnames.append(buyer_name.replace("(", "（").replace(")", "）"))
            stmt = text("""
                SELECT source_id, title, project_code, project_stage, observed_at
                FROM dom_proc_notices_current
                WHERE buyer_name IS NOT NULL
                  AND octet_length(buyer_name) <= 1024
                  AND buyer_name IN :bnames
                  AND source_id IN :psrcs
                ORDER BY observed_at DESC
                LIMIT 50
            """).bindparams(bindparam("bnames", expanding=True), bindparam("psrcs", expanding=True))
            return conn.execute(stmt, {"psrcs": list(psrcs), "bnames": bnames}).mappings().all()

        group_name = _PROVINCIAL_MIRROR_GROUPS.get(src)
        partner_src = _MIRROR_PARTNERS.get(src)

        def _provincial_fact_stage(cand_code: str) -> str | None:
            if not (partner_src and partner_src in approved_sources and cand_code):
                return None
            partner_ns = f"{partner_src}:buyer-project-code"
            sks = [json.dumps([partner_ns, buyer_key, cand_code], ensure_ascii=False)]
            if buyer_key.startswith("name:") and ("(" in buyer_key or ")" in buyer_key):
                legacy_bk = buyer_key.replace("(", "（").replace(")", "）")
                sks.append(json.dumps([partner_ns, legacy_bk, cand_code], ensure_ascii=False))
            partner_content = conn.execute(
                text("""SELECT v.content FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.info_domain = 'INF-PROC'
                          AND f.object_type = 'tendering.procurement_project'
                          AND f.source_id = :ns
                          AND f.source_key IN :sks
                          AND f.ordinal = 0
                        LIMIT 1""").bindparams(bindparam("sks", expanding=True)),
                {"ns": partner_ns, "sks": sks},
            ).scalar_one_or_none()
            if isinstance(partner_content, dict):
                try:
                    psrc = _sources(conn, partner_content)
                except ProvenanceIntegrityError:
                    psrc = frozenset()
                if psrc and psrc <= approved_sources:
                    if _mirror_title_scope(_wrapped(partner_content, "title") or "") == scope:
                        ps = partner_content.get("stage")
                        return ps if isinstance(ps, str) else None
            return None

        # Multi-partner national <-> regional GGZY mirror folding takes priority when national & regional both match
        if src == _NATIONAL_MIRROR_SOURCE:
            national_partners = [s for s in _REGIONAL_GGZY_MIRROR_SOURCES if s in approved_sources]
        elif src in _REGIONAL_GGZY_MIRROR_SET and _NATIONAL_MIRROR_SOURCE in approved_sources:
            national_partners = [_NATIONAL_MIRROR_SOURCE]
        else:
            national_partners = []
        if national_partners:
            nat_rows = _query_partner_rows(national_partners)
            nat_matched = _matching_rows(nat_rows)
            if nat_matched:
                combined_matched = list(nat_matched)
                if group_name and partner_src and partner_src in approved_sources:
                    prov_rows = _query_partner_rows([partner_src])
                    combined_matched.extend(_matching_rows(prov_rows))

                partner_stage = None
                valid_codes = {code} if has_valid_code else set()
                for r in combined_matched:
                    rc = (r.get("project_code") or "").strip() if isinstance(r.get("project_code"), str) else ""
                    if rc and not is_junk_project_code(rc):
                        valid_codes.add(rc)
                    ps = r.get("project_stage")
                    if isinstance(ps, str) and _MIRROR_STAGE_RANK.get(ps, 0) > _MIRROR_STAGE_RANK.get(
                        partner_stage or current_stage or "", 0
                    ):
                        partner_stage = ps

                if len(valid_codes) == 1:
                    only_code = next(iter(valid_codes))
                    if prov_ps := _provincial_fact_stage(only_code):
                        if _MIRROR_STAGE_RANK.get(prov_ps, 0) > _MIRROR_STAGE_RANK.get(
                            partner_stage or current_stage or "", 0
                        ):
                            partner_stage = prov_ps
                    digest = hashlib.sha256(f"{buyer_key}|{only_code}".encode("utf-8")).hexdigest()[:16]
                    return f"grp:ggzy-national:{scope}:{digest}", partner_stage
                if core_title:
                    digest = hashlib.sha256(f"{buyer_key}|{core_title}".encode("utf-8")).hexdigest()[:16]
                    return f"grp:ggzy-national:{scope}:t:{digest}", partner_stage

        if group_name and partner_src and partner_src in approved_sources:
            partner_rows = _query_partner_rows([partner_src])
            partner_stage = None

            def _maybe_upgrade_stage(ps: object) -> None:
                nonlocal partner_stage
                if isinstance(ps, str) and _MIRROR_STAGE_RANK.get(ps, 0) > _MIRROR_STAGE_RANK.get(
                    partner_stage or current_stage or "", 0
                ):
                    partner_stage = ps

            if not has_valid_code:
                matched_rows = [
                    r for r in partner_rows
                    if core_title and _within_window(r.get("observed_at"))
                    and _mirror_title_scope(r.get("title") or "") == scope
                    and _mirror_core_title(r.get("title") or "") == core_title
                ]
                if not matched_rows:
                    return None, None
                adopted_code = next(
                    (
                        str(r["project_code"]).strip()
                        for r in matched_rows
                        if isinstance(r.get("project_code"), str) and not is_junk_project_code(r["project_code"])
                    ),
                    None,
                )
                for r in matched_rows:
                    _maybe_upgrade_stage(r.get("project_stage"))
                if adopted_code:
                    code = adopted_code
                    digest = hashlib.sha256(f"{buyer_key}|{code}".encode("utf-8")).hexdigest()[:16]
                    group_key = f"grp:{group_name}:{scope}:{digest}"
                else:
                    digest = hashlib.sha256(f"{buyer_key}|{core_title}".encode("utf-8")).hexdigest()[:16]
                    return f"grp:{group_name}:{scope}:t:{digest}", partner_stage
            else:
                digest = hashlib.sha256(f"{buyer_key}|{code}".encode("utf-8")).hexdigest()[:16]
                group_key = f"grp:{group_name}:{scope}:{digest}"

            _maybe_upgrade_stage(_provincial_fact_stage(code))
            if has_curr and partner_rows:
                for r in _matching_rows(partner_rows):
                    _maybe_upgrade_stage(r.get("project_stage"))
            return group_key, partner_stage

        return None, None

    def _record(self, conn, fact, kind, sources, live, deadline, *, approved_sources=frozenset()):
        fact_id = fact["id"]
        old = conn.execute(text("SELECT * FROM dom_search_projection WHERE fact_id=:id"),
                           {"id": fact_id}).mappings().one_or_none()
        if not live and old is None:
            return []
        version = fact["version"] if live else old["public_version"]
        mutation = {
            "ref": {"kind": kind, "domain": DOMAIN, "id": fact_id, "version": str(version)},
            "withdrawn": not live,
        }
        current_notice = None
        if live and kind == "notice":
            has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
            if has_curr:
                row = conn.execute(text("""
                    SELECT published_at, published_at_source, published_at_estimated, first_observed_at
                    FROM dom_proc_notices_current WHERE fact_id = :id
                """), {"id": fact_id}).mappings().one_or_none()
                if row is not None:
                    current_notice = dict(row)
        if live:
            mutation["source_ids"] = sorted(sources)
            mutation.update(_metadata(fact, current_notice=current_notice))
            if kind == "notice":
                mutation["project_group_key"] = fact_id
                proj_meta = self._resolve_notice_project(conn, fact, approved_sources)
                if proj_meta:
                    eff_bid = proj_meta.pop("_effective_bid_submission_at", None)
                    eff_doc = proj_meta.pop("_effective_doc_obtain_end_at", None)
                    mutation.update(proj_meta)
                    if fact.get("notice_type") not in TERMINAL_DEADLINE_NOTICE_TYPES:
                        if "bid_submission_at" not in mutation and eff_bid:
                            mutation["bid_submission_at"] = eff_bid
                        if "doc_obtain_end_at" not in mutation and eff_doc:
                            mutation["doc_obtain_end_at"] = eff_doc
                else:
                    fallback_stage = derive_fallback_project_stage(fact)
                    if fallback_stage:
                        mutation["project_stage"] = fallback_stage
                mirror_key, partner_stage = self._resolve_mirror_group(
                    conn, fact, sources, approved_sources, mutation.get("project_stage"),
                )
                if mirror_key:
                    mutation["project_group_key"] = mirror_key
                if partner_stage:
                    mutation["project_stage"] = partner_stage
        texts = ()
        if live and kind == "notice" and self.notice_chunks is not None:
            document = self.notice_chunks.read(
                fact["snapshot_ref"], lambda groups: bool(groups) and all(
                    group.source_id in sources and group.tags == (f"public:{group.source_id}",) for group in groups
                ), deadline=deadline,
            )
            if document is None:
                raise ProjectionUnavailable("approved notice chunk snapshot unavailable")
            texts = tuple(span.text for span in document.spans)
        chunk_slots = max(old["chunk_slots"] if old else 0, len(texts))
        chunk_meta = _chunk_metadata(fact, current_notice=current_notice) if (live and texts) else None
        chunk_mutations = []
        for ordinal in range(chunk_slots):
            piece = {"ref": {**mutation["ref"], "kind": "chunk", "id": f"{fact_id}~{ordinal:02d}"},
                     "withdrawn": ordinal >= len(texts)}
            if not piece["withdrawn"]:
                piece["source_ids"] = sorted(sources)
                piece.update({k: chunk_meta[k] for k in ("identifiers", "region", "notice_type", "published_at")
                              if k in chunk_meta})
                piece["identifiers"] = [*piece["identifiers"], piece["ref"]["id"]]
                piece["text"] = texts[ordinal]
            chunk_mutations.append(piece)
        digest = fingerprint([mutation, *chunk_mutations]) if chunk_slots else fingerprint(mutation)
        revision = old["revision"] if old else 0
        if old is None or old["digest"] != digest:
            revision += 1
            conn.execute(text("""
                INSERT INTO dom_search_projection(fact_id,public_version,revision,digest,source_ids,chunk_slots)
                VALUES(:id,:version,:revision,:digest,:sources,:slots)
                ON CONFLICT(fact_id) DO UPDATE SET public_version=excluded.public_version,
                    revision=excluded.revision,digest=excluded.digest,source_ids=excluded.source_ids,
                    chunk_slots=excluded.chunk_slots
            """), {"id": fact_id, "version": version, "revision": revision,
                    "digest": digest, "sources": sorted(sources) if live else old["source_ids"], "slots": chunk_slots})
        return [{**row, "revision": revision} for row in (mutation, *chunk_mutations)]

    def confirm(self, prepared, *, deadline):
        if prepared.versions:
            with self.database.tx(deadline=deadline) as conn:
                rows = conn.execute(text("""
                  SELECT f.id, f.current_version, p.revision
                  FROM dom_facts f LEFT JOIN dom_search_projection p ON p.fact_id=f.id
                  WHERE f.id=ANY(:ids)
                """), {"ids": list(prepared.versions)}).all()
            if {row.id: row.current_version for row in rows} != prepared.versions or any(
                row.revision != prepared.revisions.get(row.id) for row in rows
            ):
                raise ProjectionUnavailable("current fact or export revision changed during export")
        if self._decide(prepared.source_ids, deadline) != prepared.decision:
            raise ProjectionUnavailable("current discovery rights changed during export")
