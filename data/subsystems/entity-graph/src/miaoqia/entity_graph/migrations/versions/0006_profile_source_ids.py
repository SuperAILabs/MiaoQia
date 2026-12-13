"""Materialize source_ids on ent_public_org_profiles for zero-probe source rights lookup.

Eliminates 20,000+ index probes on ent_public_org_mentions during lookup_organizations
and conditionally builds a pg_trgm GIN index on name_norm when pg_trgm is installed.

Revision ID: 0006
Revises: 0005
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE ent_public_org_profiles
    ADD COLUMN IF NOT EXISTS source_ids text[] NOT NULL DEFAULT '{}'::text[];

WITH latest_versions AS (
    SELECT fact_id, max(fact_version) AS fact_version
    FROM ent_public_org_mentions
    GROUP BY fact_id
),
agg_sources AS (
    SELECT
        CASE
            WHEN m.uscc IS NOT NULL THEN 'uscc:' || m.uscc
            ELSE 'name:' || m.name_norm
        END AS pkey,
        array_agg(DISTINCT m.source_id ORDER BY m.source_id) AS sids
    FROM ent_public_org_mentions m
    JOIN latest_versions lv
      ON lv.fact_id = m.fact_id AND lv.fact_version = m.fact_version
    GROUP BY 1
)
UPDATE ent_public_org_profiles p
SET source_ids = COALESCE(a.sids, '{}'::text[])
FROM agg_sources a
WHERE p.profile_key = a.pkey;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS ent_public_org_profiles_name_norm_trgm ON ent_public_org_profiles USING gin (name_norm gin_trgm_ops)';
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS ent_public_org_profiles_name_norm_trgm;
ALTER TABLE ent_public_org_profiles
    DROP COLUMN IF EXISTS source_ids;
""")
