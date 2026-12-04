-- +goose Up
ALTER TABLE sea_watch_queries
    ADD COLUMN notice_types jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(notice_types) = 'array'),
    ADD COLUMN keywords_any jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(keywords_any) = 'array'),
    ADD COLUMN keywords_all jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(keywords_all) = 'array'),
    ADD COLUMN exclude_keywords jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_keywords) = 'array'),
    ADD COLUMN brands jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(brands) = 'array'),
    ADD COLUMN buyers jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(buyers) = 'array'),
    ADD COLUMN winners jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(winners) = 'array'),
    ADD COLUMN min_amount_cny bigint CHECK (min_amount_cny IS NULL OR min_amount_cny >= 0),
    ADD COLUMN max_amount_cny bigint CHECK (max_amount_cny IS NULL OR max_amount_cny >= 0),
    ADD COLUMN authorization_required boolean,
    ADD CONSTRAINT sea_watch_queries_amount_range CHECK (min_amount_cny IS NULL OR max_amount_cny IS NULL OR min_amount_cny <= max_amount_cny);

CREATE INDEX sea_watch_queries_fact_types_gin ON sea_watch_queries USING gin (fact_types);
CREATE INDEX sea_watch_queries_regions_gin ON sea_watch_queries USING gin (regions);
CREATE INDEX sea_watch_queries_categories_gin ON sea_watch_queries USING gin (categories);

-- +goose Down
DROP INDEX sea_watch_queries_categories_gin;
DROP INDEX sea_watch_queries_regions_gin;
DROP INDEX sea_watch_queries_fact_types_gin;
ALTER TABLE sea_watch_queries
    DROP CONSTRAINT sea_watch_queries_amount_range,
    DROP COLUMN authorization_required,
    DROP COLUMN max_amount_cny,
    DROP COLUMN min_amount_cny,
    DROP COLUMN winners,
    DROP COLUMN buyers,
    DROP COLUMN brands,
    DROP COLUMN exclude_keywords,
    DROP COLUMN keywords_all,
    DROP COLUMN keywords_any,
    DROP COLUMN notice_types;
