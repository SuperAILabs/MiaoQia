package bff

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	commerce "github.com/superailabs/miaoqia/services/subsystems/commerce/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

const maxBatchEvidence = 20

// BatchEvidenceItem 是 POST /v1/evidence/resolve 返回的逐项结果。
type BatchEvidenceItem struct {
	EvidenceID string     `json:"evidence_id"`
	Status     string     `json:"status"`
	ReasonCode string     `json:"reason_code,omitempty"`
	Evidence   *Evidence  `json:"evidence,omitempty"`
	Used       *int64     `json:"used,omitempty"`
	Limit      *int64     `json:"limit,omitempty"`
	ResetsAt   *time.Time `json:"resets_at,omitempty"`
}

// QuotaSnapshot 是批量解析响应附带的当前租户当日额度快照。
type QuotaSnapshot struct {
	Used     int64     `json:"used"`
	Limit    int64     `json:"limit"`
	ResetsAt time.Time `json:"resets_at"`
}

// BatchEvidenceResolveResponse 是 POST /v1/evidence/resolve 的响应。
type BatchEvidenceResolveResponse struct {
	Items []BatchEvidenceItem `json:"items"`
	Quota *QuotaSnapshot      `json:"quota,omitempty"`
}

// ResolveEvidenceBatch 有界批量解析最多 20 条受控证据，严格复用单条证据权利/覆盖/4 级 strictest/metadata_only 裁剪，
// 并实现父请求体指纹幂等、逐项确定性子键计量与配额中途耗尽语义。
func (s *Service) ResolveEvidenceBatch(ctx context.Context, evidenceIDs []string, rawKey string) (*BatchEvidenceResolveResponse, error) {
	rc, err := s.member(ctx)
	if err != nil {
		return nil, err
	}
	if len(evidenceIDs) == 0 || len(evidenceIDs) > maxBatchEvidence {
		return nil, &Error{Status: 400, Code: "invalid_request", Detail: fmt.Sprintf("evidence_ids 数量须在 1 到 %d 之间", maxBatchEvidence)}
	}
	parentKey, explicitKey, err := validateBatchIdempotencyKey(rawKey)
	if err != nil {
		return nil, err
	}
	var evReplayFP string
	if explicitKey {
		canonicalReq := map[string]any{"evidence_ids": evidenceIDs}
		if err := s.checkBatchParentAttempt(ctx, rc, "evidence_resolve", parentKey, canonicalReq); err != nil {
			return nil, err
		}
		if cached, fp, ok := s.getBatchReplay(rc, "evidence_resolve", parentKey, canonicalReq); ok {
			if resp, okCast := cached.(*BatchEvidenceResolveResponse); okCast {
				return resp, nil
			}
		} else {
			evReplayFP = fp
		}
	}

	const evConcurrency = 6
	type evResolvedSlot struct {
		raw       *api.Evidence
		projected *Evidence
		err       error
	}
	resolvedSlots := make([]evResolvedSlot, len(evidenceIDs))
	sem := make(chan struct{}, evConcurrency)
	var wg sync.WaitGroup
	// Phase 1: Bounded-parallel evidence resolution (unmetered).
	for i, evID := range evidenceIDs {
		wg.Add(1)
		go func(idx int, id string) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			e, projected, err := s.resolveEvidenceUnmetered(ctx, id)
			resolvedSlots[idx] = evResolvedSlot{raw: e, projected: projected, err: err}
		}(i, evID)
	}
	wg.Wait()

	// Phase 2: Sequential metering in input order.
	items := make([]BatchEvidenceItem, 0, len(evidenceIDs))
	okCount := 0
	exhaustedCount := 0
	var lastQuota *QuotaSnapshot

	for i, evID := range evidenceIDs {
		e, projected, err := resolvedSlots[i].raw, resolvedSlots[i].projected, resolvedSlots[i].err
		if err != nil {
			var safe *Error
			if errors.As(err, &safe) {
				switch safe.Status {
				case 404:
					items = append(items, BatchEvidenceItem{EvidenceID: evID, Status: "not_found", ReasonCode: safe.Code})
				case 403:
					items = append(items, BatchEvidenceItem{EvidenceID: evID, Status: "forbidden", ReasonCode: safe.Code})
				default:
					items = append(items, BatchEvidenceItem{EvidenceID: evID, Status: "unavailable", ReasonCode: safe.Code})
				}
			} else {
				items = append(items, BatchEvidenceItem{EvidenceID: evID, Status: "unavailable", ReasonCode: "evidence_unavailable"})
			}
			continue
		}

		subKey := deriveSubKey(parentKey, "evidence_resolve", e.ID)
		m, err := s.meter(ctx, rc, commerce.EvidenceView, e.ID, subKey)
		if err != nil {
			var safe *Error
			if errors.As(err, &safe) && safe.Code == "quota.exhausted" {
				exhaustedCount++
				used, limit, resets := safe.Used, safe.Limit, safe.ResetsAt.UTC()
				lastQuota = &QuotaSnapshot{Used: used, Limit: limit, ResetsAt: resets}
				items = append(items, BatchEvidenceItem{
					EvidenceID: evID,
					Status:     "quota_exhausted",
					ReasonCode: "quota.exhausted",
					Used:       &used,
					Limit:      &limit,
					ResetsAt:   &resets,
				})
				continue
			}
			code := "metering_unavailable"
			if errors.As(err, &safe) && safe.Code != "" {
				code = safe.Code
			}
			items = append(items, BatchEvidenceItem{EvidenceID: evID, Status: "unavailable", ReasonCode: code})
			continue
		}

		projected.Meter = *m
		if m.Used != nil && m.Limit != nil && m.ResetsAt != nil {
			lastQuota = &QuotaSnapshot{Used: *m.Used, Limit: *m.Limit, ResetsAt: m.ResetsAt.UTC()}
		}
		okCount++
		items = append(items, BatchEvidenceItem{
			EvidenceID: evID,
			Status:     "ok",
			Evidence:   projected,
		})
	}

	if okCount == 0 && exhaustedCount > 0 && lastQuota != nil {
		return nil, &Error{
			Status:   429,
			Code:     "quota.exhausted",
			Used:     lastQuota.Used,
			Limit:    lastQuota.Limit,
			ResetsAt: lastQuota.ResetsAt,
		}
	}

	outResp := &BatchEvidenceResolveResponse{
		Items: items,
		Quota: lastQuota,
	}
	if explicitKey && evReplayFP != "" {
		s.putBatchReplay(rc, "evidence_resolve", parentKey, evReplayFP, outResp)
	}
	return outResp, nil
}
