"""Allow verbatim manufacturer role in ent_public_org_mentions.

Revision ID: 0005
Revises: 0004
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
ALTER TABLE ent_public_org_mentions
    DROP CONSTRAINT IF EXISTS ent_public_org_mentions_role_check;

ALTER TABLE ent_public_org_mentions
    ADD CONSTRAINT ent_public_org_mentions_role_check
    CHECK (role IN ('buyer', 'agency', 'project_owner', 'winner', 'candidate', 'consortium_member', 'supplier', 'manufacturer'));
""")


def downgrade():
    op.execute("""
DELETE FROM ent_public_org_mentions WHERE role = 'manufacturer';

ALTER TABLE ent_public_org_mentions
    DROP CONSTRAINT IF EXISTS ent_public_org_mentions_role_check;

ALTER TABLE ent_public_org_mentions
    ADD CONSTRAINT ent_public_org_mentions_role_check
    CHECK (role IN ('buyer', 'agency', 'project_owner', 'winner', 'candidate', 'consortium_member', 'supplier'));
""")
