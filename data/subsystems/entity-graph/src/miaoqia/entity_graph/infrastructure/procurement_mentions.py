"""SQL persistence for public procurement organization mentions and profiles in ent."""
from __future__ import annotations

from datetime import datetime
import re

from sqlalchemy import Connection, text

from ..domain.procurement_mentions import (
    ORG_ID_RE,
    PublicOrgMention,
    PublicOrgProfile,
    SOURCE_COVERAGE,
    USCC_RE,
    profile_key_for,
    public_org_id_for,
)

_INSERT_MENTION_SQL = text("""
INSERT INTO ent_public_org_mentions (
    fact_id, fact_version, source_id, role,
    name_raw, name_norm, uscc,
    evidence_ref, field_path, observed_at, recorded_at, source_coverage
) VALUES (
    :fact_id, :fact_version, :source_id, :role,
    :name_raw, :name_norm, :uscc,
    :evidence_ref, :field_path, :observed_at, :recorded_at, :source_coverage
)
ON CONFLICT (fact_id, fact_version, role, field_path, name_raw) DO NOTHING
""")

_RECOMPUTE_USCC_PROFILE_SQL = text("""
WITH candidate_facts AS MATERIALIZED (
    SELECT DISTINCT m.fact_id
    FROM ent_public_org_mentions m
    WHERE m.uscc = :uscc
),
latest_versions AS (
    SELECT m.fact_id, max(m.fact_version) AS fact_version
    FROM ent_public_org_mentions m
    JOIN candidate_facts cf ON cf.fact_id = m.fact_id
    GROUP BY m.fact_id
),
scoped AS (
    SELECT m.name_raw, m.name_norm, m.role, m.source_id, m.observed_at, m.recorded_at, m.fact_id, m.fact_version
    FROM ent_public_org_mentions m
    JOIN latest_versions lv
      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
    WHERE m.uscc = :uscc
),
agg AS (
    SELECT
        count(*)::bigint AS mention_count,
        count(DISTINCT fact_id) FILTER (WHERE role IN ('winner', 'consortium_member', 'supplier'))::bigint AS award_count,
        count(DISTINCT fact_id) FILTER (WHERE role IN ('buyer', 'project_owner'))::bigint AS buyer_count,
        min(observed_at) AS first_seen_at,
        max(observed_at) AS last_seen_at,
        COALESCE(array_agg(DISTINCT source_id ORDER BY source_id), '{}'::text[]) AS source_ids
    FROM scoped
),
latest AS (
    SELECT name_raw, name_norm
    FROM scoped
    ORDER BY observed_at DESC, recorded_at DESC, fact_id DESC, fact_version DESC
    LIMIT 1
),
linked AS (
    SELECT o.org_id
    FROM ent_organizations o
    WHERE o.identifier_namespace = 'cn-uscc'
      AND o.identifier_value = :uscc
      AND NOT EXISTS (
          SELECT 1 FROM ent_organization_conflicts c WHERE c.org_id = o.org_id
      )
    LIMIT 1
)
INSERT INTO ent_public_org_profiles (
    profile_key, identity_basis, display_name, name_norm, uscc,
    source_coverage, mention_count, award_count, buyer_count,
    first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids
)
SELECT
    :profile_key, 'uscc', latest.name_raw, latest.name_norm, :uscc,
    :source_coverage, agg.mention_count, agg.award_count, agg.buyer_count,
    agg.first_seen_at, agg.last_seen_at, (SELECT org_id FROM linked), :public_org_id, agg.source_ids
FROM agg CROSS JOIN latest
ON CONFLICT (profile_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    name_norm = EXCLUDED.name_norm,
    mention_count = EXCLUDED.mention_count,
    award_count = EXCLUDED.award_count,
    buyer_count = EXCLUDED.buyer_count,
    first_seen_at = EXCLUDED.first_seen_at,
    last_seen_at = EXCLUDED.last_seen_at,
    linked_org_id = EXCLUDED.linked_org_id,
    public_org_id = COALESCE(ent_public_org_profiles.public_org_id, EXCLUDED.public_org_id),
    source_ids = EXCLUDED.source_ids
RETURNING 1
""")

_RECOMPUTE_NAME_PROFILE_SQL = text("""
WITH candidate_facts AS MATERIALIZED (
    SELECT DISTINCT m.fact_id
    FROM ent_public_org_mentions m
    WHERE m.uscc IS NULL AND m.name_norm = :name_norm
),
latest_versions AS (
    SELECT m.fact_id, max(m.fact_version) AS fact_version
    FROM ent_public_org_mentions m
    JOIN candidate_facts cf ON cf.fact_id = m.fact_id
    GROUP BY m.fact_id
),
scoped AS (
    SELECT m.name_raw, m.name_norm, m.role, m.source_id, m.observed_at, m.recorded_at, m.fact_id, m.fact_version
    FROM ent_public_org_mentions m
    JOIN latest_versions lv
      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
    WHERE m.uscc IS NULL AND m.name_norm = :name_norm
),
agg AS (
    SELECT
        count(*)::bigint AS mention_count,
        count(DISTINCT fact_id) FILTER (WHERE role IN ('winner', 'consortium_member', 'supplier'))::bigint AS award_count,
        count(DISTINCT fact_id) FILTER (WHERE role IN ('buyer', 'project_owner'))::bigint AS buyer_count,
        min(observed_at) AS first_seen_at,
        max(observed_at) AS last_seen_at,
        COALESCE(array_agg(DISTINCT source_id ORDER BY source_id), '{}'::text[]) AS source_ids
    FROM scoped
),
latest AS (
    SELECT name_raw, name_norm
    FROM scoped
    ORDER BY observed_at DESC, recorded_at DESC, fact_id DESC, fact_version DESC
    LIMIT 1
)
INSERT INTO ent_public_org_profiles (
    profile_key, identity_basis, display_name, name_norm, uscc,
    source_coverage, mention_count, award_count, buyer_count,
    first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids
)
SELECT
    :profile_key, 'name_only', latest.name_raw, latest.name_norm, NULL,
    :source_coverage, agg.mention_count, agg.award_count, agg.buyer_count,
    agg.first_seen_at, agg.last_seen_at, NULL, :public_org_id, agg.source_ids
FROM agg CROSS JOIN latest
ON CONFLICT (profile_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    name_norm = EXCLUDED.name_norm,
    mention_count = EXCLUDED.mention_count,
    award_count = EXCLUDED.award_count,
    buyer_count = EXCLUDED.buyer_count,
    first_seen_at = EXCLUDED.first_seen_at,
    last_seen_at = EXCLUDED.last_seen_at,
    linked_org_id = NULL,
    public_org_id = COALESCE(ent_public_org_profiles.public_org_id, EXCLUDED.public_org_id),
    source_ids = EXCLUDED.source_ids
RETURNING 1
""")

_DELETE_STALE_PROFILE_SQL = text("""
DELETE FROM ent_public_org_profiles WHERE profile_key = :profile_key
""")


def _recompute_or_delete_profiles(
    conn: Connection,
    affected: dict[str, tuple[str, str | None, str]],
) -> None:
    """Lock, recompute, or prune affected public org profile rows in deterministic key order."""
    for pkey in sorted(affected):
        basis, uscc, name_norm = affected[pkey]
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"ent:pub_profile:{pkey}"},
        )
        if basis == "uscc":
            updated = conn.execute(
                _RECOMPUTE_USCC_PROFILE_SQL,
                {
                    "profile_key": pkey,
                    "uscc": uscc,
                    "source_coverage": SOURCE_COVERAGE,
                    "public_org_id": public_org_id_for(pkey),
                },
            ).one_or_none()
        else:
            updated = conn.execute(
                _RECOMPUTE_NAME_PROFILE_SQL,
                {
                    "profile_key": pkey,
                    "name_norm": name_norm,
                    "source_coverage": SOURCE_COVERAGE,
                    "public_org_id": public_org_id_for(pkey),
                },
            ).one_or_none()
        if updated is None:
            conn.execute(_DELETE_STALE_PROFILE_SQL, {"profile_key": pkey})


def upsert_procurement_mentions(
    conn: Connection,
    mentions: list[PublicOrgMention],
    *,
    replace_fact_versions: tuple[tuple[str, int], ...] = (),
) -> None:
    """Idempotently persist mentions and recompute affected profiles from latest fact versions."""
    if not mentions and not replace_fact_versions:
        return

    affected: dict[str, tuple[str, str | None, str]] = {}
    fact_ids = sorted({m.fact_id for m in mentions} | {fid for fid, _ in replace_fact_versions})

    # Guard against out-of-order Kafka replay: never re-insert or regress behind an already-persisted newer version.
    max_ver_rows = conn.execute(
        text("""
            SELECT fact_id, COALESCE(max(fact_version), 0) AS max_ver
            FROM ent_public_org_mentions
            WHERE fact_id = ANY(:fids)
            GROUP BY fact_id
        """),
        {"fids": fact_ids},
    ).all()
    max_ver_by_fact = {r.fact_id: int(r.max_ver) for r in max_ver_rows}
    mentions = [m for m in mentions if m.fact_version >= max_ver_by_fact.get(m.fact_id, 0)]
    replace_fact_versions = tuple(
        (fid, fv) for fid, fv in replace_fact_versions if fv >= max_ver_by_fact.get(fid, 0)
    )
    if not mentions and not replace_fact_versions:
        return
    fact_ids = sorted({m.fact_id for m in mentions} | {fid for fid, _ in replace_fact_versions})

    # Collect profiles referenced by prior versions of the same fact_id(s) so removed/replaced orgs
    # are accurately recomputed or deleted when a newer fact_version supersedes them.
    for fact_id in fact_ids:
        prev_rows = conn.execute(
            text("SELECT DISTINCT uscc, name_norm FROM ent_public_org_mentions WHERE fact_id = :fact_id"),
            {"fact_id": fact_id},
        ).all()
        for row in prev_rows:
            if row.uscc is not None:
                affected[f"uscc:{row.uscc}"] = ("uscc", row.uscc, row.name_norm)
            else:
                affected[f"name:{row.name_norm}"] = ("name_only", None, row.name_norm)

    for fact_id, fact_version in sorted(set(replace_fact_versions)):
        conn.execute(
            text("DELETE FROM ent_public_org_mentions WHERE fact_id = :fact_id AND fact_version <= :fact_version"),
            {"fact_id": fact_id, "fact_version": fact_version},
        )

    for m in mentions:
        conn.execute(
            _INSERT_MENTION_SQL,
            {
                "fact_id": m.fact_id,
                "fact_version": m.fact_version,
                "source_id": m.source_id,
                "role": m.role,
                "name_raw": m.name_raw,
                "name_norm": m.name_norm,
                "uscc": m.uscc,
                "evidence_ref": m.evidence_ref,
                "field_path": m.field_path,
                "observed_at": m.observed_at,
                "recorded_at": m.recorded_at,
                "source_coverage": m.source_coverage,
            },
        )
        pkey, basis = profile_key_for(m.name_raw, m.uscc)
        affected[pkey] = (basis, m.uscc, m.name_norm)

    _recompute_or_delete_profiles(conn, affected)


def delete_procurement_mentions_for_fact(
    conn: Connection,
    *,
    fact_id: str,
    max_fact_version: int,
) -> int:
    """Delete mentions for a retracted notice up to max_fact_version and recompute/prune affected profiles."""
    max_ver = int(
        conn.execute(
            text("""
                SELECT COALESCE(max(fact_version), 0)
                FROM ent_public_org_mentions
                WHERE fact_id = :fact_id
            """),
            {"fact_id": fact_id},
        ).scalar_one()
    )
    if max_ver == 0 or max_ver > max_fact_version:
        return 0

    prev_rows = conn.execute(
        text("""
            SELECT DISTINCT uscc, name_norm
            FROM ent_public_org_mentions
            WHERE fact_id = :fact_id
              AND fact_version <= :max_fact_version
        """),
        {"fact_id": fact_id, "max_fact_version": max_fact_version},
    ).all()
    if not prev_rows:
        return 0

    affected: dict[str, tuple[str, str | None, str]] = {}
    for row in prev_rows:
        if row.uscc is not None:
            affected[f"uscc:{row.uscc}"] = ("uscc", row.uscc, row.name_norm)
        else:
            affected[f"name:{row.name_norm}"] = ("name_only", None, row.name_norm)

    deleted = int(
        conn.execute(
            text("""
                DELETE FROM ent_public_org_mentions
                WHERE fact_id = :fact_id
                  AND fact_version <= :max_fact_version
            """),
            {"fact_id": fact_id, "max_fact_version": max_fact_version},
        ).rowcount
        or 0
    )

    _recompute_or_delete_profiles(conn, affected)

    return deleted


def _row_to_profile(row) -> PublicOrgProfile:
    raw_sids = getattr(row, "source_ids", None) or ()
    return PublicOrgProfile(
        profile_key=row.profile_key,
        identity_basis=row.identity_basis,
        display_name=row.display_name,
        name_norm=row.name_norm,
        uscc=row.uscc,
        source_coverage=row.source_coverage,
        mention_count=row.mention_count,
        award_count=row.award_count,
        buyer_count=row.buyer_count,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        linked_org_id=row.linked_org_id,
        public_org_id=row.public_org_id,
        source_ids=tuple(s for s in raw_sids if isinstance(s, str) and s),
    )


def _row_to_mention(row) -> PublicOrgMention:
    return PublicOrgMention(
        fact_id=row.fact_id,
        fact_version=row.fact_version,
        source_id=row.source_id,
        role=row.role,
        name_raw=row.name_raw,
        name_norm=row.name_norm,
        uscc=row.uscc,
        evidence_ref=row.evidence_ref,
        field_path=row.field_path,
        observed_at=row.observed_at,
        recorded_at=row.recorded_at,
        source_coverage=row.source_coverage,
    )


def get_profile(
    conn: Connection,
    *,
    uscc: str | None = None,
    name_norm: str | None = None,
) -> PublicOrgProfile | None:
    if uscc is not None:
        profile_key = f"uscc:{uscc}"
    elif name_norm is not None:
        profile_key = f"name:{name_norm}"
    else:
        return None
    row = conn.execute(
        text("""
            SELECT profile_key, identity_basis, display_name, name_norm, uscc,
                   source_coverage, mention_count, award_count, buyer_count,
                   first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids
            FROM ent_public_org_profiles
            WHERE profile_key = :profile_key
        """),
        {"profile_key": profile_key},
    ).one_or_none()
    return _row_to_profile(row) if row is not None else None


def get_profile_by_org_id(conn: Connection, org_id: str) -> PublicOrgProfile | None:
    if not isinstance(org_id, str) or not ORG_ID_RE.fullmatch(org_id):
        return None
    row = conn.execute(
        text("""
            SELECT profile_key, identity_basis, display_name, name_norm, uscc,
                   source_coverage, mention_count, award_count, buyer_count,
                   first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids
            FROM ent_public_org_profiles
            WHERE linked_org_id = :org_id OR public_org_id = :org_id
            ORDER BY COALESCE(linked_org_id = :org_id, false) DESC, mention_count DESC, profile_key ASC
            LIMIT 1
        """),
        {"org_id": org_id},
    ).one_or_none()
    return _row_to_profile(row) if row is not None else None


_LIKE_ESCAPE_RE = re.compile(r"([%_\\])")


def _escape_like(value: str) -> str:
    return _LIKE_ESCAPE_RE.sub(r"\\\1", value)


def _has_ascii_alpha(s: str) -> bool:
    return any("a" <= ch <= "z" or "A" <= ch <= "Z" for ch in s)


def lookup_profiles(
    conn: Connection,
    *,
    uscc: str | None = None,
    exact_names: tuple[str, ...] = (),
    prefix_names: tuple[str, ...] = (),
    umbrella_exact_names: tuple[str, ...] = (),
    umbrella_prefix_names: tuple[str, ...] = (),
    contains_query: str | None = None,
    contains_queries: tuple[str, ...] = (),
    limit: int = 20,
) -> list[PublicOrgProfile]:
    """Search public org profiles by USCC, normalized exact/alias names, and/or bounded OR terms."""
    if uscc is not None and not USCC_RE.fullmatch(uscc):
        return []
    clean_exact = tuple(dict.fromkeys(n for n in exact_names if n))
    clean_exact_lower = tuple(dict.fromkeys(n.lower() for n in clean_exact))
    clean_umbrella_exact = tuple(dict.fromkeys(n for n in umbrella_exact_names if n))
    clean_umbrella_exact_lower = tuple(dict.fromkeys(n.lower() for n in clean_umbrella_exact))
    all_exact_names = tuple(dict.fromkeys([*clean_exact, *clean_umbrella_exact]))
    clean_prefixes = [
        p for p in dict.fromkeys(prefix_names)
        if p and len(p) >= 2 and (not p.isascii() or len(p) > 2)
    ][:32]
    clean_umbrella_prefixes = [
        p for p in dict.fromkeys(umbrella_prefix_names)
        if p and len(p) >= 2 and (not p.isascii() or len(p) > 2) and p not in clean_prefixes
    ][:32]
    raw_contains: list[str] = []
    if contains_query:
        raw_contains.append(contains_query)
    for cq in contains_queries:
        if cq and cq not in raw_contains:
            raw_contains.append(cq)
    clean_contains = [
        cq for cq in raw_contains
        if cq and len(cq) >= 2 and (not cq.isascii() or len(cq) > 2)
    ][:32]
    if uscc is None and not all_exact_names and not clean_contains:
        return []

    indexed_clauses: list[str] = []
    short_clauses: list[str] = []
    params: dict[str, object] = {
        "limit": limit,
        "exact_names": list(all_exact_names),
        "exact_names_lower": list(clean_exact_lower),
        "umbrella_exact_lower": list(clean_umbrella_exact_lower),
    }
    if uscc is not None:
        indexed_clauses.append("uscc = :uscc")
        params["uscc"] = uscc
    if all_exact_names:
        indexed_clauses.append("name_norm = ANY(:exact_names)")
    if clean_contains:
        indexed_like_parts: list[str] = []
        short_cjk_terms: list[str] = []
        short_like_parts: list[str] = []
        for idx, term in enumerate(clean_contains):
            pkey = f"like_pat_{idx}"
            if len(term) >= 3:
                # >=3-char individual OR LIKE/ILIKE triggers gin_trgm_ops BitmapOr scan (LIKE ANY(array) cannot).
                op = "ILIKE" if _has_ascii_alpha(term) else "LIKE"
                indexed_like_parts.append(f"name_norm {op} :{pkey} ESCAPE '\\'")
                params[pkey] = f"%{_escape_like(term)}%"
            elif _has_ascii_alpha(term):
                short_like_parts.append(f"name_norm ILIKE :{pkey} ESCAPE '\\'")
                params[pkey] = f"%{_escape_like(term)}%"
            else:
                short_cjk_terms.append(term)
        if indexed_like_parts:
            indexed_clauses.append("(" + " OR ".join(indexed_like_parts) + ")")
        if short_cjk_terms:
            # 2-char CJK overlap uses ent_public_org_profiles_name_bigrams_gin expression GIN index.
            indexed_clauses.append("public.ent_text_bigrams(name_norm) && CAST(:short_cjk_terms AS text[])")
            params["short_cjk_terms"] = short_cjk_terms
        if short_like_parts:
            short_clauses.append("(" + " OR ".join(short_like_parts) + ")")

    pref_parts: list[str] = []
    for idx, pref in enumerate(clean_prefixes):
        pkey = f"pref_pat_{idx}"
        if _has_ascii_alpha(pref):
            pref_parts.append(f"name_norm ILIKE :{pkey} ESCAPE '\\'")
            params[pkey] = f"{_escape_like(pref)}%"
        else:
            pref_parts.append(f"starts_with(name_norm, :{pkey})")
            params[pkey] = pref

    umbrella_pref_parts: list[str] = []
    for idx, pref in enumerate(clean_umbrella_prefixes):
        pkey = f"umb_pref_pat_{idx}"
        if _has_ascii_alpha(pref):
            umbrella_pref_parts.append(f"name_norm ILIKE :{pkey} ESCAPE '\\'")
            params[pkey] = f"{_escape_like(pref)}%"
        else:
            umbrella_pref_parts.append(f"starts_with(name_norm, :{pkey})")
            params[pkey] = pref

    umbrella_conds: list[str] = []
    if clean_umbrella_exact_lower:
        umbrella_conds.append("lower(name_norm) = ANY(:umbrella_exact_lower)")
    if umbrella_pref_parts:
        umbrella_conds.extend(umbrella_pref_parts)

    rank_expr = "CASE "
    if uscc is not None:
        rank_expr += "WHEN uscc = :uscc THEN 0 "
    rank_expr += "WHEN cardinality(CAST(:exact_names_lower AS text[])) > 0 AND lower(name_norm) = ANY(:exact_names_lower) THEN 1 "
    if pref_parts:
        rank_expr += f"WHEN ({' OR '.join(pref_parts)}) THEN 2 "
    if umbrella_conds:
        rank_expr += f"WHEN ({' OR '.join(umbrella_conds)}) THEN 3 "
    rank_expr += "ELSE 4 END"
    cols_sql = (
        "profile_key, identity_basis, display_name, name_norm, uscc, "
        "source_coverage, mention_count, award_count, buyer_count, "
        "first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids"
    )
    order_sql = f"{rank_expr}, (award_count + buyer_count) DESC, mention_count DESC, (identity_basis = 'uscc') DESC, last_seen_at DESC, profile_key ASC"
    if indexed_clauses and short_clauses:
        # Isolate GIN-indexable predicates from 2-char CJK Seq Scan so ILIKE never runs per-row in Seq Scan.
        indexed_where = " OR ".join(indexed_clauses)
        short_where = " OR ".join(short_clauses)
        query_sql = f"""
            WITH matched AS (
                SELECT {cols_sql}
                FROM ent_public_org_profiles
                WHERE ({indexed_where})
                UNION
                SELECT {cols_sql}
                FROM ent_public_org_profiles
                WHERE ({short_where})
            )
            SELECT {cols_sql}
            FROM matched
            ORDER BY {order_sql}
            LIMIT :limit
        """
    else:
        where_sql = " OR ".join(indexed_clauses or short_clauses)
        query_sql = f"""
            SELECT {cols_sql}
            FROM ent_public_org_profiles
            WHERE ({where_sql})
            ORDER BY {order_sql}
            LIMIT :limit
        """
    rows = conn.execute(text(query_sql), params).all()
    return [_row_to_profile(r) for r in rows]


def get_profiles_by_name_norms(conn: Connection, name_norms: tuple[str, ...]) -> list[PublicOrgProfile]:
    """Batch-fetch profiles by exact name_norm using the ent_public_org_profiles_name_norm index."""
    clean_norms = tuple(dict.fromkeys(n for n in name_norms if n))
    if not clean_norms:
        return []
    rows = conn.execute(
        text("""
            SELECT profile_key, identity_basis, display_name, name_norm, uscc,
                   source_coverage, mention_count, award_count, buyer_count,
                   first_seen_at, last_seen_at, linked_org_id, public_org_id, source_ids
            FROM ent_public_org_profiles
            WHERE name_norm = ANY(:name_norms)
            ORDER BY (uscc IS NOT NULL) DESC, (award_count + buyer_count) DESC, mention_count DESC, profile_key ASC
        """),
        {"name_norms": list(clean_norms)},
    ).all()
    return [_row_to_profile(r) for r in rows]


def _profile_scope_clause(uscc: str | None, alias: str = "m", *, include_name_only: bool = False) -> str:
    if uscc is not None:
        if include_name_only:
            return f"({alias}.uscc = :uscc OR ({alias}.uscc IS NULL AND {alias}.name_norm = :name_norm))"
        return f"{alias}.uscc = :uscc"
    return f"{alias}.uscc IS NULL AND {alias}.name_norm = :name_norm"


def list_profile_sources(
    conn: Connection,
    *,
    uscc: str | None,
    name_norm: str | None,
    include_name_only: bool = False,
) -> set[str]:
    if uscc is None and not name_norm:
        return set()
    scope_sql = _profile_scope_clause(uscc, "m", include_name_only=bool(include_name_only and name_norm))
    rows = conn.execute(
        text(f"""
            WITH candidate_facts AS MATERIALIZED (
                SELECT DISTINCT m.fact_id
                FROM ent_public_org_mentions m
                WHERE {scope_sql}
            ),
            latest_versions AS (
                SELECT m.fact_id, max(m.fact_version) AS fact_version
                FROM ent_public_org_mentions m
                JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                GROUP BY m.fact_id
            )
            SELECT DISTINCT m.source_id
            FROM ent_public_org_mentions m
            JOIN latest_versions lv
              ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
            WHERE {scope_sql}
        """),
        {"uscc": uscc, "name_norm": name_norm},
    ).scalars().all()
    return {s for s in rows if isinstance(s, str) and s}


def list_profile_sources_batch(conn: Connection, profiles: list[PublicOrgProfile]) -> dict[str, set[str]]:
    if not profiles:
        return {}
    out: dict[str, set[str]] = {}
    fallback_profiles: list[PublicOrgProfile] = []
    for p in profiles:
        if p.source_ids:
            out[p.profile_key] = set(p.source_ids)
        else:
            out[p.profile_key] = set()
            fallback_profiles.append(p)
    if not fallback_profiles:
        return out
    usccs = sorted({p.uscc for p in fallback_profiles if p.uscc is not None})
    name_norms = sorted({p.name_norm for p in fallback_profiles if p.uscc is None})
    if not usccs and not name_norms:
        return out
    rows = conn.execute(
        text("""
            WITH candidate_facts AS MATERIALIZED (
                SELECT DISTINCT m.fact_id
                FROM ent_public_org_mentions m
                WHERE (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
                   OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
            ),
            latest_versions AS (
                SELECT m.fact_id, max(m.fact_version) AS fact_version
                FROM ent_public_org_mentions m
                JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                GROUP BY m.fact_id
            )
            SELECT DISTINCT
                CASE WHEN m.uscc IS NOT NULL THEN 'uscc:' || m.uscc ELSE 'name:' || m.name_norm END AS pkey,
                m.source_id
            FROM ent_public_org_mentions m
            JOIN latest_versions lv
              ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
            WHERE (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
               OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
        """),
        {"usccs": usccs, "name_norms": name_norms},
    ).all()
    for pkey, src in rows:
        if pkey in out and isinstance(src, str) and src:
            out[pkey].add(src)
    return out


def list_profile_roles_batch(
    conn: Connection,
    profiles: list[PublicOrgProfile],
    *,
    allowed_sources: frozenset[str],
) -> dict[str, set[str]]:
    """Batch-fetch distinct persisted mention roles for multiple profiles over admitted latest-version rows."""
    if not profiles or not allowed_sources:
        return {p.profile_key: set() for p in profiles}
    usccs = sorted({p.uscc for p in profiles if p.uscc is not None})
    name_norms = sorted({p.name_norm for p in profiles if p.uscc is None})
    out: dict[str, set[str]] = {p.profile_key: set() for p in profiles}
    if not usccs and not name_norms:
        return out
    rows = conn.execute(
        text("""
            WITH candidate_facts AS MATERIALIZED (
                SELECT DISTINCT m.fact_id
                FROM ent_public_org_mentions m
                WHERE m.source_id = ANY(:sources)
                  AND (
                      (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
                      OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
                  )
            ),
            latest_versions AS (
                SELECT m.fact_id, max(m.fact_version) AS fact_version
                FROM ent_public_org_mentions m
                JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                WHERE m.source_id = ANY(:sources)
                GROUP BY m.fact_id
            )
            SELECT DISTINCT
                CASE WHEN m.uscc IS NOT NULL THEN 'uscc:' || m.uscc ELSE 'name:' || m.name_norm END AS pkey,
                m.role
            FROM ent_public_org_mentions m
            JOIN latest_versions lv
              ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
            WHERE m.source_id = ANY(:sources)
              AND (
                  (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
                  OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
              )
        """),
        {
            "usccs": usccs,
            "name_norms": name_norms,
            "sources": sorted(allowed_sources),
        },
    ).all()
    for r in rows:
        if r.pkey in out and isinstance(r.role, str) and r.role:
            out[r.pkey].add(r.role)
    return out


def list_profile_mentions_batch(
    conn: Connection,
    profiles: list[PublicOrgProfile],
    *,
    allowed_sources: frozenset[str],
    roles: tuple[str, ...] | None = None,
) -> dict[str, list[PublicOrgMention]]:
    """Batch-fetch latest-version admitted mentions for multiple profiles in a single query."""
    if not profiles or not allowed_sources:
        return {p.profile_key: [] for p in profiles}
    usccs = sorted({p.uscc for p in profiles if p.uscc is not None})
    name_norms = sorted({p.name_norm for p in profiles if p.uscc is None})
    out: dict[str, list[PublicOrgMention]] = {p.profile_key: [] for p in profiles}
    if not usccs and not name_norms:
        return out
    role_list = list(roles) if roles else []
    rows = conn.execute(
        text("""
            WITH candidate_facts AS MATERIALIZED (
                SELECT DISTINCT m.fact_id
                FROM ent_public_org_mentions m
                WHERE m.source_id = ANY(:sources)
                  AND (
                      (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
                      OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
                  )
            ),
            latest_versions AS (
                SELECT m.fact_id, max(m.fact_version) AS fact_version
                FROM ent_public_org_mentions m
                JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                WHERE m.source_id = ANY(:sources)
                GROUP BY m.fact_id
            )
            SELECT
                CASE WHEN m.uscc IS NOT NULL THEN 'uscc:' || m.uscc ELSE 'name:' || m.name_norm END AS pkey,
                m.fact_id, m.fact_version, m.source_id, m.role,
                m.name_raw, m.name_norm, m.uscc,
                m.evidence_ref, m.field_path, m.observed_at, m.recorded_at, m.source_coverage
            FROM ent_public_org_mentions m
            JOIN latest_versions lv
              ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
            WHERE m.source_id = ANY(:sources)
              AND (cardinality(CAST(:roles AS text[])) = 0 OR m.role = ANY(:roles))
              AND (
                  (cardinality(CAST(:usccs AS text[])) > 0 AND m.uscc = ANY(:usccs))
                  OR (cardinality(CAST(:name_norms AS text[])) > 0 AND m.uscc IS NULL AND m.name_norm = ANY(:name_norms))
              )
            ORDER BY m.observed_at DESC, m.recorded_at DESC, m.fact_id DESC, m.fact_version DESC, m.field_path ASC
        """),
        {
            "usccs": usccs,
            "name_norms": name_norms,
            "sources": sorted(allowed_sources),
            "roles": role_list,
        },
    ).all()
    for r in rows:
        if r.pkey in out:
            out[r.pkey].append(_row_to_mention(r))
    return out


def list_profile_mentions(
    conn: Connection,
    *,
    uscc: str | None,
    name_norm: str | None,
    allowed_sources: frozenset[str],
    roles: tuple[str, ...] | None = None,
    recorded_cutoff: datetime | None = None,
    limit: int = 200,
    include_name_only: bool = False,
) -> tuple[list[PublicOrgMention], int]:
    """List rights-filtered latest-version mentions for a profile, plus later_count when cutoff is set."""
    if not allowed_sources or (uscc is None and not name_norm):
        return [], 0
    inc_name = bool(include_name_only and name_norm)
    scope_sql = _profile_scope_clause(uscc, "m", include_name_only=inc_name)
    earlier_scope_sql = _profile_scope_clause(uscc, "earlier", include_name_only=inc_name)
    role_list = list(roles) if roles else []
    params = {
        "uscc": uscc,
        "name_norm": name_norm,
        "sources": sorted(allowed_sources),
        "roles": role_list,
        "cutoff": recorded_cutoff,
        "limit": limit,
    }
    rows = conn.execute(
        text(f"""
            WITH candidate_facts AS MATERIALIZED (
                SELECT DISTINCT m.fact_id
                FROM ent_public_org_mentions m
                WHERE {scope_sql}
                  AND m.source_id = ANY(:sources)
                  AND (CAST(:cutoff AS timestamptz) IS NULL OR m.recorded_at <= :cutoff)
            ),
            latest_versions AS (
                SELECT m.fact_id, max(m.fact_version) AS fact_version
                FROM ent_public_org_mentions m
                JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                WHERE m.source_id = ANY(:sources)
                  AND (CAST(:cutoff AS timestamptz) IS NULL OR m.recorded_at <= :cutoff)
                GROUP BY m.fact_id
            )
            SELECT m.fact_id, m.fact_version, m.source_id, m.role,
                   m.name_raw, m.name_norm, m.uscc,
                   m.evidence_ref, m.field_path, m.observed_at, m.recorded_at, m.source_coverage
            FROM ent_public_org_mentions m
            JOIN latest_versions lv
              ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
            WHERE {scope_sql}
              AND m.source_id = ANY(:sources)
              AND (cardinality(CAST(:roles AS text[])) = 0 OR m.role = ANY(:roles))
            ORDER BY m.observed_at DESC, m.recorded_at DESC, m.fact_id DESC, m.fact_version DESC, m.field_path ASC
            LIMIT :limit
        """),
        params,
    ).all()
    later_count = 0
    if recorded_cutoff is not None:
        later_count = int(
            conn.execute(
                text(f"""
                    WITH candidate_facts AS MATERIALIZED (
                        SELECT DISTINCT m.fact_id
                        FROM ent_public_org_mentions m
                        WHERE {scope_sql}
                          AND m.source_id = ANY(:sources)
                    ),
                    latest_versions AS (
                        SELECT m.fact_id, max(m.fact_version) AS fact_version
                        FROM ent_public_org_mentions m
                        JOIN candidate_facts cf ON cf.fact_id = m.fact_id
                        WHERE m.source_id = ANY(:sources)
                        GROUP BY m.fact_id
                    )
                    SELECT count(DISTINCT m.fact_id)
                    FROM ent_public_org_mentions m
                    JOIN latest_versions lv
                      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
                    WHERE {scope_sql}
                      AND m.source_id = ANY(:sources)
                      AND (cardinality(CAST(:roles AS text[])) = 0 OR m.role = ANY(:roles))
                      AND NOT EXISTS (
                          SELECT 1 FROM ent_public_org_mentions earlier
                          WHERE earlier.fact_id = m.fact_id
                            AND {earlier_scope_sql}
                            AND (cardinality(CAST(:roles AS text[])) = 0 OR earlier.role = ANY(:roles))
                            AND earlier.recorded_at <= :cutoff
                            AND earlier.source_id = ANY(:sources)
                      )
                """),
                params,
            ).scalar_one()
            or 0
        )
    return [_row_to_mention(r) for r in rows], later_count


def _profile_role_facts_sql(scope_sql: str) -> str:
    return f"""
        WITH candidate_facts AS MATERIALIZED (
            SELECT DISTINCT m.fact_id
            FROM ent_public_org_mentions m
            WHERE {scope_sql}
              AND m.role = :role
              AND m.source_id = ANY(:sources)
        ),
        latest_versions AS (
            SELECT m.fact_id, max(m.fact_version) AS fact_version
            FROM ent_public_org_mentions m
            JOIN candidate_facts cf ON cf.fact_id = m.fact_id
            WHERE m.source_id = ANY(:sources)
            GROUP BY m.fact_id
        )
        SELECT DISTINCT m.fact_id
        FROM ent_public_org_mentions m
        JOIN latest_versions lv
          ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
        WHERE {scope_sql}
          AND m.role = :role
    """


def list_profile_role_fact_ids(
    conn: Connection,
    *,
    uscc: str | None,
    name_norm: str | None,
    role: str,
    allowed_sources: frozenset[str],
    include_name_only: bool = False,
) -> set[str]:
    """Return distinct latest-version fact_ids where this org profile appears in the given role."""
    if not allowed_sources or not role or (uscc is None and not name_norm):
        return set()
    scope_sql = _profile_scope_clause(uscc, "m", include_name_only=bool(include_name_only and name_norm))
    rows = conn.execute(
        text(_profile_role_facts_sql(scope_sql)),
        {"uscc": uscc, "name_norm": name_norm, "role": role, "sources": sorted(allowed_sources)},
    ).scalars().all()
    return {str(fid) for fid in rows if isinstance(fid, str) and fid}


def count_profile_role_facts(
    conn: Connection,
    *,
    uscc: str | None,
    name_norm: str | None,
    role: str,
    allowed_sources: frozenset[str],
    include_name_only: bool = False,
) -> int:
    """Count distinct latest-version facts where this org profile appears in the given role."""
    return len(
        list_profile_role_fact_ids(
            conn,
            uscc=uscc,
            name_norm=name_norm,
            role=role,
            allowed_sources=allowed_sources,
            include_name_only=include_name_only,
        )
    )


def list_org_aliases(conn: Connection, *, name_norm: str) -> list[str]:
    if not name_norm:
        return []
    rows = conn.execute(
        text("""
            WITH matched AS (
                SELECT DISTINCT canonical_key
                FROM ent_canonical_aliases
                WHERE entity_kind = 'org' AND status = 'active'
                  AND (alias_norm = :name_norm OR canonical_key = :name_norm)
            )
            SELECT a.canonical_name, a.alias_raw
            FROM ent_canonical_aliases a
            JOIN matched m ON m.canonical_key = a.canonical_key
            WHERE a.entity_kind = 'org' AND a.status = 'active'
            LIMIT 32
        """),
        {"name_norm": name_norm},
    ).all()
    seen: set[str] = set()
    out: list[str] = []
    for canonical_name, alias_raw in rows:
        for val in (canonical_name, alias_raw):
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(cleaned)
    return out


def list_mentions(
    conn: Connection,
    *,
    uscc: str | None = None,
    name_norm: str | None = None,
    role: str | None = None,
    limit: int = 50,
) -> list[PublicOrgMention]:
    rows = conn.execute(
        text("""
            SELECT fact_id, fact_version, source_id, role,
                   name_raw, name_norm, uscc,
                   evidence_ref, field_path, observed_at, recorded_at, source_coverage
            FROM ent_public_org_mentions
            WHERE (CAST(:uscc AS text) IS NULL OR uscc = :uscc)
              AND (CAST(:name_norm AS text) IS NULL OR name_norm = :name_norm)
              AND (CAST(:role AS text) IS NULL OR role = :role)
            ORDER BY observed_at DESC, recorded_at DESC, fact_id DESC, fact_version DESC, field_path ASC
            LIMIT :limit
        """),
        {"uscc": uscc, "name_norm": name_norm, "role": role, "limit": limit},
    ).all()
    return [_row_to_mention(r) for r in rows]
