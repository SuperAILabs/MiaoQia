"""Add deterministic public_org_id to ent_public_org_profiles for org_* dossier lookup and resolution.

Revision ID: 0004
Revises: 0003
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
ALTER TABLE ent_public_org_profiles ADD COLUMN public_org_id text;

UPDATE ent_public_org_profiles
SET public_org_id = 'org_' || (
    SELECT string_agg(
        substr('0123456789ABCDEFGHJKMNPQRSTVWXYZ',
               ((get_byte(sha256(convert_to('miaoqia:org_profile:v1:' || profile_key, 'UTF8')), i) & 31) + 1),
               1),
        '' ORDER BY i
    )
    FROM generate_series(0, 25) AS i
)
WHERE public_org_id IS NULL;

ALTER TABLE ent_public_org_profiles ALTER COLUMN public_org_id SET NOT NULL;
ALTER TABLE ent_public_org_profiles
    ADD CONSTRAINT ent_public_org_profiles_public_org_id_key UNIQUE (public_org_id),
    ADD CONSTRAINT ent_public_org_profiles_public_org_id_check CHECK (public_org_id ~ '^org_[0-9A-HJKMNP-TV-Z]{26}$');

CREATE INDEX IF NOT EXISTS ent_public_org_profiles_linked_org_id
    ON ent_public_org_profiles (linked_org_id)
    WHERE linked_org_id IS NOT NULL;
""")


def downgrade():
    op.execute("""
DROP INDEX IF EXISTS ent_public_org_profiles_linked_org_id;
ALTER TABLE ent_public_org_profiles
    DROP CONSTRAINT IF EXISTS ent_public_org_profiles_public_org_id_check,
    DROP CONSTRAINT IF EXISTS ent_public_org_profiles_public_org_id_key,
    DROP COLUMN IF EXISTS public_org_id;
""")
