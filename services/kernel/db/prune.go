package db

import (
	"context"
	"fmt"
	"time"
)

const (
	DefaultOutboxRetention      = 7 * 24 * time.Hour
	DefaultTenantInboxRetention = 14 * 24 * time.Hour
	DefaultPublicInboxRetention = 45 * 24 * time.Hour
	DefaultPruneBatchSize       = 5000
	MaxPruneBatchSize           = 50000
	DefaultPruneMaxBatches      = 20
)

// PruneOptions controls bounded retention cleanup for kernel_outbox and kernel_inbox.
type PruneOptions struct {
	OutboxRetention time.Duration
	InboxRetention  time.Duration
	BatchSize       int
	MaxBatches      int
}

// DefaultPruneOptions returns retention bounds aligned with Kafka topic retention
// (public 30d + 15d buffer; tenant/platform 7d + 7d buffer; published outbox 7d).
func DefaultPruneOptions(scope string) PruneOptions {
	inbox := DefaultTenantInboxRetention
	if scope == "public" {
		inbox = DefaultPublicInboxRetention
	}
	return PruneOptions{
		OutboxRetention: DefaultOutboxRetention,
		InboxRetention:  inbox,
		BatchSize:       DefaultPruneBatchSize,
		MaxBatches:      DefaultPruneMaxBatches,
	}
}

// PruneResult reports how many expired kernel rows were removed in one round.
type PruneResult struct {
	OutboxDeleted int64
	InboxDeleted  int64
}

func (o PruneOptions) normalize() (PruneOptions, error) {
	if o.OutboxRetention < 0 || o.InboxRetention < 0 {
		return PruneOptions{}, fmt.Errorf("prune retention must be non-negative")
	}
	if o.OutboxRetention == 0 {
		o.OutboxRetention = DefaultOutboxRetention
	}
	if o.InboxRetention == 0 {
		o.InboxRetention = DefaultTenantInboxRetention
	}
	if o.OutboxRetention < time.Second || o.InboxRetention < time.Second {
		return PruneOptions{}, fmt.Errorf("prune retention must be at least 1s")
	}
	if o.BatchSize < 0 || o.BatchSize > MaxPruneBatchSize {
		return PruneOptions{}, fmt.Errorf("prune batch size %d out of range (1..%d)", o.BatchSize, MaxPruneBatchSize)
	}
	if o.BatchSize == 0 {
		o.BatchSize = DefaultPruneBatchSize
	}
	if o.MaxBatches < 0 {
		return PruneOptions{}, fmt.Errorf("prune max batches must be non-negative")
	}
	if o.MaxBatches == 0 {
		o.MaxBatches = DefaultPruneMaxBatches
	}
	return o, nil
}

// PruneKernelTables removes expired published kernel_outbox rows and expired
// kernel_inbox rows in bounded batches. Unpublished outbox rows (published_at IS NULL)
// are never deleted.
func (d *DB) PruneKernelTables(ctx context.Context, opts PruneOptions) (PruneResult, error) {
	cfg, err := opts.normalize()
	if err != nil {
		return PruneResult{}, err
	}
	var res PruneResult
	outboxSecs := cfg.OutboxRetention.Seconds()
	for range cfg.MaxBatches {
		tag, err := d.Pool.Exec(ctx, `
			DELETE FROM kernel_outbox
			WHERE seq IN (
				SELECT seq FROM kernel_outbox
				WHERE published_at IS NOT NULL
				  AND published_at < now() - make_interval(secs => $1)
				ORDER BY seq
				LIMIT $2
			)`, outboxSecs, cfg.BatchSize)
		if err != nil {
			return res, fmt.Errorf("prune kernel_outbox: %w", err)
		}
		n := tag.RowsAffected()
		res.OutboxDeleted += n
		if n < int64(cfg.BatchSize) {
			break
		}
	}
	inboxSecs := cfg.InboxRetention.Seconds()
	for range cfg.MaxBatches {
		tag, err := d.Pool.Exec(ctx, `
			DELETE FROM kernel_inbox
			WHERE ctid IN (
				SELECT ctid FROM kernel_inbox
				WHERE processed_at < now() - make_interval(secs => $1)
				LIMIT $2
			)`, inboxSecs, cfg.BatchSize)
		if err != nil {
			return res, fmt.Errorf("prune kernel_inbox: %w", err)
		}
		n := tag.RowsAffected()
		res.InboxDeleted += n
		if n < int64(cfg.BatchSize) {
			break
		}
	}
	return res, nil
}
