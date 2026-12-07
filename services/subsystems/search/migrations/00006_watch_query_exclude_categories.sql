-- +goose Up
-- Wave 9A: 为实时订阅匹配与 SavedSearchWatch 增加 exclude_categories 分类反向排除维度。

ALTER TABLE sea_watch_queries
    ADD COLUMN exclude_categories jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_categories) = 'array');

ALTER TABLE sea_saved_watches
    ADD COLUMN exclude_categories jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_categories) = 'array');

-- +goose Down
ALTER TABLE sea_saved_watches
    DROP COLUMN exclude_categories;

ALTER TABLE sea_watch_queries
    DROP COLUMN exclude_categories;
