"""Add missing B-tree FK indexes referencing public.acq_fetch_attempts(id) for fast non-blocking pruning.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
CREATE INDEX IF NOT EXISTS ix_acq_request_tasks_last_attempt
    ON public.acq_request_tasks (last_attempt) WHERE last_attempt IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_acq_detail_checks_attempt_id
    ON public.acq_detail_checks (attempt_id);
CREATE INDEX IF NOT EXISTS ix_acq_observation_attachments_attempt_id
    ON public.acq_observation_attachments (attempt_id);
""")


def downgrade():
    op.execute("""
DROP INDEX IF EXISTS public.ix_acq_observation_attachments_attempt_id;
DROP INDEX IF EXISTS public.ix_acq_detail_checks_attempt_id;
DROP INDEX IF EXISTS public.ix_acq_request_tasks_last_attempt;
""")
