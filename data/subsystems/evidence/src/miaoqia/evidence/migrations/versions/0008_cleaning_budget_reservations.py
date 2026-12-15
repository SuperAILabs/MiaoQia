"""Add evd_cleaning_budget_reservations table for atomic reserve->settle daily token budgets (M1.4a).

Revision ID: 0008
Revises: 0007
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS public.evd_cleaning_budget_reservations (
    reservation_id  text PRIMARY KEY,
    budget_day      date NOT NULL,
    snapshot_id     text NOT NULL REFERENCES evd_snapshots (id),
    cleaner_version text NOT NULL CHECK (cleaner_version <> ''),
    owner_id        text NOT NULL CHECK (owner_id <> ''),
    reserved_tokens integer NOT NULL CHECK (reserved_tokens >= 0),
    actual_tokens   integer CHECK (actual_tokens IS NULL OR actual_tokens >= 0),
    status          text NOT NULL CHECK (status IN ('reserved', 'settled', 'released')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    settled_at      timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX IF NOT EXISTS evd_cleaning_budget_res_day_status_idx
    ON public.evd_cleaning_budget_reservations (budget_day, status, expires_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evd_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.evd_cleaning_budget_reservations TO evd_app;
    END IF;
END $$;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.evd_cleaning_budget_res_day_status_idx;
DROP TABLE IF EXISTS public.evd_cleaning_budget_reservations;
""")