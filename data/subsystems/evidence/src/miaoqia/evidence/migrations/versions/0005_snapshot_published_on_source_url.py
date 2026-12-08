"""Add published_on to evd_snapshots and (published_on, source_url) to evd_live_observations.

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
ALTER TABLE evd_snapshots
    ADD COLUMN published_on date;

ALTER TABLE evd_live_observations
    ADD COLUMN published_on date,
    ADD COLUMN source_url text;

CREATE INDEX IF NOT EXISTS evd_live_observations_source_stream
    ON evd_live_observations (source_id, stream_key);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_evd_ro') THEN
        GRANT SELECT (source_id, notice_key, stream_key, published_on, source_url)
            ON public.evd_live_observations TO mq_data_api_evd_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_evd_ro') THEN
        GRANT SELECT (source_id, notice_key, stream_key, published_on, source_url)
            ON public.evd_live_observations TO mq_search_export_evd_ro;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS evd_live_observations_source_stream;
ALTER TABLE evd_live_observations
    DROP COLUMN IF EXISTS source_url,
    DROP COLUMN IF EXISTS published_on;
ALTER TABLE evd_snapshots
    DROP COLUMN IF EXISTS published_on;
""")
