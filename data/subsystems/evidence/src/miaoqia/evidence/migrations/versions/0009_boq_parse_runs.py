"""Add evd_boq_parse_runs idempotent cache table for Stage 2 async BoQ attachment parsing.

Revision ID: 0009
Revises: 0008
"""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.evd_boq_parse_runs (
    attachment_sha256      text NOT NULL CHECK (attachment_sha256 ~ '^[0-9a-f]{64}$'),
    parser_version         text NOT NULL CHECK (parser_version <> ''),
    status                 text NOT NULL CHECK (
        status IN (
            'parsed_deterministic',
            'parsed_llm',
            'no_boq_table',
            'unsupported_format',
            'scanned_no_text',
            'error'
        )
    ),
    parse_mode             text NOT NULL CHECK (parse_mode IN ('deterministic', 'llm_fallback', 'skipped')),
    media_type             text,
    attachment_snapshot_id text REFERENCES evd_snapshots (id),
    revision_id            text REFERENCES evd_extraction_revisions (id),
    extracted_rows         jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(extracted_rows) = 'array'),
    item_count             integer NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    comparable_count       integer NOT NULL DEFAULT 0 CHECK (comparable_count >= 0),
    model                  text,
    input_tokens           integer CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens          integer CHECK (output_tokens IS NULL OR output_tokens >= 0),
    reasoning_tokens       integer CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
    latency_ms             integer CHECK (latency_ms IS NULL OR latency_ms >= 0),
    error_message          text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (attachment_sha256, parser_version)
);

CREATE INDEX IF NOT EXISTS ix_evd_boq_runs_att_snp
    ON public.evd_boq_parse_runs (attachment_snapshot_id)
    WHERE attachment_snapshot_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_evd_boq_runs_rev
    ON public.evd_boq_parse_runs (revision_id)
    WHERE revision_id IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evd_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.evd_boq_parse_runs TO evd_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_evd_ro') THEN
        GRANT SELECT ON public.evd_boq_parse_runs TO mq_data_api_evd_ro;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE IF EXISTS public.evd_boq_parse_runs;
""")
