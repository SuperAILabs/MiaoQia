"""Add dom_fact_retractions ledger table for M1.4b explicit non-procurement / ops retractions.

Revision ID: 0016
Revises: 0015
"""
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.dom_fact_retractions (
    fact_id       text NOT NULL PRIMARY KEY REFERENCES dom_facts (id),
    fact_version  integer NOT NULL CHECK (fact_version >= 1),
    snapshot_ref  text NOT NULL,
    revision_ref  text NOT NULL,
    reason_code   text NOT NULL CHECK (reason_code <> ''),
    retracted_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dom_fact_retractions_retracted_at_idx
    ON public.dom_fact_retractions (retracted_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_fact_retractions TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_fact_retractions TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_fact_retractions TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.dom_fact_retractions_retracted_at_idx;
DROP TABLE IF EXISTS public.dom_fact_retractions;
""")