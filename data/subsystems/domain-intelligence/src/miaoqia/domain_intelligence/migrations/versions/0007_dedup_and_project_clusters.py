"""Add L1-L3 buyer aliases, canonical notice keys, and persistent project cluster tables.

Revision ID: 0007
Revises: 0006
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE dom_buyer_aliases (
    norm_name       text NOT NULL,
    province_prefix text NOT NULL DEFAULT '',
    uscc            text NOT NULL,
    sample_fact_id  text NOT NULL,
    recorded_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (norm_name, province_prefix, uscc)
);

CREATE INDEX IF NOT EXISTS dom_buyer_aliases_lookup
    ON dom_buyer_aliases (norm_name, province_prefix);

CREATE TABLE dom_notice_canonical_keys (
    fact_id            text PRIMARY KEY REFERENCES dom_facts (id),
    fact_version       integer NOT NULL,
    source_id          text NOT NULL,
    source_tier        smallint NOT NULL,
    notice_type        text NOT NULL,
    stage_bucket       text NOT NULL,
    scope              text NOT NULL,
    region_code        text,
    province_prefix    text NOT NULL DEFAULT '',
    code_norm          text,
    code_base_norm     text,
    subproject_token   text,
    code_high_entropy  boolean NOT NULL DEFAULT false,
    buyer_equiv_key    text,
    core_title_norm    text,
    title_stem_len     integer NOT NULL DEFAULT 0,
    body_sha256        text NOT NULL,
    body_simhash       bigint NOT NULL,
    simhash_b0         integer NOT NULL,
    simhash_b1         integer NOT NULL,
    simhash_b2         integer NOT NULL,
    simhash_b3         integer NOT NULL,
    is_content_dup     boolean NOT NULL DEFAULT false,
    content_dup_of     text,
    completeness_score smallint NOT NULL DEFAULT 0,
    effective_pub_at   timestamptz NOT NULL,
    has_amount         boolean NOT NULL DEFAULT false,
    has_budget         boolean NOT NULL DEFAULT false,
    has_award          boolean NOT NULL DEFAULT false,
    orig_ref_code      text,
    orig_ref_title     text,
    project_id         text,
    updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS dom_notice_ck_source_body
    ON dom_notice_canonical_keys (source_id, body_sha256);
CREATE INDEX IF NOT EXISTS dom_notice_ck_body_sha256
    ON dom_notice_canonical_keys (body_sha256);
CREATE INDEX IF NOT EXISTS dom_notice_ck_simhash_b0
    ON dom_notice_canonical_keys (simhash_b0);
CREATE INDEX IF NOT EXISTS dom_notice_ck_simhash_b1
    ON dom_notice_canonical_keys (simhash_b1);
CREATE INDEX IF NOT EXISTS dom_notice_ck_simhash_b2
    ON dom_notice_canonical_keys (simhash_b2);
CREATE INDEX IF NOT EXISTS dom_notice_ck_simhash_b3
    ON dom_notice_canonical_keys (simhash_b3);
CREATE INDEX IF NOT EXISTS dom_notice_ck_code_norm
    ON dom_notice_canonical_keys (code_norm, scope) WHERE code_norm IS NOT NULL;
CREATE INDEX IF NOT EXISTS dom_notice_ck_code_base
    ON dom_notice_canonical_keys (code_base_norm, scope) WHERE code_base_norm IS NOT NULL;
CREATE INDEX IF NOT EXISTS dom_notice_ck_buyer_scope
    ON dom_notice_canonical_keys (buyer_equiv_key, scope, effective_pub_at DESC)
    WHERE buyer_equiv_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS dom_notice_ck_core_title
    ON dom_notice_canonical_keys (core_title_norm, scope) WHERE title_stem_len >= 10;
CREATE INDEX IF NOT EXISTS dom_notice_ck_orig_ref_code
    ON dom_notice_canonical_keys (orig_ref_code, scope) WHERE orig_ref_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS dom_notice_ck_project_id
    ON dom_notice_canonical_keys (project_id) WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS dom_proc_notices_current_source_pub
    ON dom_proc_notices_current (source_id, published_at DESC) WHERE project_id IS NOT NULL;

CREATE TABLE dom_project_clusters (
    cluster_id            text PRIMARY KEY CHECK (cluster_id ~ '^pcl_[0-9A-HJKMNP-TV-Z]{26}$'),
    canonical_key         text UNIQUE,
    scope                 text NOT NULL,
    province_prefix       text NOT NULL DEFAULT '',
    has_high_entropy_code boolean NOT NULL DEFAULT false,
    member_count          integer NOT NULL DEFAULT 0,
    rep_fact_id           text,
    cluster_stage         text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE dom_project_cluster_members (
    cluster_id     text NOT NULL REFERENCES dom_project_clusters (cluster_id),
    fact_id        text PRIMARY KEY REFERENCES dom_facts (id),
    source_id      text NOT NULL,
    match_tier     smallint NOT NULL CHECK (match_tier BETWEEN 0 AND 4),
    match_rule     text NOT NULL,
    confidence     real NOT NULL,
    is_content_dup boolean NOT NULL DEFAULT false,
    recorded_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS dom_cluster_members_cluster
    ON dom_project_cluster_members (cluster_id);
CREATE INDEX IF NOT EXISTS dom_cluster_members_source
    ON dom_project_cluster_members (source_id, cluster_id);

CREATE TABLE dom_project_cluster_events (
    id                      bigserial PRIMARY KEY,
    event_type              text NOT NULL CHECK (event_type IN (
        'created',
        'member_added',
        'clusters_merged',
        'rep_changed',
        'content_dup_marked',
        'circuit_breaker_blocked'
    )),
    cluster_id              text NOT NULL,
    merged_from_cluster_id  text,
    fact_id                 text,
    match_rule              text,
    details                 jsonb NOT NULL DEFAULT '{}'::jsonb,
    recorded_at             timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS dom_cluster_events_cluster
    ON dom_project_cluster_events (cluster_id, id DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.dom_buyer_aliases,
            public.dom_notice_canonical_keys,
            public.dom_project_clusters,
            public.dom_project_cluster_members,
            public.dom_project_cluster_events
        TO dom_app;
        GRANT USAGE, SELECT ON SEQUENCE public.dom_project_cluster_events_id_seq TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON
            public.dom_buyer_aliases,
            public.dom_notice_canonical_keys,
            public.dom_project_clusters,
            public.dom_project_cluster_members,
            public.dom_project_cluster_events
        TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON
            public.dom_buyer_aliases,
            public.dom_notice_canonical_keys,
            public.dom_project_clusters,
            public.dom_project_cluster_members,
            public.dom_project_cluster_events
        TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS dom_cluster_events_cluster;
DROP TABLE IF EXISTS dom_project_cluster_events;
DROP INDEX IF EXISTS dom_cluster_members_source;
DROP INDEX IF EXISTS dom_cluster_members_cluster;
DROP TABLE IF EXISTS dom_project_cluster_members;
DROP TABLE IF EXISTS dom_project_clusters;
DROP INDEX IF EXISTS dom_proc_notices_current_source_pub;
DROP INDEX IF EXISTS dom_notice_ck_project_id;
DROP INDEX IF EXISTS dom_notice_ck_orig_ref_code;
DROP INDEX IF EXISTS dom_notice_ck_core_title;
DROP INDEX IF EXISTS dom_notice_ck_buyer_scope;
DROP INDEX IF EXISTS dom_notice_ck_code_base;
DROP INDEX IF EXISTS dom_notice_ck_code_norm;
DROP INDEX IF EXISTS dom_notice_ck_simhash_b3;
DROP INDEX IF EXISTS dom_notice_ck_simhash_b2;
DROP INDEX IF EXISTS dom_notice_ck_simhash_b1;
DROP INDEX IF EXISTS dom_notice_ck_simhash_b0;
DROP INDEX IF EXISTS dom_notice_ck_body_sha256;
DROP INDEX IF EXISTS dom_notice_ck_source_body;
DROP TABLE IF EXISTS dom_notice_canonical_keys;
DROP INDEX IF EXISTS dom_buyer_aliases_lookup;
DROP TABLE IF EXISTS dom_buyer_aliases;
""")
