"""Allow missing_header_fields micro_schema_kind in evd_enrichment_overlays.

Revision ID: 0011
Revises: 0010
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE public.evd_enrichment_overlays
    DROP CONSTRAINT IF EXISTS evd_enrichment_overlays_micro_schema_kind_check;
ALTER TABLE public.evd_enrichment_overlays
    ADD CONSTRAINT evd_enrichment_overlays_micro_schema_kind_check CHECK (
        micro_schema_kind IN (
            'taxonomy_and_policy',
            'amount_and_lot_outcome',
            'structured_detail',
            'missing_header_fields',
            'full_notice_enrichment',
            'full_legacy_bridge'
        )
    );
""")


def downgrade() -> None:
    op.execute("""
ALTER TABLE public.evd_enrichment_overlays
    DROP CONSTRAINT IF EXISTS evd_enrichment_overlays_micro_schema_kind_check;
ALTER TABLE public.evd_enrichment_overlays
    ADD CONSTRAINT evd_enrichment_overlays_micro_schema_kind_check CHECK (
        micro_schema_kind IN (
            'taxonomy_and_policy',
            'amount_and_lot_outcome',
            'structured_detail',
            'full_legacy_bridge'
        )
    );
""")
