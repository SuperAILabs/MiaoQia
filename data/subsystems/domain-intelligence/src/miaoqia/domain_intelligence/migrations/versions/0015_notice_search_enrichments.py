"""Add dom_notice_search_enrichments mutable sidecar table for M1.3b search enrichment separation.

Separates search_keywords, flexible_attributes, decision_brief, and semantic_tags from immutable
dom_fact_versions JSONB rows so search-enrichment updates avoid version bloat.

Revision ID: 0015
Revises: 0014
"""
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.dom_notice_search_enrichments (
    fact_id             text NOT NULL PRIMARY KEY REFERENCES dom_facts (id),
    fact_version        integer NOT NULL CHECK (fact_version >= 1),
    search_keywords     jsonb,
    flexible_attributes jsonb,
    decision_brief      jsonb,
    semantic_tags       jsonb,
    revision_ref        text NOT NULL,
    enrichment_hash     text NOT NULL,
    updated_at          timestamptz NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_notice_search_enrichments TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_notice_search_enrichments TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_notice_search_enrichments TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE IF EXISTS public.dom_notice_search_enrichments;
""")
