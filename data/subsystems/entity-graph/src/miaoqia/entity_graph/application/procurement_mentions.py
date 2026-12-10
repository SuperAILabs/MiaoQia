"""Application entrypoints for harvesting and reading public procurement organization mentions."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Connection

from miaoqia.domain_intelligence import api as domain_api
from miaoqia.kernel import reqctx
from miaoqia.sdk.canon import expand_org_aliases

from .canonical_aliases import record_unverified_brand_candidates
from ..domain.canonical_aliases import normalize_alias_key
from ..domain.procurement_mentions import (
    MAX_ORG_NAME_BYTES,
    ORG_ID_RE,
    PublicOrgMention,
    PublicOrgProfile,
    USCC_RE,
    VALID_ROLES,
    extract_procurement_org_mentions,
    extract_tier_c_brand_candidates,
    normalize_org_name,
)
from ..infrastructure import procurement_mentions as store


def _source_id_from_rights_tags(rights_tags: object) -> str:
    if isinstance(rights_tags, (list, tuple)):
        for tag in rights_tags:
            if isinstance(tag, str) and tag.startswith("public:"):
                candidate = tag.split(":", 1)[1].strip()
                if candidate:
                    return candidate
    return "unknown"


class ProcurementMentionHarvester:
    """Consumes public domain.fact.upserted.v1 events and harvests INF-PROC notice org mentions."""

    def __init__(self, facts: domain_api.Facts):
        self.facts = facts

    def on_fact_upserted(self, conn: Connection, env: dict) -> None:
        if env.get("miaoqiazone") != reqctx.PUBLIC or env.get("source") != f"miaoqia/{domain_api.NAME}":
            raise ValueError("领域事实事件必须来自公共 domain-intelligence 实例")
        data = env.get("data")
        if not isinstance(data, dict):
            raise ValueError("领域事实事件缺少 data 载荷")
        if data.get("info_domain") != "INF-PROC" or data.get("object_type") != "tendering.notice":
            return
        fact_id = data.get("fact_id")
        fact_version = data.get("fact_version")
        if not isinstance(fact_id, str) or not fact_id.startswith("ntc_"):
            raise ValueError(f"无效的采购公告标识：{fact_id!r}")
        if type(fact_version) is not int or fact_version < 1:
            raise ValueError(f"无效的采购公告版本号：{fact_version!r}")
        source_id = _source_id_from_rights_tags(data.get("rights_tags"))
        read = self.facts.get_fact(fact_id, domain_api.Basis("current"), version=fact_version)
        if read is None:
            raise LookupError(f"采购公告事实尚未可读：{fact_id}@v{fact_version}")
        if read.fact.get("id") != fact_id or read.fact.get("version") != fact_version:
            raise ValueError(f"读取到的事实版本与事件不一致：{fact_id}@v{fact_version}")
        harvest_procurement_notice(conn, read.fact, source_id=source_id, replace_version=True)


def harvest_procurement_notice(
    conn: Connection,
    fact: dict,
    *,
    source_id: str,
    replace_version: bool = False,
) -> list[PublicOrgMention]:
    """Extract and idempotently persist all verified org mentions and Tier C brand candidates from a notice fact."""
    mentions = extract_procurement_org_mentions(fact, source_id=source_id)
    replace_pairs: tuple[tuple[str, int], ...] = ()
    if replace_version and isinstance(fact.get("id"), str) and type(fact.get("version")) is int:
        replace_pairs = ((fact["id"], fact["version"]),)
    store.upsert_procurement_mentions(conn, mentions, replace_fact_versions=replace_pairs)
    tier_c_candidates = extract_tier_c_brand_candidates(fact)
    if tier_c_candidates:
        record_unverified_brand_candidates(conn, tier_c_candidates)
    return mentions


def get_public_org_profile(
    conn: Connection,
    *,
    uscc: str | None = None,
    name: str | None = None,
) -> PublicOrgProfile | None:
    """Fetch a public procurement org profile by exact USCC or normalized name (never merged)."""
    if uscc is None and name is None:
        raise ValueError("either uscc or name is required")
    if uscc is not None:
        if not isinstance(uscc, str) or not USCC_RE.fullmatch(uscc):
            raise ValueError(f"invalid USCC format: {uscc!r}")
        return store.get_profile(conn, uscc=uscc)
    norm = normalize_org_name(name or "")
    if not norm or len(norm.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        return None
    return store.get_profile(conn, name_norm=norm)


def list_public_org_mentions(
    conn: Connection,
    *,
    uscc: str | None = None,
    name: str | None = None,
    role: str | None = None,
    limit: int = 50,
) -> list[PublicOrgMention]:
    """List verified public procurement org mentions filtered by USCC, normalized name, and/or role."""
    if type(limit) is not int or not (1 <= limit <= 1000):
        raise ValueError(f"limit must be an integer in [1, 1000], got {limit!r}")
    if uscc is not None and (not isinstance(uscc, str) or not USCC_RE.fullmatch(uscc)):
        raise ValueError(f"invalid USCC format: {uscc!r}")
    if role is not None and role not in VALID_ROLES:
        raise ValueError(f"unsupported role: {role!r}")
    norm = normalize_org_name(name) if name is not None else None
    if name is not None and (not norm or len(norm.encode("utf-8")) > MAX_ORG_NAME_BYTES):
        return []
    return store.list_mentions(conn, uscc=uscc, name_norm=norm, role=role, limit=limit)


class OrganizationProfileReader:
    """Read-only portal into ent_public_org_profiles / ent_public_org_mentions."""

    def __init__(self, database):
        self.database = database

    def get_profile_by_id(self, org_id: str, *, deadline=None) -> PublicOrgProfile | None:
        if not isinstance(org_id, str) or not ORG_ID_RE.fullmatch(org_id):
            return None
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.get_profile_by_org_id(conn, org_id)

    def get_profile_with_sibling(
        self, org_id: str, *, deadline=None,
    ) -> tuple[PublicOrgProfile | None, PublicOrgProfile | None, set[str], set[str]]:
        """Resolve an org_id and any unambiguous same-name USCC/name_only sibling pair via indexed profile lookup."""
        if not isinstance(org_id, str) or not ORG_ID_RE.fullmatch(org_id):
            return None, None, set(), set()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            profile = store.get_profile_by_org_id(conn, org_id)
            if profile is None:
                return None, None, set(), set()
            same_name = store.get_profiles_by_name_norms(conn, (profile.name_norm,))
            usccs = [p for p in same_name if p.uscc is not None]
            names = [p for p in same_name if p.uscc is None]
            sibling: PublicOrgProfile | None = None
            if len(usccs) == 1 and len(names) == 1:
                sibling = usccs[0] if profile.uscc is None else names[0]
                if sibling.profile_key == profile.profile_key:
                    sibling = None
            to_fetch = [profile, sibling] if sibling is not None else [profile]
            sources_map = store.list_profile_sources_batch(conn, to_fetch)
            return (
                profile,
                sibling,
                sources_map.get(profile.profile_key, set()),
                sources_map.get(sibling.profile_key, set()) if sibling is not None else set(),
            )

    def profile_sources(
        self,
        profile: PublicOrgProfile,
        *,
        include_name_only: bool = False,
        deadline=None,
    ) -> set[str]:
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.list_profile_sources(
                conn, uscc=profile.uscc, name_norm=profile.name_norm, include_name_only=include_name_only,
            )

    def profile_mentions(
        self,
        profile: PublicOrgProfile,
        *,
        allowed_sources: frozenset[str],
        roles: tuple[str, ...] | None = None,
        recorded_cutoff: datetime | None = None,
        limit: int = 200,
        include_name_only: bool = False,
        deadline=None,
    ) -> tuple[list[PublicOrgMention], int]:
        if not allowed_sources:
            return [], 0
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.list_profile_mentions(
                conn,
                uscc=profile.uscc,
                name_norm=profile.name_norm,
                allowed_sources=allowed_sources,
                roles=roles,
                recorded_cutoff=recorded_cutoff,
                limit=limit,
                include_name_only=include_name_only,
            )

    def org_aliases(self, profile: PublicOrgProfile, *, deadline=None) -> list[str]:
        seen: set[str] = {profile.display_name}
        out: list[str] = []
        for alias in expand_org_aliases(profile.display_name):
            cleaned = alias.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            db_aliases = store.list_org_aliases(conn, name_norm=normalize_alias_key("org", profile.display_name))
        for alias in db_aliases:
            if alias not in seen:
                seen.add(alias)
                out.append(alias)
        return out[:24]

    def lookup_profiles(
        self,
        *,
        query: str | None = None,
        name: str | None = None,
        uscc: str | None = None,
        limit: int = 20,
        deadline=None,
    ) -> list[tuple[PublicOrgProfile, set[str]]]:
        clean_uscc = uscc.strip().upper() if isinstance(uscc, str) and uscc.strip() else None
        if clean_uscc is None and isinstance(query, str) and USCC_RE.fullmatch(query.strip().upper()):
            clean_uscc = query.strip().upper()
        surface = (name or query or "").strip()
        if clean_uscc is None and not surface:
            return []

        exact_set: dict[str, None] = {}
        contains_norm: str | None = None
        if surface and (clean_uscc is None or surface.upper() != clean_uscc):
            norm_surface = normalize_org_name(surface)
            if norm_surface and len(norm_surface.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                contains_norm = norm_surface
                exact_set[norm_surface] = None
            for expanded in expand_org_aliases(surface):
                ne = normalize_org_name(expanded)
                if ne and len(ne.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                    exact_set[ne] = None

        fetch_limit = max(limit * 3, 30)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            if contains_norm is not None:
                alias_key = normalize_alias_key("org", surface)
                for db_alias in store.list_org_aliases(conn, name_norm=alias_key):
                    na = normalize_org_name(db_alias)
                    if na and len(na.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                        exact_set[na] = None
            profiles = store.lookup_profiles(
                conn,
                uscc=clean_uscc,
                exact_names=tuple(exact_set.keys()),
                contains_query=contains_norm,
                limit=fetch_limit,
            )
            if not profiles:
                return []
            sources_map = store.list_profile_sources_batch(conn, profiles)
        return [(p, sources_map.get(p.profile_key, set())) for p in profiles]

    def lookup_profiles_with_siblings(
        self,
        *,
        query: str | None = None,
        name: str | None = None,
        uscc: str | None = None,
        limit: int = 20,
        deadline=None,
    ) -> tuple[list[tuple[PublicOrgProfile, set[str]]], dict[str, tuple[PublicOrgProfile, set[str]]]]:
        """Fetch lookup candidates plus indexed same-name sibling profiles for unambiguous USCC/name consolidation."""
        clean_uscc = uscc.strip().upper() if isinstance(uscc, str) and uscc.strip() else None
        if clean_uscc is None and isinstance(query, str) and USCC_RE.fullmatch(query.strip().upper()):
            clean_uscc = query.strip().upper()
        surface = (name or query or "").strip()
        if clean_uscc is None and not surface:
            return [], {}

        exact_set: dict[str, None] = {}
        contains_norm: str | None = None
        if surface and (clean_uscc is None or surface.upper() != clean_uscc):
            norm_surface = normalize_org_name(surface)
            if norm_surface and len(norm_surface.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                contains_norm = norm_surface
                exact_set[norm_surface] = None
            for expanded in expand_org_aliases(surface):
                ne = normalize_org_name(expanded)
                if ne and len(ne.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                    exact_set[ne] = None

        fetch_limit = max(limit * 3, 40)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            if contains_norm is not None:
                alias_key = normalize_alias_key("org", surface)
                for db_alias in store.list_org_aliases(conn, name_norm=alias_key):
                    na = normalize_org_name(db_alias)
                    if na and len(na.encode("utf-8")) <= MAX_ORG_NAME_BYTES:
                        exact_set[na] = None
            profiles = store.lookup_profiles(
                conn,
                uscc=clean_uscc,
                exact_names=tuple(exact_set.keys()),
                contains_query=contains_norm,
                limit=fetch_limit,
            )
            if not profiles:
                return [], {}
            page_norms = tuple(dict.fromkeys(p.name_norm for p in profiles if p.name_norm))
            sibling_rows = store.get_profiles_by_name_norms(conn, page_norms)
            by_norm: dict[str, list[PublicOrgProfile]] = {}
            for sr in sibling_rows:
                by_norm.setdefault(sr.name_norm, []).append(sr)
            extra_profiles: list[PublicOrgProfile] = []
            seen_keys = {p.profile_key for p in profiles}
            for sr in sibling_rows:
                if sr.profile_key not in seen_keys:
                    seen_keys.add(sr.profile_key)
                    extra_profiles.append(sr)
            sources_map = store.list_profile_sources_batch(conn, [*profiles, *extra_profiles])

        unambiguous_siblings: dict[str, tuple[PublicOrgProfile, set[str]]] = {}
        for _nn, grp in by_norm.items():
            usccs = [p for p in grp if p.uscc is not None]
            names = [p for p in grp if p.uscc is None]
            if len(usccs) == 1 and len(names) == 1:
                u_p, n_p = usccs[0], names[0]
                unambiguous_siblings[u_p.profile_key] = (n_p, sources_map.get(n_p.profile_key, set()))
                unambiguous_siblings[n_p.profile_key] = (u_p, sources_map.get(u_p.profile_key, set()))
        return [(p, sources_map.get(p.profile_key, set())) for p in profiles], unambiguous_siblings
