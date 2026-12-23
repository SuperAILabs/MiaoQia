"""Application entrypoints for harvesting and reading public procurement organization mentions."""
from __future__ import annotations

from datetime import datetime
import re

from sqlalchemy import Connection

from miaoqia.domain_intelligence import api as domain_api
from miaoqia.kernel import reqctx
from miaoqia.sdk.canon import (
    brand_owner_orgs,
    classify_brand,
    expand_org_aliases,
    expand_org_query,
    extract_brands_from_text,
    is_conglomerate_shared_brand,
)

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

    def on_fact_retracted(self, conn: Connection, env: dict) -> None:
        if env.get("miaoqiazone") != reqctx.PUBLIC or env.get("source") != f"miaoqia/{domain_api.NAME}":
            raise ValueError("领域事实撤回事件必须来自公共 domain-intelligence 实例")
        data = env.get("data")
        if not isinstance(data, dict):
            raise ValueError("领域事实撤回事件缺少 data 载荷")
        if data.get("info_domain") != "INF-PROC" or data.get("object_type") != "tendering.notice":
            return
        fact_id = data.get("fact_id")
        fact_version = data.get("fact_version")
        if not isinstance(fact_id, str) or not fact_id.startswith("ntc_"):
            raise ValueError(f"无效的采购公告标识：{fact_id!r}")
        if type(fact_version) is not int or fact_version < 1:
            raise ValueError(f"无效的采购公告版本号：{fact_version!r}")
        retract_procurement_notice(conn, fact_id=fact_id, fact_version=fact_version)


def retract_procurement_notice(conn: Connection, *, fact_id: str, fact_version: int) -> int:
    """Remove persisted procurement mentions up to fact_version and recompute/prune org profiles."""
    return store.delete_procurement_mentions_for_fact(
        conn,
        fact_id=fact_id,
        max_fact_version=fact_version,
    )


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
        if not include_name_only and profile.source_ids:
            return set(profile.source_ids)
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

    def profiles_mentions_batch(
        self,
        profiles: list[PublicOrgProfile],
        *,
        allowed_sources: frozenset[str],
        roles: tuple[str, ...] | None = None,
        deadline=None,
    ) -> dict[str, list[PublicOrgMention]]:
        if not profiles or not allowed_sources:
            return {p.profile_key: [] for p in profiles}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.list_profile_mentions_batch(
                conn,
                profiles,
                allowed_sources=allowed_sources,
                roles=roles,
            )

    def profiles_roles_batch(
        self,
        profiles: list[PublicOrgProfile],
        *,
        allowed_sources: frozenset[str],
        deadline=None,
    ) -> dict[str, set[str]]:
        if not profiles or not allowed_sources:
            return {p.profile_key: set() for p in profiles}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.list_profile_roles_batch(
                conn,
                profiles,
                allowed_sources=allowed_sources,
            )

    def role_fact_ids(
        self,
        profile: PublicOrgProfile,
        *,
        role: str,
        allowed_sources: frozenset[str],
        include_name_only: bool = False,
        deadline=None,
    ) -> set[str]:
        if not allowed_sources:
            return set()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            return store.list_profile_role_fact_ids(
                conn,
                uscc=profile.uscc,
                name_norm=profile.name_norm,
                role=role,
                allowed_sources=allowed_sources,
                include_name_only=include_name_only,
            )

    def count_role_facts(
        self,
        profile: PublicOrgProfile,
        *,
        role: str,
        allowed_sources: frozenset[str],
        include_name_only: bool = False,
        deadline=None,
    ) -> int:
        return len(
            self.role_fact_ids(
                profile,
                role=role,
                allowed_sources=allowed_sources,
                include_name_only=include_name_only,
                deadline=deadline,
            )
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

    @staticmethod
    def _usable_contains_term(term: str) -> bool:
        if len(term) < 2:
            return False
        if term.isascii() and len(term) <= 2:
            return False
        return True

    _HOSPITAL_INTENT_RE = re.compile(
        r"医院|卫生院|保健院|疾控中心|血站|医学院|医学部|诊所|卫生服务中心|中医院|妇幼"
    )
    _HOSPITAL_GEO_PREFIXES: tuple[str, ...] = (
        "北京", "上海", "天津", "重庆", "武汉", "成都", "杭州", "南京", "广州", "深圳",
        "西安", "长沙", "郑州", "济南", "苏州", "福州", "合肥", "南昌", "太原", "沈阳",
        "大连", "长春", "哈尔滨", "昆明", "贵阳", "南宁", "海口", "兰州", "银川", "西宁",
        "拉萨", "乌鲁木齐", "河北", "山西", "辽宁", "吉林", "江苏", "浙江", "安徽", "福建",
        "江西", "山东", "河南", "湖北", "湖南", "广东", "海南", "四川", "贵州", "云南",
        "陕西", "甘肃", "青海", "内蒙古", "广西", "西藏", "宁夏", "新疆",
    )
    _MEDICAL_PROFILE_CUE_RE = re.compile(
        r"医院|医疗|医学|卫生|保健|疾控|临床|急救|血站|康复|口腔|眼科|肿瘤|妇幼|中医|诊所|药|医|院区|健康"
    )
    _TWO_CHAR_STEM_BOUNDARY_RE = re.compile(
        r"^(?:医疗|生物|科技|电子|技术|仪器|器械|软件|网络|政务|信息|系统|设备|股份|有限|集团|中国|公司|控股|投资"
        r"|国际|贸易|经贸|诊断|检验|健康|医药|药业|生命|智能|数字|研发|研究|实业|发展|服务|工程"
        r"|北京|上海|深圳|广州|南京|成都|武汉|杭州|西安|合肥|苏州|香港|华东|华南|华北|华中|西南|西北|东北"
        r"|[一二三四五六七八九十百0-9]|第|高新|局|建|大|隧|电|港|航|交|能|水|城|路|桥|物|装|机|化|科|工|海|国|铁"
        r"|分|子|总|[（(])"
    )
    _SOE_TWO_CHAR_PREFIX_STEMS = frozenset({"中建", "中交"})
    _MEDICAL_QUERY_QUALS = ("医疗", "医学", "健康", "healthcare")
    _MEDICAL_ORG_CUES = ("医疗", "医学", "健康", "器械", "诊断", "影像", "医院")
    _NON_MEDICAL_CONGLOMERATE_CUES = (
        "工业", "自动化", "软件", "家电", "照明", "能源", "电梯", "电机", "机电",
        "轨道", "交通", "通讯", "电子", "风电", "发电", "电力", "电网", "燃气", "涡轮", "输变电",
    )
    _CONGLOMERATE_MEDICAL_OWNER_EXACT = frozenset({"飞利浦(中国)投资有限公司", "飞利浦（中国）投资有限公司"})

    @classmethod
    def _filter_lookup_candidates(
        cls,
        surface: str,
        exact_names: tuple[str, ...],
        prefix_names: tuple[str, ...],
        contains_queries: tuple[str, ...],
        profiles: list[PublicOrgProfile],
        *,
        query_excludes: tuple[str, ...] = (),
    ) -> list[PublicOrgProfile]:
        if not profiles:
            return []
        hospital_intent = bool(
            cls._HOSPITAL_INTENT_RE.search(surface)
            or (exact_names and cls._HOSPITAL_INTENT_RE.search(exact_names[0]))
        )
        med_qual_intent = any(q in surface.lower() for q in cls._MEDICAL_QUERY_QUALS)
        exact_lower = {t.lower() for t in exact_names if t}
        long_terms = [
            t.lower() for t in (*exact_names, *prefix_names, *contains_queries) if t and len(t) >= 3
        ]
        short_cjk_terms = [
            t for t in (*exact_names, *prefix_names, *contains_queries) if t and len(t) == 2 and not t.isascii()
        ]
        norm_excludes = [normalize_org_name(ex) for ex in query_excludes if normalize_org_name(ex)]
        out: list[PublicOrgProfile] = []
        for p in profiles:
            p_norm = p.name_norm or normalize_org_name(p.display_name)
            p_check = p_norm
            if norm_excludes and any(ex in p_check for ex in norm_excludes):
                for ex in norm_excludes:
                    p_check = p_check.replace(ex, " ")
            p_low = p_check.lower()
            if hospital_intent and not cls._MEDICAL_PROFILE_CUE_RE.search(p_norm or p.display_name):
                continue
            if med_qual_intent:
                dname = p.display_name or ""
                if (
                    any(nm in dname for nm in cls._NON_MEDICAL_CONGLOMERATE_CUES)
                    and not any(m in dname for m in cls._MEDICAL_ORG_CUES)
                ):
                    continue
            if norm_excludes and not (
                p_low in exact_lower
                or any(lt in p_low for lt in long_terms)
                or (
                    short_cjk_terms
                    and any(
                        not (after := p_check[idx + len(stem):]) or cls._TWO_CHAR_STEM_BOUNDARY_RE.match(after)
                        for stem in short_cjk_terms
                        if (idx := p_check.find(stem)) != -1
                    )
                )
            ):
                continue
            if p_low in exact_lower or any(lt in p_low for lt in long_terms):
                out.append(p)
                continue
            if short_cjk_terms:
                matched_boundary = False
                for stem in short_cjk_terms:
                    start = 0
                    while (idx := p_check.find(stem, start)) != -1:
                        after = p_check[idx + len(stem):]
                        if not after or cls._TWO_CHAR_STEM_BOUNDARY_RE.match(after):
                            matched_boundary = True
                            break
                        start = idx + 1
                    if matched_boundary:
                        break
                if not matched_boundary:
                    continue
            out.append(p)
        return out

    @classmethod
    def _expand_lookup_terms(
        cls, conn, surface: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Collect normalized exact aliases, prefix boosts, <=32 safe contains patterns, and query excludes."""
        exact, prefix, contains, excludes, _db_aliases = cls._expand_lookup_terms_with_db_aliases(conn, surface)
        return exact, prefix, contains, excludes

    @classmethod
    def _expand_lookup_terms_with_db_aliases(
        cls, conn, surface: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Collect normalized exact aliases, prefix boosts, <=32 safe contains patterns, query excludes, and DB aliases."""
        exact_set: dict[str, None] = {}
        prefix_list: list[str] = []
        prefix_seen: set[str] = set()
        contains_list: list[str] = []
        contains_seen: set[str] = set()
        excludes_seen: dict[str, None] = {}
        db_alias_list: list[str] = []
        surface_norm = normalize_org_name(surface)
        has_med_qual = any(q in surface.lower() for q in cls._MEDICAL_QUERY_QUALS)
        surface_geo_tags = (
            tuple(g for g in cls._HOSPITAL_GEO_PREFIXES if g in surface_norm)
            if cls._HOSPITAL_INTENT_RE.search(surface_norm)
            else ()
        )

        def _add(raw: str | None, *, as_prefix: bool = True) -> None:
            if not isinstance(raw, str):
                return
            cleaned = raw.strip()
            if not cleaned:
                return
            nv = normalize_org_name(cleaned)
            if not nv or len(nv.encode("utf-8")) > MAX_ORG_NAME_BYTES:
                return
            exact_set[nv] = None
            if nv.isascii() and len(nv) > 2:
                exact_set[nv.lower()] = None
                exact_set[nv.upper()] = None
            if len(surface_norm) >= 4 and not nv.isascii() and len(nv) <= 2 and nv != surface_norm:
                if nv in cls._SOE_TWO_CHAR_PREFIX_STEMS:
                    if nv not in prefix_seen and len(prefix_list) < 32:
                        prefix_seen.add(nv)
                        prefix_list.append(nv)
                    if nv not in contains_seen and len(contains_list) < 32:
                        contains_seen.add(nv)
                        contains_list.append(nv)
                return
            if cls._usable_contains_term(nv):
                if as_prefix and nv not in prefix_seen and len(prefix_list) < 32:
                    prefix_seen.add(nv)
                    prefix_list.append(nv)
                if nv not in contains_seen and len(contains_list) < 32:
                    contains_seen.add(nv)
                    contains_list.append(nv)

        def _add_with_org_aliases(raw: str, *, expand_sub_contains: bool = True, use_umbrella: bool = False) -> None:
            if use_umbrella:
                expanded, q_ex = expand_org_query(raw)
                for ex in q_ex:
                    excludes_seen[ex] = None
            else:
                expanded = expand_org_aliases(raw)
            if expanded:
                # Curated canonical full name goes first so it never gets crowded out of slices.
                _add(expanded[0], as_prefix=True)
            _add(raw, as_prefix=True)
            for item in expanded:
                if surface_geo_tags and expanded and item != expanded[0]:
                    item_norm = normalize_org_name(item)
                    if not any(g in item_norm for g in surface_geo_tags):
                        continue
                _add(item, as_prefix=(expand_sub_contains or len(item) >= 6))

        _add_with_org_aliases(surface, use_umbrella=True)
        canon_brands: list[str] = []
        for is_med in (True, False):
            bcls = classify_brand(surface, is_medical=is_med)
            if bcls.tier == "A" and bcls.canonical and bcls.canonical not in canon_brands:
                canon_brands.append(bcls.canonical)
        for is_med in (True, False):
            for eb in extract_brands_from_text(surface, is_medical=is_med):
                if eb not in canon_brands:
                    canon_brands.append(eb)
        surf_norm = normalize_org_name(surface)
        for cb in canon_brands:
            owners = brand_owner_orgs(cb)
            med_scoped = has_med_qual and is_conglomerate_shared_brand(cb)
            if med_scoped:
                owners = tuple(
                    o for o in owners
                    if any(c in o for c in cls._MEDICAL_ORG_CUES) or o in cls._CONGLOMERATE_MEDICAL_OWNER_EXACT
                )
            for owner in owners:
                _add(owner, as_prefix=True)
                _add_with_org_aliases(owner)
            if med_scoped:
                continue
            cb_norm = normalize_org_name(cb)
            # Avoid expanding generic short brand canonicals (e.g. "新产业" from "新产业生物")
            # into broad substring LIKE scans when owner_orgs exist or the query is more specific.
            if cb_norm and len(cb_norm) < len(surf_norm) and owners:
                continue
            _add_with_org_aliases(cb, expand_sub_contains=False)

        seen_alias_keys: set[str] = set()
        for key_src in (surface, *canon_brands):
            ak = normalize_alias_key("org", key_src)
            if not ak or ak in seen_alias_keys:
                continue
            seen_alias_keys.add(ak)
            for db_alias in store.list_org_aliases(conn, name_norm=ak):
                _add(db_alias, as_prefix=True)
                db_alias_list.append(db_alias)

        return tuple(exact_set.keys()), tuple(prefix_list), tuple(contains_list), tuple(excludes_seen.keys()), tuple(db_alias_list)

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

        use_surface = bool(surface and (clean_uscc is None or surface.upper() != clean_uscc))
        fetch_limit = max(limit * 2 + 4, 24)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            exact_names, prefix_names, contains_queries, query_excludes, db_aliases = (
                self._expand_lookup_terms_with_db_aliases(conn, surface) if use_surface else ((), (), (), (), ())
            )
            direct_exact, direct_prefixes, umbrella_exact, umbrella_prefixes = self._split_direct_vs_umbrella(
                surface, exact_names, prefix_names, db_aliases=db_aliases
            )
            profiles = store.lookup_profiles(
                conn,
                uscc=clean_uscc,
                exact_names=direct_exact,
                prefix_names=direct_prefixes,
                umbrella_exact_names=umbrella_exact,
                umbrella_prefix_names=umbrella_prefixes,
                contains_queries=contains_queries,
                limit=fetch_limit,
            )
            if use_surface and clean_uscc is None:
                profiles = self._filter_lookup_candidates(
                    surface,
                    exact_names,
                    prefix_names,
                    contains_queries,
                    profiles,
                    query_excludes=query_excludes,
                )
            if not profiles:
                return []
            sources_map = store.list_profile_sources_batch(conn, profiles)
        return [(p, sources_map.get(p.profile_key, set())) for p in profiles]

    @staticmethod
    def _split_direct_vs_umbrella(
        surface: str,
        exact_names: tuple[str, ...],
        prefix_names: tuple[str, ...],
        *,
        db_aliases: tuple[str, ...] = (),
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Separate direct surface/alias terms (Tiers 1-2) from umbrella/brand-expanded terms (Tier 3)."""
        direct_alias_norms = {
            normalize_org_name(a).lower()
            for a in (surface, *expand_org_aliases(surface), *db_aliases)
            if isinstance(a, str) and normalize_org_name(a)
        }
        direct_exact = tuple(n for n in exact_names if n.lower() in direct_alias_norms)
        direct_prefixes = tuple(p for p in prefix_names if p.lower() in direct_alias_norms)
        direct_exact_low = {n.lower() for n in direct_exact}
        direct_pref_low = {p.lower() for p in direct_prefixes}
        umbrella_exact = tuple(n for n in exact_names if n.lower() not in direct_exact_low)
        umbrella_prefixes = tuple(p for p in prefix_names if p.lower() not in direct_pref_low)
        return direct_exact, direct_prefixes, umbrella_exact, umbrella_prefixes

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

        use_surface = bool(surface and (clean_uscc is None or surface.upper() != clean_uscc))
        fetch_limit = max(limit * 2 + 4, 24)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(store.text("SET TRANSACTION READ ONLY"))
            exact_names, prefix_names, contains_queries, query_excludes, db_aliases = (
                self._expand_lookup_terms_with_db_aliases(conn, surface) if use_surface else ((), (), (), (), ())
            )
            direct_exact, direct_prefixes, umbrella_exact, umbrella_prefixes = self._split_direct_vs_umbrella(
                surface, exact_names, prefix_names, db_aliases=db_aliases
            )
            profiles = store.lookup_profiles(
                conn,
                uscc=clean_uscc,
                exact_names=direct_exact,
                prefix_names=direct_prefixes,
                umbrella_exact_names=umbrella_exact,
                umbrella_prefix_names=umbrella_prefixes,
                contains_queries=contains_queries,
                limit=fetch_limit,
            )
            if use_surface and clean_uscc is None:
                profiles = self._filter_lookup_candidates(
                    surface,
                    exact_names,
                    prefix_names,
                    contains_queries,
                    profiles,
                    query_excludes=query_excludes,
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
