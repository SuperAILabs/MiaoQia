package bff

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	commerceapi "github.com/superailabs/miaoqia/services/contracts/apis/commerce"
	gw "github.com/superailabs/miaoqia/services/contracts/apis/gateway"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	commerce "github.com/superailabs/miaoqia/services/subsystems/commerce/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

type recordingQuotaMeter struct {
	mu       sync.Mutex
	limit    int64
	used     int64
	metered  map[string]bool   // kind|target -> true
	attempts map[string]string // actor|key -> target|outcome
	calls    int
	resetsAt time.Time
}

func newRecordingQuotaMeter(limit, initialUsed int64, alreadyMetered ...string) *recordingQuotaMeter {
	m := &recordingQuotaMeter{
		limit:    limit,
		used:     initialUsed,
		metered:  make(map[string]bool),
		attempts: make(map[string]string),
		resetsAt: time.Date(2026, 12, 18, 0, 0, 0, 0, time.UTC),
	}
	for _, tgt := range alreadyMetered {
		m.metered[commerce.EvidenceView+"|"+tgt] = true
		m.metered[commerce.ObjectView+"|"+tgt] = true
	}
	return m
}

func (m *recordingQuotaMeter) RecordView(_ context.Context, kind, target, requestKey string) (*commerce.Receipt, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.calls++

	fp := kind + "|" + target
	if prev, ok := m.attempts[requestKey]; ok {
		if prev != fp {
			return nil, &commerce.Error{Status: 409, Code: "idempotency_conflict"}
		}
		return &commerce.Receipt{
			Kind:        commerceapi.ViewKind(kind),
			Target:      target,
			MeteringDay: m.resetsAt.Add(-24 * time.Hour),
			TimeZone:    "Asia/Shanghai",
			Outcome:     "unchanged",
			Used:        m.used,
			Limit:       m.limit,
			ResetsAt:    m.resetsAt,
		}, nil
	}

	if m.metered[fp] {
		m.attempts[requestKey] = fp
		return &commerce.Receipt{
			Kind:        commerceapi.ViewKind(kind),
			Target:      target,
			MeteringDay: m.resetsAt.Add(-24 * time.Hour),
			TimeZone:    "Asia/Shanghai",
			Outcome:     "unchanged",
			Used:        m.used,
			Limit:       m.limit,
			ResetsAt:    m.resetsAt,
		}, nil
	}

	if m.used >= m.limit {
		return nil, &commerce.Error{
			Status:   429,
			Code:     "quota.exhausted",
			Used:     m.used,
			Limit:    m.limit,
			ResetsAt: m.resetsAt,
		}
	}

	m.used++
	m.metered[fp] = true
	m.attempts[requestKey] = fp
	return &commerce.Receipt{
		Kind:        commerceapi.ViewKind(kind),
		Target:      target,
		MeteringDay: m.resetsAt.Add(-24 * time.Hour),
		TimeZone:    "Asia/Shanghai",
		Outcome:     "counted",
		Used:        m.used,
		Limit:       m.limit,
		ResetsAt:    m.resetsAt,
	}, nil
}

type stubMultiEvidence struct {
	data map[string]*api.Evidence
}

func (s stubMultiEvidence) Resolve(_ context.Context, id, _ string) (*api.Evidence, error) {
	ev, ok := s.data[id]
	if !ok {
		return nil, api.ErrNotFound
	}
	return ev, nil
}

func TestPageCompositeSingleBasisSingleMeterAndCursorContinuity(t *testing.T) {
	ppID := "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	meter := newRecordingQuotaMeter(100, 0)
	asOf := time.Date(2026, 12, 17, 8, 0, 0, 0, time.UTC)

	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			return &api.Object{ID: id, Type: "procurement_project", Name: "Composite Test", InfoDomain: "INF-PROC", Region: "330100"}, nil
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			switch req.Section {
			case "summary":
				return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": ppID, "stage": "awarded"}}}, nil
			case "lots":
				if req.Cursor == "1" {
					return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"lot_key": "B"}}}, nil
				}
				return &api.SectionData{
					Status: "ok", Basis: req.Basis,
					Items:      []map[string]any{{"lot_key": "A"}},
					NextCursor: "1",
				}, nil
			default:
				return &api.SectionData{Status: "empty", ReasonCode: "no_schedule", Basis: req.Basis, Items: []map[string]any{}}, nil
			}
		},
	}

	svc := &Service{
		Authz: allow, Public: pub, Entitlements: &stubEntitlements{covered: true}, Meter: meter,
		CursorKey: []byte(strings.Repeat("c", MinCursorKey)),
		Now:       func() time.Time { return asOf },
	}

	// Reject unknown section with 400 and ZERO metering
	if code, msg := status(t, func() error {
		_, err := svc.PageComposite(user, ppID, api.ViewCurrent, "", "comp-bad-0123456789ab", "summary,bogus", 5, false)
		return err
	}()); code != 400 || msg != "invalid_request" {
		t.Fatalf("expected 400 invalid_request, got %d %s", code, msg)
	}
	if meter.calls != 0 {
		t.Fatalf("invalid composite section must not meter, calls=%d", meter.calls)
	}

	// Valid composite request: 3 sections loaded with strictly 1 meter call
	page, err := svc.PageComposite(user, ppID, api.ViewCurrent, "", "comp-ok-0123456789abc", "summary,lots,bid_schedule", 1, false)
	if err != nil {
		t.Fatalf("PageComposite error: %v", err)
	}
	if meter.calls != 1 {
		t.Fatalf("expected single meter call for composite page, got %d", meter.calls)
	}
	if len(page.SectionResults) != 3 {
		t.Fatalf("expected 3 section_results, got %d", len(page.SectionResults))
	}
	lots := page.SectionResults["lots"]
	if lots == nil || !lots.Truncated || lots.NextCursor == "" {
		t.Fatalf("expected truncated lots with sealed next_cursor, got %+v", lots)
	}

	// Sealed cursor from composite section_results must work with GetSection
	p2, err := svc.GetSection(user, ppID, "lots", api.ViewCurrent, "", "comp-p2-0123456789abc", false, 1, lots.NextCursor)
	if err != nil {
		t.Fatalf("follow-up GetSection failed: %v", err)
	}
	if len(p2.Items) != 1 || p2.Items[0]["lot_key"] != "B" {
		t.Fatalf("unexpected follow-up items: %#v", p2.Items)
	}
}

func TestBatchObjectsAuthCoverageRevocationAndIdempotency(t *testing.T) {
	ppOK := "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"
	ppDenied := "pp_01JAAAAAAAAAAAAAAAAAAAAAAB"
	ppMissing := "pp_01JAAAAAAAAAAAAAAAAAAAAAAC"
	orgOK := "org_01JAAAAAAAAAAAAAAAAAAAAAAA"

	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	meter := newRecordingQuotaMeter(100, 0)
	asOf := time.Date(2026, 12, 17, 8, 0, 0, 0, time.UTC)

	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			switch id {
			case ppMissing:
				return nil, api.ErrNotFound
			case orgOK:
				return &api.Object{ID: id, Type: "organization", Name: "Allowed Org", InfoDomain: "INF-PROC", Region: "330100"}, nil
			case ppDenied:
				return &api.Object{ID: id, Type: "procurement_project", Name: "Restricted Project", InfoDomain: "INF-PROC", Region: "990000"}, nil
			default:
				return &api.Object{ID: id, Type: "procurement_project", Name: "Allowed Project", InfoDomain: "INF-PROC", Region: "330100"}, nil
			}
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": req.Object.ID}}}, nil
		},
	}
	ent := domainEntitlements(func(_ context.Context, obj api.Object) (bool, error) {
		return obj.Region == "330100", nil
	})
	svc := &Service{
		Authz: allow, Public: pub, Entitlements: ent, Meter: meter,
		CursorKey: []byte(strings.Repeat("b", MinCursorKey)),
		Now:       func() time.Time { return asOf },
	}
	srv := &Server{Service: svc}
	h, err := gw.NewServer(srv, gw.WithErrorHandler(WriteProtocolError))
	if err != nil {
		t.Fatalf("NewServer error: %v", err)
	}

	body, _ := json.Marshal(map[string]any{
		"object_ids": []string{ppOK, ppDenied, ppMissing, orgOK},
		"sections":   []string{"summary", "lots"},
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/objects/batch", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Idempotency-Key", "batch-obj-key-0123456789")
	req = req.WithContext(user)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", rec.Code, rec.Body.String())
	}

	var resp BatchObjectsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode response failed: %v", err)
	}
	if len(resp.Items) != 4 {
		t.Fatalf("expected 4 items, got %d", len(resp.Items))
	}
	if resp.Items[0].Status != "ok" || resp.Items[0].SectionResults["summary"] == nil {
		t.Fatalf("expected ok item 0, got %+v", resp.Items[0])
	}
	// Coverage denied must expose ONLY object_name and ZERO sections/content
	if resp.Items[1].Status != "forbidden" || resp.Items[1].ObjectName == nil || resp.Items[1].Object != nil || len(resp.Items[1].SectionResults) != 0 {
		t.Fatalf("expected restricted forbidden item 1 with zero content leak, got %+v", resp.Items[1])
	}
	if resp.Items[2].Status != "not_found" {
		t.Fatalf("expected not_found item 2, got %+v", resp.Items[2])
	}
	if resp.Items[3].Status != "ok" || resp.Items[3].SectionResults["lots"].Status != "not_applicable" {
		t.Fatalf("expected org_ lots -> not_applicable, got %+v", resp.Items[3].SectionResults["lots"])
	}
	usedAfterFirst := meter.used

	// Same key + same body -> replay OK, ZERO extra quota consumed
	req2 := httptest.NewRequest(http.MethodPost, "/v1/objects/batch", bytes.NewReader(body))
	req2.Header.Set("Content-Type", "application/json")
	req2.Header.Set("Idempotency-Key", "batch-obj-key-0123456789")
	req2 = req2.WithContext(user)
	rec2 := httptest.NewRecorder()
	h.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusOK || meter.used != usedAfterFirst {
		t.Fatalf("expected idempotent replay without re-charge, status=%d used=%d vs %d", rec2.Code, meter.used, usedAfterFirst)
	}

	// Same key + different body -> 409 idempotency_conflict
	bodyDiff, _ := json.Marshal(map[string]any{"object_ids": []string{ppOK}})
	req3 := httptest.NewRequest(http.MethodPost, "/v1/objects/batch", bytes.NewReader(bodyDiff))
	req3.Header.Set("Content-Type", "application/json")
	req3.Header.Set("Idempotency-Key", "batch-obj-key-0123456789")
	req3 = req3.WithContext(user)
	rec3 := httptest.NewRecorder()
	h.ServeHTTP(rec3, req3)
	if rec3.Code != http.StatusConflict {
		t.Fatalf("expected 409 idempotency_conflict, got %d: %s", rec3.Code, rec3.Body.String())
	}
}

type domainEntitlements func(ctx context.Context, obj api.Object) (bool, error)

func (f domainEntitlements) Covered(ctx context.Context, obj api.Object) (bool, error) {
	return f(ctx, obj)
}

func TestResolveEvidenceBatchStrictestMetadataOnlyAndMidBatchQuotaExhaustion(t *testing.T) {
	evAlready := "ev_01JAAAAAAAAAAAAAAAAAAAAAAA"
	evNew1 := "ev_01JAAAAAAAAAAAAAAAAAAAAAAB"
	evNew2 := "ev_01JAAAAAAAAAAAAAAAAAAAAAAC"
	evAlready2 := "ev_01JAAAAAAAAAAAAAAAAAAAAAAD"
	evMeta := "ev_01JAAAAAAAAAAAAAAAAAAAAAAE"
	evDenied := "ev_01JAAAAAAAAAAAAAAAAAAAAAAF"

	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	asOf := time.Date(2026, 12, 17, 8, 0, 0, 0, time.UTC)

	evMap := map[string]*api.Evidence{
		evAlready: {
			ID: evAlready, Kind: "derivation", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip1", Context: "fullctx1", Locator: "b1", RecordValue: "val1",
			Source: api.EvidenceSource{Name: "S1", Title: "T1", URL: "https://example.invalid/1", Reachable: true},
			Inputs: []api.EvidenceInput{{ID: evNew1, DisplayLevel: api.Excerpt}}, // strictest -> excerpt!
		},
		evNew1: {
			ID: evNew1, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip2", Context: "fullctx2",
			Source: api.EvidenceSource{Name: "S2", Title: "T2", URL: "https://example.invalid/2", Reachable: true},
		},
		evNew2: {
			ID: evNew2, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "secret should not appear when quota exhausted",
			Source: api.EvidenceSource{Name: "S3", Title: "T3", URL: "https://example.invalid/3", Reachable: true},
		},
		evAlready2: {
			ID: evAlready2, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.CitationOnly, Snippet: "must be stripped on citation_only",
			Source: api.EvidenceSource{Name: "S4", Title: "T4", URL: "https://example.invalid/4", Reachable: true},
		},
		evMeta: {
			ID: evMeta, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, MetadataOnly: true,
			Snippet: "secret", Context: "secret_ctx", RecordValue: "secret_val",
			Source: api.EvidenceSource{Name: "S5", Title: "T5", URL: "https://example.invalid/5", Reachable: true},
		},
		evDenied: {
			ID: evDenied, Kind: "document", InfoDomain: "INF-PROC", Region: "990000",
			DisplayLevel: api.FullText, Snippet: "out of region",
			Source: api.EvidenceSource{Name: "S6", Title: "T6", URL: "https://example.invalid/6", Reachable: true},
		},
	}

	// Quota limit=1, already metered: evAlready, evAlready2
	meter := newRecordingQuotaMeter(1, 0, evAlready, evAlready2)
	svc := &Service{
		Authz: allow, Evidence: stubMultiEvidence{data: evMap},
		Entitlements: domainEntitlements(func(_ context.Context, obj api.Object) (bool, error) {
			return obj.Region == "330100", nil
		}),
		Meter: meter, Now: func() time.Time { return asOf },
	}
	srv := &Server{Service: svc}
	h, err := gw.NewServer(srv, gw.WithErrorHandler(WriteProtocolError))
	if err != nil {
		t.Fatalf("NewServer error: %v", err)
	}

	// 1) Mid-batch quota exhaustion: [evAlready (unchanged->ok), evNew1 (counted->ok, used=1), evNew2 (quota_exhausted), evAlready2 (unchanged->ok), evDenied (forbidden)]
	body, _ := json.Marshal(map[string]any{
		"evidence_ids": []string{evAlready, evNew1, evNew2, evAlready2, evDenied},
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/evidence/resolve", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Idempotency-Key", "batch-ev-key-01234567890")
	req = req.WithContext(user)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected HTTP 200 on mid-batch exhaustion, got %d: %s", rec.Code, rec.Body.String())
	}
	var resp BatchEvidenceResolveResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if len(resp.Items) != 5 {
		t.Fatalf("expected 5 items, got %d", len(resp.Items))
	}
	// Item 0: strictest downgraded full_text -> excerpt
	if resp.Items[0].Status != "ok" || resp.Items[0].Evidence.DisplayLevel != api.Excerpt || resp.Items[0].Evidence.Context != "" {
		t.Fatalf("expected excerpt without context for item 0, got %+v", resp.Items[0].Evidence)
	}
	// Item 1: counted
	if resp.Items[1].Status != "ok" || resp.Items[1].Evidence.Meter.Outcome != "counted" {
		t.Fatalf("expected counted item 1, got %+v", resp.Items[1])
	}
	// Item 2: quota_exhausted with NO evidence payload leaked
	if resp.Items[2].Status != "quota_exhausted" || resp.Items[2].Evidence != nil || resp.Items[2].Used == nil || *resp.Items[2].Used != 1 {
		t.Fatalf("expected quota_exhausted item 2 with zero payload, got %+v", resp.Items[2])
	}
	// Item 3: already metered today AFTER quota hit limit must STILL succeed (unchanged)
	if resp.Items[3].Status != "ok" || resp.Items[3].Evidence.Snippet != "" || resp.Items[3].Evidence.DisplayLevel != api.CitationOnly {
		t.Fatalf("expected already-metered item 3 ok (citation_only), got %+v", resp.Items[3])
	}
	// Item 4: coverage denied -> forbidden
	if resp.Items[4].Status != "forbidden" {
		t.Fatalf("expected forbidden item 4, got %+v", resp.Items[4])
	}

	// 2) Same key + different body -> 409 idempotency_conflict
	bodyDiff, _ := json.Marshal(map[string]any{"evidence_ids": []string{evMeta}})
	reqConflict := httptest.NewRequest(http.MethodPost, "/v1/evidence/resolve", bytes.NewReader(bodyDiff))
	reqConflict.Header.Set("Content-Type", "application/json")
	reqConflict.Header.Set("Idempotency-Key", "batch-ev-key-01234567890")
	reqConflict = reqConflict.WithContext(user)
	recConflict := httptest.NewRecorder()
	h.ServeHTTP(recConflict, reqConflict)
	if recConflict.Code != http.StatusConflict {
		t.Fatalf("expected 409 idempotency_conflict, got %d", recConflict.Code)
	}

	// 3) Starting quota at 0 (no already-metered items) -> HTTP 429 quota.exhausted
	bodyZero, _ := json.Marshal(map[string]any{"evidence_ids": []string{evNew2}})
	reqZero := httptest.NewRequest(http.MethodPost, "/v1/evidence/resolve", bytes.NewReader(bodyZero))
	reqZero.Header.Set("Content-Type", "application/json")
	reqZero.Header.Set("Idempotency-Key", "batch-ev-zero-0123456789")
	reqZero = reqZero.WithContext(user)
	recZero := httptest.NewRecorder()
	h.ServeHTTP(recZero, reqZero)
	if recZero.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429 quota.exhausted when starting quota is 0, got %d: %s", recZero.Code, recZero.Body.String())
	}

	// 4) MetadataOnly strips snippet/context/record_value even with full_text display_level
	svcFull := &Service{
		Authz: allow, Evidence: stubMultiEvidence{data: evMap},
		Entitlements: &stubEntitlements{covered: true},
		Meter:        newRecordingQuotaMeter(100, 0),
		Now:          func() time.Time { return asOf },
	}
	resMeta, err := svcFull.ResolveEvidenceBatch(user, []string{evMeta}, "batch-ev-meta-0123456789")
	if err != nil {
		t.Fatalf("metadata_only batch failed: %v", err)
	}
	if evOut := resMeta.Items[0].Evidence; evOut == nil || evOut.Snippet != "" || evOut.Context != "" || evOut.RecordValue != "" || !evOut.MetadataOnly {
		t.Fatalf("expected metadata_only stripped, got %+v", evOut)
	}
}

func TestBatchParentAdvisoryLockKeyIsASCIIWithoutNULBytes(t *testing.T) {
	k1, err := payloadFingerprint([]string{"gw_batch", "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "usr_1", "objects_batch", "key-1"})
	if err != nil {
		t.Fatal(err)
	}
	k2, err := payloadFingerprint([]string{"gw_batch", "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", "usr_1", "evidence_resolve", "key-1"})
	if err != nil {
		t.Fatal(err)
	}
	if len(k1) != 64 || strings.ContainsRune(k1, '\x00') || k1 == k2 {
		t.Fatalf("invalid PostgreSQL advisory lock key: k1=%q k2=%q", k1, k2)
	}
}

func TestUnkeyedBatchRequestsSkipParentAttemptPersistence(t *testing.T) {
	ppOK := "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"
	evOK := "ev_01JAAAAAAAAAAAAAAAAAAAAAAA"
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	asOf := time.Date(2026, 12, 17, 8, 0, 0, 0, time.UTC)

	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			return &api.Object{ID: id, Type: "procurement_project", Name: "Allowed Project", InfoDomain: "INF-PROC", Region: "330100"}, nil
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": req.Object.ID}}}, nil
		},
	}
	evMap := map[string]*api.Evidence{
		evOK: {
			ID: evOK, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip",
			Source: api.EvidenceSource{Name: "S1", Title: "T1", URL: "https://example.invalid/1", Reachable: true},
		},
	}
	svc := &Service{
		Authz:        allow,
		Public:       pub,
		Evidence:     stubMultiEvidence{data: evMap},
		Entitlements: &stubEntitlements{covered: true},
		Meter:        newRecordingQuotaMeter(100, 0),
		CursorKey:    []byte(strings.Repeat("b", MinCursorKey)),
		Now:          func() time.Time { return asOf },
	}

	if _, err := svc.BatchObjects(user, BatchObjectsInput{ObjectIDs: []string{ppOK}, Sections: []string{"summary"}}, ""); err != nil {
		t.Fatalf("unkeyed BatchObjects failed: %v", err)
	}
	if _, err := svc.ResolveEvidenceBatch(user, []string{evOK}, ""); err != nil {
		t.Fatalf("unkeyed ResolveEvidenceBatch failed: %v", err)
	}
	svc.batchAttemptMu.Lock()
	attemptsCount := len(svc.batchAttemptMem)
	svc.batchAttemptMu.Unlock()
	if attemptsCount != 0 {
		t.Fatalf("expected 0 parent batch attempts recorded for unkeyed calls, got %d", attemptsCount)
	}
}

type stubErrEvidence struct {
	data map[string]*api.Evidence
	errs map[string]error
}

func (s stubErrEvidence) Resolve(_ context.Context, id, _ string) (*api.Evidence, error) {
	if err, ok := s.errs[id]; ok {
		return nil, err
	}
	ev, ok := s.data[id]
	if !ok {
		return nil, api.ErrNotFound
	}
	return ev, nil
}

func TestBatchParallelOrderQuotaAndEvidence403(t *testing.T) {
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	asOf := time.Date(2026, 12, 17, 8, 0, 0, 0, time.UTC)

	ids := []string{
		"pp_01JAAAAAAAAAAAAAAAAAAAAAA1",
		"pp_01JAAAAAAAAAAAAAAAAAAAAAA2",
		"pp_01JAAAAAAAAAAAAAAAAAAAAAA3",
	}
	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			// Reverse latency so concurrent workers finish out of order.
			if id == ids[0] {
				time.Sleep(25 * time.Millisecond)
			} else if id == ids[1] {
				time.Sleep(10 * time.Millisecond)
			}
			return &api.Object{ID: id, Type: "procurement_project", Name: "Project " + id[len(id)-1:], InfoDomain: "INF-PROC", Region: "330100"}, nil
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": req.Object.ID}}}, nil
		},
	}
	evMap := map[string]*api.Evidence{
		"ev_01JAAAAAAAAAAAAAAAAAAAAAA1": {
			ID: "ev_01JAAAAAAAAAAAAAAAAAAAAAA1", Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip-1",
			Source: api.EvidenceSource{Name: "S1", Title: "T1", URL: "https://example.invalid/1", Reachable: true},
		},
		"ev_01JAAAAAAAAAAAAAAAAAAAAAA3": {
			ID: "ev_01JAAAAAAAAAAAAAAAAAAAAAA3", Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip-3",
			Source: api.EvidenceSource{Name: "S3", Title: "T3", URL: "https://example.invalid/3", Reachable: true},
		},
	}
	svc := &Service{
		Authz:  allow,
		Public: pub,
		Evidence: stubErrEvidence{
			data: evMap,
			errs: map[string]error{"ev_01JAAAAAAAAAAAAAAAAAAAAAA2": api.ErrSourceRightsDenied},
		},
		Entitlements: &stubEntitlements{covered: true},
		Meter:        newRecordingQuotaMeter(2, 0),
		CursorKey:    []byte(strings.Repeat("c", MinCursorKey)),
		Now:          func() time.Time { return asOf },
	}

	// BatchObjects: input order and quota exhaustion strictly deterministic (items 0 & 1 ok, item 2 quota.exhausted).
	batchRes, err := svc.BatchObjects(user, BatchObjectsInput{ObjectIDs: ids, Sections: []string{"summary"}}, "key-parallel-obj-0001")
	if err != nil {
		t.Fatalf("BatchObjects failed: %v", err)
	}
	if len(batchRes.Items) != 3 {
		t.Fatalf("expected 3 items, got %d", len(batchRes.Items))
	}
	if batchRes.Items[0].ObjectID != ids[0] || batchRes.Items[0].Status != "ok" ||
		batchRes.Items[1].ObjectID != ids[1] || batchRes.Items[1].Status != "ok" ||
		batchRes.Items[2].ObjectID != ids[2] || batchRes.Items[2].Status != "quota_exhausted" {
		t.Fatalf("unexpected parallel BatchObjects order/quota result: %+v", batchRes.Items)
	}

	// ResolveEvidenceBatch: revoked evidence returns forbidden/source_rights_denied, NOT unavailable/500.
	svc2 := &Service{
		Authz:  allow,
		Public: pub,
		Evidence: stubErrEvidence{
			data: evMap,
			errs: map[string]error{"ev_01JAAAAAAAAAAAAAAAAAAAAAA2": api.ErrSourceRightsDenied},
		},
		Entitlements: &stubEntitlements{covered: true},
		Meter:        newRecordingQuotaMeter(10, 0),
		CursorKey:    []byte(strings.Repeat("d", MinCursorKey)),
		Now:          func() time.Time { return asOf },
	}
	evRes, err := svc2.ResolveEvidenceBatch(user, []string{
		"ev_01JAAAAAAAAAAAAAAAAAAAAAA1",
		"ev_01JAAAAAAAAAAAAAAAAAAAAAA2",
		"ev_01JAAAAAAAAAAAAAAAAAAAAAA3",
	}, "key-parallel-ev-0001")
	if err != nil {
		t.Fatalf("ResolveEvidenceBatch failed: %v", err)
	}
	if evRes.Items[0].Status != "ok" ||
		evRes.Items[1].Status != "forbidden" || evRes.Items[1].ReasonCode != "source_rights_denied" ||
		evRes.Items[2].Status != "ok" {
		t.Fatalf("unexpected ResolveEvidenceBatch items: %+v", evRes.Items)
	}
	if _, err := svc2.GetEvidence(user, "ev_01JAAAAAAAAAAAAAAAAAAAAAA2", ""); err == nil || !strings.Contains(err.Error(), "source_rights_denied") {
		t.Fatalf("expected GetEvidence source_rights_denied error, got %v", err)
	}
}

func TestBatchIdempotencyReplayEnforcesLiveSourceRightsRevocation(t *testing.T) {
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	asOf := time.Date(2026, 12, 21, 8, 0, 0, 0, time.UTC)

	var mu sync.RWMutex
	revoked := map[string]bool{}
	ev1 := "ev_01JAAAAAAAAAAAAAAAAAAAAAA1"
	ev2 := "ev_01JAAAAAAAAAAAAAAAAAAAAAA2"
	pp1 := "pp_01JAAAAAAAAAAAAAAAAAAAAAA1"
	pp2 := "pp_01JAAAAAAAAAAAAAAAAAAAAAA2"

	evData := map[string]*api.Evidence{
		ev1: {
			ID: ev1, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "snip-1",
			Source: api.EvidenceSource{Name: "S1", Title: "T1", URL: "https://example.invalid/1", Reachable: true},
		},
		ev2: {
			ID: ev2, Kind: "document", InfoDomain: "INF-PROC", Region: "330100",
			DisplayLevel: api.FullText, Snippet: "secret-snip-2",
			Source: api.EvidenceSource{Name: "S2", Title: "T2", URL: "https://example.invalid/2", Reachable: true},
		},
	}

	evResolver := revocableEvidenceResolver{mu: &mu, revoked: revoked, data: evData}
	pub := stubStage1Public{
		resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
			mu.RLock()
			isRev := revoked[id]
			mu.RUnlock()
			if isRev {
				return nil, api.ErrSourceRightsDenied
			}
			return &api.Object{ID: id, Type: "procurement_project", Name: "Project " + id[len(id)-1:], InfoDomain: "INF-PROC", Region: "330100"}, nil
		},
		sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
			return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": req.Object.ID}}}, nil
		},
	}

	meter := newRecordingQuotaMeter(100, 0)
	svc := &Service{
		Authz:        allow,
		Public:       pub,
		Evidence:     evResolver,
		Entitlements: &stubEntitlements{covered: true},
		Meter:        meter,
		CursorKey:    []byte(strings.Repeat("e", MinCursorKey)),
		Now:          func() time.Time { return asOf },
	}

	// 1) ResolveEvidenceBatch: 200 OK -> revoke ev2 -> immediate replay same Idempotency-Key -> ev2 forbidden, zero extra quota.
	evKey := "batch-ev-revoke-0123456789"
	r1, err := svc.ResolveEvidenceBatch(user, []string{ev1, ev2}, evKey)
	if err != nil {
		t.Fatalf("initial ResolveEvidenceBatch failed: %v", err)
	}
	if r1.Items[0].Status != "ok" || r1.Items[1].Status != "ok" || r1.Items[1].Evidence == nil || meter.used != 2 {
		t.Fatalf("unexpected initial evidence batch: %+v used=%d", r1.Items, meter.used)
	}

	mu.Lock()
	revoked[ev2] = true
	mu.Unlock()

	r2, err := svc.ResolveEvidenceBatch(user, []string{ev1, ev2}, evKey)
	if err != nil {
		t.Fatalf("replay ResolveEvidenceBatch failed: %v", err)
	}
	if r2 == r1 {
		t.Fatal("replay returned shared response pointer")
	}
	if r2.Items[0].Status != "ok" || r2.Items[1].Status != "forbidden" || r2.Items[1].ReasonCode != "source_rights_denied" || r2.Items[1].Evidence != nil {
		t.Fatalf("expected ev2 revoked on replay with zero leak, got %+v", r2.Items)
	}
	if meter.used != 2 {
		t.Fatalf("expected zero extra quota on replay, used=%d", meter.used)
	}

	// 2) BatchObjects: 200 OK -> revoke pp2 -> immediate replay same Idempotency-Key -> pp2 forbidden, zero extra quota.
	objKey := "batch-obj-revoke-012345678"
	in := BatchObjectsInput{ObjectIDs: []string{pp1, pp2}, Sections: []string{"summary"}}
	b1, err := svc.BatchObjects(user, in, objKey)
	if err != nil {
		t.Fatalf("initial BatchObjects failed: %v", err)
	}
	if b1.Items[0].Status != "ok" || b1.Items[1].Status != "ok" || meter.used != 4 {
		t.Fatalf("unexpected initial BatchObjects: %+v used=%d", b1.Items, meter.used)
	}

	mu.Lock()
	revoked[pp2] = true
	mu.Unlock()

	b2, err := svc.BatchObjects(user, in, objKey)
	if err != nil {
		t.Fatalf("replay BatchObjects failed: %v", err)
	}
	if b2 == b1 {
		t.Fatal("BatchObjects replay returned shared response pointer")
	}
	if b2.Items[0].Status != "ok" || b2.Items[1].Status != "forbidden" || b2.Items[1].ReasonCode != "source_rights_denied" || b2.Items[1].Object != nil {
		t.Fatalf("expected pp2 revoked on replay with zero leak, got %+v", b2.Items)
	}
	if meter.used != 4 {
		t.Fatalf("expected zero extra quota on BatchObjects replay, used=%d", meter.used)
	}

	// 3) Concurrent replay under -race yields distinct response pointers and preserves revocation.
	const conc = 4
	results := make([]*BatchObjectsResponse, conc)
	errs := make([]error, conc)
	var wg sync.WaitGroup
	for i := 0; i < conc; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			results[idx], errs[idx] = svc.BatchObjects(user, in, objKey)
		}(i)
	}
	wg.Wait()
	for i := 0; i < conc; i++ {
		if errs[i] != nil {
			t.Fatalf("concurrent replay %d failed: %v", i, errs[i])
		}
		if results[i].Items[1].Status != "forbidden" || results[i].Items[1].Object != nil {
			t.Fatalf("concurrent replay %d leaked revoked object: %+v", i, results[i].Items[1])
		}
		for j := i + 1; j < conc; j++ {
			if results[i] == results[j] {
				t.Fatalf("concurrent replays %d and %d returned identical pointer", i, j)
			}
		}
	}
}

type revocableEvidenceResolver struct {
	mu      *sync.RWMutex
	revoked map[string]bool
	data    map[string]*api.Evidence
}

func (r revocableEvidenceResolver) Resolve(_ context.Context, id, _ string) (*api.Evidence, error) {
	r.mu.RLock()
	isRev := r.revoked[id]
	r.mu.RUnlock()
	if isRev {
		return nil, api.ErrSourceRightsDenied
	}
	ev, ok := r.data[id]
	if !ok {
		return nil, api.ErrNotFound
	}
	return ev, nil
}
