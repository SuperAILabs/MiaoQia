package gateway

import (
	"context"
	"errors"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/db"
)

const pgMeterTimeout = 5 * time.Second

// PGMeter 把模型调用计量记录追加写入 PostgreSQL（aip_invocations 表）。
type PGMeter struct {
	db *db.DB
}

var _ Meter = (*PGMeter)(nil)

// NewPGMeter 构造基于 PostgreSQL 连接池的持久化计量器。
func NewPGMeter(d *db.DB) *PGMeter {
	return &PGMeter{db: d}
}

const insertInvocationSQL = `
INSERT INTO aip_invocations (
    id, call_id, occurred_at, tenant_id, principal_id, purpose,
    task, prompt_ref, capability, classification,
    endpoint, provider, model, model_version, attempt, input_hash,
    billing_unit, input_tokens, output_tokens, requests,
    cost_micro_yuan, cost_unknown, latency_ms,
    status, outcome, error_code
) VALUES (
    $1, $2, $3, $4, $5, $6,
    $7, $8, $9, $10,
    $11, $12, $13, $14, $15, $16,
    $17, $18, $19, $20,
    $21, $22, $23,
    $24, $25, $26
)`

// Record 追加写入一条调用计量记录。使用 context.WithoutCancel 搭配有界超时，
// 确保上游请求取消时，已发起或失败的供应商调用计量仍能落库且不泄漏连接。
func (m *PGMeter) Record(ctx context.Context, inv Invocation) error {
	if m == nil || m.db == nil || m.db.Pool == nil {
		return errors.New("pgmeter requires initialized database pool")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	mctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), pgMeterTimeout)
	defer cancel()

	occurredAt := inv.At
	if occurredAt.IsZero() {
		occurredAt = time.Now().UTC()
	}
	latencyMs := inv.Latency.Milliseconds()
	if latencyMs < 0 {
		latencyMs = 0
	}

	_, err := m.db.Pool.Exec(mctx, insertInvocationSQL,
		inv.ID,
		inv.CallID,
		occurredAt,
		inv.Tenant,
		inv.Principal,
		inv.Purpose,
		inv.Task,
		inv.PromptRef,
		string(inv.Capability),
		string(inv.Classification),
		inv.Endpoint,
		inv.Model.Provider,
		inv.Model.Model,
		inv.Model.Version,
		inv.Attempt,
		inv.InputHash,
		string(inv.Usage.Unit),
		inv.Usage.InputTokens,
		inv.Usage.OutputTokens,
		inv.Usage.Requests,
		inv.Usage.CostMicroYuan,
		inv.CostUnknown,
		latencyMs,
		inv.Status,
		string(inv.Outcome),
		inv.ErrorCode,
	)
	return err
}

// UsageSummary 是租户在时间窗口内的模型调用汇总。未知费用条数单独列出，不把未知费用当作零掩盖。
type UsageSummary struct {
	TotalCalls       int64
	OKCalls          int64
	FailedCalls      int64
	RejectedCalls    int64
	InputTokens      int64
	OutputTokens     int64
	CostMicroYuan    int64
	CostUnknownCount int64
}

const summarizeTenantUsageSQL = `
SELECT
    count(*),
    count(*) FILTER (WHERE status = 'ok'),
    count(*) FILTER (WHERE status = 'failed'),
    count(*) FILTER (WHERE status = 'rejected'),
    COALESCE(SUM(input_tokens), 0)::bigint,
    COALESCE(SUM(output_tokens), 0)::bigint,
    COALESCE(SUM(CASE WHEN NOT cost_unknown THEN cost_micro_yuan ELSE 0 END), 0)::bigint,
    count(*) FILTER (WHERE cost_unknown)
FROM aip_invocations
WHERE tenant_id = $1 AND occurred_at >= $2`

// SummarizeTenantUsage 汇总指定租户自 since（含）以来的调用次数、token 用量、已知费用与未知费用条数。
func (m *PGMeter) SummarizeTenantUsage(ctx context.Context, tenantID string, since time.Time) (UsageSummary, error) {
	if m == nil || m.db == nil || m.db.Pool == nil {
		return UsageSummary{}, errors.New("pgmeter requires initialized database pool")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	qctx, cancel := context.WithTimeout(ctx, pgMeterTimeout)
	defer cancel()

	var summary UsageSummary
	err := m.db.Pool.QueryRow(qctx, summarizeTenantUsageSQL, tenantID, since).Scan(
		&summary.TotalCalls,
		&summary.OKCalls,
		&summary.FailedCalls,
		&summary.RejectedCalls,
		&summary.InputTokens,
		&summary.OutputTokens,
		&summary.CostMicroYuan,
		&summary.CostUnknownCount,
	)
	return summary, err
}
