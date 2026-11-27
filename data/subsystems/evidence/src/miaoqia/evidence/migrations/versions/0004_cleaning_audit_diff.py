"""Add run_mode, reasoning_tokens, rule_llm_diff, and verification_stats audit columns to evd_cleaning_runs.

Revision ID: 0004
Revises: 0003
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE evd_cleaning_runs
    ADD COLUMN run_mode text NOT NULL DEFAULT 'dev' CHECK (run_mode IN ('dev', 'prod')),
    ADD COLUMN reasoning_tokens integer NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    ADD COLUMN rule_llm_diff jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(rule_llm_diff) = 'object'),
    ADD COLUMN verification_stats jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(verification_stats) = 'object');
""")


def downgrade() -> None:
    op.execute("""
ALTER TABLE evd_cleaning_runs
    DROP COLUMN IF EXISTS verification_stats,
    DROP COLUMN IF EXISTS rule_llm_diff,
    DROP COLUMN IF EXISTS reasoning_tokens,
    DROP COLUMN IF EXISTS run_mode;
""")
