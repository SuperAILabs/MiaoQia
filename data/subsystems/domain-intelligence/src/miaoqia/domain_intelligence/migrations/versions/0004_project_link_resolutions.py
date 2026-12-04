"""Add dom_notice_link_resolutions and project_stage/project_notice_count on dom_proc_notices_current.

Allows non-destructive, append-only re-evaluation of pending/unlinked notices under
updated project aggregation rules without mutating dom_notice_links, while surfacing
denormalized project lifecycle stage and notice count directly on dom_proc_notices_current.

Revision ID: 0004
Revises: 0003
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE dom_notice_link_resolutions (
    notice_id      text        NOT NULL,
    notice_version integer     NOT NULL,
    rule_version   text        NOT NULL,
    project_id     text,
    status         text        NOT NULL,
    reason         jsonb       NOT NULL,
    recorded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (notice_id, notice_version, rule_version),
    FOREIGN KEY (notice_id, notice_version) REFERENCES dom_fact_versions (fact_id, version)
);
CREATE INDEX dom_notice_link_resolutions_project
    ON dom_notice_link_resolutions (project_id)
    WHERE project_id IS NOT NULL;
CREATE TRIGGER dom_notice_link_resolutions_immutable
    BEFORE UPDATE OR DELETE ON dom_notice_link_resolutions
    FOR EACH ROW EXECUTE FUNCTION dom_versions_immutable();

ALTER TABLE dom_proc_notices_current
    ADD COLUMN IF NOT EXISTS project_stage        text,
    ADD COLUMN IF NOT EXISTS project_notice_count integer;
CREATE INDEX IF NOT EXISTS dom_proc_notices_current_project_id
    ON dom_proc_notices_current (project_id)
    WHERE project_id IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT ON public.dom_notice_link_resolutions TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_notice_link_resolutions, public.dom_proc_notices_current TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_notice_links, public.dom_notice_link_resolutions, public.dom_proc_notices_current TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS dom_proc_notices_current_project_id;
ALTER TABLE dom_proc_notices_current
    DROP COLUMN IF EXISTS project_notice_count,
    DROP COLUMN IF EXISTS project_stage;
DROP TRIGGER IF EXISTS dom_notice_link_resolutions_immutable ON dom_notice_link_resolutions;
DROP INDEX IF EXISTS dom_notice_link_resolutions_project;
DROP TABLE IF EXISTS dom_notice_link_resolutions;
""")
