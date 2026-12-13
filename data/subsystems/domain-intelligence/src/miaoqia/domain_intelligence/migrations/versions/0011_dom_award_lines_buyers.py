"""Add split joint buyer columns and active-winner partial index to dom_award_lines.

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
ALTER TABLE dom_award_lines
    ADD COLUMN IF NOT EXISTS buyer_names text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS buyer_org_ids text[] NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_dom_award_lines_buyer_org_ids_gin
    ON dom_award_lines USING GIN (buyer_org_ids);

CREATE INDEX IF NOT EXISTS idx_dom_award_lines_winner_org_proj
    ON dom_award_lines (winner_org_id, stage, cluster_id)
    WHERE is_project_active AND winner_org_id IS NOT NULL;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_dom_award_lines_winner_org_proj;
DROP INDEX IF EXISTS idx_dom_award_lines_buyer_org_ids_gin;
ALTER TABLE dom_award_lines
    DROP COLUMN IF EXISTS buyer_org_ids,
    DROP COLUMN IF EXISTS buyer_names;
""")
