"""Structured current-state read table for INF-PROC tendering.notice facts.

Keeps dom_fact_versions(content jsonb) as the immutable authoritative history while
providing typed columns and B-tree/GIN indexes for fast filtering, winner lookups,
and domain statistics without full-table JSONB scans.

Revision ID: 0002
Revises: 0001
"""
from alembic import op
from sqlalchemy import text

from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE dom_proc_notices_current (
    fact_id              text        PRIMARY KEY REFERENCES dom_facts (id),
    current_version      integer     NOT NULL CHECK (current_version >= 1),
    source_id            text        NOT NULL,
    notice_type          text        NOT NULL,
    trading_system       text,
    method               text,
    procurement_category text,
    title                text        NOT NULL,
    project_code         text,
    project_id           text,
    buyer_name           text,
    buyer_uscc           text,
    winner_names         text[]      NOT NULL DEFAULT '{}',
    winner_usccs         text[]      NOT NULL DEFAULT '{}',
    categories           text[]      NOT NULL DEFAULT '{}',
    region_code          text,
    budget_cny           numeric,
    award_amount_cny     numeric,
    published_at         timestamptz,
    bid_submission_at    timestamptz,
    observed_at          timestamptz NOT NULL,
    recorded_at          timestamptz NOT NULL,
    FOREIGN KEY (fact_id, current_version) REFERENCES dom_fact_versions (fact_id, version)
);

CREATE INDEX dom_proc_notices_current_type_obs
    ON dom_proc_notices_current (notice_type, observed_at DESC, fact_id);
CREATE INDEX dom_proc_notices_current_region_type_obs
    ON dom_proc_notices_current (region_code, notice_type, observed_at DESC)
    WHERE region_code IS NOT NULL;
CREATE INDEX dom_proc_notices_current_buyer
    ON dom_proc_notices_current (buyer_name, observed_at DESC)
    WHERE buyer_name IS NOT NULL;
CREATE INDEX dom_proc_notices_current_project_code
    ON dom_proc_notices_current (project_code)
    WHERE project_code IS NOT NULL;
CREATE INDEX dom_proc_notices_current_winners
    ON dom_proc_notices_current USING gin (winner_names);
CREATE INDEX dom_proc_notices_current_winner_usccs
    ON dom_proc_notices_current USING gin (winner_usccs);
CREATE INDEX dom_proc_notices_current_categories
    ON dom_proc_notices_current USING gin (categories);
""")

    conn = op.get_bind()
    rows = conn.execute(text("""
        SELECT f.source_id, v.content
        FROM dom_facts f
        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
        WHERE f.info_domain = 'INF-PROC' AND f.object_type = 'tendering.notice'
    """)).all()
    for source_id, content in rows:
        projected = extract_notice_current(content, source_id=source_id)
        conn.execute(text("""
            INSERT INTO dom_proc_notices_current (
                fact_id, current_version, source_id, notice_type, trading_system, method,
                procurement_category, title, project_code, project_id, buyer_name, buyer_uscc,
                winner_names, winner_usccs, categories, region_code, budget_cny, award_amount_cny,
                published_at, bid_submission_at, observed_at, recorded_at
            ) VALUES (
                :fact_id, :current_version, :source_id, :notice_type, :trading_system, :method,
                :procurement_category, :title, :project_code, :project_id, :buyer_name, :buyer_uscc,
                :winner_names, :winner_usccs, :categories, :region_code, :budget_cny, :award_amount_cny,
                :published_at, :bid_submission_at, :observed_at, :recorded_at
            )
            ON CONFLICT (fact_id) DO NOTHING
        """), projected)


def downgrade() -> None:
    op.execute("DROP TABLE dom_proc_notices_current")
