package bff

import (
	"context"
	"strings"
	"testing"
	"time"

	detectionapi "github.com/superailabs/miaoqia/services/contracts/apis/detection"
	ccapi "github.com/superailabs/miaoqia/services/contracts/apis/customer-context"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	commerce "github.com/superailabs/miaoqia/services/subsystems/commerce/api"
	customercontext "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

type stubSignalExplainer func(ctx context.Context, signalID string) (*detectionapi.Explanation, error)

func (f stubSignalExplainer) Explain(ctx context.Context, signalID string) (*detectionapi.Explanation, error) {
	return f(ctx, signalID)
}

type stubStage1Public struct {
	api.NotWired
	resolveFn func(ctx context.Context, id string, basis api.Basis) (*api.Object, error)
	sectionFn func(ctx context.Context, req api.SectionRequest) (*api.SectionData, error)
}

func (s stubStage1Public) Resolve(ctx context.Context, id string, basis api.Basis) (*api.Object, error) {
	return s.resolveFn(ctx, id, basis)
}

func (s stubStage1Public) Section(ctx context.Context, req api.SectionRequest) (*api.SectionData, error) {
	return s.sectionFn(ctx, req)
}

func TestGetSectionCursorInvalidatesOnPinnedOrMineChange(t *testing.T) {
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	cutoff := time.Date(2026, 12, 17, 9, 0, 0, 0, time.UTC)

	pinnedVer := int64(2)
	ctxVer := int64(7)
	cats := []string{"CAT-B", "CAT-A"}

	signals := stubSignalExplainer(func(_ context.Context, id string) (*detectionapi.Explanation, error) {
		return &detectionapi.Explanation{
			SignalID: id,
			Inputs: detectionapi.ExplanationInputs{
				Subject:           detectionapi.SubjectRef{ID: "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", Version: 1},
				OrgUnitID:         customercontext.RootUnit,
				SnapshotAvailable: true,
				EvaluatedAt:       cutoff,
				CreatedAt:         cutoff,
				ContextSnapshotVersion: ctxVer,
				ViewItems: []detectionapi.ExplanationInputsViewItemsItem{
					{Name: "project", ID: detectionapi.NewOptString("pp_01JAAAAAAAAAAAAAAAAAAAAAAA"), Version: detectionapi.NewOptInt64(pinnedVer)},
				},
			},
		}, nil
	})
	cc := stubContextReader(func(_ context.Context, _ string, _ int64) (*customercontext.Snapshot, error) {
		return &customercontext.Snapshot{
			TenantID:       "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
			OrgUnitID:      customercontext.RootUnit,
			ContextVersion: ctxVer,
			PolicyView:     ccapi.ContextPolicyView{OfferingCategories: append([]string{}, cats...)},
		}, nil
	})
	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			return &api.Object{ID: id, Type: "procurement_project", Name: "Test Proj", InfoDomain: "INF-PROC", Region: "330100"}, nil
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			return &api.SectionData{
				Status:     "ok",
				Basis:      req.Basis,
				Items:      []map[string]any{{"lot_key": "1"}},
				NextCursor: "v2:next-inner",
			}, nil
		},
	}
	meter := stubMeter{receipt: &commerce.Receipt{
		Kind: commerce.ObjectView, Target: "pp_01JAAAAAAAAAAAAAAAAAAAAAAA",
		MeteringDay: cutoff, TimeZone: "Asia/Shanghai", Outcome: "counted", Used: 1, Limit: 200, ResetsAt: cutoff.Add(24 * time.Hour),
	}}

	svc := &Service{
		Authz: allow, Signals: signals, Context: cc, Public: pub,
		Entitlements: &stubEntitlements{covered: true}, Meter: meter,
		CursorKey: []byte(strings.Repeat("s", MinCursorKey)),
		Now:       func() time.Time { return cutoff },
	}

	// Page 1 under signal_time + mine=true captures Pinned(v=2) and categories [CAT-A, CAT-B]
	p1, err := svc.GetSection(user, "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "lots", api.ViewSignalTime, "sig_1", "k-mine-p1-1234567890", true, 1, "")
	if err != nil {
		t.Fatalf("page 1 unexpected error: %v", err)
	}
	if p1.NextCursor == "" {
		t.Fatalf("expected non-empty sealed cursor")
	}

	// 1. Mutate Pinned version -> must reject with 400 invalid_cursor
	pinnedVer = 3
	if code, msg := status(t, func() error {
		_, err := svc.GetSection(user, "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "lots", api.ViewSignalTime, "sig_1", "k-mine-p2-1234567890", true, 1, p1.NextCursor)
		return err
	}()); code != 400 || msg != "invalid_cursor" {
		t.Fatalf("expected 400 invalid_cursor on Pinned mutation, got %d %s", code, msg)
	}
	pinnedVer = 2

	// 2. Mutate mine OfferingCategories -> must reject with 400 invalid_cursor
	cats = []string{"CAT-B", "CAT-C"}
	if code, msg := status(t, func() error {
		_, err := svc.GetSection(user, "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "lots", api.ViewSignalTime, "sig_1", "k-mine-p2b-123456789", true, 1, p1.NextCursor)
		return err
	}()); code != 400 || msg != "invalid_cursor" {
		t.Fatalf("expected 400 invalid_cursor on OfferingCategories mutation, got %d %s", code, msg)
	}
	cats = []string{"CAT-A", "CAT-B"}

	// 3. Reordered categories with same contextVersion and same Pinned -> must STILL succeed
	if _, err := svc.GetSection(user, "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "lots", api.ViewSignalTime, "sig_1", "k-mine-p2c-123456789", true, 1, p1.NextCursor); err != nil {
		t.Fatalf("expected reordered identical categories to remain valid, got %v", err)
	}

	// 4. Mutate contextVersion -> must reject with 400 invalid_cursor
	ctxVer = 8
	if code, msg := status(t, func() error {
		_, err := svc.GetSection(user, "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "lots", api.ViewSignalTime, "sig_1", "k-mine-p2d-123456789", true, 1, p1.NextCursor)
		return err
	}()); code != 400 || msg != "invalid_cursor" {
		t.Fatalf("expected 400 invalid_cursor on ContextVersion mutation, got %d %s", code, msg)
	}
}

func TestBatchParentIdempotencyAndDerivedSubKeys(t *testing.T) {
	rc := reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	}
	svc := &Service{}
	parentKey, explicitKey, err := validateBatchIdempotencyKey("batch-key-0123456789abcdef")
	if err != nil || !explicitKey {
		t.Fatalf("valid key failed: explicit=%v err=%v", explicitKey, err)
	}
	if _, _, badErr := validateBatchIdempotencyKey("short"); badErr == nil {
		t.Fatalf("expected short Idempotency-Key to fail")
	}
	if anonKey, anonExplicit, anonErr := validateBatchIdempotencyKey(""); anonErr != nil || anonExplicit || anonKey == "" {
		t.Fatalf("expected ephemeral non-explicit key, got key=%q explicit=%v err=%v", anonKey, anonExplicit, anonErr)
	}

	reqA := map[string]any{"evidence_ids": []string{"ev_1", "ev_2"}}
	reqB := map[string]any{"evidence_ids": []string{"ev_1", "ev_3"}}
	if err := svc.checkBatchParentAttempt(context.Background(), rc, "evidence_resolve", parentKey, reqA); err != nil {
		t.Fatalf("first parent check failed: %v", err)
	}
	// Identical key + identical payload -> allowed (idempotent replay)
	if err := svc.checkBatchParentAttempt(context.Background(), rc, "evidence_resolve", parentKey, reqA); err != nil {
		t.Fatalf("replay parent check failed: %v", err)
	}
	// Identical key + different payload -> 409 idempotency_conflict
	if code, msg := status(t, svc.checkBatchParentAttempt(context.Background(), rc, "evidence_resolve", parentKey, reqB)); code != 409 || msg != "idempotency_conflict" {
		t.Fatalf("expected 409 idempotency_conflict, got %d %s", code, msg)
	}

	sub1 := deriveSubKey(parentKey, "evidence_resolve", "ev_01JAAAAAAAAAAAAAAAAAAAAAAA")
	sub2 := deriveSubKey(parentKey, "evidence_resolve", "ev_01JAAAAAAAAAAAAAAAAAAAAAAB")
	if sub1 == sub2 || !idempotencyKeyRE.MatchString(sub1) || !idempotencyKeyRE.MatchString(sub2) {
		t.Fatalf("unexpected sub-keys: %q vs %q", sub1, sub2)
	}
}
