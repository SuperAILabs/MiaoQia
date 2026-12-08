"""Application entrypoints for harvesting and reading public procurement organization mentions."""
from __future__ import annotations

from sqlalchemy import Connection

from miaoqia.domain_intelligence import api as domain_api
from miaoqia.kernel import reqctx

from .canonical_aliases import record_unverified_brand_candidates
from ..domain.procurement_mentions import (
    MAX_ORG_NAME_BYTES,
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
        harvest_procurement_notice(conn, read.fact, source_id=source_id)


def harvest_procurement_notice(conn: Connection, fact: dict, *, source_id: str) -> list[PublicOrgMention]:
    """Extract and idempotently persist all verified org mentions and Tier C brand candidates from a notice fact."""
    mentions = extract_procurement_org_mentions(fact, source_id=source_id)
    store.upsert_procurement_mentions(conn, mentions)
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
