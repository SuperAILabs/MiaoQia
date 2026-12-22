package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search"
)

type stubAuthorityCapabilitiesReader struct {
	dataread.Reader
	capFn func(context.Context) (*dataapi.CapabilitiesRead, error)
}

func (s stubAuthorityCapabilitiesReader) ReadCapabilities(ctx context.Context) (*dataapi.CapabilitiesRead, error) {
	return s.capFn(ctx)
}

type stubIndexStatusReader struct {
	pub search.PublicPublication
	lat *time.Time
	eff time.Time
}

func (s stubIndexStatusReader) Current(context.Context) (search.PublicPublication, error) {
	return s.pub, nil
}

func (s stubIndexStatusReader) LatestObservedAt(context.Context) (*time.Time, error) {
	return s.lat, nil
}

func (s stubIndexStatusReader) EffectiveIndexedAt(context.Context, search.PublicPublication) time.Time {
	return s.eff
}

func TestPublicIndexStatusHandler(t *testing.T) {
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})
	now := time.Date(2026, 12, 17, 12, 30, 0, 0, time.UTC)

	t.Run("published", func(t *testing.T) {
		replayed := now.Add(5 * time.Minute)
		h := publicIndexStatusHandler(func(context.Context) (search.PublicPublication, error) {
			return search.PublicPublication{Generation: "abcd1234abcd1234abcd1234abcd1234", IndexedAt: now, LastReplayedAt: &replayed}, nil
		}, &waveADenyAuthorizer{allow: true})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/search/index-status", nil).WithContext(userCtx))
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var out struct {
			Available      bool       `json:"available"`
			Generation     string     `json:"generation"`
			AsOf           time.Time  `json:"as_of"`
			LastReplayedAt *time.Time `json:"last_replayed_at"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
			t.Fatal(err)
		}
		if !out.Available || out.Generation != "abcd1234abcd1234abcd1234abcd1234" || !out.AsOf.Equal(now) || out.LastReplayedAt == nil || !out.LastReplayedAt.Equal(replayed) {
			t.Fatalf("unexpected payload: %+v", out)
		}
	})

	t.Run("resolve_advances_indexed_at", func(t *testing.T) {
		later := now.Add(12 * time.Minute)
		got, err := resolvePublicIndexStatus(userCtx, stubIndexStatusReader{
			pub: search.PublicPublication{Generation: "abcd1234abcd1234abcd1234abcd1234", IndexedAt: now},
			lat: &later,
			eff: later,
		})
		if err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
		if !got.IndexedAt.Equal(later) || got.LastReplayedAt == nil || !got.LastReplayedAt.Equal(later) {
			t.Fatalf("expected IndexedAt and LastReplayedAt=%v, got %+v", later, got)
		}
	})

	t.Run("unpublished", func(t *testing.T) {
		h := publicIndexStatusHandler(func(context.Context) (search.PublicPublication, error) {
			return search.PublicPublication{}, search.ErrPublicIndexUnpublished
		}, &waveADenyAuthorizer{allow: true})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/search/index-status", nil).WithContext(userCtx))
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var out map[string]any
		_ = json.Unmarshal(rec.Body.Bytes(), &out)
		if out["available"] != false {
			t.Fatalf("expected available=false, got %+v", out)
		}
	})

	t.Run("denied_without_context", func(t *testing.T) {
		h := publicIndexStatusHandler(func(context.Context) (search.PublicPublication, error) {
			t.Fatal("should not query index when unauthenticated")
			return search.PublicPublication{}, nil
		}, &waveADenyAuthorizer{allow: true})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/search/index-status", nil))
		if rec.Code != http.StatusForbidden {
			t.Fatalf("expected 403, got %d", rec.Code)
		}
	})
}

func TestPublicSearchAuthoritySourceHealthCache(t *testing.T) {
	var calls atomic.Int32
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})
	auth := publicSearchAuthority{
		authorizer:  &waveADenyAuthorizer{allow: true},
		reader: stubAuthorityCapabilitiesReader{
			capFn: func(context.Context) (*dataapi.CapabilitiesRead, error) {
				calls.Add(1)
				return &dataapi.CapabilitiesRead{
					Sources: dataapi.CapabilitiesReadSources{
						ConfiguredActive: 12,
						CurrentlyHealthy: 10,
						Degraded:         1,
						Unavailable:      1,
						HealthStatus:     dataapi.NewOptString("ok"),
					},
				}, nil
			},
		},
		healthCache: newSourceHealthCache(45 * time.Second),
	}

	s1, c1 := auth.SourceHealth(userCtx)
	s2, c2 := auth.SourceHealth(userCtx)
	if s1 == nil || s2 == nil || c1 != 12 || c2 != 12 || s1.CurrentlyHealthy != 10 {
		t.Fatalf("unexpected source health result: %+v c1=%d", s1, c1)
	}
	if calls.Load() != 1 {
		t.Fatalf("expected 1 upstream call with 45s cache, got %d", calls.Load())
	}
}

func TestPublicSearchAuthoritySourceHealthStaleWhileRevalidateAndColdBound(t *testing.T) {
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})

	t.Run("stale_while_revalidate_nonblocking", func(t *testing.T) {
		var calls atomic.Int32
		gate := make(chan struct{})
		refreshed := make(chan struct{})
		now := time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)
		cache := newSourceHealthCache(45 * time.Second)
		cache.now = func() time.Time { return now }
		auth := publicSearchAuthority{
		authorizer:  &waveADenyAuthorizer{allow: true},
			reader: stubAuthorityCapabilitiesReader{
				capFn: func(context.Context) (*dataapi.CapabilitiesRead, error) {
					n := calls.Add(1)
					if n == 2 {
						<-gate
						defer close(refreshed)
					}
					return &dataapi.CapabilitiesRead{
						Sources: dataapi.CapabilitiesReadSources{
							ConfiguredActive: 52,
							CurrentlyHealthy: 10 + int(n),
							HealthStatus:     dataapi.NewOptString("ok"),
						},
					}, nil
				},
			},
			healthCache: cache,
		}

		s1, c1 := auth.SourceHealth(userCtx)
		if s1 == nil || c1 != 52 || s1.CurrentlyHealthy != 11 {
			t.Fatalf("unexpected initial result: %+v c1=%d", s1, c1)
		}

		// Advance beyond 45s fresh TTL, within 10m stale TTL.
		now = now.Add(60 * time.Second)
		t0 := time.Now()
		s2, c2 := auth.SourceHealth(userCtx)
		if elapsed := time.Since(t0); elapsed > 100*time.Millisecond {
			t.Fatalf("expected immediate stale return, took %v", elapsed)
		}
		if s2 == nil || c2 != 52 || s2.CurrentlyHealthy != 11 {
			t.Fatalf("expected stale value 11, got %+v", s2)
		}

		close(gate)
		select {
		case <-refreshed:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for background refresh")
		}
		// Give setWithWindows a moment after stub returns.
		deadline := time.Now().Add(500 * time.Millisecond)
		for time.Now().Before(deadline) {
			s3, _ := auth.SourceHealth(userCtx)
			if s3 != nil && s3.CurrentlyHealthy == 12 {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		s3, _ := auth.SourceHealth(userCtx)
		t.Fatalf("expected refreshed CurrentlyHealthy=12, got %+v", s3)
	})

	t.Run("cold_miss_bounded_wait_warms_background", func(t *testing.T) {
		doneFetch := make(chan struct{})
		cache := newSourceHealthCache(45 * time.Second)
		auth := publicSearchAuthority{
		authorizer:  &waveADenyAuthorizer{allow: true},
			reader: stubAuthorityCapabilitiesReader{
				capFn: func(context.Context) (*dataapi.CapabilitiesRead, error) {
					defer close(doneFetch)
					time.Sleep(650 * time.Millisecond)
					return &dataapi.CapabilitiesRead{
						Sources: dataapi.CapabilitiesReadSources{
							ConfiguredActive: 52,
							CurrentlyHealthy: 20,
							HealthStatus:     dataapi.NewOptString("ok"),
						},
					}, nil
				},
			},
			healthCache: cache,
		}

		t0 := time.Now()
		s1, c1 := auth.SourceHealth(userCtx)
		elapsed := time.Since(t0)
		if elapsed > 600*time.Millisecond {
			t.Fatalf("expected bounded cold wait <=600ms, took %v", elapsed)
		}
		if s1 == nil || s1.HealthStatus != "unavailable" || c1 != 0 {
			t.Fatalf("expected degraded cold fallback, got %+v c1=%d", s1, c1)
		}

		select {
		case <-doneFetch:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for background cold fill")
		}
		deadline := time.Now().Add(500 * time.Millisecond)
		for time.Now().Before(deadline) {
			s2, c2 := auth.SourceHealth(userCtx)
			if s2 != nil && s2.HealthStatus == "ok" && c2 == 52 && s2.CurrentlyHealthy == 20 {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		s2, c2 := auth.SourceHealth(userCtx)
		t.Fatalf("expected warmed cache on retry, got %+v c2=%d", s2, c2)
	})
}

func TestPublicSearchAuthoritySourceHealthServiceCtxAndDegradedGuard(t *testing.T) {
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})

	t.Run("cold_miss_uses_service_reqctx", func(t *testing.T) {
		var gotRC reqctx.Context
		var okRC bool
		auth := publicSearchAuthority{
			authorizer: &waveADenyAuthorizer{allow: true},
			reader: stubAuthorityCapabilitiesReader{
				capFn: func(ctx context.Context) (*dataapi.CapabilitiesRead, error) {
					gotRC, okRC = reqctx.From(ctx)
					return &dataapi.CapabilitiesRead{
						Sources: dataapi.CapabilitiesReadSources{
							ConfiguredActive: 48,
							CurrentlyHealthy: 45,
							HealthStatus:     dataapi.NewOptString("ok"),
						},
					}, nil
				},
			},
			healthCache: newSourceHealthCache(45 * time.Second),
		}
		s, c := auth.SourceHealth(userCtx)
		if s == nil || c != 48 || s.CurrentlyHealthy != 45 {
			t.Fatalf("unexpected source health: %+v c=%d", s, c)
		}
		if !okRC || gotRC.Principal.Kind != "service" || gotRC.Principal.ID != "svc:"+publicSearchAPI || gotRC.Purpose != "monitoring" {
			t.Fatalf("expected service monitoring reqctx, got ok=%v rc=%+v", okRC, gotRC)
		}
	})

	t.Run("degraded_http200_preserves_stale_and_uses_short_retry_when_cold", func(t *testing.T) {
		var calls atomic.Int32
		now := time.Date(2026, 12, 23, 0, 0, 0, 0, time.UTC)
		cache := newSourceHealthCache(45 * time.Second)
		cache.now = func() time.Time { return now }
		auth := publicSearchAuthority{
			authorizer: &waveADenyAuthorizer{allow: true},
			reader: stubAuthorityCapabilitiesReader{
				capFn: func(context.Context) (*dataapi.CapabilitiesRead, error) {
					n := calls.Add(1)
					if n == 1 {
						return &dataapi.CapabilitiesRead{
							Sources: dataapi.CapabilitiesReadSources{
								ConfiguredActive: 0,
								HealthStatus:     dataapi.NewOptString("unavailable"),
							},
						}, nil
					}
					if n == 2 {
						return &dataapi.CapabilitiesRead{
							Sources: dataapi.CapabilitiesReadSources{
								ConfiguredActive: 52,
								CurrentlyHealthy: 50,
								HealthStatus:     dataapi.NewOptString("ok"),
							},
						}, nil
					}
					return &dataapi.CapabilitiesRead{
						Sources: dataapi.CapabilitiesReadSources{
							ConfiguredActive: 0,
							HealthStatus:     dataapi.NewOptString("unavailable"),
						},
					}, nil
				},
			},
			healthCache: cache,
		}

		s1, c1 := auth.SourceHealth(userCtx)
		if s1 == nil || s1.HealthStatus != "unavailable" || c1 != 0 {
			t.Fatalf("expected unavailable cold response, got %+v c1=%d", s1, c1)
		}
		now = now.Add(3 * time.Second)
		s2, c2 := auth.SourceHealth(userCtx)
		if s2 == nil || s2.HealthStatus != "ok" || c2 != 52 || s2.CurrentlyHealthy != 50 {
			t.Fatalf("expected cache recovery after 3s retry TTL, got %+v c2=%d", s2, c2)
		}
		now = now.Add(60 * time.Second)
		res, cfg := auth.refreshSourceHealth(sourceHealthServiceCtx(context.Background()), time.Second)
		if res == nil || res.HealthStatus != "ok" || cfg != 52 || res.CurrentlyHealthy != 50 {
			t.Fatalf("expected healthy stale preserved on degraded HTTP 200, got %+v cfg=%d", res, cfg)
		}
	})
}
