package search

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	defaultAnalyticsTopN     = 10
	maxAnalyticsTopN         = 30
	analyticsProbeSize       = minPublicAuthChunk
	maxAnalyticsTrendBuckets = 1000
)

var analyticsChinaTZ = time.FixedZone("CST", 8*3600)

type publicAnalyzer struct {
	index     *PublicOpenSearch
	authority api.PublicAuthority
}

// NewPublicAnalyzer creates a stateless OpenSearch aggregation analyzer protected by PublicAuthority.
func NewPublicAnalyzer(index *PublicOpenSearch, authority api.PublicAuthority) (api.PublicAnalyzer, error) {
	if index == nil || authority == nil {
		return nil, errors.New("search: public analytics requires OpenSearch and an authority")
	}
	return &publicAnalyzer{index: index, authority: authority}, nil
}

func normalizeAnalyticsAmountField(field api.PublicAmountField) (api.PublicAmountField, string, bool) {
	switch api.PublicAmountField(strings.ToLower(strings.TrimSpace(string(field)))) {
	case "", api.PublicAmountEffective:
		return api.PublicAmountEffective, "effective_amount_cny", true
	case api.PublicAmountBudget:
		return api.PublicAmountBudget, "budget_cny", true
	case api.PublicAmountMaxPrice:
		return api.PublicAmountMaxPrice, "max_price_cny", true
	case api.PublicAmountAward:
		return api.PublicAmountAward, "award_amount_cny", true
	case api.PublicAmountCandidateBid:
		return api.PublicAmountCandidateBid, "candidate_rank1_amount_cny", true
	default:
		return "", "", false
	}
}

func normalizeAnalyticsInterval(interval api.PublicAnalyticsInterval) (api.PublicAnalyticsInterval, bool) {
	switch api.PublicAnalyticsInterval(strings.ToLower(strings.TrimSpace(string(interval)))) {
	case "", api.PublicIntervalMonth:
		return api.PublicIntervalMonth, true
	case api.PublicIntervalWeek:
		return api.PublicIntervalWeek, true
	case api.PublicIntervalDay:
		return api.PublicIntervalDay, true
	default:
		return "", false
	}
}

func normalizeAnalyticsRankBy(rankBy api.PublicAnalyticsRankBy) (api.PublicAnalyticsRankBy, bool) {
	switch api.PublicAnalyticsRankBy(strings.ToLower(strings.TrimSpace(string(rankBy)))) {
	case "", api.PublicRankByCount:
		return api.PublicRankByCount, true
	case api.PublicRankByProjects:
		return api.PublicRankByProjects, true
	case api.PublicRankByAmount:
		return api.PublicRankByAmount, true
	default:
		return "", false
	}
}

func normalizeAnalyticsTopN(topN int) (int, bool) {
	if topN == 0 {
		return defaultAnalyticsTopN, true
	}
	if topN < 1 || topN > maxAnalyticsTopN {
		return 0, false
	}
	return topN, true
}

func roundCNY(v float64) (float64, bool) {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0, false
	}
	rounded := math.Round(v*100) / 100
	if rounded < 0 {
		if rounded > -0.01 {
			rounded = 0
		} else {
			return 0, false
		}
	}
	return rounded, true
}

func roundCNYPtr(v *float64) *float64 {
	if v == nil {
		return nil
	}
	rounded, ok := roundCNY(*v)
	if !ok {
		return nil
	}
	return &rounded
}

func analyticsTermsAgg(field string, size int, include, exclude string, rankBy api.PublicAnalyticsRankBy, subAggs map[string]any) map[string]any {
	termsSpec := map[string]any{
		"field": field,
		"size":  size,
	}
	if include != "" {
		termsSpec["include"] = include
	}
	if exclude != "" {
		termsSpec["exclude"] = exclude
	}
	switch rankBy {
	case api.PublicRankByAmount:
		termsSpec["order"] = map[string]string{"amount_sum": "desc"}
		termsSpec["shard_size"] = max(size*4, 100)
	case api.PublicRankByProjects:
		termsSpec["order"] = map[string]string{"project_count": "desc"}
		termsSpec["shard_size"] = max(size*4, 100)
	}
	return map[string]any{
		"terms": termsSpec,
		"aggs":  subAggs,
	}
}

type rawAnalyticsBucket struct {
	Key          string `json:"key"`
	DocCount     int64  `json:"doc_count"`
	ProjectCount *struct {
		Value int64 `json:"value"`
	} `json:"project_count"`
	AmountSum *struct {
		Value *float64 `json:"value"`
	} `json:"amount_sum"`
}

type rawAnalyticsTerms struct {
	Buckets []rawAnalyticsBucket `json:"buckets"`
}

func convertAnalyticsBuckets(raw *rawAnalyticsTerms) []api.PublicAnalyticsBucket {
	if raw == nil || len(raw.Buckets) == 0 {
		return nil
	}
	out := make([]api.PublicAnalyticsBucket, 0, len(raw.Buckets))
	for _, b := range raw.Buckets {
		if strings.TrimSpace(b.Key) == "" || b.DocCount < 0 {
			continue
		}
		var projectCount int64
		if b.ProjectCount != nil && b.ProjectCount.Value > 0 {
			projectCount = b.ProjectCount.Value
		}
		if projectCount > b.DocCount {
			projectCount = b.DocCount
		}
		var amountSum float64
		if b.AmountSum != nil && b.AmountSum.Value != nil {
			if rounded, ok := roundCNY(*b.AmountSum.Value); ok {
				amountSum = rounded
			}
		}
		out = append(out, api.PublicAnalyticsBucket{
			Value:        b.Key,
			NoticeCount:  b.DocCount,
			ProjectCount: projectCount,
			AmountSumCNY: amountSum,
		})
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

type rawCandidateAgg struct {
	Buckets []rawAnalyticsBucket `json:"buckets"`
	Rank1   *struct {
		Bidders *struct {
			Buckets []struct {
				Key     string `json:"key"`
				Notices *struct {
					DocCount     int64 `json:"doc_count"`
					ProjectCount *struct {
						Value int64 `json:"value"`
					} `json:"project_count"`
				} `json:"notices"`
				TotalPrice *struct {
					AmountSum *struct {
						Value *float64 `json:"value"`
					} `json:"amount_sum"`
				} `json:"total_price"`
			} `json:"buckets"`
		} `json:"bidders"`
	} `json:"rank1"`
}

func nestedCandidateRank1Agg(size int, rankBy api.PublicAnalyticsRankBy) map[string]any {
	termsSpec := map[string]any{
		"field": "bid_entries.bidder_name",
		"size":  size,
	}
	switch rankBy {
	case api.PublicRankByAmount:
		termsSpec["order"] = map[string]string{"total_price>amount_sum": "desc"}
		termsSpec["shard_size"] = max(size*4, 100)
	case api.PublicRankByProjects:
		termsSpec["order"] = map[string]string{"notices>project_count": "desc"}
		termsSpec["shard_size"] = max(size*4, 100)
	default:
		termsSpec["order"] = map[string]string{"notices>_count": "desc"}
		termsSpec["shard_size"] = max(size*4, 100)
	}
	return map[string]any{
		"nested": map[string]any{"path": "bid_entries"},
		"aggs": map[string]any{
			"rank1": map[string]any{
				"filter": map[string]any{"term": map[string]any{"bid_entries.rank": 1}},
				"aggs": map[string]any{
					"bidders": map[string]any{
						"terms": termsSpec,
						"aggs": map[string]any{
							"notices": map[string]any{
								"reverse_nested": map[string]any{},
								"aggs": map[string]any{
									"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key"}},
								},
							},
							"total_price": map[string]any{
								"filter": map[string]any{"term": map[string]any{"bid_entries.price_kind": "total"}},
								"aggs": map[string]any{
									"amount_sum": map[string]any{"sum": map[string]any{"field": "bid_entries.price_cny"}},
								},
							},
						},
					},
				},
			},
		},
	}
}

func convertCandidateAnalyticsBuckets(raw *rawCandidateAgg) []api.PublicAnalyticsBucket {
	if raw == nil {
		return nil
	}
	if raw.Rank1 != nil && raw.Rank1.Bidders != nil && len(raw.Rank1.Bidders.Buckets) > 0 {
		out := make([]api.PublicAnalyticsBucket, 0, len(raw.Rank1.Bidders.Buckets))
		for _, b := range raw.Rank1.Bidders.Buckets {
			if strings.TrimSpace(b.Key) == "" || b.Notices == nil || b.Notices.DocCount < 0 {
				continue
			}
			var projectCount int64
			if b.Notices.ProjectCount != nil && b.Notices.ProjectCount.Value > 0 {
				projectCount = b.Notices.ProjectCount.Value
			}
			if projectCount > b.Notices.DocCount {
				projectCount = b.Notices.DocCount
			}
			var amountSum float64
			if b.TotalPrice != nil && b.TotalPrice.AmountSum != nil && b.TotalPrice.AmountSum.Value != nil {
				if rounded, ok := roundCNY(*b.TotalPrice.AmountSum.Value); ok {
					amountSum = rounded
				}
			}
			out = append(out, api.PublicAnalyticsBucket{
				Value:        b.Key,
				NoticeCount:  b.Notices.DocCount,
				ProjectCount: projectCount,
				AmountSumCNY: amountSum,
			})
		}
		if len(out) == 0 {
			return nil
		}
		return out
	}
	if len(raw.Buckets) > 0 {
		return convertAnalyticsBuckets(&rawAnalyticsTerms{Buckets: raw.Buckets})
	}
	return nil
}

func equalSplitSubAggs(amountOSField, arrayField string) map[string]any {
	return map[string]any{
		"amount_sum": map[string]any{
			"sum": map[string]any{
				"script": map[string]any{
					"lang":   "painless",
					"source": "doc[params.amt].size() == 0 ? 0.0 : doc[params.amt].value / Math.max(1, doc[params.arr].size())",
					"params": map[string]any{"amt": amountOSField, "arr": arrayField},
				},
			},
		},
		"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key"}},
	}
}

func (s *PublicOpenSearch) analyze(ctx context.Context, generation string, req api.PublicAnalyticsRequest, amountOSField string, allowedSources ...[]string) (api.PublicAnalyticsResponse, []api.PublicRef, error) {
	subAggs := map[string]any{
		"amount_sum":    map[string]any{"sum": map[string]any{"field": amountOSField}},
		"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key"}},
	}
	aggs := map[string]any{
		"total_projects":        map[string]any{"cardinality": map[string]any{"field": "project_group_key"}},
		"amount_stats":          map[string]any{"stats": map[string]any{"field": amountOSField}},
		"amount_percentiles":    map[string]any{"percentiles": map[string]any{"field": amountOSField, "percents": []int{25, 50, 75, 90}}},
		"top_buyers":            analyticsTermsAgg("buyer.raw", req.TopN, "", "", req.RankBy, subAggs),
		"top_winners":           analyticsTermsAgg("winners.raw", req.TopN, "", "", req.RankBy, equalSplitSubAggs(amountOSField, "winners.raw")),
		"top_candidates":        nestedCandidateRank1Agg(req.TopN, req.RankBy),
		"top_agencies":          analyticsTermsAgg("agency.raw", req.TopN, "", "", req.RankBy, subAggs),
		"top_brands":            analyticsTermsAgg("brands.raw", req.TopN, "", "", req.RankBy, equalSplitSubAggs(amountOSField, "brands.raw")),
		"top_provinces":         analyticsTermsAgg("region", req.TopN, "[0-9]{2}0000", "", req.RankBy, subAggs),
		"top_cities":            analyticsTermsAgg("region", req.TopN, "[0-9]{2}[0-9]{2}00", "[0-9]{2}0000", req.RankBy, subAggs),
		"top_categories":        analyticsTermsAgg("categories", req.TopN, "", "", req.RankBy, subAggs),
		"top_semantic_tags":     analyticsTermsAgg("semantic_tags.raw", req.TopN, "", "", req.RankBy, subAggs),
		"stage_breakdown":       analyticsTermsAgg("project_stage", 16, "", "", req.RankBy, subAggs),
		"notice_type_breakdown": analyticsTermsAgg("notice_type", 24, "", "", req.RankBy, subAggs),
		"trend": map[string]any{
			"date_histogram": map[string]any{
				"field":             "effective_published_at",
				"calendar_interval": string(req.Interval),
				"time_zone":         "+08:00",
				"min_doc_count":     1,
				"format":            "strict_date_optional_time",
			},
			"aggs": subAggs,
		},
	}
	var srcFilter []string
	if len(allowedSources) > 0 {
		srcFilter = allowedSources[0]
	}
	body := map[string]any{
		"size":             analyticsProbeSize,
		"_source":          []string{"ref"},
		"track_total_hits": true,
		"sort": []any{
			map[string]string{"_score": "desc"},
			map[string]any{"effective_published_at": map[string]any{"order": "desc", "missing": "_last"}},
			map[string]string{"key": "asc"},
		},
		"query": map[string]any{"bool": buildPublicBoolQuery(req.Query, true, srcFilter)},
		"aggs":  aggs,
	}

	var result struct {
		TimedOut bool `json:"timed_out"`
		Shards   struct {
			Failed int `json:"failed"`
		} `json:"_shards"`
		Hits *struct {
			Total json.RawMessage `json:"total"`
			Hits  []struct {
				Source struct {
					Ref api.PublicRef `json:"ref"`
				} `json:"_source"`
			} `json:"hits"`
		} `json:"hits"`
		Aggregations *struct {
			TotalProjects *struct {
				Value int64 `json:"value"`
			} `json:"total_projects"`
			AmountStats *struct {
				Count int64    `json:"count"`
				Min   *float64 `json:"min"`
				Max   *float64 `json:"max"`
				Avg   *float64 `json:"avg"`
				Sum   *float64 `json:"sum"`
			} `json:"amount_stats"`
			AmountPercentiles *struct {
				Values map[string]*float64 `json:"values"`
			} `json:"amount_percentiles"`
			TopBuyers           *rawAnalyticsTerms `json:"top_buyers"`
			TopWinners          *rawAnalyticsTerms `json:"top_winners"`
			TopCandidates       *rawCandidateAgg   `json:"top_candidates"`
			TopAgencies         *rawAnalyticsTerms `json:"top_agencies"`
			TopBrands           *rawAnalyticsTerms `json:"top_brands"`
			TopProvinces        *rawAnalyticsTerms `json:"top_provinces"`
			TopCities           *rawAnalyticsTerms `json:"top_cities"`
			TopCategories       *rawAnalyticsTerms `json:"top_categories"`
			TopSemanticTags     *rawAnalyticsTerms `json:"top_semantic_tags"`
			StageBreakdown      *rawAnalyticsTerms `json:"stage_breakdown"`
			NoticeTypeBreakdown *rawAnalyticsTerms `json:"notice_type_breakdown"`
			Trend               *struct {
				Buckets []struct {
					KeyAsString  string `json:"key_as_string"`
					Key          int64  `json:"key"`
					DocCount     int64  `json:"doc_count"`
					ProjectCount *struct {
						Value int64 `json:"value"`
					} `json:"project_count"`
					AmountSum *struct {
						Value *float64 `json:"value"`
					} `json:"amount_sum"`
				} `json:"buckets"`
			} `json:"trend"`
		} `json:"aggregations"`
	}

	_, err := s.call(ctx, http.MethodPost, "/"+s.prefix+generation+"/_search",
		url.Values{"allow_partial_search_results": {"false"}}, body, &result)
	if err != nil {
		return api.PublicAnalyticsResponse{}, nil, err
	}
	if result.TimedOut || result.Shards.Failed != 0 || result.Hits == nil || result.Hits.Hits == nil ||
		len(result.Hits.Hits) > analyticsProbeSize || result.Aggregations == nil {
		return api.PublicAnalyticsResponse{}, nil, errors.New("search: incomplete public analytics response")
	}

	var totalObj struct {
		Value int64 `json:"value"`
	}
	if len(result.Hits.Total) == 0 || json.Unmarshal(result.Hits.Total, &totalObj) != nil || totalObj.Value < 0 ||
		(totalObj.Value > 0 && len(result.Hits.Hits) == 0) {
		return api.PublicAnalyticsResponse{}, nil, errors.New("search: invalid public analytics total hits")
	}

	probeRefs := make([]api.PublicRef, 0, len(result.Hits.Hits))
	seen := make(map[string]bool, len(result.Hits.Hits))
	for _, hit := range result.Hits.Hits {
		ref := hit.Source.Ref
		if !validPublicRef(ref) {
			return api.PublicAnalyticsResponse{}, nil, errors.New("search: invalid public analytics probe reference")
		}
		key := publicKey(ref)
		if seen[key] {
			continue
		}
		seen[key] = true
		probeRefs = append(probeRefs, ref)
	}

	ag := result.Aggregations
	var totalProjects int64
	if ag.TotalProjects != nil && ag.TotalProjects.Value > 0 {
		totalProjects = ag.TotalProjects.Value
	}
	if totalProjects > totalObj.Value {
		totalProjects = totalObj.Value
	}

	var stats api.PublicAmountStats
	if ag.AmountStats != nil && ag.AmountStats.Count > 0 {
		stats.PricedCount = ag.AmountStats.Count
		if ag.AmountStats.Sum != nil {
			if sum, ok := roundCNY(*ag.AmountStats.Sum); ok {
				stats.SumCNY = sum
			}
		}
		stats.AvgCNY = roundCNYPtr(ag.AmountStats.Avg)
		stats.MinCNY = roundCNYPtr(ag.AmountStats.Min)
		stats.MaxCNY = roundCNYPtr(ag.AmountStats.Max)
		if ag.AmountPercentiles != nil && ag.AmountPercentiles.Values != nil {
			stats.P25CNY = roundCNYPtr(ag.AmountPercentiles.Values["25.0"])
			stats.P50CNY = roundCNYPtr(ag.AmountPercentiles.Values["50.0"])
			stats.P75CNY = roundCNYPtr(ag.AmountPercentiles.Values["75.0"])
			stats.P90CNY = roundCNYPtr(ag.AmountPercentiles.Values["90.0"])
		}
	}

	var trend []api.PublicAnalyticsTrendPoint
	if ag.Trend != nil && len(ag.Trend.Buckets) > 0 {
		trend = make([]api.PublicAnalyticsTrendPoint, 0, len(ag.Trend.Buckets))
		for _, b := range ag.Trend.Buckets {
			if b.DocCount < 0 {
				continue
			}
			var ts time.Time
			if b.KeyAsString != "" {
				parsed, perr := time.Parse(time.RFC3339, b.KeyAsString)
				if perr != nil {
					continue
				}
				ts = parsed
			} else {
				ts = time.UnixMilli(b.Key).In(analyticsChinaTZ)
			}
			var projectCount int64
			if b.ProjectCount != nil && b.ProjectCount.Value > 0 {
				projectCount = b.ProjectCount.Value
			}
			if projectCount > b.DocCount {
				projectCount = b.DocCount
			}
			var amountSum float64
			if b.AmountSum != nil && b.AmountSum.Value != nil {
				if rounded, ok := roundCNY(*b.AmountSum.Value); ok {
					amountSum = rounded
				}
			}
			trend = append(trend, api.PublicAnalyticsTrendPoint{
				BucketStart:  ts,
				NoticeCount:  b.DocCount,
				ProjectCount: projectCount,
				AmountSumCNY: amountSum,
			})
		}
		if len(trend) > maxAnalyticsTrendBuckets {
			trend = trend[len(trend)-maxAnalyticsTrendBuckets:]
		}
		if len(trend) == 0 {
			trend = nil
		}
	}

	return api.PublicAnalyticsResponse{
		TotalNotices:        totalObj.Value,
		TotalProjects:       totalProjects,
		AmountField:         req.AmountField,
		Interval:            req.Interval,
		RankBy:              req.RankBy,
		AmountStats:         stats,
		TopBuyers:           convertAnalyticsBuckets(ag.TopBuyers),
		TopWinners:          convertAnalyticsBuckets(ag.TopWinners),
		TopCandidates:       convertCandidateAnalyticsBuckets(ag.TopCandidates),
		TopAgencies:         convertAnalyticsBuckets(ag.TopAgencies),
		TopBrands:           convertAnalyticsBuckets(ag.TopBrands),
		TopProvinces:        convertAnalyticsBuckets(ag.TopProvinces),
		TopCities:           convertAnalyticsBuckets(ag.TopCities),
		TopCategories:       convertAnalyticsBuckets(ag.TopCategories),
		TopSemanticTags:     convertAnalyticsBuckets(ag.TopSemanticTags),
		StageBreakdown:      convertAnalyticsBuckets(ag.StageBreakdown),
		NoticeTypeBreakdown: convertAnalyticsBuckets(ag.NoticeTypeBreakdown),
		Trend:               trend,
	}, probeRefs, nil
}

func (a *publicAnalyzer) Analyze(ctx context.Context, request api.PublicAnalyticsRequest) (api.PublicAnalyticsResponse, error) {
	ctx, cancel := context.WithTimeout(ctx, publicQueryTimeout)
	defer cancel()
	scope, ok := reqctx.From(ctx)
	if !ok || scope.Validate() != nil || scope.Tenant == "" || scope.Purpose == "" ||
		(scope.Principal.Kind != "user" && scope.Principal.Kind != "service") {
		return api.PublicAnalyticsResponse{}, api.ErrPublicDenied
	}

	request.Query = trimPublicQuery(request.Query)
	if request.Query.Kind != "" && request.Query.Kind != api.PublicNotice {
		return api.PublicAnalyticsResponse{}, api.ErrPublicRequest
	}
	amountField, amountOSField, okAmount := normalizeAnalyticsAmountField(request.AmountField)
	interval, okInterval := normalizeAnalyticsInterval(request.Interval)
	rankBy, okRankBy := normalizeAnalyticsRankBy(request.RankBy)
	topN, okTopN := normalizeAnalyticsTopN(request.TopN)
	if !okAmount || !okInterval || !okRankBy || !okTopN || !validPublicQueryFilters(request.Query) {
		return api.PublicAnalyticsResponse{}, api.ErrPublicRequest
	}
	request.Query.Kind = api.PublicNotice
	request.AmountField = amountField
	request.Interval = interval
	request.RankBy = rankBy
	request.TopN = topN

	current, err := a.index.Current(ctx)
	if err != nil {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}
	var allowedSources []string
	if provider, ok := a.authority.(api.PublicSourceScopeProvider); ok {
		allowedSources, err = provider.AllowedPublicSources(ctx)
		if errors.Is(err, api.ErrPublicDenied) {
			return api.PublicAnalyticsResponse{}, api.ErrPublicDenied
		}
		if err != nil {
			return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
		}
		if allowedSources == nil {
			allowedSources = []string{}
		}
	}
	res, probeRefs, err := a.index.analyze(ctx, current.Generation, request, amountOSField, allowedSources)
	if err != nil {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}
	recheck, err := a.index.Current(ctx)
	if err != nil || recheck != current {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}

	verified, err := a.authority.AuthorizePublicSearch(ctx, request.Query, probeRefs)
	if errors.Is(err, api.ErrPublicDenied) {
		return api.PublicAnalyticsResponse{}, api.ErrPublicDenied
	}
	if err != nil || ctx.Err() != nil {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}
	if len(probeRefs) == 0 && len(verified) != 0 {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}
	if res.TotalNotices == 0 || (len(probeRefs) > 0 && len(verified) == 0) {
		// Fail closed when OpenSearch hits exist but none pass current discovery/owner rights.
		return api.PublicAnalyticsResponse{
			IndexedAt:   current.IndexedAt,
			AmountField: request.AmountField,
			Interval:    request.Interval,
			RankBy:      request.RankBy,
		}, nil
	}

	res.IndexedAt = current.IndexedAt
	return res, nil
}
