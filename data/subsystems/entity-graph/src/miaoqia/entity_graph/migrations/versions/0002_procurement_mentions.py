"""Entity graph additive tables for public procurement organization mentions and profiles.

Additive only: ent_organizations remains exclusively confirmed ogr_... registration facts.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE TABLE ent_public_org_mentions (
    fact_id text NOT NULL CHECK (fact_id ~ '^ntc_[0-9A-HJKMNP-TV-Z]{26}$'),
    fact_version bigint NOT NULL CHECK (fact_version > 0),
    source_id text NOT NULL CHECK (source_id <> ''),
    role text NOT NULL CHECK (role IN ('buyer', 'agency', 'project_owner', 'winner', 'candidate', 'consortium_member', 'supplier')),
    name_raw text NOT NULL CHECK (name_raw <> ''),
    name_norm text NOT NULL CHECK (name_norm <> ''),
    uscc text CHECK (uscc IS NULL OR uscc ~ '^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$'),
    evidence_ref text NOT NULL CHECK (evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    field_path text NOT NULL CHECK (field_path <> ''),
    observed_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL,
    source_coverage text NOT NULL DEFAULT 'public_procurement_notice' CHECK (source_coverage = 'public_procurement_notice'),
    PRIMARY KEY (fact_id, fact_version, role, field_path, name_raw)
);

CREATE TABLE ent_public_org_profiles (
    profile_key text PRIMARY KEY,
    identity_basis text NOT NULL CHECK (identity_basis IN ('uscc', 'name_only')),
    display_name text NOT NULL CHECK (display_name <> ''),
    name_norm text NOT NULL CHECK (name_norm <> ''),
    uscc text UNIQUE CHECK (uscc IS NULL OR uscc ~ '^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$'),
    source_coverage text NOT NULL DEFAULT 'public_procurement_notice' CHECK (source_coverage = 'public_procurement_notice'),
    mention_count bigint NOT NULL DEFAULT 0 CHECK (mention_count >= 0),
    award_count bigint NOT NULL DEFAULT 0 CHECK (award_count >= 0),
    buyer_count bigint NOT NULL DEFAULT 0 CHECK (buyer_count >= 0),
    first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    linked_org_id text REFERENCES ent_organizations (org_id),
    CHECK (
        (identity_basis = 'uscc' AND uscc IS NOT NULL AND profile_key = 'uscc:' || uscc)
        OR (identity_basis = 'name_only' AND uscc IS NULL AND profile_key = 'name:' || name_norm)
    )
);

CREATE INDEX ent_public_org_mentions_name_norm ON ent_public_org_mentions (name_norm, observed_at DESC);
CREATE INDEX ent_public_org_mentions_uscc ON ent_public_org_mentions (uscc, observed_at DESC) WHERE uscc IS NOT NULL;
CREATE INDEX ent_public_org_mentions_role_observed ON ent_public_org_mentions (role, observed_at DESC);
CREATE INDEX ent_public_org_profiles_name_norm ON ent_public_org_profiles (name_norm);
CREATE INDEX ent_public_org_profiles_award_count ON ent_public_org_profiles (award_count DESC, last_seen_at DESC);
""")


def downgrade():
    op.execute("""
DROP TABLE ent_public_org_profiles;
DROP TABLE ent_public_org_mentions;
""")
