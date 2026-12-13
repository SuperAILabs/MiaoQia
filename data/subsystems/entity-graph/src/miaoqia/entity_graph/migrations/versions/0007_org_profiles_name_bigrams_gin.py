"""Add public.ent_text_bigrams(text) and expression GIN index for 2-char CJK org lookup.

Fixes Sequential Scan on 2-character CJK organization terms (e.g. '华为', '迈瑞', '浪潮')
by indexing exact 2-character overlapping substrings via GIN (array overlap `&&`).

Revision ID: 0007
Revises: 0006
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE OR REPLACE FUNCTION public.ent_text_bigrams(input text)
RETURNS text[]
LANGUAGE sql
IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog
AS $$
    SELECT COALESCE(
        ARRAY(
            SELECT DISTINCT substr(input, i, 2)
            FROM generate_series(1, GREATEST(char_length(input) - 1, 0)) AS i
        ),
        ARRAY[]::text[]
    );
$$;

GRANT EXECUTE ON FUNCTION public.ent_text_bigrams(text) TO PUBLIC;

CREATE INDEX IF NOT EXISTS ent_public_org_profiles_name_bigrams_gin
    ON public.ent_public_org_profiles USING gin (public.ent_text_bigrams(name_norm));
""")


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS public.ent_public_org_profiles_name_bigrams_gin;
DROP FUNCTION IF EXISTS public.ent_text_bigrams(text);
""")
