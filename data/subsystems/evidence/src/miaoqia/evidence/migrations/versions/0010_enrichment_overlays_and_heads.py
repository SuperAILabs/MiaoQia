"""Add evd_enrichment_overlays and evd_snapshot_heads for Cleaning Engine v3 layered overlays.

Revision ID: 0010
Revises: 0009
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.evd_enrichment_overlays (
    overlay_id            text PRIMARY KEY CHECK (overlay_id ~ '^ovl_[0-9A-HJKMNP-TV-Z]{26}$'),
    snapshot_id           text NOT NULL REFERENCES public.evd_snapshots (id),
    base_rule_revision_id text NOT NULL REFERENCES public.evd_extraction_revisions (id),
    pack_id               text NOT NULL CHECK (pack_id <> ''),
    micro_schema_kind     text NOT NULL CHECK (
        micro_schema_kind IN (
            'taxonomy_and_policy',
            'amount_and_lot_outcome',
            'structured_detail',
            'full_legacy_bridge'
        )
    ),
    prompt_ver            text NOT NULL CHECK (prompt_ver <> ''),
    model                 text NOT NULL CHECK (model <> ''),
    reasoning_effort      text NOT NULL CHECK (
        reasoning_effort IN ('none', 'low', 'medium', 'high', 'xhigh', 'max')
    ),
    overlay_facts         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(overlay_facts) = 'object'),
    evidence_refs         jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_refs) = 'array'),
    invariant_repairs     jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(invariant_repairs) = 'array'),
    ambiguous_flags       jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(ambiguous_flags) = 'array'),
    input_tokens          integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens         integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    reasoning_tokens      integer NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    latency_ms            integer NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    status                text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'rejected')),
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_evd_overlays_snap_kind_status
    ON public.evd_enrichment_overlays (snapshot_id, micro_schema_kind, status);
CREATE INDEX IF NOT EXISTS ix_evd_overlays_base_rev
    ON public.evd_enrichment_overlays (base_rule_revision_id);
CREATE INDEX IF NOT EXISTS ix_evd_overlays_created_at
    ON public.evd_enrichment_overlays (created_at);

CREATE TABLE IF NOT EXISTS public.evd_snapshot_heads (
    snapshot_id           text PRIMARY KEY REFERENCES public.evd_snapshots (id),
    rule_revision_id      text NOT NULL REFERENCES public.evd_extraction_revisions (id),
    overlay_id            text REFERENCES public.evd_enrichment_overlays (overlay_id),
    active_overlay_ids    jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(active_overlay_ids) = 'array'),
    effective_revision_id text REFERENCES public.evd_extraction_revisions (id),
    gap_class             text NOT NULL DEFAULT 'none',
    ambiguous_flags       jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(ambiguous_flags) = 'array'),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_evd_heads_rule_rev
    ON public.evd_snapshot_heads (rule_revision_id);
CREATE INDEX IF NOT EXISTS ix_evd_heads_overlay
    ON public.evd_snapshot_heads (overlay_id);
CREATE INDEX IF NOT EXISTS ix_evd_heads_effective_rev
    ON public.evd_snapshot_heads (effective_revision_id);
CREATE INDEX IF NOT EXISTS ix_evd_heads_gap_class
    ON public.evd_snapshot_heads (gap_class);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evd_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.evd_enrichment_overlays, public.evd_snapshot_heads TO evd_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_data_api_evd_ro') THEN
        GRANT SELECT ON public.evd_enrichment_overlays, public.evd_snapshot_heads TO mq_data_api_evd_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mq_search_export_evd_ro') THEN
        GRANT SELECT ON public.evd_enrichment_overlays, public.evd_snapshot_heads TO mq_search_export_evd_ro;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE IF EXISTS public.evd_snapshot_heads;
DROP TABLE IF EXISTS public.evd_enrichment_overlays;
""")
