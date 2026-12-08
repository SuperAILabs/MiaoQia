"""Add 3-tier published_at metadata, first_observed_at, and candidate_rank1_amount_cny to dom_proc_notices_current.

Revision ID: 0006
Revises: 0005
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE dom_proc_notices_current
    ADD COLUMN first_observed_at timestamptz,
    ADD COLUMN published_at_source text CHECK (published_at_source IN ('notice_body', 'portal_list', 'observed_fallback')),
    ADD COLUMN published_at_estimated boolean,
    ADD COLUMN candidate_rank1_amount_cny numeric;

WITH first_obs AS (
    SELECT fact_id, MIN(observed_at) AS first_observed_at
    FROM dom_fact_versions
    GROUP BY fact_id
)
UPDATE dom_proc_notices_current c
SET
    first_observed_at = COALESCE(f.first_observed_at, c.observed_at),
    published_at_source = CASE
        WHEN c.published_at IS NOT NULL
         AND c.published_at >= '2010-01-01T00:00:00Z'::timestamptz
         AND c.published_at <= COALESCE(f.first_observed_at, c.observed_at) + interval '24 hours'
        THEN 'notice_body'
        ELSE 'observed_fallback'
    END,
    published_at_estimated = NOT (
        c.published_at IS NOT NULL
        AND c.published_at >= '2010-01-01T00:00:00Z'::timestamptz
        AND c.published_at <= COALESCE(f.first_observed_at, c.observed_at) + interval '24 hours'
    ),
    published_at = CASE
        WHEN c.published_at IS NOT NULL
         AND c.published_at >= '2010-01-01T00:00:00Z'::timestamptz
         AND c.published_at <= COALESCE(f.first_observed_at, c.observed_at) + interval '24 hours'
        THEN c.published_at
        ELSE COALESCE(f.first_observed_at, c.observed_at)
    END
FROM first_obs f
WHERE c.fact_id = f.fact_id;

UPDATE dom_proc_notices_current
SET
    first_observed_at = COALESCE(first_observed_at, observed_at),
    published_at_source = COALESCE(published_at_source, 'observed_fallback'),
    published_at_estimated = COALESCE(published_at_estimated, true),
    published_at = COALESCE(published_at, first_observed_at, observed_at)
WHERE first_observed_at IS NULL
   OR published_at_source IS NULL
   OR published_at_estimated IS NULL
   OR published_at IS NULL;

ALTER TABLE dom_proc_notices_current
    ALTER COLUMN first_observed_at SET NOT NULL,
    ALTER COLUMN published_at_source SET NOT NULL,
    ALTER COLUMN published_at_estimated SET NOT NULL,
    ALTER COLUMN published_at SET NOT NULL;

CREATE INDEX IF NOT EXISTS dom_proc_notices_current_published_at
    ON dom_proc_notices_current (published_at DESC, fact_id);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_dom_ro') THEN
        GRANT SELECT ON public.dom_proc_notices_current TO mq_data_api_dom_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_dom') THEN
        GRANT SELECT ON public.dom_proc_notices_current TO mq_search_export_dom;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS dom_proc_notices_current_published_at;
ALTER TABLE dom_proc_notices_current
    ALTER COLUMN published_at DROP NOT NULL,
    DROP COLUMN IF EXISTS candidate_rank1_amount_cny,
    DROP COLUMN IF EXISTS published_at_estimated,
    DROP COLUMN IF EXISTS published_at_source,
    DROP COLUMN IF EXISTS first_observed_at;
""")
