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

func TestPublicIndexStatusHandler(t *testing.T) {
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})
	now := time.Date(2026, 12, 17, 12, 30, 0, 0, time.UTC)

	t.Run("published", func(t *testing.T) {
		h := publicIndexStatusHandler(func(context.Context) (search.PublicPublication, error) {
			return search.PublicPublication{Generation: "abcd1234abcd1234abcd1234abcd1234", IndexedAt: now}, nil
		})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/search/index-status", nil).WithContext(userCtx))
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		var out struct {
			Available  bool      `json:"available"`
			Generation string    `json:"generation"`
			AsOf       time.Time `json:"as_of"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
			t.Fatal(err)
		}
		if !out.Available || out.Generation != "abcd1234abcd1234abcd1234abcd1234" || !out.AsOf.Equal(now) {
			t.Fatalf("unexpected payload: %+v", out)
		}
	})

	t.Run("unpublished", func(t *testing.T) {
		h := publicIndexStatusHandler(func(context.Context) (search.PublicPublication, error) {
			return search.PublicPublication{}, search.ErrPublicIndexUnpublished
		})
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
		})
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
