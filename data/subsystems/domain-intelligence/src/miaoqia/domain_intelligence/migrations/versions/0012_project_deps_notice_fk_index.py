"""Add incoming-FK supporting index on dom_project_dependencies (notice_id, notice_version).

Prevents O(N*M) sequential scans during C.1 version compaction of dom_fact_versions.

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
CREATE INDEX IF NOT EXISTS idx_dom_project_dependencies_notice_version
    ON public.dom_project_dependencies (notice_id, notice_version);

CREATE INDEX IF NOT EXISTS idx_dom_enrichment_receipts_notice_id
    ON public.dom_enrichment_receipts (notice_id);
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_dom_enrichment_receipts_notice_id;
DROP INDEX IF EXISTS idx_dom_project_dependencies_notice_version;
""")
