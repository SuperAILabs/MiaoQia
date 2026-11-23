"""Guard B-tree indexes on dom_proc_notices_current and backfill derived award_amount_cny.

Prevents PostgreSQL ProgramLimitExceeded on oversized project_code / buyer_name values
and re-projects existing dom_proc_notices_current rows from authoritative dom_fact_versions.

Revision ID: 0003
Revises: 0002
"""
from alembic import op
from sqlalchemy import text

from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS dom_proc_notices_current_project_code;
CREATE INDEX dom_proc_notices_current_project_code
    ON dom_proc_notices_current (project_code)
    WHERE project_code IS NOT NULL AND octet_length(project_code) <= 512;

DROP INDEX IF EXISTS dom_proc_notices_current_buyer;
CREATE INDEX dom_proc_notices_current_buyer
    ON dom_proc_notices_current (buyer_name, observed_at DESC)
    WHERE buyer_name IS NOT NULL AND octet_length(buyer_name) <= 1024;
""")

    conn = op.get_bind()
    rows = conn.execute(text("""
        SELECT c.fact_id, f.source_id, v.content
        FROM dom_proc_notices_current c
        JOIN dom_facts f ON f.id = c.fact_id
        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
        WHERE f.info_domain = 'INF-PROC' AND f.object_type = 'tendering.notice'
    """)).all()
    for fact_id, source_id, content in rows:
        projected = extract_notice_current(content, source_id=source_id)
        conn.execute(text("""
            UPDATE dom_proc_notices_current
            SET project_code = :project_code,
                buyer_name = :buyer_name,
                award_amount_cny = :award_amount_cny
            WHERE fact_id = :fact_id
        """), {
            "fact_id": fact_id,
            "project_code": projected["project_code"],
            "buyer_name": projected["buyer_name"],
            "award_amount_cny": projected["award_amount_cny"],
        })


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS dom_proc_notices_current_project_code;
CREATE INDEX dom_proc_notices_current_project_code
    ON dom_proc_notices_current (project_code)
    WHERE project_code IS NOT NULL;

DROP INDEX IF EXISTS dom_proc_notices_current_buyer;
CREATE INDEX dom_proc_notices_current_buyer
    ON dom_proc_notices_current (buyer_name, observed_at DESC)
    WHERE buyer_name IS NOT NULL;
""")
