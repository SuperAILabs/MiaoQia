package bff

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

type stubCapReader struct {
	calls atomic.Int32
	gate  chan struct{}
	fn    func(context.Context) (*api.CapabilitiesSnapshot, error)
}

func (s *stubCapReader) ReadCapabilities(ctx context.Context) (*api.CapabilitiesSnapshot, error) {
	s.calls.Add(1)
	if s.gate != nil {
		<-s.gate
	}
	return s.fn(ctx)
}

type stubIdxReader struct {
	calls atomic.Int32
	fn    func(context.Context) (*api.SearchIndexStatus, error)
}

func (s *stubIdxReader) SearchIndexStatus(ctx context.Context) (*api.SearchIndexStatus, error) {
	s.calls.Add(1)
	return s.fn(ctx)
}

func TestGetCapabilitiesAuthBeforeCacheSingleflightTTLExternalDomainsAndGracefulSearchFallback(t *testing.T) {
	now := time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	curNow := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		mu.Lock()
		now = now.Add(d)
		mu.Unlock()
	}

	var memberAllowed atomic.Bool
	memberAllowed.Store(true)

	gate := make(chan struct{})
	caps := &stubCapReader{
		gate: gate,
		fn: func(_ context.Context) (*api.CapabilitiesSnapshot, error) {
			return &api.CapabilitiesSnapshot{
				GeneratedAt: curNow(),
				Sources: api.CapabilitiesSources{
					ConfiguredActive:       10,
					Staged:                 2,
					DeferredAccessReview:   5,
					Decommissioned:         1,
					FetchSucceeded7d:       9,
					NoticesProduced7d:      8,
					CurrentlyHealthy:       9,
					Degraded:               1,
					Unavailable:            0,
					Revoked:                0,
					HealthStatus:           "ok",
					DeferredBlockerReasons: map[string]int{"login_required": 5},
				},
				Coverage: api.CapabilitiesCoverage{
					TotalNotices:  140000,
					TotalProjects: 80000,
					ByCategory: []api.CategoryCoverage{
						{
							Category:          "medical_equipment",
							NoticeCount:       7546,
							ResultNoticeCount: 5268,
						},
					},
					FillRates:           map[string]float64{"buyer_name": 0.99},
					AllocationMethodMix: map[string]int64{"solo_award": 50},
				},
			}, nil
		},
	}
	var searchFail atomic.Bool
	idx := &stubIdxReader{
		fn: func(ctx context.Context) (*api.SearchIndexStatus, error) {
			if api.ForwardedAuth(ctx) == "" {
				t.Error("expected forwarded Bearer auth passed to SearchIndexStatus")
			}
			if searchFail.Load() {
				return nil, errors.New("search down")
			}
			ts := curNow()
			replayed := ts.Add(3 * time.Minute)
			return &api.SearchIndexStatus{Available: true, Generation: "gen123", AsOf: &ts, LastReplayedAt: &replayed}, nil
		},
	}

	svc := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return memberAllowed.Load(), nil }),
		Capabilities: caps,
		SearchIndex:  idx,
		Now:          curNow,
	}

	userCtx := reqctx.With(api.WithForwardedAuth(context.Background(), "Bearer tok-1"), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})

	// 1. Concurrent cold requests coalesce via singleflight into a single upstream ReadCapabilities call.
	var wg sync.WaitGroup
	results := make([]*CapabilitiesView, 4)
	errs := make([]error, 4)
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(slot int) {
			defer wg.Done()
			results[slot], errs[slot] = svc.GetCapabilities(userCtx)
		}(i)
	}
	time.Sleep(25 * time.Millisecond)
	close(gate)
	wg.Wait()

	for i := 0; i < 4; i++ {
		if errs[i] != nil {
			t.Fatalf("concurrent call %d failed: %v", i, errs[i])
		}
		if results[i].CacheTTLSeconds != 45 || !results[i].SearchIndex.Available || results[i].SearchIndex.Generation != "gen123" || results[i].SearchIndex.LastReplayedAt == nil {
			t.Fatalf("unexpected capabilities result[%d]: %+v", i, results[i])
		}
	}
	if got := caps.calls.Load(); got != 1 {
		t.Fatalf("expected 1 ReadCapabilities call under singleflight, got %d", got)
	}
	if results[0].Limits.BatchObjectsMax != maxBatchObjects || results[0].Limits.BatchEvidenceMax != maxBatchEvidence {
		t.Fatalf("unexpected limits: %+v", results[0].Limits)
	}
	if len(results[0].Coverage.ByCategory) != 1 || results[0].Coverage.ByCategory[0].Category != "medical_equipment" || results[0].Coverage.ByCategory[0].ResultNoticeCount != 5268 {
		t.Fatalf("unexpected by_category: %+v", results[0].Coverage.ByCategory)
	}
	extByID := map[string]string{}
	for _, ed := range results[0].ExternalDomains {
		extByID[ed.Domain] = ed.Status
	}
	if extByID["INF-PROC"] != "connected" || extByID["INF-ENTREG"] != "not_connected" || extByID["INF-CRED"] != "not_connected" {
		t.Fatalf("unexpected external domains: %+v", extByID)
	}

	// 2. Auth-before-cache: denied user must receive 403 even while warm cache is valid!
	memberAllowed.Store(false)
	if _, err := svc.GetCapabilities(userCtx); err == nil {
		t.Fatal("expected auth failure even with warm capabilities cache")
	}
	memberAllowed.Store(true)

	// 3. Unauthenticated request without reqctx fails closed with 401 before touching cache.
	if _, err := svc.GetCapabilities(context.Background()); err == nil {
		t.Fatal("expected missing context failure before cache")
	}

	// 4. Warm hit within 45s does NOT re-call ReadCapabilities.
	advance(30 * time.Second)
	if _, err := svc.GetCapabilities(userCtx); err != nil {
		t.Fatalf("warm call failed: %v", err)
	}
	if got := caps.calls.Load(); got != 1 {
		t.Fatalf("expected warm hit to avoid upstream call, got %d", got)
	}

	// 5. After 45s expiry, refreshes; search index error degrades gracefully to Available=false.
	advance(20 * time.Second)
	searchFail.Store(true)
	caps.gate = nil
	refreshed, err := svc.GetCapabilities(userCtx)
	if err != nil {
		t.Fatalf("expected graceful degradation when search index unavailable, got %v", err)
	}
	if got := caps.calls.Load(); got != 2 {
		t.Fatalf("expected refresh after 45s TTL, got %d calls", got)
	}
	if refreshed.SearchIndex.Available {
		t.Fatalf("expected search_index.available=false on search error, got %+v", refreshed.SearchIndex)
	}
}

func TestCapabilitiesNoBearerDoesNotPoisonCache(t *testing.T) {
	now := time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC)
	caps := &stubCapReader{
		fn: func(context.Context) (*api.CapabilitiesSnapshot, error) {
			return &api.CapabilitiesSnapshot{GeneratedAt: now}, nil
		},
	}
	idx := &stubIdxReader{
		fn: func(ctx context.Context) (*api.SearchIndexStatus, error) {
			if api.ForwardedAuth(ctx) == "" {
				return nil, errors.New("missing bearer")
			}
			ts := now
			return &api.SearchIndexStatus{Available: true, Generation: "gen-ok", AsOf: &ts}, nil
		},
	}
	svc := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return true, nil }),
		Capabilities: caps,
		SearchIndex:  idx,
		Now:          func() time.Time { return now },
	}
	rc := reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	}
	noAuthCtx := reqctx.With(context.Background(), rc)
	authCtx := reqctx.With(api.WithForwardedAuth(context.Background(), "Bearer tok-ok"), rc)

	vNoAuth, err := svc.GetCapabilities(noAuthCtx)
	if err != nil {
		t.Fatalf("no-auth call failed: %v", err)
	}
	if vNoAuth.SearchIndex.Available {
		t.Fatalf("expected no-auth call degraded, got %+v", vNoAuth.SearchIndex)
	}
	vAuth, err := svc.GetCapabilities(authCtx)
	if err != nil {
		t.Fatalf("auth call failed: %v", err)
	}
	if !vAuth.SearchIndex.Available || vAuth.SearchIndex.Generation != "gen-ok" {
		t.Fatalf("expected Bearer call unaffected by prior no-Bearer call, got %+v", vAuth.SearchIndex)
	}

	// Expired/revoked Bearer returning ErrSearchIndexUnauthorized must NOT poison shared cache either.
	var unauthHit atomic.Bool
	idx2 := &stubIdxReader{
		fn: func(ctx context.Context) (*api.SearchIndexStatus, error) {
			if unauthHit.Load() {
				return nil, api.ErrSearchIndexUnauthorized
			}
			ts := now
			return &api.SearchIndexStatus{Available: true, Generation: "gen-2", AsOf: &ts}, nil
		},
	}
	svc2 := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return true, nil }),
		Capabilities: caps,
		SearchIndex:  idx2,
		Now:          func() time.Time { return now },
	}
	unauthHit.Store(true)
	vRevoked, err := svc2.GetCapabilities(authCtx)
	if err != nil || vRevoked.SearchIndex.Available {
		t.Fatalf("expected degraded response for unauthorized bearer, got %+v err=%v", vRevoked, err)
	}
	unauthHit.Store(false)
	vFresh, err := svc2.GetCapabilities(authCtx)
	if err != nil || !vFresh.SearchIndex.Available || vFresh.SearchIndex.Generation != "gen-2" {
		t.Fatalf("expected ErrSearchIndexUnauthorized NOT to poison capsCache, got %+v err=%v", vFresh, err)
	}
}

func TestWarmupCapabilitiesAndStaleFallback(t *testing.T) {
	now := time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)
	var failRead atomic.Bool
	var sawValidServiceCtx atomic.Bool
	caps := &stubCapReader{
		fn: func(ctx context.Context) (*api.CapabilitiesSnapshot, error) {
			if rc, ok := reqctx.From(ctx); ok && rc.Validate() == nil &&
				rc.Tenant != "" && rc.Cell != "" &&
				rc.Purpose == "monitoring" &&
				rc.Principal.Kind == "service" && rc.Principal.ID == "svc:gateway" {
				sawValidServiceCtx.Store(true)
			}
			if failRead.Load() {
				return nil, errors.New("data-api timeout")
			}
			return &api.CapabilitiesSnapshot{
				GeneratedAt: now,
				Coverage:    api.CapabilitiesCoverage{TotalNotices: 175000, TotalProjects: 120000},
			}, nil
		},
	}
	var allowed atomic.Bool
	allowed.Store(true)
	svc := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return allowed.Load(), nil }),
		Capabilities: caps,
		Now:          func() time.Time { return now },
	}
	if err := svc.WarmupCapabilities(context.Background()); err != nil {
		t.Fatalf("WarmupCapabilities failed: %v", err)
	}
	if !sawValidServiceCtx.Load() {
		t.Fatal("expected WarmupCapabilities to attach a valid service reqctx when missing")
	}
	failRead.Store(true)
	userCtx := reqctx.With(api.WithForwardedAuth(context.Background(), "Bearer tok-1"), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	view, err := svc.GetCapabilities(userCtx)
	if err != nil {
		t.Fatalf("expected stale fallback HTTP 200 on upstream error, got %v", err)
	}
	if view.Coverage.TotalNotices != 175000 {
		t.Fatalf("unexpected stale fallback view: %+v", view.Coverage)
	}
	// Auth-before-cache must still reject denied callers even with stale snapshot present.
	allowed.Store(false)
	if _, err := svc.GetCapabilities(userCtx); err == nil {
		t.Fatal("expected auth failure even with stale capabilities snapshot")
	}
}

func TestCapabilitiesDegradedEmptySnapshotUsesStaleAndNeverPoisons45sCache(t *testing.T) {
	now := time.Date(2026, 12, 23, 3, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	curNow := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		mu.Lock()
		now = now.Add(d)
		mu.Unlock()
	}

	var mode atomic.Int32 // 0 = empty/unavailable, 1 = healthy, 2 = zero notices ok, 3 = nonzero unavailable
	caps := &stubCapReader{
		fn: func(_ context.Context) (*api.CapabilitiesSnapshot, error) {
			switch mode.Load() {
			case 0:
				return &api.CapabilitiesSnapshot{
					GeneratedAt: curNow(),
					Sources:     api.CapabilitiesSources{HealthStatus: "unavailable"},
					Coverage:    api.CapabilitiesCoverage{TotalNotices: 0},
				}, nil
			case 2:
				return &api.CapabilitiesSnapshot{
					GeneratedAt: curNow(),
					Sources:     api.CapabilitiesSources{HealthStatus: "ok"},
					Coverage:    api.CapabilitiesCoverage{TotalNotices: 0},
				}, nil
			case 3:
				return &api.CapabilitiesSnapshot{
					GeneratedAt: curNow(),
					Sources:     api.CapabilitiesSources{HealthStatus: "unavailable"},
					Coverage:    api.CapabilitiesCoverage{TotalNotices: 179386},
				}, nil
			default:
				return &api.CapabilitiesSnapshot{
					GeneratedAt: curNow(),
					Sources:     api.CapabilitiesSources{HealthStatus: "ok", ConfiguredActive: 50, CurrentlyHealthy: 40},
					Coverage:    api.CapabilitiesCoverage{TotalNotices: 179386, TotalProjects: 123301},
				}, nil
			}
		},
	}
	svc := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return true, nil }),
		Capabilities: caps,
		Now:          curNow,
	}
	userCtx := reqctx.With(api.WithForwardedAuth(context.Background(), "Bearer tok-1"), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})

	// 1. WarmupCapabilities rejects degraded/empty snapshots and does NOT populate capsStale.
	mode.Store(0)
	if err := svc.WarmupCapabilities(context.Background()); err == nil {
		t.Fatal("expected WarmupCapabilities to reject empty/unavailable snapshot")
	}
	if _, ok := svc.staleCapabilities(curNow()); ok {
		t.Fatal("expected capsStale to remain empty after degraded warmup")
	}
	mode.Store(3)
	if err := svc.WarmupCapabilities(context.Background()); err == nil {
		t.Fatal("expected WarmupCapabilities to reject unavailable health_status")
	}

	// 2. Cold empty/unavailable snapshot must NOT be cached for 45s (expires in <= 3s).
	mode.Store(0)
	vEmpty, err := svc.GetCapabilities(userCtx)
	if err != nil {
		t.Fatalf("cold empty call failed: %v", err)
	}
	if vEmpty.Coverage.TotalNotices != 0 || vEmpty.Sources.HealthStatus != "unavailable" {
		t.Fatalf("unexpected cold empty view: %+v", vEmpty)
	}
	advance(3 * time.Second)
	mode.Store(1)
	vHealthy, err := svc.GetCapabilities(userCtx)
	if err != nil {
		t.Fatalf("refresh after 3s failed: %v", err)
	}
	if vHealthy.Coverage.TotalNotices != 179386 || vHealthy.Sources.HealthStatus != "ok" {
		t.Fatalf("expected healthy recovery after 3s, got notices=%d status=%s", vHealthy.Coverage.TotalNotices, vHealthy.Sources.HealthStatus)
	}

	// 3. Once healthy stale exists, subsequent empty or unavailable upstream returns non-empty stale.
	advance(50 * time.Second)
	mode.Store(2)
	vStale1, err := svc.GetCapabilities(userCtx)
	if err != nil || vStale1.Coverage.TotalNotices != 179386 || vStale1.Sources.HealthStatus != "ok" {
		t.Fatalf("expected non-empty stale on TotalNotices=0, got %+v err=%v", vStale1, err)
	}
	mode.Store(3)
	vStale2, err := svc.GetCapabilities(userCtx)
	if err != nil || vStale2.Coverage.TotalNotices != 179386 || vStale2.Sources.HealthStatus != "ok" {
		t.Fatalf("expected non-empty stale on HealthStatus=unavailable, got %+v err=%v", vStale2, err)
	}
	// Stale snapshot itself remains intact and upstream recovery works cleanly.
	mode.Store(1)
	vRecovered, err := svc.GetCapabilities(userCtx)
	if err != nil || vRecovered.Coverage.TotalNotices != 179386 || vRecovered.Sources.HealthStatus != "ok" {
		t.Fatalf("expected clean recovery after degraded blip, got %+v err=%v", vRecovered, err)
	}
}
