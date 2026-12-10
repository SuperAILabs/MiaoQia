"""Add brands text[] column and GIN index on dom_proc_notices_current for brand_matches lookup.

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
ALTER TABLE dom_proc_notices_current
    ADD COLUMN IF NOT EXISTS brands text[] NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_dom_proc_notices_current_brands_gin
    ON dom_proc_notices_current USING GIN (brands);
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_dom_proc_notices_current_brands_gin;
ALTER TABLE dom_proc_notices_current
    DROP COLUMN IF EXISTS brands;
""")
