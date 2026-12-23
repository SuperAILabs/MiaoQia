package search

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func publicNoticeRef(id string) api.PublicRef {
	return api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: id, Version: "2"}
}

func TestPublicAnalyticsQueryMatrixAndResponseParsing(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"
	ref1 := publicNoticeRef("ntc_01JXYZ00000000000000000001")
	ref2 := publicNoticeRef("ntc_01JXYZ00000000000000000002")

	var lastReq map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search":
			if r.Method != http.MethodPost || r.URL.Query().Get("allow_partial_search_results") != "false" {
				t.Errorf("unexpected analyze request: %s %s", r.Method, r.URL.String())
			}
			if err := json.NewDecoder(r.Body).Decode(&lastReq); err != nil {
				t.Fatal(err)
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 120, "relation": "eq"},
					"hits": []map[string]any{
						{"_source": map[string]any{"ref": ref1}},
						{"_source": map[string]any{"ref": ref1}},
						{"_source": map[string]any{"ref": ref2}},
					},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 999}, // Should clamp to total_notices=120
					"amount_stats": map[string]any{
						"count": 80, "min": 1000.126, "max": 5000000.0, "avg": 250000.555, "sum": 20000044.444,
					},
					"amount_percentiles": map[string]any{
						"values": map[string]any{"25.0": 50000.0, "50.0": 150000.333, "75.0": 350000.666, "90.0": 900000.0},
					},
					"top_buyers": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "合肥市第一人民医院", "notices": map[string]any{"doc_count": 10, "project_count": map[string]any{"value": 14}}, "amount_sum": map[string]any{"value": 1234567.894}},
									{"key": "   ", "notices": map[string]any{"doc_count": 2}},
								},
							},
						},
					},
					"top_winners": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "中标医疗公司", "notices": map[string]any{"doc_count": 6, "project_count": map[string]any{"value": 5}}, "amount_sum": map[string]any{"value": 980000.0}},
								},
							},
						},
					},
					"top_candidates":        map[string]any{"buckets": []map[string]any{{"key": "候选人公司", "doc_count": 4, "project_count": map[string]any{"value": 4}, "amount_sum": map[string]any{"value": 0.0}}}},
					"top_agencies":          map[string]any{"buckets": []map[string]any{{"key": "安徽省招标集团", "doc_count": 12, "project_count": map[string]any{"value": 10}, "amount_sum": map[string]any{"value": 4500000.0}}}},
					"top_brands": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{
										"key":        "迈瑞",
										"notices":    map[string]any{"doc_count": 7, "project_count": map[string]any{"value": 7}},
										"amount_sum": map[string]any{"value": 5929600.0},
									},
								},
							},
						},
					},
					"top_provinces":         map[string]any{"buckets": []map[string]any{{"key": "340000", "doc_count": 45, "project_count": map[string]any{"value": 40}, "amount_sum": map[string]any{"value": 8000000.0}}}},
					"top_cities":            map[string]any{"buckets": []map[string]any{{"key": "340100", "doc_count": 20, "project_count": map[string]any{"value": 18}, "amount_sum": map[string]any{"value": 4000000.0}}}},
					"top_categories":        map[string]any{"buckets": []map[string]any{{"key": "medical_equipment", "doc_count": 120, "project_count": map[string]any{"value": 95}, "amount_sum": map[string]any{"value": 20000044.44}}}},
					"top_semantic_tags":     map[string]any{"buckets": []map[string]any{{"key": "三甲医院", "doc_count": 30, "project_count": map[string]any{"value": 25}, "amount_sum": map[string]any{"value": 9000000.0}}}},
					"stage_breakdown":       map[string]any{"buckets": []map[string]any{{"key": "awarded", "doc_count": 35, "project_count": map[string]any{"value": 30}, "amount_sum": map[string]any{"value": 7500000.0}}}},
					"notice_type_breakdown": map[string]any{"buckets": []map[string]any{{"key": "award", "doc_count": 35, "project_count": map[string]any{"value": 30}, "amount_sum": map[string]any{"value": 7500000.0}}}},
					"trend": map[string]any{"buckets": []map[string]any{
						{"key_as_string": "2026-11-01T00:00:00.000+08:00", "key": 1793462400000, "doc_count": 50, "project_count": map[string]any{"value": 55}, "amount_sum": map[string]any{"value": 12000000.123}},
					}},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	var gotAuthQuery api.PublicQuery
	var gotAuthRefs []api.PublicRef
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, q api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		gotAuthQuery = q
		gotAuthRefs = refs
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(context.Background(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{
			Regions:         []string{"340000"},
			Categories:      []string{"medical_equipment"},
			KeywordsAny:     []string{"超声", "彩超"},
			KeywordsAll:     []string{"医院"},
			ExcludeKeywords: []string{"维保"},
			TitleKeywords:   []string{"采购"},
			ProjectStage:    "awarded",
			Buyer:           "  合肥市第一人民医院  ",
		},
		AmountField: api.PublicAmountAward,
		Interval:    api.PublicIntervalWeek,
		RankBy:      api.PublicRankByAmount,
		TopN:        5,
	})
	if err != nil {
		t.Fatalf("Analyze failed: %v", err)
	}
	if gotAuthQuery.Kind != api.PublicNotice || gotAuthQuery.Buyer != "合肥市第一人民医院" || len(gotAuthRefs) != 2 {
		t.Fatalf("unexpected authority call: query=%+v refs=%+v", gotAuthQuery, gotAuthRefs)
	}

	// Verify OpenSearch query payload structure (size=8, track_total_hits=true, rank_by order + shard_size, region regex).
	if int(lastReq["size"].(float64)) != analyticsProbeSize || lastReq["track_total_hits"] != true {
		t.Fatalf("unexpected top-level analyze body: %+v", lastReq)
	}
	rawJSON, _ := json.Marshal(lastReq)
	for _, want := range []string{
		`"ref.kind":"notice"`, `"withdrawn":false`, `"active_award_amount_cny"`,
		`"calendar_interval":"week"`, `"include":"[0-9]{2}0000"`, `"exclude":"[0-9]{2}0000|`, `[0-9]{2}9000`,
		`"order":{"amount_sum":"desc"}`, `"shard_size":60`, `"size":5`,
		`"超声"`, `"彩超"`, `"维保"`,
		`"nested":{"path":"winner_entries"}`, `"field":"winner_entries.winner_name.raw"`, `"field":"winner_entries.pro_rata_amount_cny"`,
		`"nested":{"path":"buyer_entities"}`, `"field":"buyer_entities.buyer_name.raw"`, `"field":"buyer_entities.award_amount_cny"`,
		`"nested":{"path":"brand_entries"}`, `"field":"brand_entries.brand"`, `"field":"brand_entries.award_amount_cny"`,
		`"nested":{"path":"bid_entries"}`, `"term":{"bid_entries.rank":1}`, `"field":"bid_entries.bidder_name"`,
		`"reverse_nested":{}`, `"field":"bid_entries.price_cny"`,
		`"precision_threshold":256`,
	} {
		if !strings.Contains(string(rawJSON), want) {
			t.Fatalf("missing %s in OpenSearch analytics request: %s", want, rawJSON)
		}
	}
	if strings.Contains(string(rawJSON), "painless") {
		t.Fatalf("expected ZERO painless script in Two-Grain analytics request: %s", rawJSON)
	}

	// Verify response parsing, rounding & HLL clamping.
	if resp.TotalNotices != 120 || resp.TotalProjects != 120 ||
		resp.AmountField != api.PublicAmountAward || resp.Interval != api.PublicIntervalWeek || resp.RankBy != api.PublicRankByAmount ||
		resp.IndexedAt.UnixMilli() != 1795068000000 {
		t.Fatalf("unexpected top-level analytics response: %+v", resp)
	}
	if resp.AmountStats.PricedCount != 80 || resp.AmountStats.SumCNY != 20000044.44 ||
		*resp.AmountStats.MinCNY != 1000.13 || *resp.AmountStats.AvgCNY != 250000.56 ||
		*resp.AmountStats.P50CNY != 150000.33 || *resp.AmountStats.P75CNY != 350000.67 {
		t.Fatalf("unexpected amount_stats rounding: %+v", resp.AmountStats)
	}
	if len(resp.TopBuyers) != 1 || resp.TopBuyers[0].ProjectCount != 10 || resp.TopBuyers[0].AmountSumCNY != 1234567.89 {
		t.Fatalf("expected blank buyer filtered and project_count clamped to 10, got %+v", resp.TopBuyers)
	}
	if len(resp.TopBrands) != 1 || resp.TopBrands[0].Value != "迈瑞" || resp.TopBrands[0].NoticeCount != 7 || resp.TopBrands[0].ProjectCount != 7 || resp.TopBrands[0].AmountSumCNY != 5929600.0 {
		t.Fatalf("unexpected nested top_brands parsing: %+v", resp.TopBrands)
	}
	if len(resp.Trend) != 1 || resp.Trend[0].ProjectCount != 50 || resp.Trend[0].AmountSumCNY != 12000000.12 {
		t.Fatalf("unexpected trend point: %+v", resp.Trend)
	}

	// Verify default options and rank_by=projects uses breadth_first over-fetch (no depth_first project_count order).
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:  api.PublicQuery{Region: "340000"},
		RankBy: api.PublicRankByProjects,
	})
	if err != nil {
		t.Fatalf("default Analyze failed: %v", err)
	}
	var rawProjBuf bytes.Buffer
	projEnc := json.NewEncoder(&rawProjBuf)
	projEnc.SetEscapeHTML(false)
	if err := projEnc.Encode(lastReq); err != nil {
		t.Fatalf("encode rank_by=projects request: %v", err)
	}
	rawDefault := rawProjBuf.String()
	for _, want := range []string{`"active_effective_amount_cny"`, `"buyer_entities.effective_amount_cny"`, `"calendar_interval":"month"`, `"collect_mode":"breadth_first"`, `"size":50`} {
		if !strings.Contains(rawDefault, want) {
			t.Fatalf("missing %s in rank_by=projects analytics request: %s", want, rawDefault)
		}
	}
	for _, forbid := range []string{`"order":{"project_count":"desc"}`, `"order":{"notices>project_count":"desc"}`} {
		if strings.Contains(rawDefault, forbid) {
			t.Fatalf("unexpected %s in breadth_first rank_by=projects request: %s", forbid, rawDefault)
		}
	}

	// Verify count mode sets breadth_first (pruning nested buckets before reverse_nested cardinality) and omits value_count.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:  api.PublicQuery{Region: "340000"},
		RankBy: api.PublicRankByCount,
	})
	if err != nil {
		t.Fatalf("count Analyze failed: %v", err)
	}
	var rawCountBuf bytes.Buffer
	enc := json.NewEncoder(&rawCountBuf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(lastReq); err != nil {
		t.Fatalf("encode count request: %v", err)
	}
	rawCount := rawCountBuf.String()
	for _, want := range []string{`"collect_mode":"breadth_first"`, `"precision_threshold":256`, `"project_group_key"`} {
		if !strings.Contains(rawCount, want) {
			t.Fatalf("missing %s in count analytics request: %s", want, rawCount)
		}
	}
	for _, forbid := range []string{`"notices>notice_count"`, `"value_count"`} {
		if strings.Contains(rawCount, forbid) {
			t.Fatalf("unexpected %s in breadth_first count analytics request: %s", forbid, rawCount)
		}
	}
}

func TestPublicAnalyticsFailClosedAndValidation(t *testing.T) {
	if _, err := NewPublicAnalyzer(nil, publicAuthorityFunc(func(context.Context, api.PublicQuery, []api.PublicRef) ([]api.PublicHit, error) {
		return nil, nil
	})); err == nil {
		t.Fatal("expected error for nil index")
	}

	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	var activation atomic.Value
	activation.Store(generation + ":1795068000000")
	ref := publicNoticeRef("ntc_01JXYZ00000000000000000099")

	var mode atomic.Value
	mode.Store("normal")

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation.Load().(string))
		case "/" + physical + "/_search":
			switch mode.Load().(string) {
			case "alias_flip":
				activation.Store(generation + ":1795068005000")
			case "timed_out":
				putPublicJSON(t, w, map[string]any{"timed_out": true, "_shards": map[string]int{"failed": 0}, "hits": map[string]any{"total": map[string]int{"value": 0}, "hits": []any{}}, "aggregations": map[string]any{}})
				return
			case "shard_fail":
				putPublicJSON(t, w, map[string]any{"timed_out": false, "_shards": map[string]int{"failed": 1}, "hits": map[string]any{"total": map[string]int{"value": 0}, "hits": []any{}}, "aggregations": map[string]any{}})
				return
			case "total_without_hits":
				putPublicJSON(t, w, map[string]any{"timed_out": false, "_shards": map[string]int{"failed": 0}, "hits": map[string]any{"total": map[string]int{"value": 10}, "hits": []any{}}, "aggregations": map[string]any{}})
				return
			case "empty":
				putPublicJSON(t, w, map[string]any{
					"timed_out": false,
					"_shards":   map[string]int{"failed": 0},
					"hits":      map[string]any{"total": map[string]any{"value": 0, "relation": "eq"}, "hits": []any{}},
					"aggregations": map[string]any{
						"total_projects":     map[string]any{"value": 0},
						"amount_stats":       map[string]any{"count": 0, "min": nil, "max": nil, "avg": nil, "sum": 0.0},
						"amount_percentiles": map[string]any{"values": map[string]any{"25.0": nil, "50.0": nil, "75.0": nil, "90.0": nil}},
					},
				})
				return
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]int{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 42, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": ref}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 40},
					"amount_stats":   map[string]any{"count": 42, "sum": 999999.0},
					"top_buyers": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{{"key": "私密采购人", "notices": map[string]any{"doc_count": 42}}},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	var authBehavior atomic.Value
	authBehavior.Store("allow")
	var authRefsCount int
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		authRefsCount = len(refs)
		switch authBehavior.Load().(string) {
		case "deny":
			return nil, api.ErrPublicDenied
		case "err":
			return nil, errors.New("data-api down")
		case "withhold":
			return nil, nil
		default:
			out := make([]api.PublicHit, 0, len(refs))
			for _, r := range refs {
				out = append(out, api.PublicHit{Ref: r})
			}
			return out, nil
		}
	}))
	if err != nil {
		t.Fatal(err)
	}

	// Missing reqctx -> ErrPublicDenied.
	if _, err := analyzer.Analyze(context.Background(), api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}}); !errors.Is(err, api.ErrPublicDenied) {
		t.Fatalf("expected ErrPublicDenied without reqctx, got %v", err)
	}

	ctx := reqctx.With(context.Background(), publicUser())
	// Validation errors -> ErrPublicRequest.
	for _, bad := range []api.PublicAnalyticsRequest{
		{Query: api.PublicQuery{Kind: api.PublicEntity}},
		{Query: api.PublicQuery{Region: "340000"}, AmountField: "bad"},
		{Query: api.PublicQuery{Region: "340000"}, Interval: "year"},
		{Query: api.PublicQuery{Region: "340000"}, RankBy: "score"},
		{Query: api.PublicQuery{Region: "340000"}, TopN: -1},
		{Query: api.PublicQuery{Region: "340000"}, TopN: 101},
		{Query: api.PublicQuery{Region: "340000"}, DedupMode: "bad"},
	} {
		if _, err := analyzer.Analyze(ctx, bad); !errors.Is(err, api.ErrPublicRequest) {
			t.Fatalf("expected ErrPublicRequest for %+v, got %v", bad, err)
		}
	}
	if _, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}, TopN: 100}); err != nil {
		t.Fatalf("expected TopN=100 to succeed, got %v", err)
	}

	// Withhold all probe refs -> fail-closed zeroed response.
	authBehavior.Store("withhold")
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}})
	if err != nil {
		t.Fatalf("expected clean zeroed response on withhold, got %v", err)
	}
	if resp.TotalNotices != 0 || resp.TotalProjects != 0 || len(resp.TopBuyers) != 0 || resp.AmountStats.SumCNY != 0 {
		t.Fatalf("withheld analytics leaked index totals/buckets: %+v", resp)
	}

	// Empty OpenSearch result still checks authority with []refs and handles null percentiles cleanly.
	mode.Store("empty")
	authBehavior.Store("allow")
	emptyResp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}})
	if err != nil || authRefsCount != 0 || emptyResp.TotalNotices != 0 || emptyResp.AmountStats.P50CNY != nil {
		t.Fatalf("unexpected empty analytics result: %+v err=%v authRefs=%d", emptyResp, err, authRefsCount)
	}

	// Authority errors & OpenSearch failures.
	mode.Store("normal")
	authBehavior.Store("deny")
	if _, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}}); !errors.Is(err, api.ErrPublicDenied) {
		t.Fatalf("expected ErrPublicDenied, got %v", err)
	}
	authBehavior.Store("err")
	if _, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}}); !errors.Is(err, api.ErrPublicUnavailable) {
		t.Fatalf("expected ErrPublicUnavailable on auth error, got %v", err)
	}
	authBehavior.Store("allow")
	for _, m := range []string{"alias_flip", "timed_out", "shard_fail", "total_without_hits"} {
		mode.Store(m)
		if _, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{Region: "340000"}}); !errors.Is(err, api.ErrPublicUnavailable) {
			t.Fatalf("mode=%s: expected ErrPublicUnavailable, got %v", m, err)
		}
	}

	// PublicSourceScopeProvider injects source_ids terms/match_none into analytics OpenSearch DSL.
	var capturedAnalyticsDSL string
	scopeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias") {
			_, _ = w.Write([]byte(`{"mq-public-t-0123456789abcdef0123456789abcdef":{"aliases":{"mq-public-t-current":{"filter":{"match_all":{"_name":"0123456789abcdef0123456789abcdef:1700000000000"}}}}}}`))
			return
		}
		if strings.HasSuffix(r.URL.Path, "/_search") {
			raw, _ := io.ReadAll(r.Body)
			capturedAnalyticsDSL = string(raw)
			_, _ = w.Write([]byte(`{"_shards":{"failed":0},"hits":{"total":{"value":0,"relation":"eq"},"hits":[]},"aggregations":{"total_projects":{"value":0},"amount_stats":{"count":0,"sum":0}}}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer scopeSrv.Close()
	scopeIdx, _ := NewPublicOpenSearch(scopeSrv.URL, "t", scopeSrv.Client())
	scopedAnalyzer, err := NewPublicAnalyzer(scopeIdx, scopedPublicAuthority{
		publicAuthorityFunc: func(context.Context, api.PublicQuery, []api.PublicRef) ([]api.PublicHit, error) {
			return nil, nil
		},
		allowed: func(context.Context) ([]string, error) { return []string{"anhui-open"}, nil },
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := scopedAnalyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{Region: "340000", ExcludeProjectStages: []string{"awarded"}},
	}); err != nil {
		t.Fatalf("scoped Analyze failed: %v", err)
	}
	if !strings.Contains(capturedAnalyticsDSL, `"terms":{"source_ids":["anhui-open"]}`) ||
		!strings.Contains(capturedAnalyticsDSL, `"terms":{"project_stage":["awarded"]}`) {
		t.Fatalf("analytics DSL missing source_ids or exclude_project_stages: %s", capturedAnalyticsDSL)
	}
}

func TestCommit3BAnalyticsDedupModesAndScopedAggs(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	var lastReq map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			if err := json.NewDecoder(r.Body).Decode(&lastReq); err != nil {
				t.Fatalf("decode analytics DSL failed: %v", err)
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 10, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 4},
					"top_buyers": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "医院A", "notices": map[string]any{"doc_count": 2, "project_count": map[string]any{"value": 2}}, "amount_sum": map[string]any{"value": 6000}},
								},
							},
						},
					},
					"dedup_scope": map[string]any{
						"doc_count":          4,
						"total_projects":     map[string]any{"value": 4},
						"amount_stats":       map[string]any{"count": 3, "min": 1000, "max": 5000, "avg": 3000, "sum": 9000},
						"amount_percentiles": map[string]any{"values": map[string]any{"50.0": 3000, "75.0": 4000}},
						"trend":              map[string]any{"buckets": []map[string]any{{"key": 1793491200000, "doc_count": 4, "project_count": map[string]any{"value": 4}, "amount_sum": map[string]any{"value": 9000}}}},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())

	// 1. auto + no notice_type -> stage_rep inside single dedup_scope + active_effective_amount_cny, no stage_scope.
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{Region: "340000"},
	})
	if err != nil {
		t.Fatalf("auto default Analyze failed: %v", err)
	}
	if resp.DedupMode != api.PublicDedupModeAuto || resp.TotalNotices != 4 || resp.TotalProjects != 4 ||
		len(resp.TopBuyers) != 1 || resp.TopBuyers[0].ProjectCount != 2 {
		t.Fatalf("unexpected auto scoped analytics response: %+v", resp)
	}
	dslAuto, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dslAuto), `"dedup_scope"`) ||
		!strings.Contains(string(dslAuto), `"dedup_roles":"stage_rep"`) ||
		!strings.Contains(string(dslAuto), `"field":"active_effective_amount_cny"`) ||
		strings.Contains(string(dslAuto), `"stage_scope"`) {
		t.Fatalf("expected single dedup_scope with stage_rep + active_effective_amount_cny, got %s", dslAuto)
	}

	// 2. auto + no notice_type + budget amount_field -> dedup_roles=stage_rep + active_budget_cny + nested is_budget_active, no stage_scope.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Region: "340000"},
		AmountField: api.PublicAmountBudget,
	})
	if err != nil {
		t.Fatalf("auto budget Analyze failed: %v", err)
	}
	dslBudget, _ := json.Marshal(lastReq)
	for _, want := range []string{
		`"dedup_roles":"stage_rep"`,
		`"field":"active_budget_cny"`,
		`"buyer_entities.is_budget_active":true`,
		`"brand_entries.is_budget_active":true`,
	} {
		if !strings.Contains(string(dslBudget), want) {
			t.Fatalf("expected %s for auto budget mode, got %s", want, dslBudget)
		}
	}
	if strings.Contains(string(dslBudget), `"stage_scope"`) {
		t.Fatalf("unexpected stage_scope in auto budget mode: %s", dslBudget)
	}
	for _, forbid := range []string{`"award_scope"`, `"budget_rep"`, `"award_rep"`, `"painless"`} {
		if strings.Contains(string(dslBudget), forbid) {
			t.Fatalf("unexpected legacy token %s for auto budget mode: %s", forbid, dslBudget)
		}
	}

	// 3. auto + notice_type=tender -> stage_rep + nested is_stage_active, without award_scope.
	respStage, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{Region: "340000", NoticeType: "tender"},
	})
	if err != nil {
		t.Fatalf("auto tender Analyze failed: %v", err)
	}
	if respStage.DedupMode != api.PublicDedupModeAuto {
		t.Fatalf("expected auto mode echoed, got %q", respStage.DedupMode)
	}
	dslStage, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dslStage), `"dedup_roles":"stage_rep"`) ||
		!strings.Contains(string(dslStage), `"winner_entries.is_stage_active":true`) ||
		!strings.Contains(string(dslStage), `"buyer_entities.is_stage_active":true`) ||
		strings.Contains(string(dslStage), `"active_effective_amount_cny"`) ||
		strings.Contains(string(dslStage), `"award_scope"`) {
		t.Fatalf("expected stage_rep + nested is_stage_active + non-active effective_amount_cny for tender auto mode, got %s", dslStage)
	}

	// 3b. auto + candidate_bid amount_field -> stage_rep + nested is_stage_active on buyer_entities/brand_entries.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Region: "340000"},
		AmountField: api.PublicAmountCandidateBid,
	})
	if err != nil {
		t.Fatalf("auto candidate_bid Analyze failed: %v", err)
	}
	dslCand, _ := json.Marshal(lastReq)
	for _, want := range []string{
		`"dedup_roles":"stage_rep"`,
		`"buyer_entities.is_stage_active":true`,
		`"brand_entries.is_stage_active":true`,
	} {
		if !strings.Contains(string(dslCand), want) {
			t.Fatalf("expected %s for auto candidate_bid mode, got %s", want, dslCand)
		}
	}

	// 3c. consortium_role filters nested winner_entries inside top_winners.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query: api.PublicQuery{Region: "340000", ConsortiumRole: "lead"},
	})
	if err != nil {
		t.Fatalf("consortium_role Analyze failed: %v", err)
	}
	dslCons, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dslCons), `"winner_entries.consortium_role":"lead"`) {
		t.Fatalf("expected winner_entries.consortium_role:lead in top_winners agg: %s", dslCons)
	}

	// 4a. explicit project without stage filter uses cluster_rep + active_award_amount_cny.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Region: "340000"},
		AmountField: api.PublicAmountAward,
		DedupMode:   api.PublicDedupModeProject,
	})
	if err != nil {
		t.Fatalf("explicit project Analyze failed: %v", err)
	}
	dslProject, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dslProject), `"dedup_roles":"cluster_rep"`) ||
		!strings.Contains(string(dslProject), `"field":"active_award_amount_cny"`) {
		t.Fatalf("expected cluster_rep + active_award_amount_cny override, got %s", dslProject)
	}
	// 4b. explicit project WITH single-stage filter (notice_type=tender) uses stage_rep + stage-scoped award_amount_cny
	// so superseded projects are not silently dropped from single-stage totals (matching auto/stage semantics).
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Region: "340000", NoticeType: "tender"},
		AmountField: api.PublicAmountAward,
		DedupMode:   api.PublicDedupModeProject,
	})
	if err != nil {
		t.Fatalf("explicit project stage-filtered Analyze failed: %v", err)
	}
	dslProjectStage, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dslProjectStage), `"dedup_roles":"stage_rep"`) ||
		!strings.Contains(string(dslProjectStage), `"field":"award_amount_cny"`) ||
		strings.Contains(string(dslProjectStage), `"field":"active_award_amount_cny"`) {
		t.Fatalf("expected stage_rep + stage-scoped award_amount_cny under single-stage filter, got %s", dslProjectStage)
	}

	// 5. raw -> excludes is_content_dup=true without dedup_scope wrapper.
	_, err = analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:     api.PublicQuery{Region: "340000"},
		DedupMode: api.PublicDedupModeRaw,
	})
	if err != nil {
		t.Fatalf("raw Analyze failed: %v", err)
	}
	dslRaw, _ := json.Marshal(lastReq)
	if strings.Contains(string(dslRaw), `"dedup_scope"`) || !strings.Contains(string(dslRaw), `"is_content_dup":true`) {
		t.Fatalf("expected raw mode without dedup_scope and excluding is_content_dup, got %s", dslRaw)
	}

	// 6. Single-scope convergence: TotalNotices always matches dedup_scope.doc_count in non-raw modes (no stage_scope).
	gen2 := randomPublicID()
	phys2, alias2 := "mq-public-test2-"+gen2, "mq-public-test2-current"
	act2 := gen2 + ":1795068000000"
	srv2 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, phys2, alias2, act2)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 16921, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 14000},
					"dedup_scope":    map[string]any{"doc_count": 15008, "notice_type_breakdown": map[string]any{"buckets": []map[string]any{{"key": "award", "doc_count": 15008}}}, "amount_stats": map[string]any{"count": 0}, "amount_percentiles": map[string]any{"values": map[string]any{}}},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv2.Close()
	idx2, err := NewPublicOpenSearch(srv2.URL, "test2", srv2.Client())
	if err != nil {
		t.Fatal(err)
	}
	an2, err := NewPublicAnalyzer(idx2, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	respDedupCount, err := an2.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{NoticeType: "award"}, DedupMode: api.PublicDedupModeAuto})
	if err != nil || respDedupCount.TotalNotices != 15008 {
		t.Fatalf("expected TotalNotices=15008 matching dedup_scope.doc_count, got %d (err=%v)", respDedupCount.TotalNotices, err)
	}
	respRawCount, err := an2.Analyze(ctx, api.PublicAnalyticsRequest{Query: api.PublicQuery{NoticeType: "award"}, DedupMode: api.PublicDedupModeRaw})
	if err != nil || respRawCount.TotalNotices != 16921 {
		t.Fatalf("expected raw TotalNotices=16921, got %d (err=%v)", respRawCount.TotalNotices, err)
	}

	// Milestone B2: verify convertNestedAnalyticsBuckets parses active.items.buckets and sorts count mode by NoticeCount DESC.
	nestedBrands := convertNestedAnalyticsBuckets(&rawNestedTermsAgg{
		Active: &struct {
			Items *struct {
				Buckets []struct {
					Key     string `json:"key"`
					Notices *struct {
						DocCount     int64 `json:"doc_count"`
						ProjectCount *struct {
							Value int64 `json:"value"`
						} `json:"project_count"`
					} `json:"notices"`
					AmountSum *struct {
						Value *float64 `json:"value"`
					} `json:"amount_sum"`
				} `json:"buckets"`
			} `json:"items"`
		}{
			Items: &struct {
				Buckets []struct {
					Key     string `json:"key"`
					Notices *struct {
						DocCount     int64 `json:"doc_count"`
						ProjectCount *struct {
							Value int64 `json:"value"`
						} `json:"project_count"`
					} `json:"notices"`
					AmountSum *struct {
						Value *float64 `json:"value"`
					} `json:"amount_sum"`
				} `json:"buckets"`
			}{
				Buckets: []struct {
					Key     string `json:"key"`
					Notices *struct {
						DocCount     int64 `json:"doc_count"`
						ProjectCount *struct {
							Value int64 `json:"value"`
						} `json:"project_count"`
					} `json:"notices"`
					AmountSum *struct {
						Value *float64 `json:"value"`
					} `json:"amount_sum"`
				}{
					{
						Key: "华为",
						Notices: &struct {
							DocCount     int64 `json:"doc_count"`
							ProjectCount *struct {
								Value int64 `json:"value"`
							} `json:"project_count"`
						}{DocCount: 3},
					},
				},
			},
		},
	}, api.PublicRankByCount)
	if len(nestedBrands) != 1 || nestedBrands[0].Value != "华为" || nestedBrands[0].NoticeCount != 3 {
		t.Fatalf("expected nested brand bucket, got %+v", nestedBrands)
	}
}

func TestWave18A1TotalProjectsNeverExceedsTotalNotices(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	var lastReq map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			if err := json.NewDecoder(r.Body).Decode(&lastReq); err != nil {
				t.Fatalf("decode analytics DSL failed: %v", err)
			}
			// Simulate HLL++ overestimation where total_projects (16250) > dedup_scope.doc_count (15506) and root hits.total (16200)
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 16200, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 16250},
					"dedup_scope": map[string]any{
						"doc_count": 15506,
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())

	for _, mode := range []api.PublicDedupMode{
		api.PublicDedupModeRaw,
		api.PublicDedupModeStage,
		api.PublicDedupModeAuto,
		api.PublicDedupModeProject,
	} {
		resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
			Query:     api.PublicQuery{Region: "510000"},
			DedupMode: mode,
		})
		if err != nil {
			t.Fatalf("Analyze(%s) failed: %v", mode, err)
		}
		if resp.TotalProjects > resp.TotalNotices {
			t.Fatalf("mode %s violated total_projects <= total_notices: %d > %d", mode, resp.TotalProjects, resp.TotalNotices)
		}
		if mode != api.PublicDedupModeRaw {
			if resp.TotalNotices != 15506 || resp.TotalProjects != 15506 {
				t.Fatalf("mode %s expected 15506/15506, got notices=%d projects=%d", mode, resp.TotalNotices, resp.TotalProjects)
			}
			dsl, _ := json.Marshal(lastReq)
			if !strings.Contains(string(dsl), `"precision_threshold":40000`) {
				t.Fatalf("expected precision_threshold:40000 in DSL: %s", dsl)
			}
		} else if resp.TotalNotices != 16200 || resp.TotalProjects != 16200 {
			t.Fatalf("raw mode expected 16200/16200, got notices=%d projects=%d", resp.TotalNotices, resp.TotalProjects)
		}
	}
}

func TestNestedWinnerAggSumsAttributedAwardNotBudgetFallback(t *testing.T) {
	cases := map[api.PublicAmountField]string{
		api.PublicAmountEffective:    `"field":"winner_entries.pro_rata_amount_cny"`,
		api.PublicAmountAward:        `"field":"winner_entries.pro_rata_amount_cny"`,
		api.PublicAmountCandidateBid: `"field":"winner_entries.pro_rata_amount_cny"`,
		api.PublicAmountBudget:       `"field":"winner_entries.budget_cny"`,
		api.PublicAmountMaxPrice:     `"field":"winner_entries.max_price_cny"`,
	}
	for field, want := range cases {
		raw, err := json.Marshal(nestedWinnerAgg(10, field, api.PublicDedupModeAuto, api.PublicQuery{}, api.PublicAnalyticsRankBy("")))
		if err != nil {
			t.Fatalf("%s: marshal: %v", field, err)
		}
		if !strings.Contains(string(raw), want) {
			t.Fatalf("%s: winner agg must sum %s, got %s", field, want, raw)
		}
		if strings.Contains(string(raw), "winner_entries.effective_amount_cny") {
			t.Fatalf("%s: winner agg must not sum the budget-fallback effective amount: %s", field, raw)
		}
	}
}

func TestAnalyticsTotalProjectsMatchesRootGroupByUniverse(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]int{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 28000, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 23085},
					"dedup_scope": map[string]any{
						"doc_count":      26978,
						"total_projects": map[string]any{"value": 22956},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:     api.PublicQuery{ProcurementCategory: "works"},
		DedupMode: api.PublicDedupModeStage,
	})
	if err != nil {
		t.Fatalf("Analyze failed: %v", err)
	}
	if resp.TotalNotices != 26978 || resp.TotalProjects != 23085 {
		t.Fatalf("expected TotalNotices=26978 TotalProjects=23085 (root group_by parity), got notices=%d projects=%d", resp.TotalNotices, resp.TotalProjects)
	}
}

func TestWave20CountOverfetchSliceAmountStatsPositiveFilterAndProjectCap(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	var lastReq map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			if err := json.NewDecoder(r.Body).Decode(&lastReq); err != nil {
				t.Fatal(err)
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]int{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 50, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 4},
					"dedup_scope": map[string]any{
						"doc_count": 10,
						"amount_stats_scope": map[string]any{
							"amount_stats": map[string]any{
								"count": 4, "min": 100000.0, "max": 500000.0, "avg": 250000.0, "sum": 1000000.0,
							},
						},
						"trend": map[string]any{
							"buckets": []map[string]any{
								{"key_as_string": "2026-12-01T00:00:00Z", "doc_count": 8, "project_count": map[string]any{"value": 7}, "amount_sum": map[string]any{"value": 400000.0}},
							},
						},
					},
					"top_winners": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "C公司", "notices": map[string]any{"doc_count": 2, "project_count": map[string]any{"value": 2}}},
									{"key": "A公司", "notices": map[string]any{"doc_count": 7, "project_count": map[string]any{"value": 6}}},
									{"key": "B公司", "notices": map[string]any{"doc_count": 5, "project_count": map[string]any{"value": 3}}},
								},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		return []api.PublicHit{{Ref: refs[0]}}, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Region: "330000"},
		AmountField: api.PublicAmountAward,
		RankBy:      api.PublicRankByCount,
		TopN:        2,
	})
	if err != nil {
		t.Fatalf("Analyze failed: %v", err)
	}
	dsl, _ := json.Marshal(lastReq)
	if !strings.Contains(string(dsl), `"amount_stats_scope"`) || !strings.Contains(string(dsl), `"gt":0`) {
		t.Fatalf("expected amount_stats_scope with gt:0 range filter in DSL: %s", dsl)
	}
	if !strings.Contains(string(dsl), `"size":50`) {
		t.Fatalf("expected count-mode overfetch size=50 in DSL: %s", dsl)
	}
	if len(resp.TopWinners) != 2 || resp.TopWinners[0].Value != "A公司" || resp.TopWinners[1].Value != "B公司" {
		t.Fatalf("expected sorted+sliced top 2 winners [A公司, B公司], got %+v", resp.TopWinners)
	}
	if resp.TopWinners[0].ProjectCount != 4 {
		t.Fatalf("expected TopWinners[0].ProjectCount clamped to TotalProjects=4, got %d", resp.TopWinners[0].ProjectCount)
	}
	if len(resp.Trend) != 1 || resp.Trend[0].ProjectCount != 4 {
		t.Fatalf("expected Trend[0].ProjectCount clamped to TotalProjects=4, got %+v", resp.Trend)
	}
	if resp.AmountStats.PricedCount != 4 || resp.AmountStats.SumCNY != 1000000.0 {
		t.Fatalf("expected amount_stats_scope parsed cleanly, got %+v", resp.AmountStats)
	}
}

func TestAnalyticsRankByProjectsSortsOverfetchedBucketsInGo(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	var lastReq map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search":
			if err := json.NewDecoder(r.Body).Decode(&lastReq); err != nil {
				t.Fatal(err)
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 50, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 20},
					"dedup_scope": map[string]any{
						"doc_count": 30,
						"top_agencies": map[string]any{
							"buckets": []map[string]any{
								{"key": "机构A", "doc_count": 10, "project_count": map[string]any{"value": 3}, "amount_sum": map[string]any{"value": 500000.0}},
								{"key": "机构B", "doc_count": 7, "project_count": map[string]any{"value": 6}, "amount_sum": map[string]any{"value": 300000.0}},
								{"key": "机构C", "doc_count": 6, "project_count": map[string]any{"value": 6}, "amount_sum": map[string]any{"value": 900000.0}},
							},
						},
					},
					"top_buyers": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "医院A", "notices": map[string]any{"doc_count": 10, "project_count": map[string]any{"value": 3}}, "amount_sum": map[string]any{"value": 500000.0}},
									{"key": "医院B", "notices": map[string]any{"doc_count": 8, "project_count": map[string]any{"value": 7}}, "amount_sum": map[string]any{"value": 200000.0}},
									{"key": "医院C", "notices": map[string]any{"doc_count": 8, "project_count": map[string]any{"value": 7}}, "amount_sum": map[string]any{"value": 600000.0}},
								},
							},
						},
					},
					"top_winners": map[string]any{
						"active": map[string]any{
							"items": map[string]any{
								"buckets": []map[string]any{
									{"key": "中标X", "notices": map[string]any{"doc_count": 9, "project_count": map[string]any{"value": 2}}},
									{"key": "中标Y", "notices": map[string]any{"doc_count": 6, "project_count": map[string]any{"value": 5}}},
									{"key": "中标Z", "notices": map[string]any{"doc_count": 7, "project_count": map[string]any{"value": 5}}},
								},
							},
						},
					},
					"top_candidates": map[string]any{
						"rank1": map[string]any{
							"bidders": map[string]any{
								"buckets": []map[string]any{
									{"key": "候选1", "notices": map[string]any{"doc_count": 8, "project_count": map[string]any{"value": 2}}},
									{"key": "候选2", "notices": map[string]any{"doc_count": 5, "project_count": map[string]any{"value": 4}}, "total_price": map[string]any{"amount_sum": map[string]any{"value": 100000.0}}},
									{"key": "候选3", "notices": map[string]any{"doc_count": 5, "project_count": map[string]any{"value": 4}}, "total_price": map[string]any{"amount_sum": map[string]any{"value": 400000.0}}},
								},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		return []api.PublicHit{{Ref: refs[0]}}, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:  api.PublicQuery{ProcurementCategory: "works"},
		RankBy: api.PublicRankByProjects,
		TopN:   2,
	})
	if err != nil {
		t.Fatalf("Analyze rank_by=projects failed: %v", err)
	}
	if len(resp.TopAgencies) != 2 || resp.TopAgencies[0].Value != "机构B" || resp.TopAgencies[1].Value != "机构C" {
		t.Fatalf("expected TopAgencies sorted by ProjectCount DESC, NoticeCount DESC and sliced to 2, got %+v", resp.TopAgencies)
	}
	if len(resp.TopBuyers) != 2 || resp.TopBuyers[0].Value != "医院C" || resp.TopBuyers[1].Value != "医院B" {
		t.Fatalf("expected TopBuyers tie-broken by AmountSumCNY DESC and sliced to 2, got %+v", resp.TopBuyers)
	}
	if len(resp.TopWinners) != 2 || resp.TopWinners[0].Value != "中标Z" || resp.TopWinners[1].Value != "中标Y" {
		t.Fatalf("expected TopWinners sorted by ProjectCount DESC, NoticeCount DESC and sliced to 2, got %+v", resp.TopWinners)
	}
	if len(resp.TopCandidates) != 2 || resp.TopCandidates[0].Value != "候选3" || resp.TopCandidates[1].Value != "候选2" {
		t.Fatalf("expected TopCandidates tie-broken by AmountSumCNY DESC and sliced to 2, got %+v", resp.TopCandidates)
	}
}

func TestAnalyticsProjectDedupModeNoticeTypeBreakdownParity(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search":
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 120, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 100},
					"dedup_scope": map[string]any{
						"doc_count": 105,
						"amount_stats_scope": map[string]any{
							"amount_stats": map[string]any{"count": 90, "min": 100.0, "max": 5000.0, "avg": 1000.0, "sum": 300000.0},
						},
						"stage_breakdown": map[string]any{
							"buckets": []map[string]any{
								{"key": "awarded", "doc_count": 105, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": 300000.0}},
							},
						},
						"notice_type_breakdown": map[string]any{
							"buckets": []map[string]any{
								{"key": "award", "doc_count": 105, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": 300000.0}},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		return []api.PublicHit{{Ref: refs[0]}}, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:     api.PublicQuery{NoticeType: "award"},
		DedupMode: api.PublicDedupModeProject,
	})
	if err != nil {
		t.Fatalf("Analyze failed: %v", err)
	}
	// M3.2 single-scope convergence: project mode derives total_notices, stage_breakdown, and notice_type_breakdown from dedup_scope.
	if resp.TotalNotices != 105 {
		t.Fatalf("expected TotalNotices=105 (dedup_scope), got %d", resp.TotalNotices)
	}
	if len(resp.NoticeTypeBreakdown) != 1 || resp.NoticeTypeBreakdown[0].AmountSumCNY != resp.AmountStats.SumCNY {
		t.Fatalf("expected project dedup_mode NoticeTypeBreakdown to match AmountStats SumCNY %.2f, got %+v", resp.AmountStats.SumCNY, resp.NoticeTypeBreakdown)
	}
}

func TestPublicAnalyticsM3SingleScopeAndCityExclude(t *testing.T) {
	t.Parallel()

	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	activation := generation + ":1795068000000"

	var captured map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search"):
			captured = nil
			_ = json.NewDecoder(r.Body).Decode(&captured)
			aggsReq, _ := captured["aggs"].(map[string]any)
			dsReq, _ := aggsReq["dedup_scope"].(map[string]any)
			var aggsResp map[string]any
			if dsReq != nil {
				filterMap, _ := dsReq["filter"].(map[string]any)
				termMap, _ := filterMap["term"].(map[string]any)
				role, _ := termMap["dedup_roles"].(string)
				cnt := int64(115)
				sumCNY := 250000.0
				if role == "cluster_rep" {
					cnt = 102
					sumCNY = 200000.0
				}
				aggsResp = map[string]any{
					"total_projects": map[string]any{"value": 100},
					"dedup_scope": map[string]any{
						"doc_count": cnt,
						"amount_stats_scope": map[string]any{
							"amount_stats": map[string]any{"count": cnt, "min": 1000.0, "max": 5000.0, "avg": 2000.0, "sum": sumCNY},
						},
						"notice_type_breakdown": map[string]any{
							"buckets": []map[string]any{{"key": "award", "doc_count": cnt, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": sumCNY}}},
						},
						"stage_breakdown": map[string]any{
							"buckets": []map[string]any{{"key": "awarded", "doc_count": cnt, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": sumCNY}}},
						},
						"trend": map[string]any{
							"buckets": []map[string]any{{"key_as_string": "2026-12-01T00:00:00Z", "doc_count": cnt, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": sumCNY}}},
						},
					},
				}
			} else {
				aggsResp = map[string]any{
					"total_projects": map[string]any{"value": 100},
					"amount_stats_scope": map[string]any{
						"amount_stats": map[string]any{"count": 150, "min": 1000.0, "max": 5000.0, "avg": 2000.0, "sum": 300000.0},
					},
					"notice_type_breakdown": map[string]any{
						"buckets": []map[string]any{{"key": "award", "doc_count": 150, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": 300000.0}}},
					},
					"stage_breakdown": map[string]any{
						"buckets": []map[string]any{{"key": "awarded", "doc_count": 150, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": 300000.0}}},
					},
					"trend": map[string]any{
						"buckets": []map[string]any{{"key_as_string": "2026-12-01T00:00:00Z", "doc_count": 150, "project_count": map[string]any{"value": 100}, "amount_sum": map[string]any{"value": 300000.0}}},
					},
				}
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out":    false,
				"_shards":      map[string]any{"total": 1, "successful": 1, "skipped": 0, "failed": 0},
				"hits":         map[string]any{"total": map[string]any{"value": 150, "relation": "eq"}, "hits": []map[string]any{{"_source": map[string]any{"ref": publicNoticeRef("ntc_01JXYZ00000000000000000001")}}}},
				"aggregations": aggsResp,
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		return []api.PublicHit{{Ref: refs[0]}}, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())

	modeCases := []struct {
		mode    api.PublicDedupMode
		wantTot int64
	}{
		{api.PublicDedupModeAuto, 115},
		{api.PublicDedupModeStage, 115},
		{api.PublicDedupModeProject, 102},
		{api.PublicDedupModeRaw, 150},
	}
	for _, tc := range modeCases {
		mode, wantTot := tc.mode, tc.wantTot
		resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
			Query:     api.PublicQuery{Category: "medical_equipment"},
			DedupMode: mode,
		})
		if err != nil {
			t.Fatalf("Analyze(%s) failed: %v", mode, err)
		}
		if resp.TotalNotices != wantTot {
			t.Fatalf("mode %s expected TotalNotices=%d, got %d", mode, wantTot, resp.TotalNotices)
		}
		if resp.TotalProjects > resp.TotalNotices {
			t.Fatalf("mode %s violated TotalProjects <= TotalNotices: %d > %d", mode, resp.TotalProjects, resp.TotalNotices)
		}
		if len(resp.NoticeTypeBreakdown) == 0 || resp.NoticeTypeBreakdown[0].NoticeCount != resp.TotalNotices ||
			resp.NoticeTypeBreakdown[0].AmountSumCNY != resp.AmountStats.SumCNY {
			t.Fatalf("mode %s notice_type_breakdown mismatch: %+v vs TotalNotices=%d AmountStats=%+v", mode, resp.NoticeTypeBreakdown, resp.TotalNotices, resp.AmountStats)
		}
		if len(resp.StageBreakdown) == 0 || resp.StageBreakdown[0].NoticeCount != resp.TotalNotices ||
			resp.StageBreakdown[0].AmountSumCNY != resp.AmountStats.SumCNY {
			t.Fatalf("mode %s stage_breakdown mismatch: %+v vs TotalNotices=%d AmountStats=%+v", mode, resp.StageBreakdown, resp.TotalNotices, resp.AmountStats)
		}
		if len(resp.Trend) == 0 || resp.Trend[0].NoticeCount != resp.TotalNotices ||
			resp.Trend[0].AmountSumCNY != resp.AmountStats.SumCNY {
			t.Fatalf("mode %s trend mismatch: %+v vs TotalNotices=%d AmountStats=%+v", mode, resp.Trend, resp.TotalNotices, resp.AmountStats)
		}
		aggsMap, _ := captured["aggs"].(map[string]any)
		if _, hasStageScope := aggsMap["stage_scope"]; hasStageScope {
			t.Fatalf("mode %s unexpected stage_scope in DSL", mode)
		}
		if mode != api.PublicDedupModeRaw {
			ds, _ := aggsMap["dedup_scope"].(map[string]any)
			dsAggs, _ := ds["aggs"].(map[string]any)
			topCities, _ := dsAggs["top_cities"].(map[string]any)
			termsSpec, _ := topCities["terms"].(map[string]any)
			if excl, _ := termsSpec["exclude"].(string); !strings.Contains(excl, "[0-9]{2}9000") {
				t.Fatalf("mode %s expected top_cities exclude to contain XX9000 pattern, got %q", mode, excl)
			}
		}
	}

	// Stage-filtered dedup_mode=project uses stage_rep (Analytics -27 fix) and includes top_methods agg.
	if _, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:     api.PublicQuery{Category: "medical_equipment", NoticeType: "tender"},
		DedupMode: api.PublicDedupModeProject,
	}); err != nil {
		t.Fatalf("Analyze(project+notice_type) failed: %v", err)
	}
	aggsStg, _ := captured["aggs"].(map[string]any)
	dsStg, _ := aggsStg["dedup_scope"].(map[string]any)
	dsFilter, _ := dsStg["filter"].(map[string]any)
	dsTerm, _ := dsFilter["term"].(map[string]any)
	if dsTerm["dedup_roles"] != "stage_rep" {
		t.Fatalf("expected stage-filtered project dedup_mode to use stage_rep, got %+v", dsFilter)
	}
	dsAggsStg, _ := dsStg["aggs"].(map[string]any)
	if _, okM := dsAggsStg["top_methods"]; !okM {
		t.Fatalf("expected top_methods aggregation in analytics DSL")
	}
}

func TestAnalyticsPrimaryDedupRoleProjectStagesPlural(t *testing.T) {
	got := analyticsPrimaryDedupRole(
		api.PublicDedupModeProject,
		api.PublicAmountEffective,
		api.PublicQuery{ProjectStages: []string{"awarded"}},
	)
	if got != "stage_rep" {
		t.Fatalf("expected ProjectStages filter to select stage_rep, got %q", got)
	}
	gotUnfiltered := analyticsPrimaryDedupRole(
		api.PublicDedupModeProject,
		api.PublicAmountEffective,
		api.PublicQuery{},
	)
	if gotUnfiltered != "cluster_rep" {
		t.Fatalf("expected unfiltered project mode to select cluster_rep, got %q", gotUnfiltered)
	}
}

func TestW1BrandWinnerFilterAndProjectAmountDedupRole(t *testing.T) {
	filters := winnerActiveFilters(api.PublicDedupModeProject, api.PublicQuery{Brand: "迈瑞"})
	raw, _ := json.Marshal(filters)
	if !strings.Contains(string(raw), `"winner_entries.brands"`) || !strings.Contains(string(raw), `"迈瑞"`) {
		t.Fatalf("expected winner_entries.brands filter for brand query, got %s", raw)
	}
	minBudget := 500000000.0
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, api.PublicAmountBudget, api.PublicQuery{MinBudgetCNY: &minBudget}); got != "stage_rep" {
		t.Fatalf("expected MinBudgetCNY filter to select stage_rep, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, api.PublicAmountEffective, api.PublicQuery{KeywordsAny: []string{"EPC"}}); got != "stage_rep" {
		t.Fatalf("expected KeywordsAny filter to select stage_rep, got %q", got)
	}
}

func TestPublicAnalyticsSetsRequestCacheParam(t *testing.T) {
	const gen = "0123456789abcdef0123456789abcdef"
	var gotAllowPartial, gotRequestCache string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/_alias/mq-public-procurement-current":
			_ = json.NewEncoder(w).Encode(map[string]any{gen: map[string]any{}})
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/_search"):
			gotAllowPartial = r.URL.Query().Get("allow_partial_search_results")
			gotRequestCache = r.URL.Query().Get("request_cache")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 0, "relation": "eq"},
					"hits":  []any{},
				},
				"aggregations": map[string]any{
					"total_projects": map[string]any{"value": 0},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()

	idx, err := NewPublicOpenSearch(server.URL, "procurement", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := idx.analyze(reqctx.With(context.Background(), publicUser()), gen, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Kind: api.PublicNotice},
		AmountField: api.PublicAmountEffective,
		Interval:    api.PublicIntervalMonth,
		RankBy:      api.PublicRankByCount,
		TopN:        10,
	}, "effective_amount_cny"); err != nil {
		t.Fatalf("analyze failed: %v", err)
	}
	if gotAllowPartial != "false" || gotRequestCache != "true" {
		t.Fatalf("want allow_partial_search_results=false request_cache=true, got allow_partial=%q request_cache=%q", gotAllowPartial, gotRequestCache)
	}
}
