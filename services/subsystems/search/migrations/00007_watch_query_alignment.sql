-- +goose Up
-- Phase 1: 对齐 SavedSearchWatch 与公共检索查询过滤维度（sme_reserved / exclude_sme_reserved / title_keywords / methods / tags）。

ALTER TABLE sea_watch_queries
    ADD COLUMN sme_reserved boolean,
    ADD COLUMN exclude_sme_reserved boolean,
    ADD COLUMN title_keywords jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(title_keywords) = 'array'),
    ADD COLUMN methods jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(methods) = 'array'),
    ADD COLUMN tags jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(tags) = 'array');

ALTER TABLE sea_saved_watches
    ADD COLUMN sme_reserved boolean,
    ADD COLUMN exclude_sme_reserved boolean,
    ADD COLUMN title_keywords jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(title_keywords) = 'array'),
    ADD COLUMN methods jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(methods) = 'array'),
    ADD COLUMN tags jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(tags) = 'array');

-- +goose Down
ALTER TABLE sea_saved_watches
    DROP COLUMN tags,
    DROP COLUMN methods,
    DROP COLUMN title_keywords,
    DROP COLUMN exclude_sme_reserved,
    DROP COLUMN sme_reserved;

ALTER TABLE sea_watch_queries
    DROP COLUMN tags,
    DROP COLUMN methods,
    DROP COLUMN title_keywords,
    DROP COLUMN exclude_sme_reserved,
    DROP COLUMN sme_reserved;
