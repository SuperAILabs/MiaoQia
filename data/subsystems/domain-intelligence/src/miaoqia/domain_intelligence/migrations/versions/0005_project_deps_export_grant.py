"""Grant SELECT on dom_project_dependencies columns to mq_search_export_dom.

Revision ID: 0005
Revises: 0004
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT (project_id, project_version, notice_id, notice_version)
            ON public.dom_project_dependencies TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        REVOKE SELECT ON public.dom_project_dependencies FROM mq_search_export_dom;
    END IF;
END $$;
""")
