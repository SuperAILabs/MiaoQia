"""Add partial active buyer indexes on dom_award_lines for fast large-org procured_history queries.

Revision ID: 0018
Revises: 0017
"""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("""
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_dom_award_lines_buyer_org_active_pub
    ON dom_award_lines (buyer_org_id, published_at DESC, observed_at DESC, fact_id DESC)
    WHERE is_stage_active AND buyer_org_id IS NOT NULL
        """)
        op.execute("""
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_dom_award_lines_buyer_org_ids_active_gin
    ON dom_award_lines USING GIN (buyer_org_ids)
    WHERE is_stage_active
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_dom_award_lines_buyer_org_ids_active_gin")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_dom_award_lines_buyer_org_active_pub")
