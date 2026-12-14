-- +goose Up
ALTER TABLE sea_watch_hits
    ADD COLUMN IF NOT EXISTS deadline_at timestamptz;

-- +goose Down
ALTER TABLE sea_watch_hits
    DROP COLUMN IF EXISTS deadline_at;
