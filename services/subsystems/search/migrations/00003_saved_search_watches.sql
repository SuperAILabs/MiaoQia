-- +goose Up
-- SavedSearchWatch 检索订阅与实时命中流（sea_saved_watches `swt_*`、sea_watch_hits `swh_*`），
-- 同时收紧 sea_watch_queries 的服务主体 RLS：仅当 app.tenant_id 为空（公共事件粗筛阶段）时允许跨租户可见；
-- 进入单租户处理（app.tenant_id 非空）后，即使是 svc:detection 也严格按租户隔离。

DROP POLICY tenant_isolation ON sea_watch_queries;
CREATE POLICY tenant_isolation ON sea_watch_queries
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        OR (
            current_setting('app.principal', true) = 'svc:detection'
            AND COALESCE(current_setting('app.tenant_id', true), '') = ''
        )
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        OR (
            current_setting('app.principal', true) = 'svc:detection'
            AND COALESCE(current_setting('app.tenant_id', true), '') = ''
        )
    );

CREATE TABLE sea_saved_watches (
    id                     text PRIMARY KEY CHECK (id ~ '^swt_[0-9A-HJKMNP-TV-Z]{26}$'),
    tenant_id              text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    cell                   text NOT NULL CHECK (cell ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    created_by             text NOT NULL CHECK (char_length(created_by) BETWEEN 1 AND 128),
    name                   text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 128),
    description            text NOT NULL DEFAULT '' CHECK (char_length(description) <= 512),
    status                 text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    fact_types             jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(fact_types) = 'array'),
    regions                jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(regions) = 'array'),
    categories             jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(categories) = 'array'),
    notice_types           jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(notice_types) = 'array'),
    keywords_any           jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(keywords_any) = 'array'),
    keywords_all           jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(keywords_all) = 'array'),
    exclude_keywords       jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_keywords) = 'array'),
    brands                 jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(brands) = 'array'),
    buyers                 jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(buyers) = 'array'),
    winners                jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(winners) = 'array'),
    min_amount_cny         bigint CHECK (min_amount_cny IS NULL OR (min_amount_cny >= 0 AND min_amount_cny <= 50000000000)),
    max_amount_cny         bigint CHECK (max_amount_cny IS NULL OR (max_amount_cny >= 0 AND max_amount_cny <= 50000000000)),
    authorization_required boolean,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sea_saved_watches_amount_range CHECK (min_amount_cny IS NULL OR max_amount_cny IS NULL OR min_amount_cny <= max_amount_cny)
);

CREATE INDEX sea_saved_watches_active_cell_idx ON sea_saved_watches (cell, tenant_id) WHERE status = 'active';
CREATE INDEX sea_saved_watches_tenant_created_idx ON sea_saved_watches (tenant_id, created_at DESC, id DESC);
CREATE INDEX sea_saved_watches_fact_types_gin ON sea_saved_watches USING gin (fact_types);
CREATE INDEX sea_saved_watches_regions_gin ON sea_saved_watches USING gin (regions);
CREATE INDEX sea_saved_watches_categories_gin ON sea_saved_watches USING gin (categories);

ALTER TABLE sea_saved_watches ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON sea_saved_watches
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        OR (
            current_setting('app.principal', true) = 'svc:detection'
            AND COALESCE(current_setting('app.tenant_id', true), '') = ''
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE TABLE sea_watch_hits (
    id                     text PRIMARY KEY CHECK (id ~ '^swh_[0-9A-HJKMNP-TV-Z]{26}$'),
    tenant_id              text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    watch_id               text NOT NULL REFERENCES sea_saved_watches(id) ON DELETE CASCADE,
    fact_id                text NOT NULL CHECK (char_length(fact_id) BETWEEN 1 AND 128),
    fact_version           bigint NOT NULL CHECK (fact_version >= 1),
    fact_type              text NOT NULL DEFAULT '',
    notice_type            text NOT NULL DEFAULT '',
    title                  text NOT NULL DEFAULT '',
    region                 text NOT NULL DEFAULT '',
    buyer_name             text NOT NULL DEFAULT '',
    winner_name            text NOT NULL DEFAULT '',
    amount_cny             bigint CHECK (amount_cny IS NULL OR (amount_cny >= 0 AND amount_cny <= 50000000000)),
    decision_brief         text NOT NULL DEFAULT '',
    procurement_project_id text CHECK (procurement_project_id IS NULL OR procurement_project_id ~ '^pp_[0-9A-HJKMNP-TV-Z]{26}$'),
    matched_at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (watch_id, fact_id, fact_version)
);

CREATE INDEX sea_watch_hits_watch_matched_idx ON sea_watch_hits (watch_id, matched_at DESC, id DESC);
CREATE INDEX sea_watch_hits_tenant_matched_idx ON sea_watch_hits (tenant_id, matched_at DESC);

ALTER TABLE sea_watch_hits ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON sea_watch_hits
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- +goose ENVSUB ON
REVOKE TRUNCATE ON sea_saved_watches FROM ${MIAOQIA_DB_APP_ROLE};
REVOKE TRUNCATE ON sea_watch_hits FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

-- +goose Down
DROP TABLE sea_watch_hits;
DROP TABLE sea_saved_watches;

DROP POLICY tenant_isolation ON sea_watch_queries;
CREATE POLICY tenant_isolation ON sea_watch_queries
    USING (tenant_id = current_setting('app.tenant_id', true) OR current_setting('app.principal', true) = 'svc:detection')
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true) OR current_setting('app.principal', true) = 'svc:detection');
