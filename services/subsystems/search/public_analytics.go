package search

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	defaultAnalyticsTopN       = 10
	maxAnalyticsTopN           = 100
	analyticsProbeSize         = minPublicAuthChunk
	maxAnalyticsTrendBuckets   = 1000
	analyticsPrecisionThresh   = 256
	analyticsMinTermsShardSize = 60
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
	switch strings.ToLower(strings.TrimSpace(string(field))) {
	case "", string(api.PublicAmountEffective), "effective_amount_cny":
		return api.PublicAmountEffective, "effective_amount_cny", true
	case string(api.PublicAmountBudget), "budget_cny":
		return api.PublicAmountBudget, "budget_cny", true
	case string(api.PublicAmountMaxPrice), "max_price_cny":
		return api.PublicAmountMaxPrice, "max_price_cny", true
	case string(api.PublicAmountAward), "award_amount_cny":
		return api.PublicAmountAward, "award_amount_cny", true
	case string(api.PublicAmountCandidateBid), "candidate_rank1_amount_cny":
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

func normalizeAnalyticsDedupMode(mode api.PublicDedupMode) (api.PublicDedupMode, bool) {
	switch api.PublicDedupMode(strings.ToLower(strings.TrimSpace(string(mode)))) {
	case "", api.PublicDedupModeAuto:
		return api.PublicDedupModeAuto, true
	case api.PublicDedupModeProject:
		return api.PublicDedupModeProject, true
	case api.PublicDedupModeStage:
		return api.PublicDedupModeStage, true
	case api.PublicDedupModeRaw:
		return api.PublicDedupModeRaw, true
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
		termsSpec["shard_size"] = max(size*2, analyticsMinTermsShardSize)
	case api.PublicRankByProjects:
		// Use breadth_first pruning with bounded over-fetch and sort by project_count in Go
		// to avoid depth_first HLL state explosion across tens of thousands of entity terms.
		fetchSize := nestedEntityFetchSize(size, rankBy)
		termsSpec["size"] = fetchSize
		termsSpec["collect_mode"] = "breadth_first"
		termsSpec["shard_size"] = max(fetchSize*2, analyticsMinTermsShardSize)
	default:
		termsSpec["collect_mode"] = "breadth_first"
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

func convertAnalyticsBuckets(raw *rawAnalyticsTerms, maxProjects ...int64) []api.PublicAnalyticsBucket {
	if raw == nil || len(raw.Buckets) == 0 {
		return nil
	}
	var totalProjCap int64
	if len(maxProjects) > 0 {
		totalProjCap = maxProjects[0]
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
		if totalProjCap > 0 && projectCount > totalProjCap {
			projectCount = totalProjCap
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

func sortBucketsByNoticeCount(out []api.PublicAnalyticsBucket) {
	sort.Slice(out, func(i, j int) bool {
		if out[i].NoticeCount != out[j].NoticeCount {
			return out[i].NoticeCount > out[j].NoticeCount
		}
		if out[i].ProjectCount != out[j].ProjectCount {
			return out[i].ProjectCount > out[j].ProjectCount
		}
		return out[i].Value < out[j].Value
	})
}

func sortBucketsByProjectCount(out []api.PublicAnalyticsBucket) {
	sort.Slice(out, func(i, j int) bool {
		if out[i].ProjectCount != out[j].ProjectCount {
			return out[i].ProjectCount > out[j].ProjectCount
		}
		if out[i].NoticeCount != out[j].NoticeCount {
			return out[i].NoticeCount > out[j].NoticeCount
		}
		if out[i].AmountSumCNY != out[j].AmountSumCNY {
			return out[i].AmountSumCNY > out[j].AmountSumCNY
		}
		return out[i].Value < out[j].Value
	})
}

func finalizeAnalyticsBuckets(out []api.PublicAnalyticsBucket, rankBy api.PublicAnalyticsRankBy, limit int) []api.PublicAnalyticsBucket {
	if len(out) == 0 {
		return out
	}
	if rankBy == api.PublicRankByProjects {
		sortBucketsByProjectCount(out)
	}
	if limit > 0 && len(out) > limit {
		out = out[:limit]
	}
	return out
}

func nestedEntityFetchSize(size int, rankBy api.PublicAnalyticsRankBy) int {
	if rankBy == api.PublicRankByAmount {
		return size
	}
	return min(max(size*4, 50), 200)
}

func nestedCandidateRank1Agg(size int, rankBy api.PublicAnalyticsRankBy) map[string]any {
	fetchSize := nestedEntityFetchSize(size, rankBy)
	termsSpec := map[string]any{
		"field": "bid_entries.bidder_name",
		"size":  fetchSize,
	}
	switch rankBy {
	case api.PublicRankByAmount:
		termsSpec["order"] = map[string]string{"total_price>amount_sum": "desc"}
		termsSpec["shard_size"] = max(size*2, analyticsMinTermsShardSize)
	default:
		termsSpec["collect_mode"] = "breadth_first"
		termsSpec["shard_size"] = max(fetchSize*2, analyticsMinTermsShardSize)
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
									"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": analyticsPrecisionThresh}},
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

func convertCandidateAnalyticsBuckets(raw *rawCandidateAgg, rankBy api.PublicAnalyticsRankBy, caps ...int64) []api.PublicAnalyticsBucket {
	if raw == nil {
		return nil
	}
	var limit int
	var totalProjects int64
	if len(caps) > 0 {
		limit = int(caps[0])
	}
	if len(caps) > 1 {
		totalProjects = caps[1]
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
			if totalProjects > 0 && projectCount > totalProjects {
				projectCount = totalProjects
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
		if rankBy == api.PublicRankByCount {
			sortBucketsByNoticeCount(out)
		} else if rankBy == api.PublicRankByProjects {
			sortBucketsByProjectCount(out)
		}
		if limit > 0 && len(out) > limit {
			out = out[:limit]
		}
		return out
	}
	if len(raw.Buckets) > 0 {
		out := convertAnalyticsBuckets(&rawAnalyticsTerms{Buckets: raw.Buckets}, totalProjects)
		if rankBy == api.PublicRankByCount {
			sortBucketsByNoticeCount(out)
		} else if rankBy == api.PublicRankByProjects {
			sortBucketsByProjectCount(out)
		}
		if limit > 0 && len(out) > limit {
			out = out[:limit]
		}
		return out
	}
	return nil
}

type rawNestedTermsAgg struct {
	Active *struct {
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
	} `json:"active"`
}

type rawBrandNestedTermsAgg struct {
	Active *struct {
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
				AttributionBasis *struct {
					Buckets []struct {
						Key      string `json:"key"`
						DocCount int64  `json:"doc_count"`
					} `json:"buckets"`
				} `json:"attribution_basis"`
			} `json:"buckets"`
		} `json:"items"`
	} `json:"active"`
}

func nestedActiveFilter(filters []any) map[string]any {
	if len(filters) == 0 {
		return map[string]any{"match_all": map[string]any{}}
	}
	if len(filters) == 1 {
		if m, ok := filters[0].(map[string]any); ok {
			return m
		}
	}
	return map[string]any{"bool": map[string]any{"filter": filters}}
}

func buildNestedEntityAgg(path, termField, sumField string, filters []any, size int, rankBy api.PublicAnalyticsRankBy) map[string]any {
	fetchSize := nestedEntityFetchSize(size, rankBy)
	termsSpec := map[string]any{
		"field": termField,
		"size":  fetchSize,
	}
	switch rankBy {
	case api.PublicRankByAmount:
		termsSpec["order"] = map[string]string{"amount_sum": "desc"}
		termsSpec["shard_size"] = max(size*2, analyticsMinTermsShardSize)
	default:
		termsSpec["collect_mode"] = "breadth_first"
		termsSpec["shard_size"] = max(fetchSize*2, analyticsMinTermsShardSize)
	}
	itemAggs := map[string]any{
		"notices": map[string]any{
			"reverse_nested": map[string]any{},
			"aggs": map[string]any{
				"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": analyticsPrecisionThresh}},
			},
		},
		"amount_sum": map[string]any{"sum": map[string]any{"field": sumField}},
	}
	if path == "brand_entries" {
		itemAggs["attribution_basis"] = map[string]any{
			"terms": map[string]any{"field": "brand_entries.attribution_basis", "size": 8},
		}
	}
	return map[string]any{
		"nested": map[string]any{"path": path},
		"aggs": map[string]any{
			"active": map[string]any{
				"filter": nestedActiveFilter(filters),
				"aggs": map[string]any{
					"items": map[string]any{
						"terms": termsSpec,
						"aggs":  itemAggs,
					},
				},
			},
		},
	}
}

func convertNestedAnalyticsBuckets(raw *rawNestedTermsAgg, rankBy api.PublicAnalyticsRankBy, caps ...int64) []api.PublicAnalyticsBucket {
	if raw == nil || raw.Active == nil || raw.Active.Items == nil || len(raw.Active.Items.Buckets) == 0 {
		return nil
	}
	var limit int
	var totalProjects int64
	if len(caps) > 0 {
		limit = int(caps[0])
	}
	if len(caps) > 1 {
		totalProjects = caps[1]
	}
	out := make([]api.PublicAnalyticsBucket, 0, len(raw.Active.Items.Buckets))
	for _, b := range raw.Active.Items.Buckets {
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
		if totalProjects > 0 && projectCount > totalProjects {
			projectCount = totalProjects
		}
		var amountSum float64
		if b.AmountSum != nil && b.AmountSum.Value != nil {
			if rounded, ok := roundCNY(*b.AmountSum.Value); ok {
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
	if rankBy == api.PublicRankByCount {
		sortBucketsByNoticeCount(out)
	} else if rankBy == api.PublicRankByProjects {
		sortBucketsByProjectCount(out)
	}
	if limit > 0 && len(out) > limit {
		out = out[:limit]
	}
	return out
}

func convertBrandNestedAnalyticsBuckets(raw *rawBrandNestedTermsAgg, rankBy api.PublicAnalyticsRankBy, caps ...int64) []api.PublicAnalyticsBucket {
	if raw == nil || raw.Active == nil || raw.Active.Items == nil || len(raw.Active.Items.Buckets) == 0 {
		return nil
	}
	var limit int
	var totalProjects int64
	if len(caps) > 0 {
		limit = int(caps[0])
	}
	if len(caps) > 1 {
		totalProjects = caps[1]
	}
	out := make([]api.PublicAnalyticsBucket, 0, len(raw.Active.Items.Buckets))
	for _, b := range raw.Active.Items.Buckets {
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
		if totalProjects > 0 && projectCount > totalProjects {
			projectCount = totalProjects
		}
		var amountSum float64
		if b.AmountSum != nil && b.AmountSum.Value != nil {
			if rounded, ok := roundCNY(*b.AmountSum.Value); ok {
				amountSum = rounded
			}
		}
		var mix map[string]int64
		if b.AttributionBasis != nil && len(b.AttributionBasis.Buckets) > 0 {
			mix = make(map[string]int64, len(b.AttributionBasis.Buckets))
			for _, ab := range b.AttributionBasis.Buckets {
				if ab.Key != "" && ab.DocCount > 0 {
					mix[ab.Key] = ab.DocCount
				}
			}
			if len(mix) == 0 {
				mix = nil
			}
		}
		out = append(out, api.PublicAnalyticsBucket{
			Value:               b.Key,
			NoticeCount:         b.Notices.DocCount,
			ProjectCount:        projectCount,
			AmountSumCNY:        amountSum,
			AttributionBasisMix: mix,
		})
	}
	if len(out) == 0 {
		return nil
	}
	if rankBy == api.PublicRankByCount {
		sortBucketsByNoticeCount(out)
	} else if rankBy == api.PublicRankByProjects {
		sortBucketsByProjectCount(out)
	}
	if limit > 0 && len(out) > limit {
		out = out[:limit]
	}
	return out
}

func winnerActiveFilters(mode api.PublicDedupMode, query api.PublicQuery) []any {
	var filters []any
	switch mode {
	case api.PublicDedupModeRaw:
	case api.PublicDedupModeStage:
		filters = append(filters, term("winner_entries.is_stage_active", true))
	case api.PublicDedupModeProject:
		if query.NoticeType != "" || len(query.NoticeTypes) == 1 {
			filters = append(filters, term("winner_entries.is_stage_active", true))
		} else {
			filters = append(filters, term("winner_entries.is_project_active", true))
		}
	default:
		if query.NoticeType != "" || len(query.NoticeTypes) > 0 {
			filters = append(filters, term("winner_entries.is_stage_active", true))
		} else {
			filters = append(filters, term("winner_entries.is_project_active", true))
		}
	}
	if query.ConsortiumRole != "" {
		filters = append(filters, term("winner_entries.consortium_role", query.ConsortiumRole))
	}
	if brandVals := mergeSingleAndPlural(query.Brand, query.Brands); len(brandVals) > 0 {
		var aliasSet []string
		seen := make(map[string]bool)
		for _, bv := range brandVals {
			for _, isMed := range []bool{false, true} {
				for _, al := range ExpandBrandAliases(bv, isMed) {
					if !seen[al] {
						seen[al] = true
						aliasSet = append(aliasSet, al)
					}
				}
			}
		}
		if len(aliasSet) > 0 {
			filters = append(filters, map[string]any{"terms": map[string]any{"winner_entries.brands": aliasSet}})
		}
	}
	return filters
}

func nestedWinnerAgg(size int, amountField api.PublicAmountField, mode api.PublicDedupMode, query api.PublicQuery, rankBy api.PublicAnalyticsRankBy) map[string]any {
	// Winners are ranked by the award value attributed to them: dom_award_lines.pro_rata_amount_cny,
	// i.e. the full lot for solo wins and the member share for consortium wins (organization
	// statistics expose the same split as solo + consortium_award_pro_rata_cny). Removing the
	// redundant winner_entries.effective_amount_cny field reduces nested index overhead and ensures
	// winner rankings can never mix in budget fallbacks.
	sumField := "winner_entries.pro_rata_amount_cny"
	switch amountField {
	case api.PublicAmountBudget:
		sumField = "winner_entries.budget_cny"
	case api.PublicAmountMaxPrice:
		sumField = "winner_entries.max_price_cny"
	}
	return buildNestedEntityAgg("winner_entries", "winner_entries.winner_name.raw", sumField, winnerActiveFilters(mode, query), size, rankBy)
}

func nestedBuyerOrBrandAgg(size int, path, termField, amountOSField string, amountField api.PublicAmountField, mode api.PublicDedupMode, query api.PublicQuery, rankBy api.PublicAnalyticsRankBy) map[string]any {
	var filters []any
	switch mode {
	case api.PublicDedupModeRaw:
	case api.PublicDedupModeStage:
		filters = append(filters, term(path+".is_stage_active", true))
	case api.PublicDedupModeProject:
		if query.NoticeType != "" || len(query.NoticeTypes) == 1 {
			filters = append(filters, term(path+".is_stage_active", true))
		} else {
			filters = append(filters, term(path+".is_project_active", true))
		}
	default:
		if query.NoticeType != "" || len(query.NoticeTypes) > 0 || amountField == api.PublicAmountCandidateBid {
			filters = append(filters, term(path+".is_stage_active", true))
		} else if amountField == api.PublicAmountBudget || amountField == api.PublicAmountMaxPrice {
			filters = append(filters, term(path+".is_budget_active", true))
		} else {
			filters = append(filters, term(path+".is_project_active", true))
		}
	}
	return buildNestedEntityAgg(path, termField, path+"."+amountOSField, filters, size, rankBy)
}

func analyticsPrimaryDedupRole(mode api.PublicDedupMode, _ api.PublicAmountField, q api.PublicQuery) string {
	switch mode {
	case api.PublicDedupModeProject:
		if q.NoticeType != "" || len(q.NoticeTypes) > 0 || q.ProjectStage != "" || len(q.ProjectStages) > 0 ||
			q.AuthorizationRequired != nil || q.ConsortiumAllowed != nil || q.SMEReserved != nil ||
			q.From != nil || q.Before != nil ||
			q.MinBudgetCNY != nil || q.MaxBudgetCNY != nil ||
			q.MinMaxPriceCNY != nil || q.MaxMaxPriceCNY != nil ||
			q.MinAwardCNY != nil || q.MaxAwardCNY != nil ||
			q.MinAmountCNY != nil || q.MaxAmountCNY != nil ||
			q.Text != "" || len(q.KeywordsAny) > 0 || len(q.KeywordsAll) > 0 || len(q.TitleKeywords) > 0 ||
			len(q.ExcludeCategories) > 0 || len(q.ExcludeMethods) > 0 || len(q.ExcludeProjectStages) > 0 ||
			len(q.ExcludeKeywords) > 0 || (q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved) {
			return "stage_rep"
		}
		return "cluster_rep"
	default:
		return "stage_rep"
	}
}

type rawAnalyticsTrend struct {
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
}

type rawAnalyticsAmountStats struct {
	Count int64    `json:"count"`
	Min   *float64 `json:"min"`
	Max   *float64 `json:"max"`
	Avg   *float64 `json:"avg"`
	Sum   *float64 `json:"sum"`
}

type rawAnalyticsPercentiles struct {
	Values map[string]*float64 `json:"values"`
}

type rawAmountStatsScope struct {
	AmountStats       *rawAnalyticsAmountStats `json:"amount_stats"`
	AmountPercentiles *rawAnalyticsPercentiles `json:"amount_percentiles"`
}

type rawAnalyticsScope struct {
	DocCount            int64 `json:"doc_count"`
	TotalProjects       *struct {
		Value int64 `json:"value"`
	} `json:"total_projects"`
	AmountStatsScope    *rawAmountStatsScope     `json:"amount_stats_scope"`
	AmountStats         *rawAnalyticsAmountStats `json:"amount_stats"`
	AmountPercentiles   *rawAnalyticsPercentiles `json:"amount_percentiles"`
	TopBuyers           *rawNestedTermsAgg       `json:"top_buyers"`
	TopWinners          *rawNestedTermsAgg       `json:"top_winners"`
	TopCandidates       *rawCandidateAgg         `json:"top_candidates"`
	TopAgencies         *rawAnalyticsTerms       `json:"top_agencies"`
	TopBrands           *rawBrandNestedTermsAgg  `json:"top_brands"`
	TopProvinces        *rawAnalyticsTerms       `json:"top_provinces"`
	TopCities           *rawAnalyticsTerms       `json:"top_cities"`
	TopCategories       *rawAnalyticsTerms       `json:"top_categories"`
	TopSemanticTags     *rawAnalyticsTerms       `json:"top_semantic_tags"`
	StageBreakdown      *rawAnalyticsTerms       `json:"stage_breakdown"`
	NoticeTypeBreakdown *rawAnalyticsTerms       `json:"notice_type_breakdown"`
	TopMethods          *rawAnalyticsTerms       `json:"top_methods"`
	Trend               *rawAnalyticsTrend       `json:"trend"`
}

func dedupScopeAmountOSField(dedupMode api.PublicDedupMode, amountField api.PublicAmountField, query api.PublicQuery, amountOSField string) string {
	singleStageFilter := query.NoticeType != "" || len(query.NoticeTypes) == 1
	useActive := (dedupMode == api.PublicDedupModeProject && !singleStageFilter) ||
		(dedupMode == api.PublicDedupModeAuto && query.NoticeType == "" && len(query.NoticeTypes) == 0 && amountField != api.PublicAmountCandidateBid)
	if !useActive {
		return amountOSField
	}
	switch amountOSField {
	case "award_amount_cny":
		return "active_award_amount_cny"
	case "effective_amount_cny":
		return "active_effective_amount_cny"
	case "budget_cny":
		return "active_budget_cny"
	case "max_price_cny":
		return "active_max_price_cny"
	default:
		return amountOSField
	}
}

func (s *PublicOpenSearch) analyze(ctx context.Context, generation string, req api.PublicAnalyticsRequest, amountOSField string, allowedSources ...[]string) (api.PublicAnalyticsResponse, []api.PublicRef, error) {
	dedupMode, _ := normalizeAnalyticsDedupMode(req.DedupMode)
	primaryRole := analyticsPrimaryDedupRole(dedupMode, req.AmountField, req.Query)
	dedupAmountOSField := dedupScopeAmountOSField(dedupMode, req.AmountField, req.Query, amountOSField)
	buildTermsAndTrend := func(amtField string) (map[string]any, map[string]any) {
		sa := map[string]any{
			"amount_sum":    map[string]any{"sum": map[string]any{"field": amtField}},
			"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": analyticsPrecisionThresh}},
		}
		rangeSpec := map[string]any{"gt": 0.0}
		var minBound, maxBound *float64
		switch req.AmountField {
		case api.PublicAmountBudget:
			minBound, maxBound = req.Query.MinBudgetCNY, req.Query.MaxBudgetCNY
		case api.PublicAmountMaxPrice:
			minBound, maxBound = req.Query.MinMaxPriceCNY, req.Query.MaxMaxPriceCNY
		case api.PublicAmountAward:
			minBound, maxBound = req.Query.MinAwardCNY, req.Query.MaxAwardCNY
		default:
			minBound, maxBound = req.Query.MinAmountCNY, req.Query.MaxAmountCNY
		}
		if minBound != nil && *minBound > 0 {
			rangeSpec["gte"] = *minBound
			delete(rangeSpec, "gt")
		}
		if maxBound != nil && *maxBound > 0 {
			rangeSpec["lte"] = *maxBound
		}
		aggsMap := map[string]any{
			"amount_stats_scope": map[string]any{
				"filter": map[string]any{"range": map[string]any{amtField: rangeSpec}},
				"aggs": map[string]any{
					"amount_stats":       map[string]any{"stats": map[string]any{"field": amtField}},
					"amount_percentiles": map[string]any{"percentiles": map[string]any{"field": amtField, "percents": []int{25, 50, 75, 90}}},
				},
			},
			"top_agencies":       analyticsTermsAgg("agency.raw", req.TopN, "", "", req.RankBy, sa),
			"top_provinces":      analyticsTermsAgg("region", req.TopN, "[0-9]{2}0000", "", req.RankBy, sa),
			"top_cities":         analyticsTermsAgg("region", req.TopN, "[0-9]{2}[0-9]{2}00", regionCityExcludePattern, req.RankBy, sa),
			"top_categories":     analyticsTermsAgg("categories", req.TopN, "", "", req.RankBy, sa),
			"top_semantic_tags":  analyticsTermsAgg("semantic_tags.raw", req.TopN, "", "", req.RankBy, sa),
			"top_methods":        analyticsTermsAgg("method", req.TopN, "", "", req.RankBy, sa),
			"stage_breakdown":    analyticsTermsAgg("project_stage", 16, "", "", req.RankBy, sa),
			"trend": map[string]any{
				"date_histogram": map[string]any{
					"field":             "effective_published_at",
					"calendar_interval": string(req.Interval),
					"time_zone":         "+08:00",
					"min_doc_count":     1,
					"format":            "strict_date_optional_time",
				},
				"aggs": sa,
			},
		}
		return sa, aggsMap
	}
	dedupSubAggs, dedupAggs := buildTermsAndTrend(dedupAmountOSField)
	topWinnersAgg := nestedWinnerAgg(req.TopN, req.AmountField, dedupMode, req.Query, req.RankBy)
	topBuyersAgg := nestedBuyerOrBrandAgg(req.TopN, "buyer_entities", "buyer_entities.buyer_name.raw", amountOSField, req.AmountField, dedupMode, req.Query, req.RankBy)
	topBrandsAgg := nestedBuyerOrBrandAgg(req.TopN, "brand_entries", "brand_entries.brand", amountOSField, req.AmountField, dedupMode, req.Query, req.RankBy)
	topCandidatesAgg := nestedCandidateRank1Agg(req.TopN, req.RankBy)

	aggs := map[string]any{
		"total_projects": map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": 40000}},
		"top_winners":    topWinnersAgg,
		"top_buyers":     topBuyersAgg,
		"top_brands":     topBrandsAgg,
	}
	addCoverageAggs(aggs, true, winnerActiveFilters(dedupMode, req.Query))
	if dedupMode == api.PublicDedupModeRaw {
		for k, v := range dedupAggs {
			aggs[k] = v
		}
		aggs["top_candidates"] = topCandidatesAgg
		aggs["notice_type_breakdown"] = analyticsTermsAgg("notice_type", 24, "", "", req.RankBy, dedupSubAggs)
	} else {
		dedupAggs["top_candidates"] = topCandidatesAgg
		dedupAggs["notice_type_breakdown"] = analyticsTermsAgg("notice_type", 24, "", "", req.RankBy, dedupSubAggs)
		aggs["dedup_scope"] = map[string]any{
			"filter": map[string]any{"term": map[string]any{"dedup_roles": primaryRole}},
			"aggs":   dedupAggs,
		}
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
		"query": map[string]any{"bool": buildPublicBoolQueryForScope(req.Query, true, dedupMode != api.PublicDedupModeRaw, srcFilter)},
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
			DedupScope *rawAnalyticsScope `json:"dedup_scope"`
			rawAnalyticsScope
			rawCoverageAggs
		} `json:"aggregations"`
	}

	params := url.Values{
		"allow_partial_search_results": {"false"},
		"request_cache":                {"true"},
	}
	_, err := s.call(ctx, http.MethodPost, "/"+s.prefix+generation+"/_search",
		params, body, &result)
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
	dedupScope := &ag.rawAnalyticsScope
	if dedupMode != api.PublicDedupModeRaw && ag.DedupScope != nil {
		dedupScope = ag.DedupScope
	}

	totalNotices := totalObj.Value
	if dedupMode != api.PublicDedupModeRaw && ag.DedupScope != nil && (ag.DedupScope.DocCount > 0 || totalObj.Value == 0) {
		totalNotices = ag.DedupScope.DocCount
	}

	var totalProjects int64
	if ag.TotalProjects != nil && ag.TotalProjects.Value > 0 {
		totalProjects = ag.TotalProjects.Value
	} else if dedupMode != api.PublicDedupModeRaw && ag.DedupScope != nil && ag.DedupScope.TotalProjects != nil && ag.DedupScope.TotalProjects.Value > 0 {
		totalProjects = ag.DedupScope.TotalProjects.Value
	}
	if totalProjects > totalNotices {
		totalProjects = totalNotices
	}

	var amountStatsRaw *rawAnalyticsAmountStats
	if dedupScope.AmountStatsScope != nil && dedupScope.AmountStatsScope.AmountStats != nil {
		amountStatsRaw = dedupScope.AmountStatsScope.AmountStats
	} else if dedupScope.AmountStats != nil {
		amountStatsRaw = dedupScope.AmountStats
	} else if ag.AmountStatsScope != nil && ag.AmountStatsScope.AmountStats != nil {
		amountStatsRaw = ag.AmountStatsScope.AmountStats
	} else {
		amountStatsRaw = ag.AmountStats
	}
	var amountPercentilesRaw *rawAnalyticsPercentiles
	if dedupScope.AmountStatsScope != nil && dedupScope.AmountStatsScope.AmountPercentiles != nil {
		amountPercentilesRaw = dedupScope.AmountStatsScope.AmountPercentiles
	} else if dedupScope.AmountPercentiles != nil {
		amountPercentilesRaw = dedupScope.AmountPercentiles
	} else if ag.AmountStatsScope != nil && ag.AmountStatsScope.AmountPercentiles != nil {
		amountPercentilesRaw = ag.AmountStatsScope.AmountPercentiles
	} else {
		amountPercentilesRaw = ag.AmountPercentiles
	}
	var stats api.PublicAmountStats
	if amountStatsRaw != nil && amountStatsRaw.Count > 0 {
		stats.PricedCount = amountStatsRaw.Count
		if amountStatsRaw.Sum != nil {
			if sum, ok := roundCNY(*amountStatsRaw.Sum); ok {
				stats.SumCNY = sum
			}
		}
		stats.AvgCNY = roundCNYPtr(amountStatsRaw.Avg)
		stats.MinCNY = roundCNYPtr(amountStatsRaw.Min)
		stats.MaxCNY = roundCNYPtr(amountStatsRaw.Max)
		if amountPercentilesRaw != nil && amountPercentilesRaw.Values != nil {
			stats.P25CNY = roundCNYPtr(amountPercentilesRaw.Values["25.0"])
			stats.P50CNY = roundCNYPtr(amountPercentilesRaw.Values["50.0"])
			stats.P75CNY = roundCNYPtr(amountPercentilesRaw.Values["75.0"])
			stats.P90CNY = roundCNYPtr(amountPercentilesRaw.Values["90.0"])
		}
	}

	trendRaw := dedupScope.Trend
	if trendRaw == nil {
		trendRaw = ag.Trend
	}
	var trend []api.PublicAnalyticsTrendPoint
	if trendRaw != nil && len(trendRaw.Buckets) > 0 {
		trend = make([]api.PublicAnalyticsTrendPoint, 0, len(trendRaw.Buckets))
		for _, b := range trendRaw.Buckets {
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
			if totalProjects > 0 && projectCount > totalProjects {
				projectCount = totalProjects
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

	pickTerms := func(primary, fallback *rawAnalyticsTerms) *rawAnalyticsTerms {
		if primary != nil {
			return primary
		}
		return fallback
	}
	pickCandidates := func() *rawCandidateAgg {
		if dedupMode != api.PublicDedupModeRaw && dedupScope.TopCandidates != nil {
			return dedupScope.TopCandidates
		}
		return ag.TopCandidates
	}

	stageBreakdownAgg := dedupScope.StageBreakdown
	ntBreakdownAgg := dedupScope.NoticeTypeBreakdown
	topWinners := convertNestedAnalyticsBuckets(ag.TopWinners, req.RankBy, int64(req.TopN), totalProjects)
	if req.AmountField == api.PublicAmountCandidateBid {
		// Winners do not carry candidate_bid amounts; zero out AmountSumCNY so award pro-rata is never mislabeled as candidate_bid.
		for i := range topWinners {
			topWinners[i].AmountSumCNY = 0
		}
		if req.RankBy == api.PublicRankByAmount {
			sortBucketsByProjectCount(topWinners)
		}
	}

	return api.PublicAnalyticsResponse{
		TotalNotices:        totalNotices,
		TotalProjects:       totalProjects,
		AmountField:         req.AmountField,
		Interval:            req.Interval,
		RankBy:              req.RankBy,
		DedupMode:           dedupMode,
		AmountStats:         stats,
		CoverageContext:     buildBaseCoverageContext(PublicPublication{Generation: generation}, srcFilter, parseCovDate(ag.CovMinPub), parseCovDate(ag.CovMaxPub), parseCovSourceCount(&ag.rawCoverageAggs), ag.CovAlloc),
		TopBuyers:           convertNestedAnalyticsBuckets(ag.TopBuyers, req.RankBy, int64(req.TopN), totalProjects),
		TopWinners:          topWinners,
		TopCandidates:       convertCandidateAnalyticsBuckets(pickCandidates(), req.RankBy, int64(req.TopN), totalProjects),
		TopAgencies:         finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopAgencies, ag.TopAgencies), totalProjects), req.RankBy, req.TopN),
		TopBrands:            convertBrandNestedAnalyticsBuckets(ag.TopBrands, req.RankBy, int64(req.TopN), totalProjects),
		TopBrandsMethodology: func() string {
			if ag.TopBrands != nil && ag.TopBrands.Active != nil && ag.TopBrands.Active.Items != nil && len(ag.TopBrands.Active.Items.Buckets) > 0 {
				return "notice_brand_allocation_3tier"
			}
			return ""
		}(),
		TopProvinces:        finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopProvinces, ag.TopProvinces), totalProjects), req.RankBy, req.TopN),
		TopCities:           finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopCities, ag.TopCities), totalProjects), req.RankBy, req.TopN),
		TopCategories:       finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopCategories, ag.TopCategories), totalProjects), req.RankBy, req.TopN),
		TopSemanticTags:     finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopSemanticTags, ag.TopSemanticTags), totalProjects), req.RankBy, req.TopN),
		StageBreakdown:      finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(stageBreakdownAgg, ag.StageBreakdown), totalProjects), req.RankBy, 16),
		NoticeTypeBreakdown: finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(ntBreakdownAgg, ag.NoticeTypeBreakdown), totalProjects), req.RankBy, 24),
		TopMethods:          finalizeAnalyticsBuckets(convertAnalyticsBuckets(pickTerms(dedupScope.TopMethods, ag.TopMethods), totalProjects), req.RankBy, req.TopN),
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
	dedupMode, okDedupMode := normalizeAnalyticsDedupMode(request.DedupMode)
	topN, okTopN := normalizeAnalyticsTopN(request.TopN)
	if !okAmount || !okInterval || !okRankBy || !okDedupMode || !okTopN || !validPublicQueryFilters(request.Query) {
		return api.PublicAnalyticsResponse{}, api.ErrPublicRequest
	}
	request.Query.Kind = api.PublicNotice
	request.AmountField = amountField
	request.Interval = interval
	request.RankBy = rankBy
	request.DedupMode = dedupMode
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
	if err != nil || recheck.Generation != current.Generation || recheck.Activation != current.Activation {
		return api.PublicAnalyticsResponse{}, api.ErrPublicUnavailable
	}
	current.IndexedAt = a.index.CachedIndexedAt(current)

	var verified []api.PublicHit
	detailedAuth := false
	rightsDeniedOrStale := false
	if detailed, ok := a.authority.(api.PublicDetailedAuthority); ok {
		detailedAuth = true
		var batch api.PublicSearchAuthBatch
		batch, err = detailed.AuthorizePublicSearchDetailed(ctx, request.Query, probeRefs)
		verified = batch.Hits
		rightsDeniedOrStale = batch.RightsDeniedOrStale
	} else {
		verified, err = a.authority.AuthorizePublicSearch(ctx, request.Query, probeRefs)
	}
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
		cov := buildBaseCoverageContext(current, allowedSources, nil, nil, 0, nil)
		enrichCoverageContext(ctx, a.authority, cov, true)
		return api.PublicAnalyticsResponse{
			IndexedAt:       current.IndexedAt,
			AmountField:     request.AmountField,
			Interval:        request.Interval,
			RankBy:          request.RankBy,
			DedupMode:       request.DedupMode,
			CoverageContext: cov,
		}, nil
	}

	res.IndexedAt = current.IndexedAt
	withheldAny := rightsDeniedOrStale
	if !detailedAuth {
		withheldAny = len(verified) < len(probeRefs)
	}
	if res.CoverageContext == nil {
		res.CoverageContext = buildBaseCoverageContext(current, allowedSources, nil, nil, 0, nil)
	} else {
		res.CoverageContext.IndexGeneration = current.Generation
		res.CoverageContext.IndexedAsOf = current.IndexedAt
	}
	enrichCoverageContext(ctx, a.authority, res.CoverageContext, withheldAny)
	return res, nil
}
