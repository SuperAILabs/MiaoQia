-- +goose Up
-- Wave 13C: 对齐 SavedSearchWatch 与公共检索查询文本表达式（query_text）及项目阶段过滤（stages）。

ALTER TABLE sea_watch_queries
    ADD COLUMN query_text text NOT NULL DEFAULT '',
    ADD COLUMN stages jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(stages) = 'array');

ALTER TABLE sea_saved_watches
    ADD COLUMN query_text text NOT NULL DEFAULT '',
    ADD COLUMN stages jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(stages) = 'array');

-- +goose Down
ALTER TABLE sea_saved_watches
    DROP COLUMN stages,
    DROP COLUMN query_text;

ALTER TABLE sea_watch_queries
    DROP COLUMN stages,
    DROP COLUMN query_text;
