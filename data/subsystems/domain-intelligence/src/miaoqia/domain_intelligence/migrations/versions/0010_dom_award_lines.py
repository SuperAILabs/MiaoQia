"""Add normalized dom_award_lines fact table for exact line-level analytics and org parity.

Revision ID: 0010
Revises: 0009
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE dom_award_lines (
    line_id              text PRIMARY KEY CHECK (line_id ~ '^awl_[0-9A-HJKMNP-TV-Z]{26}$'),
    fact_id              text NOT NULL REFERENCES dom_facts (id),
    fact_version         integer NOT NULL,
    source_id            text NOT NULL,
    notice_type          text NOT NULL,
    project_id           text,
    cluster_id           text NOT NULL,
    is_content_dup       boolean NOT NULL DEFAULT false,
    lot_key_norm         text NOT NULL DEFAULT '1',
    lot_name             text,
    stage                text NOT NULL CHECK (stage IN ('other', 'tender', 'candidate', 'award', 'contract')),
    stage_rank           smallint NOT NULL CHECK (stage_rank BETWEEN -1 AND 3),
    is_stage_active      boolean NOT NULL DEFAULT true,
    is_project_active    boolean NOT NULL DEFAULT true,
    is_budget_active     boolean NOT NULL DEFAULT false,
    superseded_by_line_id text,
    superseded_reason    text,
    buyer_name           text,
    buyer_uscc           text,
    buyer_org_id         text,
    agency_name          text,
    winner_name          text,
    winner_uscc          text,
    winner_org_id        text,
    winner_role          text CHECK (winner_role IS NULL OR winner_role IN ('winner', 'consortium_member', 'supplier', 'candidate')),
    candidate_rank       smallint,
    consortium_size      smallint NOT NULL DEFAULT 1,
    is_lead              boolean NOT NULL DEFAULT true,
    brands               text[] NOT NULL DEFAULT '{}',
    primary_brand        text,
    item_name            text,
    model_spec           text,
    procurement_category text,
    categories           text[] NOT NULL DEFAULT '{}',
    region_code          text,
    province_code        text,
    city_code            text,
    method               text,
    trading_system       text,
    project_stage        text,
    budget_cny           numeric(18, 2),
    max_price_cny        numeric(18, 2),
    lot_amount_cny       numeric(18, 2),
    full_lot_award_cny   numeric(18, 2),
    pro_rata_amount_cny  numeric(18, 2),
    effective_amount_cny numeric(18, 2),
    candidate_rank1_amount_cny numeric(18, 2),
    allocation_method    text NOT NULL CHECK (allocation_method IN (
        'explicit_line_price',
        'lot_total',
        'consortium_pro_rata',
        'equal_split',
        'budget_estimate',
        'unallocated'
    )),
    winner_evidence_ref  text,
    amount_evidence_ref  text,
    brand_evidence_ref   text,
    published_at         timestamptz NOT NULL,
    observed_at          timestamptz NOT NULL,
    rights_tags          text[] NOT NULL DEFAULT '{}',
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dom_award_lines_fact
    ON dom_award_lines (fact_id);
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_cluster
    ON dom_award_lines (cluster_id, lot_key_norm, stage_rank);
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_project_active
    ON dom_award_lines (source_id, stage, published_at DESC) WHERE is_project_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_budget_active
    ON dom_award_lines (source_id, published_at DESC) WHERE is_budget_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_stage_active
    ON dom_award_lines (source_id, notice_type, published_at DESC) WHERE is_stage_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_winner_org
    ON dom_award_lines (winner_org_id, stage) WHERE winner_org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_winner_name
    ON dom_award_lines (winner_name, stage) WHERE winner_name IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_buyer_org
    ON dom_award_lines (buyer_org_id, stage) WHERE buyer_org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_province_stage
    ON dom_award_lines (province_code, procurement_category, stage) WHERE is_stage_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_categories_gin
    ON dom_award_lines USING GIN (categories);
CREATE INDEX IF NOT EXISTS idx_dom_award_lines_brands_gin
    ON dom_award_lines USING GIN (brands);

CREATE TABLE dom_award_brand_lines (
    line_id                  text PRIMARY KEY CHECK (line_id ~ '^abl_[0-9A-HJKMNP-TV-Z]{26}$'),
    fact_id                  text NOT NULL REFERENCES dom_facts (id),
    fact_version             integer NOT NULL,
    source_id                text NOT NULL,
    notice_type              text NOT NULL,
    project_id               text,
    cluster_id               text NOT NULL,
    is_content_dup           boolean NOT NULL DEFAULT false,
    lot_key_norm             text NOT NULL DEFAULT '1',
    stage                    text NOT NULL CHECK (stage IN ('other', 'tender', 'candidate', 'award', 'contract')),
    stage_rank               smallint NOT NULL CHECK (stage_rank BETWEEN -1 AND 3),
    is_stage_active          boolean NOT NULL DEFAULT true,
    is_project_active        boolean NOT NULL DEFAULT true,
    is_budget_active         boolean NOT NULL DEFAULT false,
    brand                    text NOT NULL,
    attribution_basis        text NOT NULL CHECK (attribution_basis IN ('item', 'bid_result', 'equal_split')),
    buyer_org_id             text,
    winner_org_ids           text[] NOT NULL DEFAULT '{}',
    budget_cny               numeric(18, 2),
    max_price_cny            numeric(18, 2),
    award_amount_cny         numeric(18, 2),
    effective_amount_cny     numeric(18, 2),
    candidate_rank1_amount_cny numeric(18, 2),
    brand_evidence_ref       text,
    published_at             timestamptz NOT NULL,
    observed_at              timestamptz NOT NULL,
    rights_tags              text[] NOT NULL DEFAULT '{}',
    updated_at               timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dom_award_brand_lines_fact
    ON dom_award_brand_lines (fact_id);
CREATE INDEX IF NOT EXISTS idx_dom_award_brand_lines_cluster
    ON dom_award_brand_lines (cluster_id, lot_key_norm, stage_rank);
CREATE INDEX IF NOT EXISTS idx_dom_award_brand_lines_brand_stage
    ON dom_award_brand_lines (brand, stage) WHERE is_stage_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_brand_lines_project_active
    ON dom_award_brand_lines (brand, source_id, published_at DESC) WHERE is_project_active;
CREATE INDEX IF NOT EXISTS idx_dom_award_brand_lines_winners_gin
    ON dom_award_brand_lines USING GIN (winner_org_ids);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_award_lines TO dom_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_award_brand_lines TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_award_lines TO mq_data_api_dom_ro;
        GRANT SELECT ON public.dom_award_brand_lines TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_award_lines TO mq_search_export_dom;
        GRANT SELECT ON public.dom_award_brand_lines TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_dom_award_brand_lines_winners_gin;
DROP INDEX IF EXISTS idx_dom_award_brand_lines_project_active;
DROP INDEX IF EXISTS idx_dom_award_brand_lines_brand_stage;
DROP INDEX IF EXISTS idx_dom_award_brand_lines_cluster;
DROP INDEX IF EXISTS idx_dom_award_brand_lines_fact;
DROP TABLE IF EXISTS dom_award_brand_lines;
DROP INDEX IF EXISTS idx_dom_award_lines_brands_gin;
DROP INDEX IF EXISTS idx_dom_award_lines_categories_gin;
DROP INDEX IF EXISTS idx_dom_award_lines_province_stage;
DROP INDEX IF EXISTS idx_dom_award_lines_buyer_org;
DROP INDEX IF EXISTS idx_dom_award_lines_winner_name;
DROP INDEX IF EXISTS idx_dom_award_lines_winner_org;
DROP INDEX IF EXISTS idx_dom_award_lines_stage_active;
DROP INDEX IF EXISTS idx_dom_award_lines_budget_active;
DROP INDEX IF EXISTS idx_dom_award_lines_project_active;
DROP INDEX IF EXISTS idx_dom_award_lines_cluster;
DROP INDEX IF EXISTS idx_dom_award_lines_fact;
DROP TABLE IF EXISTS dom_award_lines;
""")
