"""Add immutable content-addressed evd_llm_raw_proposals vault and evd_snapshot_body_hashes sidecar.

Revision ID: 0012
Revises: 0011
"""
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.evd_snapshot_body_hashes (
    snapshot_id text PRIMARY KEY REFERENCES public.evd_snapshots (id),
    body_sha256 text NOT NULL CHECK (body_sha256 <> ''),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_evd_snapshot_body_hashes_sha
    ON public.evd_snapshot_body_hashes (body_sha256);

CREATE TABLE IF NOT EXISTS public.evd_llm_raw_proposals (
    proposal_id         text PRIMARY KEY CHECK (proposal_id ~ '^prp_[0-9A-HJKMNP-TV-Z]{26}$'),
    body_sha256         text NOT NULL CHECK (body_sha256 <> ''),
    pack_id             text NOT NULL CHECK (pack_id <> ''),
    micro_schema_kind   text NOT NULL CHECK (
        micro_schema_kind IN (
            'taxonomy_and_policy',
            'amount_and_lot_outcome',
            'structured_detail',
            'missing_header_fields',
            'full_notice_enrichment'
        )
    ),
    prompt_ver          text NOT NULL CHECK (prompt_ver <> ''),
    model               text NOT NULL CHECK (model <> ''),
    reasoning_effort    text NOT NULL CHECK (
        reasoning_effort IN ('none', 'low', 'medium', 'high', 'xhigh', 'max')
    ),
    input_digest_sha256 text NOT NULL DEFAULT '',
    raw_candidate_json  jsonb NOT NULL CHECK (jsonb_typeof(raw_candidate_json) = 'object'),
    input_tokens        integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens       integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    reasoning_tokens    integer NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    latency_ms          integer NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    created_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_evd_llm_raw_proposals_body_kind_pver
        UNIQUE (body_sha256, micro_schema_kind, prompt_ver)
);

CREATE INDEX IF NOT EXISTS ix_evd_llm_raw_proposals_created_at
    ON public.evd_llm_raw_proposals (created_at);

CREATE INDEX IF NOT EXISTS ix_evd_snapshots_body_sha256
    ON public.evd_snapshots (body_sha256)
    WHERE body_sha256 IS NOT NULL;

ALTER TABLE public.evd_enrichment_overlays
    ADD COLUMN IF NOT EXISTS proposal_id text REFERENCES public.evd_llm_raw_proposals (proposal_id);

CREATE INDEX IF NOT EXISTS ix_evd_overlays_proposal_id
    ON public.evd_enrichment_overlays (proposal_id)
    WHERE proposal_id IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evd_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.evd_llm_raw_proposals, public.evd_snapshot_body_hashes TO evd_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_evd_ro') THEN
        GRANT SELECT ON public.evd_llm_raw_proposals, public.evd_snapshot_body_hashes TO mq_data_api_evd_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_evd_ro') THEN
        GRANT SELECT ON public.evd_llm_raw_proposals, public.evd_snapshot_body_hashes TO mq_search_export_evd_ro;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.ix_evd_overlays_proposal_id;
ALTER TABLE public.evd_enrichment_overlays
    DROP COLUMN IF EXISTS proposal_id;
DROP INDEX IF EXISTS public.ix_evd_snapshots_body_sha256;
DROP TABLE IF EXISTS public.evd_llm_raw_proposals;
DROP TABLE IF EXISTS public.evd_snapshot_body_hashes;
""")
