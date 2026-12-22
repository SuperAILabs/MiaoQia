"""Add match_kind to ent_canonical_aliases and seed curated W3-B org aliases.

Revision ID: 0008
Revises: 0007
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_SEED_SQL = """
INSERT INTO ent_canonical_aliases (
    entity_kind, alias_norm, alias_raw, canonical_key, canonical_name,
    origin, confidence, status, match_kind
) VALUES
    ('org', '中国联通', '中国联通', '中国联合网络通信有限公司', '中国联合网络通信有限公司', 'curated_yaml', 1.0, 'active', 'prefix'),
    ('org', '中国联合网络通信集团有限公司', '中国联合网络通信集团有限公司', '中国联合网络通信有限公司', '中国联合网络通信有限公司', 'curated_yaml', 1.0, 'active', 'prefix'),
    ('org', '广州净水', '广州净水', '广州市净水有限公司', '广州市净水有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', '浙建', '浙建', '浙江省建设投资集团股份有限公司', '浙江省建设投资集团股份有限公司', 'curated_yaml', 1.0, 'active', 'prefix'),
    ('org', '浙建集团', '浙建集团', '浙江省建设投资集团股份有限公司', '浙江省建设投资集团股份有限公司', 'curated_yaml', 1.0, 'active', 'prefix'),
    ('org', '新产业生物', '新产业生物', '深圳市新产业生物医学工程股份有限公司', '深圳市新产业生物医学工程股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', 'snibe', 'Snibe', '深圳市新产业生物医学工程股份有限公司', '深圳市新产业生物医学工程股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', '迪瑞', '迪瑞', '迪瑞医疗科技股份有限公司', '迪瑞医疗科技股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', '迪瑞医疗', '迪瑞医疗', '迪瑞医疗科技股份有限公司', '迪瑞医疗科技股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', 'dirui', 'Dirui', '迪瑞医疗科技股份有限公司', '迪瑞医疗科技股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', '迈克生物', '迈克生物', '迈克生物股份有限公司', '迈克生物股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', 'maccura', 'Maccura', '迈克生物股份有限公司', '迈克生物股份有限公司', 'curated_yaml', 1.0, 'active', 'exact'),
    ('org', '西门子医疗', '西门子医疗', '西门子医疗系统有限公司', '西门子医疗系统有限公司', 'curated_yaml', 1.0, 'active', 'prefix')
ON CONFLICT (entity_kind, alias_norm) DO UPDATE SET
    alias_raw = EXCLUDED.alias_raw,
    canonical_key = EXCLUDED.canonical_key,
    canonical_name = EXCLUDED.canonical_name,
    origin = EXCLUDED.origin,
    confidence = EXCLUDED.confidence,
    status = EXCLUDED.status,
    match_kind = EXCLUDED.match_kind,
    updated_at = now()
WHERE ent_canonical_aliases.origin <> 'manual_override';
"""


def upgrade() -> None:
    op.execute("""
ALTER TABLE ent_canonical_aliases
    ADD COLUMN IF NOT EXISTS match_kind text NOT NULL DEFAULT 'exact'
    CHECK (match_kind IN ('exact', 'word_boundary', 'prefix'));

CREATE INDEX IF NOT EXISTS ent_canonical_aliases_match_kind_idx
    ON ent_canonical_aliases (entity_kind, match_kind, alias_norm)
    WHERE status = 'active';
""")
    op.execute(_SEED_SQL)


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS ent_canonical_aliases_match_kind_idx;
ALTER TABLE ent_canonical_aliases DROP COLUMN IF EXISTS match_kind;
""")
