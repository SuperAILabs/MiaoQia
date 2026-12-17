"""Add independent dom_award_item_quotes SKU quote table (Stage 2).

Separates single-SKU item quotes (body awarded_items, contract.items, and async BoQ attachments)
from project x lot x winner share rows in dom_award_lines.

Revision ID: 0017
Revises: 0016
"""
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.dom_award_item_quotes (
    quote_id                   text PRIMARY KEY CHECK (quote_id ~ '^aiq_[0-9A-HJKMNP-TV-Z]{26}$'),
    fact_id                    text NOT NULL REFERENCES dom_facts (id),
    fact_version               integer NOT NULL CHECK (fact_version >= 1),
    snapshot_ref               text NOT NULL CHECK (snapshot_ref ~ '^snp_[0-9A-HJKMNP-TV-Z]{26}$'),
    revision_ref               text NOT NULL CHECK (revision_ref ~ '^exr_[0-9A-HJKMNP-TV-Z]{26}$'),
    source_id                  text NOT NULL CHECK (source_id <> ''),
    notice_type                text NOT NULL CHECK (notice_type IN ('award', 'contract')),
    project_id                 text CHECK (project_id IS NULL OR project_id ~ '^pp_[0-9A-HJKMNP-TV-Z]{26}$'),
    cluster_id                 text CHECK (cluster_id IS NULL OR cluster_id <> ''),
    lot_key_norm               text NOT NULL DEFAULT '1',
    quote_source               text NOT NULL CHECK (quote_source IN ('body_item', 'contract_item', 'boq_attachment')),
    attachment_sha256          text CHECK (attachment_sha256 IS NULL OR attachment_sha256 ~ '^[0-9a-f]{64}$'),
    attachment_name            text,
    parser_version             text,
    row_ordinal                integer NOT NULL CHECK (row_ordinal >= 0),
    item_name                  text NOT NULL CHECK (item_name <> ''),
    item_name_norm             text NOT NULL CHECK (item_name_norm <> ''),
    brand_raw                  text,
    brand_canonical            text,
    model_raw                  text,
    model_norm                 text,
    spec_raw                   text,
    manufacturer_name          text,
    manufacturer_org_id        text,
    winner_name                text,
    winner_org_id              text,
    buyer_name                 text,
    buyer_org_id               text,
    region_code                text,
    province_code              text,
    categories                 text[] NOT NULL DEFAULT '{}'::text[],
    published_at               timestamptz,
    observed_at                timestamptz NOT NULL,
    quantity_value             numeric(18, 4) CHECK (quantity_value IS NULL OR quantity_value > 0),
    quantity_unit_raw          text,
    quantity_unit_norm         text NOT NULL DEFAULT 'unknown',
    unit_price_cny             numeric(18, 4) CHECK (unit_price_cny IS NULL OR unit_price_cny > 0),
    unit_price_unit_raw        text,
    unit_price_unit_norm       text NOT NULL DEFAULT 'unknown',
    total_price_cny            numeric(18, 4) CHECK (total_price_cny IS NULL OR total_price_cny > 0),
    tax_regime                 text NOT NULL DEFAULT 'unknown' CHECK (tax_regime IN ('tax_included', 'tax_excluded', 'vat_rate_stated', 'unknown')),
    delivery_scope             text,
    price_basis                text NOT NULL CHECK (price_basis IN ('explicit_unit_price', 'explicit_qty1_item_total', 'line_total_only', 'unpriced')),
    is_comparable_unit_price   boolean NOT NULL DEFAULT false,
    comparability_reason       text NOT NULL CHECK (comparability_reason <> ''),
    arithmetic_checked         boolean NOT NULL DEFAULT false,
    arithmetic_consistent      boolean,
    is_stage_active            boolean NOT NULL DEFAULT true,
    is_project_active          boolean NOT NULL DEFAULT true,
    is_content_dup             boolean NOT NULL DEFAULT false,
    item_evidence_ref          text CHECK (item_evidence_ref IS NULL OR item_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    brand_evidence_ref         text CHECK (brand_evidence_ref IS NULL OR brand_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    model_evidence_ref         text CHECK (model_evidence_ref IS NULL OR model_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    unit_price_evidence_ref    text CHECK (unit_price_evidence_ref IS NULL OR unit_price_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    total_price_evidence_ref   text CHECK (total_price_evidence_ref IS NULL OR total_price_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    winner_evidence_ref        text CHECK (winner_evidence_ref IS NULL OR winner_evidence_ref ~ '^ev_[0-9A-HJKMNP-TV-Z]{26}$'),
    created_at                 timestamptz NOT NULL DEFAULT now(),
    updated_at                 timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (fact_id, fact_version) REFERENCES dom_fact_versions (fact_id, version),
    CONSTRAINT chk_comparable_requires_unit_price CHECK (
        NOT is_comparable_unit_price
        OR (unit_price_cny IS NOT NULL AND unit_price_unit_norm <> 'unknown')
    )
);

CREATE INDEX IF NOT EXISTS ix_dom_aiq_fact_ver
    ON public.dom_award_item_quotes (fact_id, fact_version);
CREATE INDEX IF NOT EXISTS ix_dom_aiq_revision_ref
    ON public.dom_award_item_quotes (revision_ref);
CREATE INDEX IF NOT EXISTS ix_dom_aiq_cluster_id
    ON public.dom_award_item_quotes (cluster_id)
    WHERE cluster_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_dom_aiq_project_id
    ON public.dom_award_item_quotes (project_id)
    WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_dom_aiq_brand_model_unit
    ON public.dom_award_item_quotes (brand_canonical, model_norm, unit_price_unit_norm)
    WHERE is_comparable_unit_price AND is_project_active AND NOT is_content_dup;
CREATE INDEX IF NOT EXISTS ix_dom_aiq_source_pub
    ON public.dom_award_item_quotes (source_id, published_at DESC);
CREATE INDEX IF NOT EXISTS ix_dom_aiq_categories_gin
    ON public.dom_award_item_quotes USING gin (categories);
CREATE INDEX IF NOT EXISTS ix_dom_aiq_att_sha
    ON public.dom_award_item_quotes (attachment_sha256, parser_version)
    WHERE attachment_sha256 IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_award_item_quotes TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_award_item_quotes TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_award_item_quotes TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE IF EXISTS public.dom_award_item_quotes;
""")
