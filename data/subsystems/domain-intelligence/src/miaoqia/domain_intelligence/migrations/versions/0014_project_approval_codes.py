"""Add dom_project_approval_codes lookup table and index for fast approval_code matching.

Eliminates full dom_facts / dom_fact_versions JSONB scans in related_project_candidates.

Revision ID: 0014
Revises: 0013
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.dom_project_approval_codes (
    project_id    text NOT NULL PRIMARY KEY REFERENCES dom_facts (id),
    approval_code text NOT NULL,
    recorded_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS dom_project_approval_codes_ac_idx
    ON public.dom_project_approval_codes (approval_code);

INSERT INTO public.dom_project_approval_codes (project_id, approval_code)
SELECT df.id, btrim(v.content->'approval_code'->>'value')
FROM public.dom_facts df
JOIN public.dom_fact_versions v
  ON v.fact_id = df.id AND v.version = df.current_version
WHERE df.info_domain = 'INF-PROC'
  AND df.object_type = 'tendering.procurement_project'
  AND length(coalesce(btrim(v.content->'approval_code'->>'value'), '')) >= 10
ON CONFLICT (project_id) DO NOTHING;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dom_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.dom_project_approval_codes TO dom_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_project_approval_codes TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_project_approval_codes TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.dom_project_approval_codes_ac_idx;
DROP TABLE IF EXISTS public.dom_project_approval_codes;
""")
