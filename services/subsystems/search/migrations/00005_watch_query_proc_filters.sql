-- +goose Up
-- Wave 4B-3: 为实时订阅匹配与 SavedSearchWatch 增加 procurement_categories、exclude_project_stages 与 consortium_allowed 维度。

ALTER TABLE sea_watch_queries
    ADD COLUMN procurement_categories jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(procurement_categories) = 'array'),
    ADD COLUMN exclude_project_stages jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_project_stages) = 'array'),
    ADD COLUMN consortium_allowed boolean;

ALTER TABLE sea_saved_watches
    ADD COLUMN procurement_categories jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(procurement_categories) = 'array'),
    ADD COLUMN exclude_project_stages jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exclude_project_stages) = 'array'),
    ADD COLUMN consortium_allowed boolean;

-- +goose Down
ALTER TABLE sea_saved_watches
    DROP COLUMN consortium_allowed,
    DROP COLUMN exclude_project_stages,
    DROP COLUMN procurement_categories;

ALTER TABLE sea_watch_queries
    DROP COLUMN consortium_allowed,
    DROP COLUMN exclude_project_stages,
    DROP COLUMN procurement_categories;
