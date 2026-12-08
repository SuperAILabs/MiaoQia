"""Add URL-free body_sha256 content fingerprint column and per-source index to evd_snapshots.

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
ALTER TABLE evd_snapshots
    ADD COLUMN body_sha256 text;

CREATE INDEX IF NOT EXISTS evd_snapshots_source_body_sha256
    ON evd_snapshots (source_id, body_sha256)
    WHERE body_sha256 IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_evd_ro') THEN
        GRANT SELECT (id, source_id, source_key, body_sha256)
            ON public.evd_snapshots TO mq_data_api_evd_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_evd_ro') THEN
        GRANT SELECT (id, source_id, source_key, body_sha256)
            ON public.evd_snapshots TO mq_search_export_evd_ro;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS evd_snapshots_source_body_sha256;
ALTER TABLE evd_snapshots
    DROP COLUMN IF EXISTS body_sha256;
""")
