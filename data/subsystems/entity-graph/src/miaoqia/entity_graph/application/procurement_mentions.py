"""Application entrypoints for harvesting and reading public procurement organization mentions."""
from __future__ import annotations

from sqlalchemy import Connection

from ..domain.procurement_mentions import (
    PublicOrgMention,
    PublicOrgProfile,
    USCC_RE,
    VALID_ROLES,
    extract_procurement_org_mentions,
    normalize_org_name,
)
from ..infrastructure import procurement_mentions as store


def harvest_procurement_notice(conn: Connection, fact: dict, *, source_id: str) -> list[PublicOrgMention]:
    """Extract and idempotently persist all verified org mentions from a procurement notice fact."""
    mentions = extract_procurement_org_mentions(fact, source_id=source_id)
    store.upsert_procurement_mentions(conn, mentions)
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
    if not norm:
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
    if name is not None and not norm:
        return []
    return store.list_mentions(conn, uscc=uscc, name_norm=norm, role=role, limit=limit)
