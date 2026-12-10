"""Add append-only dom_project_key_aliases table for 2A-Safe-v2 late-code adoption without mutating dom_project_keys.

Revision ID: 0008
Revises: 0007
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE dom_project_key_aliases (
    namespace    text NOT NULL,
    buyer_key    text NOT NULL,
    project_code text NOT NULL,
    project_id   text NOT NULL REFERENCES dom_facts (id),
    rule_version text NOT NULL,
    recorded_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, buyer_key, project_code)
);

CREATE INDEX IF NOT EXISTS dom_project_key_aliases_project_id
    ON dom_project_key_aliases (project_id);

CREATE TRIGGER dom_project_key_aliases_immutable
    BEFORE UPDATE OR DELETE ON dom_project_key_aliases
    FOR EACH ROW EXECUTE FUNCTION dom_versions_immutable();

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT ON public.dom_project_key_aliases TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_project_key_aliases TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_project_key_aliases TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP TRIGGER IF EXISTS dom_project_key_aliases_immutable ON dom_project_key_aliases;
DROP INDEX IF EXISTS dom_project_key_aliases_project_id;
DROP TABLE IF EXISTS dom_project_key_aliases;
""")
