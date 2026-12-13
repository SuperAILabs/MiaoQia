"""Add incoming-FK supporting indexes on evd_cleaning_runs and evd_enrichments.

Prevents O(N*M) sequential scans during C.1 version compaction of evd_extraction_revisions.

Revision ID: 0007
Revises: 0006
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE INDEX IF NOT EXISTS idx_evd_cleaning_runs_revision_id
    ON public.evd_cleaning_runs (revision_id)
    WHERE revision_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_evd_enrichments_revision_ref
    ON public.evd_enrichments (revision_ref);
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_evd_enrichments_revision_ref;
DROP INDEX IF EXISTS idx_evd_cleaning_runs_revision_id;
""")
