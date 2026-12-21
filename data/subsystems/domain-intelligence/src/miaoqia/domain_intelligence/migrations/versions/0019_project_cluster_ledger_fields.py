"""Add W1 Wave C1 ledger fields (notice_stage, attribution_scope, projection_rule_ver).

Purely additive and backwards-compatible; zero table locks on reads or existing writers.
"""
from __future__ import annotations

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE dom_proc_notices_current
            ADD COLUMN IF NOT EXISTS notice_stage text,
            ADD COLUMN IF NOT EXISTS projection_rule_ver text;

        ALTER TABLE dom_award_lines
            ADD COLUMN IF NOT EXISTS attribution_scope text NOT NULL DEFAULT 'lot_exact',
            ADD COLUMN IF NOT EXISTS projection_rule_ver text;

        ALTER TABLE dom_award_brand_lines
            ADD COLUMN IF NOT EXISTS attribution_scope text NOT NULL DEFAULT 'lot_exact',
            ADD COLUMN IF NOT EXISTS projection_rule_ver text;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE dom_award_brand_lines
            DROP COLUMN IF EXISTS projection_rule_ver,
            DROP COLUMN IF EXISTS attribution_scope;

        ALTER TABLE dom_award_lines
            DROP COLUMN IF EXISTS projection_rule_ver,
            DROP COLUMN IF EXISTS attribution_scope;

        ALTER TABLE dom_proc_notices_current
            DROP COLUMN IF EXISTS projection_rule_ver,
            DROP COLUMN IF EXISTS notice_stage;
        """
    )
