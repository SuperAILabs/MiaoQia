"""Add cooldown_until column and maintenance_paused state to public.acq_sources.

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
ALTER TABLE public.acq_sources
    ADD COLUMN IF NOT EXISTS cooldown_until timestamptz;

DO $$
DECLARE
    rec record;
BEGIN
    FOR rec IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.acq_sources'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%state%'
    LOOP
        EXECUTE format('ALTER TABLE public.acq_sources DROP CONSTRAINT %I', rec.conname);
    END LOOP;
END $$;

ALTER TABLE public.acq_sources
    ADD CONSTRAINT acq_sources_state_check
        CHECK (state IN ('active', 'blocked', 'maintenance_paused')),
    ADD CONSTRAINT acq_sources_state_reason_check
        CHECK ((state IN ('blocked', 'maintenance_paused')) = (state_reason IS NOT NULL)),
    ADD CONSTRAINT acq_sources_cooldown_check
        CHECK (cooldown_until IS NULL OR state = 'blocked');
""")


def downgrade():
    op.execute("""
ALTER TABLE public.acq_sources
    DROP CONSTRAINT IF EXISTS acq_sources_cooldown_check,
    DROP CONSTRAINT IF EXISTS acq_sources_state_reason_check,
    DROP CONSTRAINT IF EXISTS acq_sources_state_check;

UPDATE public.acq_sources
SET state = 'blocked',
    state_reason = COALESCE(state_reason, 'maintenance_paused')
WHERE state = 'maintenance_paused';

ALTER TABLE public.acq_sources
    DROP COLUMN IF EXISTS cooldown_until;

ALTER TABLE public.acq_sources
    ADD CONSTRAINT acq_sources_state_check
        CHECK (state IN ('active', 'blocked')),
    ADD CONSTRAINT acq_sources_state_reason_check
        CHECK ((state = 'blocked') = (state_reason IS NOT NULL));
""")
