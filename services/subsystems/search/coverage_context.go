package search

import (
	"context"
	"math"
	"time"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type rawCovDateAgg struct {
	Value         *float64 `json:"value"`
	ValueAsString string   `json:"value_as_string"`
}

type rawCovAllocBucket struct {
	DocCount  int64 `json:"doc_count"`
	AmountSum *struct {
		Value *float64 `json:"value"`
	} `json:"amount_sum"`
	BudgetSum *struct {
		Value *float64 `json:"value"`
	} `json:"budget_sum"`
}

type rawCovAllocAgg struct {
	Active *struct {
		Buckets *struct {
			Buckets map[string]rawCovAllocBucket `json:"buckets"`
		} `json:"buckets"`
	} `json:"active"`
}

type rawCoverageAggs struct {
	CovMinPub  *rawCovDateAgg `json:"cov_min_pub"`
	CovMaxPub  *rawCovDateAgg `json:"cov_max_pub"`
	CovSources *struct {
		Value int64 `json:"value"`
	} `json:"cov_sources"`
	CovAlloc *rawCovAllocAgg `json:"cov_alloc"`
}

func addCoverageAggs(aggs map[string]any, includeAllocation bool, activeFilters []any) {
	if aggs == nil {
		return
	}
	aggs["cov_min_pub"] = map[string]any{"min": map[string]any{"field": "effective_published_at"}}
	aggs["cov_max_pub"] = map[string]any{"max": map[string]any{"field": "effective_published_at"}}
	aggs["cov_sources"] = map[string]any{"cardinality": map[string]any{"field": "source_ids", "precision_threshold": 1000}}
	if !includeAllocation {
		return
	}
	var activeFilter any = map[string]any{"match_all": map[string]any{}}
	if len(activeFilters) > 0 {
		activeFilter = map[string]any{"bool": map[string]any{"filter": activeFilters}}
	}
	aggs["cov_alloc"] = map[string]any{
		"nested": map[string]any{"path": "winner_entries"},
		"aggs": map[string]any{
			"active": map[string]any{
				"filter": activeFilter,
				"aggs": map[string]any{
					"buckets": map[string]any{
						"filters": map[string]any{
							"filters": map[string]any{
								"consortium_pro_rata": map[string]any{
									"bool": map[string]any{
										"filter": []any{
											map[string]any{"range": map[string]any{"winner_entries.consortium_size": map[string]any{"gt": 1}}},
											map[string]any{"range": map[string]any{"winner_entries.pro_rata_amount_cny": map[string]any{"gt": 0}}},
										},
									},
								},
								"solo_award": map[string]any{
									"bool": map[string]any{
										"filter": []any{
											map[string]any{"range": map[string]any{"winner_entries.pro_rata_amount_cny": map[string]any{"gt": 0}}},
										},
										"must_not": []any{
											map[string]any{"range": map[string]any{"winner_entries.consortium_size": map[string]any{"gt": 1}}},
										},
									},
								},
								"budget_fallback": map[string]any{
									"bool": map[string]any{
										"filter": []any{
											map[string]any{"range": map[string]any{"winner_entries.budget_cny": map[string]any{"gt": 0}}},
										},
										"must_not": []any{
											map[string]any{"range": map[string]any{"winner_entries.pro_rata_amount_cny": map[string]any{"gt": 0}}},
										},
									},
								},
								"unallocated": map[string]any{
									"bool": map[string]any{
										"must_not": []any{
											map[string]any{"range": map[string]any{"winner_entries.pro_rata_amount_cny": map[string]any{"gt": 0}}},
											map[string]any{"range": map[string]any{"winner_entries.budget_cny": map[string]any{"gt": 0}}},
										},
									},
								},
							},
						},
						"aggs": map[string]any{
							"amount_sum": map[string]any{"sum": map[string]any{"field": "winner_entries.pro_rata_amount_cny"}},
							"budget_sum": map[string]any{"sum": map[string]any{"field": "winner_entries.budget_cny"}},
						},
					},
				},
			},
		},
	}
}

func parseCovDate(agg *rawCovDateAgg) *time.Time {
	if agg == nil {
		return nil
	}
	if agg.ValueAsString != "" {
		if parsed, err := time.Parse(time.RFC3339Nano, agg.ValueAsString); err == nil {
			u := parsed.UTC()
			return &u
		}
		if parsed, err := time.Parse(time.RFC3339, agg.ValueAsString); err == nil {
			u := parsed.UTC()
			return &u
		}
	}
	if agg.Value != nil && !math.IsNaN(*agg.Value) && !math.IsInf(*agg.Value, 0) && *agg.Value > 0 {
		ms := int64(*agg.Value)
		u := time.UnixMilli(ms).UTC()
		return &u
	}
	return nil
}

func parseCovSourceCount(raw *rawCoverageAggs) int {
	if raw == nil || raw.CovSources == nil || raw.CovSources.Value <= 0 {
		return 0
	}
	return int(raw.CovSources.Value)
}

func buildAllocationMix(agg *rawCovAllocAgg) (map[string]int64, map[string]float64) {
	if agg == nil || agg.Active == nil || agg.Active.Buckets == nil || len(agg.Active.Buckets.Buckets) == 0 {
		return nil, nil
	}
	methodMix := make(map[string]int64)
	amountMix := make(map[string]float64)
	for method, b := range agg.Active.Buckets.Buckets {
		if b.DocCount <= 0 {
			continue
		}
		methodMix[method] = b.DocCount
		switch method {
		case "consortium_pro_rata", "solo_award":
			if b.AmountSum != nil && b.AmountSum.Value != nil {
				if rounded, ok := roundCNY(*b.AmountSum.Value); ok && rounded > 0 {
					amountMix[method] = rounded
				}
			}
		case "budget_fallback":
			if b.BudgetSum != nil && b.BudgetSum.Value != nil {
				if rounded, ok := roundCNY(*b.BudgetSum.Value); ok && rounded > 0 {
					amountMix[method] = rounded
				}
			}
		}
	}
	if len(methodMix) == 0 {
		return nil, nil
	}
	if len(amountMix) == 0 {
		amountMix = nil
	}
	return methodMix, amountMix
}

func buildBaseCoverageContext(current PublicPublication, allowedSources []string, earliest, latest *time.Time, matchedSources int, alloc *rawCovAllocAgg) *api.PublicCoverageContext {
	methodMix, amountMix := buildAllocationMix(alloc)
	cov := &api.PublicCoverageContext{
		IndexGeneration:        current.Generation,
		IndexedAsOf:            current.IndexedAt,
		MatchedEarliestAt:      earliest,
		MatchedLatestAt:        latest,
		ActiveSourceCount:      len(allowedSources),
		MatchedSourceCount:     matchedSources,
		AllocationMethodMix:    methodMix,
		AllocationAmountCNYMix: amountMix,
	}
	return cov
}

func enrichCoverageContext(ctx context.Context, auth any, cov *api.PublicCoverageContext, stripped bool) {
	if cov == nil {
		return
	}
	if provider, ok := auth.(api.PublicSourceHealthProvider); ok {
		health, _ := provider.SourceHealth(ctx)
		if health != nil {
			copyHealth := *health
			cov.SourceHealthSummary = &copyHealth
			if copyHealth.ConfiguredActive > 0 && cov.ActiveSourceCount > copyHealth.ConfiguredActive {
				cov.ActiveSourceCount = copyHealth.ConfiguredActive
			}
		}
	}
	if stripped {
		cov.MatchedEarliestAt = nil
		cov.MatchedLatestAt = nil
		cov.MatchedSourceCount = 0
		cov.AllocationMethodMix = nil
		cov.AllocationAmountCNYMix = nil
	}
}
