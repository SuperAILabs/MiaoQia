-- +goose Up
CREATE INDEX sea_public_delivery_journal_seq_idx
    ON sea_public_delivery (journal_seq)
    WHERE journal_seq IS NOT NULL;

-- +goose Down
DROP INDEX IF EXISTS sea_public_delivery_journal_seq_idx;
