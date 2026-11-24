"""Add evd_cleaning_runs table for decoupled data-cleaning & LLM enrichment metering.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE evd_cleaning_runs (
    snapshot_id       text NOT NULL REFERENCES evd_snapshots (id),
    cleaner_version   text NOT NULL CHECK (cleaner_version <> ''),
    status            text NOT NULL CHECK (status IN ('cleaned', 'unchanged', 'non_procurement', 'skipped', 'error')),
    revision_id       text REFERENCES evd_extraction_revisions (id),
    model             text,
    fields_added      jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(fields_added) = 'array'),
    prompt_tokens     integer NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens integer NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    latency_ms        integer NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    error             text,
    cleaned_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_id, cleaner_version)
);
CREATE INDEX evd_cleaning_runs_status_time ON evd_cleaning_runs (status, cleaned_at DESC);
""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS evd_cleaning_runs;")
