"""Add ent_canonical_aliases and ent_brand_candidates for unified alias & Tier C brand governance.

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE TABLE ent_canonical_aliases (
    entity_kind text NOT NULL CHECK (entity_kind IN ('brand', 'org', 'region', 'taxonomy')),
    alias_norm text NOT NULL CHECK (alias_norm <> ''),
    alias_raw text NOT NULL CHECK (alias_raw <> ''),
    canonical_key text NOT NULL CHECK (canonical_key <> ''),
    canonical_name text NOT NULL CHECK (canonical_name <> ''),
    origin text NOT NULL CHECK (origin IN ('curated_yaml', 'uscc_derived', 'promoted_candidate', 'manual_override')),
    confidence double precision NOT NULL DEFAULT 1.0 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deprecated', 'rejected')),
    evidence_fact_id text CHECK (evidence_fact_id IS NULL OR evidence_fact_id ~ '^(ntc|pp|ogr)_[0-9A-HJKMNP-TV-Z]{26}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entity_kind, alias_norm)
);

CREATE INDEX ent_canonical_aliases_canonical_idx
    ON ent_canonical_aliases (entity_kind, canonical_key)
    WHERE status = 'active';
CREATE INDEX ent_canonical_aliases_status_idx
    ON ent_canonical_aliases (status, updated_at DESC);

CREATE TABLE ent_brand_candidates (
    candidate_norm text PRIMARY KEY CHECK (candidate_norm <> ''),
    sample_raw text NOT NULL CHECK (sample_raw <> ''),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'promoted', 'rejected_noise', 'merged_alias')),
    promoted_canonical text CHECK (promoted_canonical IS NULL OR promoted_canonical <> ''),
    mention_count bigint NOT NULL DEFAULT 1 CHECK (mention_count >= 1),
    distinct_buyer_count integer NOT NULL DEFAULT 0 CHECK (distinct_buyer_count >= 0),
    distinct_source_count integer NOT NULL DEFAULT 0 CHECK (distinct_source_count >= 0),
    sample_fact_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(sample_fact_ids) = 'array'),
    first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    reviewed_at timestamptz,
    review_note text
);

CREATE INDEX ent_brand_candidates_queue_idx
    ON ent_brand_candidates (status, mention_count DESC, last_seen_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_ent_ro') THEN
        GRANT SELECT ON public.ent_canonical_aliases, public.ent_brand_candidates TO mq_data_api_ent_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_ent') THEN
        GRANT SELECT ON public.ent_canonical_aliases, public.ent_brand_candidates TO mq_search_export_ent;
    END IF;
END $$;
""")


def downgrade():
    op.execute("""
DROP TABLE IF EXISTS ent_brand_candidates;
DROP TABLE IF EXISTS ent_canonical_aliases;
""")
