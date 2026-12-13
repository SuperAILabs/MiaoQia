"""Add buyer_name_norm dual-slot column and index on dom_notice_canonical_keys.

Prevents project cluster fragmentation when one notice carries buyer USCC and
sibling notices carry only buyer name_raw (regardless of ingestion order).

Revision ID: 0013
Revises: 0012
"""
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE public.dom_notice_canonical_keys
    ADD COLUMN IF NOT EXISTS buyer_name_norm text;

UPDATE public.dom_notice_canonical_keys
SET buyer_name_norm = substr(buyer_equiv_key, 6)
WHERE buyer_name_norm IS NULL
  AND buyer_equiv_key LIKE 'name:%';

UPDATE public.dom_notice_canonical_keys k
SET buyer_name_norm = sub.norm_name
FROM (
    SELECT DISTINCT ON (uscc) uscc, norm_name
    FROM public.dom_buyer_aliases
    ORDER BY uscc, recorded_at DESC
) sub
WHERE k.buyer_name_norm IS NULL
  AND k.buyer_equiv_key = 'uscc:' || sub.uscc;

CREATE INDEX IF NOT EXISTS dom_notice_ck_buyer_name_scope
    ON public.dom_notice_canonical_keys (buyer_name_norm, scope, effective_pub_at DESC)
    WHERE buyer_name_norm IS NOT NULL;
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.dom_notice_ck_buyer_name_scope;
ALTER TABLE public.dom_notice_canonical_keys
    DROP COLUMN IF EXISTS buyer_name_norm;
""")
