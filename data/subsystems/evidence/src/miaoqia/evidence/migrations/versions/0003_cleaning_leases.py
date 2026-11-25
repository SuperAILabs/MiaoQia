"""Add evd_cleaning_leases table for distributed lease-safe concurrent LLM cleaning.

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE evd_cleaning_leases (
    snapshot_id      text NOT NULL REFERENCES evd_snapshots (id),
    cleaner_version  text NOT NULL CHECK (cleaner_version <> ''),
    owner_id         text NOT NULL CHECK (owner_id <> ''),
    claimed_at       timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz NOT NULL,
    PRIMARY KEY (snapshot_id, cleaner_version),
    CHECK (expires_at > claimed_at)
);
CREATE INDEX evd_cleaning_leases_expires_at ON evd_cleaning_leases (expires_at);
""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS evd_cleaning_leases;")
