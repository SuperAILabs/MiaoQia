package search

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type healthEnabledAuthority struct {
	authFn   func(context.Context, api.PublicQuery, []api.PublicRef) ([]api.PublicHit, error)
	sources  []string
	health   *api.PublicCoverageSourceHealth
	cfgCount int
}

func (a healthEnabledAuthority) AuthorizePublicSearch(ctx context.Context, q api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
	return a.authFn(ctx, q, refs)
}

func (a healthEnabledAuthority) AllowedPublicSources(_ context.Context) ([]string, error) {
	return a.sources, nil
}

func (a healthEnabledAuthority) SourceHealth(_ context.Context) (*api.PublicCoverageSourceHealth, int) {
	return a.health, a.cfgCount
}

func TestSearchAndAnalyticsCoverageContextAndFailClosedStripping(t *testing.T) {
	gen := "0123456789abcdef0123456789abcdef"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA", Version: "1"}
	ref2 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JAAAAAAAAAAAAAAAAAAAAAAB", Version: "1"}
	var withhold bool
	var capturedSearch map[string]any

	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/mq-public-cov-current/_alias/mq-public-cov-current":
			publicAliasFixture(t, w, "mq-public-cov-"+gen, "mq-public-cov-current", gen+":1795068000000")
		case "/mq-public-cov-" + gen + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "pit-cov"})
		case "/_search", "/mq-public-cov-" + gen + "/_search":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			aggs, _ := body["aggs"].(map[string]any)
			if _, isAnalytics := aggs["total_projects"]; isAnalytics {
				putPublicJSON(t, w, map[string]any{
					"hits": map[string]any{
						"total": map[string]any{"value": 10},
						"hits":  []any{map[string]any{"_source": map[string]any{"ref": ref1}}},
					},
					"aggregations": map[string]any{
						"total_projects": map[string]any{"value": 8},
						"cov_min_pub":    map[string]any{"value_as_string": "2026-11-01T00:00:00Z"},
						"cov_max_pub":    map[string]any{"value_as_string": "2026-12-16T00:00:00Z"},
						"cov_sources":    map[string]any{"value": 4},
						"cov_alloc": map[string]any{
							"active": map[string]any{
								"buckets": map[string]any{
									"buckets": map[string]any{
										"solo_award": map[string]any{
											"doc_count":  6,
											"amount_sum": map[string]any{"value": 1200000.0},
										},
										"consortium_pro_rata": map[string]any{
											"doc_count":  2,
											"amount_sum": map[string]any{"value": 300000.0},
										},
										"budget_fallback": map[string]any{
											"doc_count":  1,
											"budget_sum": map[string]any{"value": 500000.0},
										},
									},
								},
							},
						},
					},
				})
				return
			}
			capturedSearch = body
			var aggResp map[string]any
			if aggs != nil {
				aggResp = map[string]any{
					"cov_min_pub": map[string]any{"value_as_string": "2026-10-01T00:00:00Z"},
					"cov_max_pub": map[string]any{"value_as_string": "2026-12-17T08:00:00Z"},
					"cov_sources": map[string]any{"value": 7},
				}
			}
			hits := []any{
				map[string]any{"_source": map[string]any{"ref": ref1}, "sort": []any{1.0, publicKey(ref1)}},
				map[string]any{"_source": map[string]any{"ref": ref2}, "sort": []any{1.0, publicKey(ref2)}},
			}
			if _, hasAfter := capturedSearch["search_after"]; hasAfter {
				hits = []any{
					map[string]any{"_source": map[string]any{"ref": ref2}, "sort": []any{1.0, publicKey(ref2)}},
				}
			}
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"total": map[string]any{"value": 2, "relation": "eq"},
					"hits":  hits,
				},
				"aggregations": aggResp,
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	osClient, err := NewPublicOpenSearch(srv.URL, "cov", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	auth := healthEnabledAuthority{
		sources:  []string{"anhui-ggzy", "zhejiang-gp"},
		cfgCount: 15,
		health: &api.PublicCoverageSourceHealth{
			ConfiguredActive: 15,
			CurrentlyHealthy: 12,
			Degraded:         2,
			Unavailable:      1,
			HealthStatus:     "ok",
		},
		authFn: func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
			if withhold {
				return nil, nil
			}
			out := make([]api.PublicHit, len(refs))
			for i, r := range refs {
				out[i] = api.PublicHit{Ref: r, Title: "Title"}
			}
			return out, nil
		},
	}

	ctx := reqctx.With(context.Background(), publicUser())
	searcher, err := NewPublicSearcher(osClient, auth, make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}

	// Page 1 populates coverage_context and carries it into cursor for Page 2.
	page1, err := searcher.Search(ctx, api.PublicSearchRequest{
		Query:    api.PublicQuery{Kind: api.PublicNotice},
		PageSize: 1,
	})
	if err != nil {
		t.Fatalf("Search page1: %v", err)
	}
	if page1.CoverageContext == nil || page1.CoverageContext.MatchedSourceCount != 7 ||
		page1.CoverageContext.ActiveSourceCount != 2 ||
		page1.CoverageContext.SourceHealthSummary == nil ||
		page1.CoverageContext.SourceHealthSummary.ConfiguredActive != 15 ||
		page1.CoverageContext.MatchedEarliestAt == nil {
		t.Fatalf("unexpected page1 coverage_context: %+v", page1.CoverageContext)
	}
	if page1.NextCursor == "" {
		t.Fatal("expected next_cursor for page 2")
	}
	page2, err := searcher.Search(ctx, api.PublicSearchRequest{
		Query:    api.PublicQuery{Kind: api.PublicNotice},
		PageSize: 1,
		Cursor:   page1.NextCursor,
	})
	if err != nil {
		t.Fatalf("Search page2: %v", err)
	}
	if page2.CoverageContext == nil || page2.CoverageContext.MatchedSourceCount != 7 ||
		page2.CoverageContext.MatchedEarliestAt == nil {
		t.Fatalf("expected page2 cursor to preserve coverage_context, got %+v", page2.CoverageContext)
	}

	// Analytics includes allocation_method_mix and allocation_amount_cny_mix.
	analyzer, err := NewPublicAnalyzer(osClient, auth)
	if err != nil {
		t.Fatal(err)
	}
	ares, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{Kind: api.PublicNotice},
	})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if ares.CoverageContext == nil ||
		ares.CoverageContext.MatchedSourceCount != 4 ||
		ares.CoverageContext.AllocationMethodMix["solo_award"] != 6 ||
		ares.CoverageContext.AllocationAmountCNYMix["budget_fallback"] != 500000.0 {
		t.Fatalf("unexpected analytics coverage_context: %+v", ares.CoverageContext)
	}

	// Fail-closed: when every candidate is withheld, matched spans and source counts are stripped.
	withhold = true
	deniedPage, err := searcher.Search(ctx, api.PublicSearchRequest{
		Query:    api.PublicQuery{Kind: api.PublicNotice},
		PageSize: 2,
	})
	if err != nil {
		t.Fatalf("Search withheld: %v", err)
	}
	if deniedPage.CoverageContext == nil || deniedPage.CoverageContext.MatchedSourceCount != 0 ||
		deniedPage.CoverageContext.MatchedEarliestAt != nil || deniedPage.CoverageContext.MatchedLatestAt != nil {
		t.Fatalf("expected stripped coverage_context on withheld hits, got %+v", deniedPage.CoverageContext)
	}
	_ = time.Second
}
