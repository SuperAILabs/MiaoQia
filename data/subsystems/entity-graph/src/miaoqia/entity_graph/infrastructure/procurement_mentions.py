"""SQL persistence for public procurement organization mentions and profiles in ent."""
from __future__ import annotations

from sqlalchemy import Connection, text

from ..domain.procurement_mentions import (
    PublicOrgMention,
    PublicOrgProfile,
    SOURCE_COVERAGE,
    profile_key_for,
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
WITH latest_versions AS (
    SELECT fact_id, max(fact_version) AS fact_version
    FROM ent_public_org_mentions
    GROUP BY fact_id
),
scoped AS (
    SELECT m.name_raw, m.name_norm, m.role, m.observed_at, m.recorded_at, m.fact_id, m.fact_version
    FROM ent_public_org_mentions m
    JOIN latest_versions lv
      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
    WHERE m.uscc = :uscc
),
agg AS (
    SELECT
        count(*)::bigint AS mention_count,
        count(*) FILTER (WHERE role = 'winner')::bigint AS award_count,
        count(*) FILTER (WHERE role = 'buyer')::bigint AS buyer_count,
        min(observed_at) AS first_seen_at,
        max(observed_at) AS last_seen_at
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
    first_seen_at, last_seen_at, linked_org_id
)
SELECT
    :profile_key, 'uscc', latest.name_raw, latest.name_norm, :uscc,
    :source_coverage, agg.mention_count, agg.award_count, agg.buyer_count,
    agg.first_seen_at, agg.last_seen_at, (SELECT org_id FROM linked)
FROM agg CROSS JOIN latest
ON CONFLICT (profile_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    name_norm = EXCLUDED.name_norm,
    mention_count = EXCLUDED.mention_count,
    award_count = EXCLUDED.award_count,
    buyer_count = EXCLUDED.buyer_count,
    first_seen_at = EXCLUDED.first_seen_at,
    last_seen_at = EXCLUDED.last_seen_at,
    linked_org_id = EXCLUDED.linked_org_id
RETURNING 1
""")

_RECOMPUTE_NAME_PROFILE_SQL = text("""
WITH latest_versions AS (
    SELECT fact_id, max(fact_version) AS fact_version
    FROM ent_public_org_mentions
    GROUP BY fact_id
),
scoped AS (
    SELECT m.name_raw, m.name_norm, m.role, m.observed_at, m.recorded_at, m.fact_id, m.fact_version
    FROM ent_public_org_mentions m
    JOIN latest_versions lv
      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
    WHERE m.uscc IS NULL AND m.name_norm = :name_norm
),
agg AS (
    SELECT
        count(*)::bigint AS mention_count,
        count(*) FILTER (WHERE role = 'winner')::bigint AS award_count,
        count(*) FILTER (WHERE role = 'buyer')::bigint AS buyer_count,
        min(observed_at) AS first_seen_at,
        max(observed_at) AS last_seen_at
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
    first_seen_at, last_seen_at, linked_org_id
)
SELECT
    :profile_key, 'name_only', latest.name_raw, latest.name_norm, NULL,
    :source_coverage, agg.mention_count, agg.award_count, agg.buyer_count,
    agg.first_seen_at, agg.last_seen_at, NULL
FROM agg CROSS JOIN latest
ON CONFLICT (profile_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    name_norm = EXCLUDED.name_norm,
    mention_count = EXCLUDED.mention_count,
    award_count = EXCLUDED.award_count,
    buyer_count = EXCLUDED.buyer_count,
    first_seen_at = EXCLUDED.first_seen_at,
    last_seen_at = EXCLUDED.last_seen_at,
    linked_org_id = NULL
RETURNING 1
""")

_DELETE_STALE_PROFILE_SQL = text("""
DELETE FROM ent_public_org_profiles WHERE profile_key = :profile_key
""")


def upsert_procurement_mentions(conn: Connection, mentions: list[PublicOrgMention]) -> None:
    """Idempotently persist mentions and recompute affected profiles from latest fact versions."""
    if not mentions:
        return

    affected: dict[str, tuple[str, str | None, str]] = {}

    # Collect profiles referenced by prior versions of the same fact_id(s) so removed/replaced orgs
    # are accurately recomputed or deleted when a newer fact_version supersedes them.
    for fact_id in sorted({m.fact_id for m in mentions}):
        prev_rows = conn.execute(
            text("SELECT DISTINCT uscc, name_norm FROM ent_public_org_mentions WHERE fact_id = :fact_id"),
            {"fact_id": fact_id},
        ).all()
        for row in prev_rows:
            if row.uscc is not None:
                affected[f"uscc:{row.uscc}"] = ("uscc", row.uscc, row.name_norm)
            else:
                affected[f"name:{row.name_norm}"] = ("name_only", None, row.name_norm)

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

    for pkey in sorted(affected):
        basis, uscc, name_norm = affected[pkey]
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"ent:pub_profile:{pkey}"},
        )
        if basis == "uscc":
            updated = conn.execute(
                _RECOMPUTE_USCC_PROFILE_SQL,
                {"profile_key": pkey, "uscc": uscc, "source_coverage": SOURCE_COVERAGE},
            ).one_or_none()
        else:
            updated = conn.execute(
                _RECOMPUTE_NAME_PROFILE_SQL,
                {"profile_key": pkey, "name_norm": name_norm, "source_coverage": SOURCE_COVERAGE},
            ).one_or_none()
        if updated is None:
            conn.execute(_DELETE_STALE_PROFILE_SQL, {"profile_key": pkey})


def _row_to_profile(row) -> PublicOrgProfile:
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
                   first_seen_at, last_seen_at, linked_org_id
            FROM ent_public_org_profiles
            WHERE profile_key = :profile_key
        """),
        {"profile_key": profile_key},
    ).one_or_none()
    return _row_to_profile(row) if row is not None else None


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
