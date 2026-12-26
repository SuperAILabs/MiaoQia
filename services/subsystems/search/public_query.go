package search

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/url"
	stdsort "sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	publicQueryTimeout          = 12 * time.Second
	publicCursorTTL             = 15 * time.Minute
	maxPublicCursor             = 16384
	minPublicAuthChunk          = 8
	maxPublicAuthRefills        = 6
	maxPublicAmountCNY          = 1e15
	maxPublicFilterItems        = 32
	maxCollapseWindow            = 10000
	publicFacetPrecisionMax      = 40000
	publicFacetPrecisionCategory = 20000
	publicFacetPrecisionRegion   = 12000
	publicFacetPrecisionTag      = 6000
	publicFacetPrecisionNarrow   = 12000

	syntheticMunicipalityCityExcludePattern = "110[12]00|120[12]00|310[12]00|500[12]00"
	regionCityExcludePattern                = "[0-9]{2}0000|" + syntheticMunicipalityCityExcludePattern + "|[0-9]{2}9000"
)

func isSyntheticMunicipalityCityCode(code string) bool {
	switch code {
	case "110100", "110200", "120100", "120200", "310100", "310200", "500100", "500200":
		return true
	default:
		return false
	}
}

func validPublicGroupBy(groupBy api.PublicGroupBy) bool {
	return groupBy == "" || groupBy == api.PublicGroupByProject || groupBy == api.PublicGroupByNone
}

func normalizePublicGroupBy(groupBy api.PublicGroupBy) api.PublicGroupBy {
	if groupBy == api.PublicGroupByNone {
		return ""
	}
	return groupBy
}

func shouldDefaultNoticeKind(q api.PublicQuery, rawGroupBy api.PublicGroupBy, groupBy api.PublicGroupBy) bool {
	if q.Kind != "" || q.Domain == "INF-ORG" {
		return false
	}
	if groupBy == api.PublicGroupByProject {
		return true
	}
	if rawGroupBy == api.PublicGroupByNone {
		id := strings.TrimSpace(q.Identifier)
		return !strings.HasPrefix(id, "pp_") && !strings.HasPrefix(id, "org_")
	}
	return false
}

func collapseInnerHitsSort(sort api.PublicSort) []any {
	switch normalizePublicSort(sort) {
	case api.PublicSortHighValue, api.PublicSortBudgetDesc:
		return []any{
			map[string]any{"effective_amount_cny": map[string]any{"order": "desc", "missing": "_last"}},
			map[string]any{"is_cluster_rep": map[string]any{"order": "desc"}},
			map[string]any{"published_day_cst": map[string]any{"order": "desc", "missing": "_last"}},
		}
	default:
		return []any{
			map[string]any{"is_cluster_rep": map[string]any{"order": "desc"}},
			map[string]any{"published_day_cst": map[string]any{"order": "desc", "missing": "_last"}},
		}
	}
}

type publicCandidate struct {
	Ref            api.PublicRef
	Sort           []json.RawMessage
	CollapseOffset int
}

type publicFindResult struct {
	Candidates    []publicCandidate
	RawHitCount   int
	RequestedSize int
	LastSort      []json.RawMessage
	TotalHits     *int64
	TotalRelation string
	Facets        *api.PublicSearchFacets
	CovEarliest   *time.Time
	CovLatest     *time.Time
	CovSources    int
}

func validPublicSortMode(sort api.PublicSort) bool {
	switch sort {
	case "", api.PublicSortRelevance, api.PublicSortOpportunity, api.PublicSortResearch,
		api.PublicSortUrgent, api.PublicSortHighValue,
		api.PublicSortPublishedDesc, api.PublicSortBudgetDesc, api.PublicSortDeadlineAsc:
		return true
	default:
		return false
	}
}

func isScoreBasedSort(sort api.PublicSort) bool {
	switch normalizePublicSort(sort) {
	case api.PublicSortRelevance, api.PublicSortOpportunity, api.PublicSortResearch, api.PublicSortUrgent:
		return true
	default:
		return false
	}
}

func usesAnchoredSort(sort api.PublicSort) bool {
	switch normalizePublicSort(sort) {
	case api.PublicSortOpportunity, api.PublicSortResearch, api.PublicSortUrgent:
		return true
	default:
		return false
	}
}

func normalizePublicSort(sort api.PublicSort) api.PublicSort {
	if sort == "" {
		return api.PublicSortRelevance
	}
	return sort
}

func openSearchSort(sort api.PublicSort, groupBy api.PublicGroupBy) []any {
	switch normalizePublicSort(sort) {
	case api.PublicSortPublishedDesc:
		return []any{
			map[string]any{"published_day_cst": map[string]any{"order": "desc", "missing": "_last"}},
			map[string]any{"published_provenance_rank": map[string]any{"order": "desc", "missing": "_last"}},
			map[string]any{"effective_published_at": map[string]any{"order": "desc", "missing": "_last"}},
			map[string]string{"key": "asc"},
		}
	case api.PublicSortBudgetDesc:
		amtField := "effective_amount_cny"
		if groupBy == api.PublicGroupByProject {
			amtField = "project_effective_amount_cny"
		}
		return []any{
			map[string]any{amtField: map[string]any{"order": "desc", "missing": "_last"}},
			map[string]string{"key": "asc"},
		}
	case api.PublicSortHighValue:
		amtField := "effective_amount_cny"
		if groupBy == api.PublicGroupByProject {
			amtField = "project_effective_amount_cny"
		}
		return []any{
			map[string]any{amtField: map[string]any{"order": "desc", "missing": "_last"}},
			map[string]string{"key": "asc"},
		}
	case api.PublicSortDeadlineAsc:
		return []any{
			map[string]any{"bid_submission_at": map[string]any{"order": "asc", "missing": "_last"}},
			map[string]string{"key": "asc"},
		}
	default:
		return []any{map[string]string{"_score": "desc"}, map[string]string{"key": "asc"}}
	}
}

func mergeSingleAndPlural(single string, plural []string) []string {
	out := make([]string, 0, 1+len(plural))
	seen := make(map[string]bool, 1+len(plural))
	add := func(v string) {
		t := strings.TrimSpace(v)
		if t == "" || seen[t] {
			return
		}
		seen[t] = true
		out = append(out, t)
	}
	if single != "" {
		add(single)
	}
	for _, p := range plural {
		add(p)
	}
	return out
}

func buildMultiFilterClause(vals []string, fn func(string) any) any {
	if len(vals) == 1 {
		return fn(vals[0])
	}
	should := make([]any, 0, len(vals))
	for _, v := range vals {
		should = append(should, fn(v))
	}
	return map[string]any{"bool": map[string]any{"should": should, "minimum_should_match": 1}}
}

func buildPublicBoolQuery(q api.PublicQuery, defaultNoticeKind bool, allowedSources ...[]string) map[string]any {
	return buildPublicBoolQueryForScope(q, defaultNoticeKind, false, allowedSources...)
}

func buildPublicBoolQueryForScope(q api.PublicQuery, defaultNoticeKind bool, projectScoped bool, allowedSources ...[]string) map[string]any {
	filters := []any{term("withdrawn", false)}
	forcesNoticeKind := (defaultNoticeKind || len(q.ExcludeProjectStages) > 0 || len(q.ExcludeCategories) > 0 || len(q.ExcludeMethods) > 0 || q.ConsortiumRole != "" || q.SMEReserved != nil || q.ExcludeSMEReserved != nil) && q.Kind == ""
	if len(allowedSources) > 0 && allowedSources[0] != nil {
		if len(allowedSources[0]) == 0 {
			filters = append(filters, map[string]any{"match_none": map[string]any{}})
		} else {
			filters = append(filters, terms("source_ids", allowedSources[0]))
			// Multi-source facts (pp_* / non-notice queries) require ALL doc.source_ids to be allowed,
			// so supplement fast terms matching with a painless subset guard whenever non-notice docs may match.
			mayIncludeMultiSource := q.Kind != api.PublicNotice && !forcesNoticeKind
			if mayIncludeMultiSource {
				filters = append(filters, map[string]any{
					"script": map[string]any{
						"script": map[string]any{
							"lang":   "painless",
							"source": "def s = doc['source_ids']; if (s.size() <= 1) return true; for (int i = 0; i < s.size(); i++) { if (!params.allowed.contains(s[i])) return false; } return true;",
							"params": map[string]any{"allowed": allowedSources[0]},
						},
					},
				})
			}
		}
	}
	if forcesNoticeKind {
		filters = append(filters, term("ref.kind", string(api.PublicNotice)))
	}
	regionSingle := q.Region
	if regionSingle == "000000" {
		regionSingle = ""
	}
	regionList := make([]string, 0, len(q.Regions))
	for _, r := range q.Regions {
		if r != "" && r != "000000" {
			regionList = append(regionList, r)
		}
	}
	for _, field := range []struct{ name, value string }{
		{"ref.kind", string(q.Kind)}, {"ref.domain", q.Domain}, {"region", regionSingle},
		{"notice_type", q.NoticeType},
		{"procurement_category", q.ProcurementCategory}, {"categories", q.Category},
		{"method", q.Method}, {"trading_system", q.TradingSystem},
		{"project_id", q.ProjectID}, {"project_stage", q.ProjectStage},
		{"evaluation_methods", q.EvaluationMethod}, {"semantic_tags.raw", MapScalarAlias(q.Tag, nil)},
	} {
		if field.value != "" {
			filters = append(filters, term(field.name, field.value))
		}
	}
	if q.Identifier != "" {
		filters = append(filters, termCaseInsensitive("identifiers", q.Identifier))
	}
	tagList := MapSliceAliases(q.Tags, nil)
	for _, list := range []struct {
		name   string
		values []string
	}{
		{"region", regionList}, {"notice_type", q.NoticeTypes},
		{"procurement_category", q.ProcurementCategories}, {"categories", q.Categories},
		{"method", q.Methods}, {"trading_system", q.TradingSystems},
		{"project_stage", q.ProjectStages},
		{"evaluation_methods", q.EvaluationMethods}, {"semantic_tags.raw", tagList},
	} {
		if len(list.values) != 0 {
			filters = append(filters, terms(list.name, list.values))
		}
	}
	if q.ConsortiumAllowed != nil {
		filters = append(filters, term("consortium_allowed", *q.ConsortiumAllowed))
	}
	if q.AuthorizationRequired != nil {
		filters = append(filters, term("authorization_required", *q.AuthorizationRequired))
	}
	if q.SMEReserved != nil {
		if projectScoped && *q.SMEReserved {
			filters = append(filters, map[string]any{"bool": map[string]any{
				"should":               []any{term("sme_reserved", true), term("project_sme_reserved", true)},
				"minimum_should_match": 1,
			}})
		} else {
			filters = append(filters, term("sme_reserved", *q.SMEReserved))
		}
	}
	if dates := timeRange(q.From, q.Before); len(dates) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"effective_published_at": dates}})
	}
	if deadlines := timeRange(q.DeadlineFrom, q.DeadlineBefore); len(deadlines) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"bid_submission_at": deadlines}})
	}
	if docObtain := timeRange(q.DocObtainFrom, q.DocObtainBefore); len(docObtain) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"doc_obtain_end_at": docObtain}})
	}
	if budget := amountRange(q.MinBudgetCNY, q.MaxBudgetCNY); len(budget) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"budget_cny": budget}})
	}
	if maxPrice := amountRange(q.MinMaxPriceCNY, q.MaxMaxPriceCNY); len(maxPrice) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"max_price_cny": maxPrice}})
	}
	if award := amountRange(q.MinAwardCNY, q.MaxAwardCNY); len(award) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"award_amount_cny": award}})
	}
	if effective := amountRange(q.MinAmountCNY, q.MaxAmountCNY); len(effective) != 0 {
		filters = append(filters, map[string]any{"range": map[string]any{"effective_amount_cny": effective}})
	}
	query := make(map[string]any, 3)
	var must []any
	if len(q.KeywordsAny) > 0 {
		should := make([]any, 0, len(q.KeywordsAny))
		for _, kw := range q.KeywordsAny {
			should = append(should, keywordMatchClause(kw))
		}
		must = append(must, map[string]any{"bool": map[string]any{
			"should":               should,
			"minimum_should_match": 1,
		}})
	}
	if len(q.KeywordsAll) > 0 {
		for _, kw := range q.KeywordsAll {
			must = append(must, keywordMatchClause(kw))
		}
	}
	if len(q.TitleKeywords) > 0 {
		should := make([]any, 0, len(q.TitleKeywords))
		for _, kw := range q.TitleKeywords {
			aliases, excludes, _ := PositiveTextQuery(kw)
			if len(aliases) <= 1 && len(excludes) == 0 {
				should = append(should, map[string]any{"match_phrase": map[string]any{
					"title": map[string]any{"query": kw},
				}})
				continue
			}
			kwLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(kw)))
			for _, alias := range aliases {
				if strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) != kwLow && IsAmbiguousShortASCIIAlias(alias) {
					continue
				}
				clause := map[string]any{"match_phrase": map[string]any{
					"title": map[string]any{"query": alias},
				}}
				should = append(should, wrapAliasWithPrefixExcludes(clause, alias, excludes, []string{"title"}))
			}
		}
		if len(should) > 0 {
			must = append(must, map[string]any{"bool": map[string]any{
				"should":               should,
				"minimum_should_match": 1,
			}})
		}
	}
	if q.Text != "" {
		if root, err := ParseTextExpr(q.Text); err == nil && root != nil {
			if expr := CompileTextExprOpenSearch(root); expr != nil {
				must = append(must, expr)
			}
		}
	}
	if buyers := mergeSingleAndPlural(q.Buyer, q.Buyers); len(buyers) > 0 {
		must = append(must, buildMultiFilterClause(buyers, func(v string) any {
			return buildOrgFilterClause("buyer", v)
		}))
	}
	for _, field := range []struct{ name, value string }{
		{"agency", q.Agency},
		{"project_owner", q.ProjectOwner},
		{"single_source_supplier", q.SingleSourceSupplier},
	} {
		if field.value != "" {
			must = append(must, buildOrgFilterClause(field.name, field.value))
		}
	}
	for _, field := range []struct{ name, value string }{
		{"funding_source", q.FundingSource},
		{"sme_policies", q.SMEPolicy},
	} {
		if field.value != "" {
			must = append(must, map[string]any{"match": map[string]any{
				field.name: map[string]any{"query": field.value, "operator": "and"},
			}})
		}
	}
	if brands := mergeSingleAndPlural(q.Brand, q.Brands); len(brands) > 0 {
		must = append(must, buildMultiFilterClause(brands, func(v string) any {
			return buildBrandFilterClause(v)
		}))
	}
	if q.Requirement != "" {
		// Align OpenSearch with authority's contiguous substring semantics (cjkTokensMatchAny)
		// so disjoint CJK bigrams cannot trigger false-positive hits and strip total_hits/facets.
		for _, tok := range strings.Fields(q.Requirement) {
			must = append(must, map[string]any{"match_phrase": map[string]any{"requirements": tok}})
		}
	}
	winners := mergeSingleAndPlural(q.Winner, q.Winners)
	if q.ConsortiumRole != "" {
		nestedFilter := []any{term("winner_entries.consortium_role", q.ConsortiumRole)}
		nestedBool := map[string]any{"filter": nestedFilter}
		if len(winners) > 0 {
			nestedBool["must"] = buildMultiFilterClause(winners, func(v string) any {
				return buildOrgFilterClause("winner_entries.winner_name", v)
			})
		}
		filters = append(filters, map[string]any{"nested": map[string]any{
			"path":  "winner_entries",
			"query": map[string]any{"bool": nestedBool},
		}})
	} else if len(winners) > 0 {
		must = append(must, buildMultiFilterClause(winners, func(v string) any {
			return buildOrgFilterClause("winners", v)
		}))
	}
	if q.Candidate != "" {
		must = append(must, buildOrgFilterClause("candidates", q.Candidate))
	}
	if len(filters) > 0 {
		query["filter"] = filters
	}
	if len(must) == 1 {
		query["must"] = must[0]
	} else if len(must) > 1 {
		query["must"] = must
	}
	mustNot := []any{term("is_content_dup", true)}
	for _, kw := range q.ExcludeKeywords {
		mustNot = append(mustNot, keywordMatchClauseRaw(kw))
	}
	if len(q.ExcludeProjectStages) > 0 {
		mustNot = append(mustNot, terms("project_stage", q.ExcludeProjectStages))
	}
	if len(q.ExcludeCategories) > 0 {
		mustNot = append(mustNot, terms("categories", q.ExcludeCategories))
	}
	if len(q.ExcludeMethods) > 0 {
		mustNot = append(mustNot, terms("method", q.ExcludeMethods))
	}
	if q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		mustNot = append(mustNot, term("sme_reserved", true))
		if projectScoped {
			mustNot = append(mustNot, term("project_sme_reserved", true))
		}
	}
	if len(mustNot) > 0 {
		query["must_not"] = mustNot
	}
	return query
}

// facetPrecisionThreshold returns an exact-count cardinality ceiling matched
// to each facet's cardinality and active query narrowing so the 512MB OpenSearch
// heap avoids unnecessary 40k HLL++ tables while preserving exact <40k counts.
func facetPrecisionThreshold(q api.PublicQuery, field string) int {
	base := publicFacetPrecisionMax
	switch field {
	case "categories":
		base = publicFacetPrecisionCategory
	case "region":
		base = publicFacetPrecisionRegion
	case "semantic_tags.raw":
		base = publicFacetPrecisionTag
	}
	if q.ProjectID != "" || q.Identifier != "" || q.Text != "" ||
		len(q.KeywordsAny) > 0 || len(q.KeywordsAll) > 0 || len(q.TitleKeywords) > 0 ||
		q.Buyer != "" || len(q.Buyers) > 0 || q.Winner != "" || len(q.Winners) > 0 || q.Candidate != "" || q.Brand != "" || len(q.Brands) > 0 ||
		q.Agency != "" || q.ProjectOwner != "" || q.SingleSourceSupplier != "" ||
		q.Region != "" || len(q.Regions) == 1 ||
		q.SMEReserved != nil || q.ExcludeSMEReserved != nil ||
		q.AuthorizationRequired != nil || q.ConsortiumAllowed != nil ||
		len(q.Categories) > 1 ||
		len(q.NoticeTypes) > 0 || q.NoticeType != "" {
		base = min(base, publicFacetPrecisionNarrow)
	} else if q.Category != "" || len(q.Categories) == 1 {
		base = min(base, publicFacetPrecisionCategory)
	}
	return base
}

// The OpenSearch hit allows only ref to be read from _source.
func (s *PublicOpenSearch) find(ctx context.Context, pit string, q api.PublicQuery, sort api.PublicSort, groupBy api.PublicGroupBy, anchoredAt time.Time, after []json.RawMessage, from int, pageSize int, allowedSources ...[]string) (publicFindResult, error) {
	return s.findInGeneration(ctx, "", pit, q, sort, groupBy, groupBy == api.PublicGroupByProject, anchoredAt, after, from, pageSize, allowedSources...)
}

func (s *PublicOpenSearch) findInGeneration(ctx context.Context, generation string, pit string, q api.PublicQuery, sort api.PublicSort, groupBy api.PublicGroupBy, defaultNoticeKind bool, anchoredAt time.Time, after []json.RawMessage, from int, pageSize int, allowedSources ...[]string) (publicFindResult, error) {
	if groupBy == api.PublicGroupByProject && (from < 0 || from >= maxCollapseWindow) {
		return publicFindResult{}, nil
	}
	var srcFilter []string
	if len(allowedSources) > 0 {
		srcFilter = allowedSources[0]
	}
	query := buildPublicBoolQueryForScope(q, defaultNoticeKind, groupBy == api.PublicGroupByProject, srcFilter)
	size := maxPublicCandidates
	if pageSize > 0 {
		if groupBy == api.PublicGroupByProject {
			size = min(maxPublicCandidates, max(pageSize+16, 40))
		} else {
			size = min(maxPublicCandidates, max(pageSize*2, 64))
		}
	}
	if groupBy == api.PublicGroupByProject {
		size = min(size, maxCollapseWindow-from)
	}
	request := map[string]any{
		"query":            wrapRankingQuery(query, sort, anchoredAt),
		"size":             size,
		"_source":          []string{"ref"},
		"track_total_hits": 10000,
		"sort":             openSearchSort(sort, groupBy),
	}
	if pit != "" {
		request["pit"] = map[string]string{"id": pit, "keep_alive": publicPITLifetime}
	}
	isFirstPage := len(after) == 0 && from == 0
	if groupBy == api.PublicGroupByProject {
		request["collapse"] = map[string]any{
			"field": "project_group_key",
			"inner_hits": map[string]any{
				"name":    "cluster_rep",
				"size":    1,
				"_source": []string{"ref"},
				"sort": collapseInnerHitsSort(sort),
			},
		}
		if from > 0 {
			request["from"] = from
		}
	} else if len(after) != 0 {
		request["search_after"] = after
	}
	skipProcCatCard := groupBy == api.PublicGroupByProject && q.ProcurementCategory != ""
	skipNoticeTypeCard := groupBy == api.PublicGroupByProject && q.NoticeType != ""
	skipProjectStageCard := groupBy == api.PublicGroupByProject && q.ProjectStage != ""
	if isFirstPage {
		facetTerms := func(field string, size int, excludePattern string, skipProjectCard bool) map[string]any {
			termsSpec := map[string]any{"field": field, "size": size}
			if excludePattern != "" {
				termsSpec["exclude"] = excludePattern
			}
			if groupBy != api.PublicGroupByProject || skipProjectCard {
				return map[string]any{"terms": termsSpec}
			}
			termsSpec["collect_mode"] = "breadth_first"
			return map[string]any{
				"terms": termsSpec,
				"aggs": map[string]any{
					"project_count": map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": facetPrecisionThreshold(q, field)}},
				},
			}
		}
		aggs := map[string]any{
			"regions":                facetTerms("region", 32, syntheticMunicipalityCityExcludePattern+"|[0-9]{2}9000", false),
			"notice_types":           facetTerms("notice_type", 16, "", skipNoticeTypeCard),
			"procurement_categories": facetTerms("procurement_category", 8, "", skipProcCatCard),
			"categories":             facetTerms("categories", 24, "", false),
			"project_stages":         facetTerms("project_stage", 16, "", skipProjectStageCard),
			"semantic_tags":          facetTerms("semantic_tags.raw", 20, "", false),
		}
		if groupBy == api.PublicGroupByProject {
			aggs["project_groups"] = map[string]any{"cardinality": map[string]any{"field": "project_group_key", "precision_threshold": 40000}}
		}
		addCoverageAggs(aggs, false, nil)
		request["aggs"] = aggs
	}
	type rawAggBuckets struct {
		Buckets []struct {
			Key          string `json:"key"`
			DocCount     int64  `json:"doc_count"`
			ProjectCount *struct {
				Value int64 `json:"value"`
			} `json:"project_count"`
		} `json:"buckets"`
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
				InnerHits map[string]struct {
					Hits struct {
						Hits []struct {
							Source struct {
								Ref api.PublicRef `json:"ref"`
							} `json:"_source"`
						} `json:"hits"`
					} `json:"hits"`
				} `json:"inner_hits"`
				Sort []json.RawMessage `json:"sort"`
			} `json:"hits"`
		} `json:"hits"`
		Aggregations *struct {
			Regions               *rawAggBuckets `json:"regions"`
			NoticeTypes           *rawAggBuckets `json:"notice_types"`
			ProcurementCategories *rawAggBuckets `json:"procurement_categories"`
			Categories            *rawAggBuckets `json:"categories"`
			ProjectStages         *rawAggBuckets `json:"project_stages"`
			SemanticTags          *rawAggBuckets `json:"semantic_tags"`
			ProjectGroups         *struct {
				Value int64 `json:"value"`
			} `json:"project_groups"`
			rawCoverageAggs
		} `json:"aggregations"`
	}
	searchPath := "/_search"
	if pit == "" && generation != "" {
		searchPath = "/" + s.prefix + generation + "/_search"
	}
	params := url.Values{"allow_partial_search_results": {"false"}}
	if pit == "" && !usesAnchoredSort(sort) {
		params.Set("request_cache", "true")
	}
	status, err := s.call(ctx, http.MethodPost, searchPath, params, request, &result)
	if pit != "" && status == http.StatusNotFound {
		return publicFindResult{}, errPublicPIT
	}
	if err != nil {
		return publicFindResult{}, err
	}
	if result.TimedOut || result.Shards.Failed != 0 || result.Hits == nil || result.Hits.Hits == nil || len(result.Hits.Hits) > size {
		return publicFindResult{}, errors.New("search: incomplete public candidate response")
	}
	candidates := make([]publicCandidate, 0, len(result.Hits.Hits))
	seen := make(map[string]bool, len(result.Hits.Hits))
	var lastSort []json.RawMessage
	for hitIdx, hit := range result.Hits.Hits {
		outerRef := hit.Source.Ref
		outerKey := publicKey(outerRef)
		if !validPublicRef(outerRef) || !validPublicSort(hit.Sort, sort, outerKey) {
			return publicFindResult{}, errors.New("search: invalid public candidate")
		}
		lastSort = hit.Sort
		ref := outerRef
		if groupBy == api.PublicGroupByProject {
			if ih, ok := hit.InnerHits["cluster_rep"]; ok && len(ih.Hits.Hits) > 0 {
				repRef := ih.Hits.Hits[0].Source.Ref
				if validPublicRef(repRef) {
					ref = repRef
				}
			}
		}
		key := publicKey(ref)
		if seen[key] {
			continue
		}
		seen[key] = true
		candidates = append(candidates, publicCandidate{Ref: ref, Sort: hit.Sort, CollapseOffset: from + hitIdx})
	}
	out := publicFindResult{
		Candidates:    candidates,
		RawHitCount:   len(result.Hits.Hits),
		RequestedSize: size,
		LastSort:      lastSort,
	}
	if len(result.Hits.Total) != 0 {
		var totalObj struct {
			Value    int64  `json:"value"`
			Relation string `json:"relation"`
		}
		if json.Unmarshal(result.Hits.Total, &totalObj) == nil && totalObj.Value >= 0 &&
			(totalObj.Relation == "eq" || totalObj.Relation == "gte") {
			total := totalObj.Value
			out.TotalHits = &total
			out.TotalRelation = totalObj.Relation
		}
	}
	if groupBy == api.PublicGroupByProject {
		if from == 0 && len(candidates) < size {
			total := int64(len(candidates))
			out.TotalHits = &total
			out.TotalRelation = "eq"
		} else if result.Aggregations != nil && result.Aggregations.ProjectGroups != nil && result.Aggregations.ProjectGroups.Value >= 0 {
			total := result.Aggregations.ProjectGroups.Value
			rel := "eq"
			if total >= maxCollapseWindow || total >= 40000 {
				rel = "gte"
			}
			out.TotalHits = &total
			out.TotalRelation = rel
		} else {
			out.TotalHits = nil
			out.TotalRelation = ""
		}
	}
	if aggs := result.Aggregations; aggs != nil {
		convertBuckets := func(raw *rawAggBuckets, skipSyntheticMunicipality bool, singleFilterExact bool) []api.PublicFacetBucket {
			if raw == nil || len(raw.Buckets) == 0 {
				return nil
			}
			buckets := make([]api.PublicFacetBucket, 0, len(raw.Buckets))
			for _, b := range raw.Buckets {
				if strings.TrimSpace(b.Key) == "" || b.DocCount < 0 {
					continue
				}
				if skipSyntheticMunicipality && isSyntheticMunicipalityCityCode(b.Key) {
					continue
				}
				count := b.DocCount
				if groupBy == api.PublicGroupByProject {
					if b.ProjectCount != nil && b.ProjectCount.Value >= 0 {
						count = min(b.ProjectCount.Value, b.DocCount)
					} else if singleFilterExact && len(raw.Buckets) == 1 && aggs.ProjectGroups != nil && aggs.ProjectGroups.Value >= 0 {
						count = min(aggs.ProjectGroups.Value, b.DocCount)
					}
				}
				buckets = append(buckets, api.PublicFacetBucket{Value: b.Key, Count: count})
			}
			if groupBy == api.PublicGroupByProject {
				stdsort.Slice(buckets, func(i, j int) bool {
					if buckets[i].Count != buckets[j].Count {
						return buckets[i].Count > buckets[j].Count
					}
					return buckets[i].Value < buckets[j].Value
				})
			}
			return buckets
		}
		facets := &api.PublicSearchFacets{
			Regions:               convertBuckets(aggs.Regions, true, false),
			NoticeTypes:           convertBuckets(aggs.NoticeTypes, false, skipNoticeTypeCard),
			ProcurementCategories: convertBuckets(aggs.ProcurementCategories, false, skipProcCatCard),
			Categories:            convertBuckets(aggs.Categories, false, false),
			ProjectStages:         convertBuckets(aggs.ProjectStages, false, skipProjectStageCard),
			SemanticTags:          convertBuckets(aggs.SemanticTags, false, false),
		}
		if len(facets.Regions) > 0 || len(facets.NoticeTypes) > 0 || len(facets.ProcurementCategories) > 0 ||
			len(facets.Categories) > 0 || len(facets.ProjectStages) > 0 || len(facets.SemanticTags) > 0 {
			out.Facets = facets
		}
		out.CovEarliest = parseCovDate(aggs.CovMinPub)
		out.CovLatest = parseCovDate(aggs.CovMaxPub)
		out.CovSources = parseCovSourceCount(&aggs.rawCoverageAggs)
	}
	return out, nil
}

func validSortNumericOrNull(rawMsg json.RawMessage) bool {
	raw := bytes.TrimSpace(rawMsg)
	if bytes.Equal(raw, []byte("null")) {
		return true
	}
	var sentinel string
	if json.Unmarshal(raw, &sentinel) == nil {
		return sentinel == "-Infinity" || sentinel == "Infinity"
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var num json.Number
	if err := dec.Decode(&num); err != nil {
		return false
	}
	if _, err := strconv.ParseInt(num.String(), 10, 64); err == nil {
		return true
	}
	f, err := strconv.ParseFloat(num.String(), 64)
	return err == nil && !math.IsNaN(f) && !math.IsInf(f, 0)
}

func validPublicSort(sort []json.RawMessage, mode api.PublicSort, key string) bool {
	if normalizePublicSort(mode) == api.PublicSortPublishedDesc {
		if len(sort) != 4 {
			return false
		}
		var sortedKey string
		if json.Unmarshal(sort[3], &sortedKey) != nil || sortedKey != key {
			return false
		}
		return validSortNumericOrNull(sort[0]) && validSortNumericOrNull(sort[1]) && validSortNumericOrNull(sort[2])
	}
	if len(sort) != 2 {
		return false
	}
	var sortedKey string
	if json.Unmarshal(sort[1], &sortedKey) != nil || sortedKey != key {
		return false
	}
	if isScoreBasedSort(mode) {
		var score *float64
		return json.Unmarshal(sort[0], &score) == nil && score != nil && !math.IsNaN(*score) && !math.IsInf(*score, 0)
	}
	return validSortNumericOrNull(sort[0])
}

func term(field string, value any) map[string]any {
	return map[string]any{"term": map[string]any{field: value}}
}

func termCaseInsensitive(field, value string) map[string]any {
	return map[string]any{"term": map[string]any{field: map[string]any{
		"value":            value,
		"case_insensitive": true,
	}}}
}

func termCaseInsensitiveBoost(field, value string, boost float64) map[string]any {
	return map[string]any{"term": map[string]any{field: map[string]any{
		"value":            value,
		"case_insensitive": true,
		"boost":            boost,
	}}}
}

var keywordMatchFields = []string{
	"title^4", "item_names^3", "brands^3", "search_keywords^2.5",
	"lot_names^2", "decision_brief^1.8", "semantic_tags^1.8",
	"requirements^1.5", "flexible_attributes^1.2",
	"buyer", "winners", "candidates", "scopes", "item_specs", "text",
}

func orgPhraseClause(field, value string) map[string]any {
	return map[string]any{"match_phrase": map[string]any{field: value}}
}

func buildOrgFilterClause(field, raw string) any {
	aliases, excludes := ExpandOrgFilterQuery(raw)
	if len(aliases) == 0 {
		return orgPhraseClause(field, raw)
	}
	if len(aliases) == 1 && len(excludes) == 0 {
		return orgPhraseClause(field, aliases[0])
	}
	should := make([]any, 0, len(aliases))
	for _, a := range aliases {
		clause := orgPhraseClause(field, a)
		should = append(should, wrapAliasWithPrefixExcludes(clause, a, excludes, []string{field}))
	}
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}

func wrapAliasWithPrefixExcludes(clause map[string]any, alias string, excludes []string, fields []string) any {
	apEx := AliasPrefixExcludes(alias, excludes)
	if len(apEx) == 0 {
		return clause
	}
	mustNot := make([]any, 0, len(apEx))
	for _, ex := range apEx {
		if len(fields) == 1 {
			mustNot = append(mustNot, map[string]any{"match_phrase": map[string]any{fields[0]: ex}})
		} else {
			mustNot = append(mustNot, map[string]any{"multi_match": map[string]any{
				"query":  ex,
				"fields": fields,
				"type":   "phrase",
			}})
		}
	}
	return map[string]any{"bool": map[string]any{
		"must":     clause,
		"must_not": mustNot,
	}}
}

// keywordMatchClause treats each positive keyword/phrase atomically with bidirectional brand/org
// alias expansion so queries like "Mindray" or "中建三局" match canonicalized notices and vice versa.
func keywordMatchClause(kw string) map[string]any {
	aliases, excludes, isBrand := PositiveTextQuery(kw)
	if len(aliases) <= 1 && len(excludes) == 0 {
		return keywordMatchClauseRaw(kw)
	}
	kwLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(kw)))
	should := make([]any, 0, len(aliases)*2)
	for _, alias := range aliases {
		if isBrand {
			should = append(should, termCaseInsensitiveBoost("brands.raw", alias, 3.0))
		}
		if strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) != kwLow && IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		mm := map[string]any{"multi_match": map[string]any{
			"query":       alias,
			"fields":      keywordMatchFields,
			"type":        "phrase",
			"tie_breaker": 0.3,
		}}
		should = append(should,
			wrapAliasWithPrefixExcludes(termCaseInsensitiveBoost("search_keywords.raw", alias, 3.5), alias, excludes, []string{"search_keywords.raw"}),
			wrapAliasWithPrefixExcludes(termCaseInsensitiveBoost("semantic_tags.raw", alias, 2.5), alias, excludes, []string{"semantic_tags.raw"}),
			wrapAliasWithPrefixExcludes(mm, alias, excludes, keywordMatchFields),
		)
	}
	if len(strings.Fields(kw)) == 1 {
		should = append(should, termCaseInsensitiveBoost("identifiers", kw, 4.0))
	}
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}

func keywordMatchClauseRaw(kw string) map[string]any {
	should := []any{
		termCaseInsensitiveBoost("search_keywords.raw", kw, 3.5),
		termCaseInsensitiveBoost("brands.raw", kw, 3.0),
		termCaseInsensitiveBoost("semantic_tags.raw", kw, 2.5),
		map[string]any{"multi_match": map[string]any{
			"query":       kw,
			"fields":      keywordMatchFields,
			"type":        "phrase",
			"tie_breaker": 0.3,
		}},
	}
	if len(strings.Fields(kw)) == 1 {
		should = append(should, termCaseInsensitiveBoost("identifiers", kw, 4.0))
	}
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}

func buildBrandFilterClause(raw string) map[string]any {
	aliases := ExpandBrandAliases(raw, false)
	medAliases := ExpandBrandAliases(raw, true)
	seen := make(map[string]bool, len(aliases)+len(medAliases)+2)
	terms := make([]string, 0, len(aliases)+len(medAliases)+2)
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		low := strings.ToLower(ToHalfwidthASCII(s))
		if !seen[low] {
			seen[low] = true
			terms = append(terms, s)
		}
	}
	add(raw)
	add(ToHalfwidthASCII(raw))
	for _, a := range aliases {
		add(a)
	}
	for _, a := range medAliases {
		add(a)
	}
	rawLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(raw)))
	allowItemSpecsFallback := !IsTierABrand(raw)
	should := make([]any, 0, len(terms)*2)
	for _, t := range terms {
		should = append(should, termCaseInsensitive("brands.raw", t))
		if allowItemSpecsFallback && (strings.ToLower(ToHalfwidthASCII(t)) == rawLow || !IsAmbiguousShortASCIIAlias(t)) {
			should = append(should,
				map[string]any{"match_phrase": map[string]any{"item_specs": map[string]any{"query": t}}},
			)
		}
	}
	if len(should) == 1 {
		return should[0].(map[string]any)
	}
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}

// rankingBaseQuery ensures filter-only bool queries produce a neutral base score of 1.0
// instead of Lucene's 0.0 so function_score boost_mode="multiply" evaluates ranking weights.
func rankingBaseQuery(boolQuery map[string]any) map[string]any {
	if _, hasMust := boolQuery["must"]; hasMust {
		return map[string]any{"bool": boolQuery}
	}
	copied := make(map[string]any, len(boolQuery)+1)
	for k, v := range boolQuery {
		copied[k] = v
	}
	copied["must"] = map[string]any{"match_all": map[string]any{}}
	return map[string]any{"bool": copied}
}

func wrapRankingQuery(boolQuery map[string]any, sort api.PublicSort, anchoredAt time.Time) map[string]any {
	origin := anchoredAt.UTC().Format(time.RFC3339)
	switch normalizePublicSort(sort) {
	case api.PublicSortOpportunity:
		return map[string]any{"function_score": map[string]any{
			"query":      rankingBaseQuery(boolQuery),
			"score_mode": "multiply",
			"boost_mode": "multiply",
			"functions": []any{
				map[string]any{"exp": map[string]any{"effective_published_at": map[string]any{"origin": origin, "offset": "2d", "scale": "10d", "decay": 0.5}}},
				map[string]any{"filter": map[string]any{"bool": map[string]any{"must_not": []any{map[string]any{"exists": map[string]any{"field": "effective_published_at"}}}}}, "weight": 0.3},
				map[string]any{"filter": map[string]any{"bool": map[string]any{
					"should": []any{
						terms("project_stage", []string{"announced", "amended", "intent"}),
						term("has_open_lots", true),
					},
					"minimum_should_match": 1,
				}}, "weight": 1.85},
				map[string]any{"filter": map[string]any{"bool": map[string]any{
					"must_not": []any{term("has_open_lots", true)},
					"should": []any{
						terms("notice_type", []string{"award", "candidate", "contract", "termination", "failure", "acceptance"}),
						terms("project_stage", []string{"awarded", "contracted", "candidate_published", "failed", "terminated", "accepted", "shortlisted"}),
					},
					"minimum_should_match": 1,
				}}, "weight": 0.15},
				map[string]any{"filter": map[string]any{"range": map[string]any{"bid_submission_at": map[string]any{"gt": origin}}}, "weight": 1.35},
				map[string]any{"filter": map[string]any{"range": map[string]any{"bid_submission_at": map[string]any{"lte": origin}}}, "weight": 0.55},
				map[string]any{"filter": map[string]any{"range": map[string]any{"doc_obtain_end_at": map[string]any{"lte": origin}}}, "weight": 0.45},
				map[string]any{"filter": map[string]any{"exists": map[string]any{"field": "decision_brief"}}, "weight": 1.1},
				map[string]any{"filter": map[string]any{"exists": map[string]any{"field": "effective_amount_cny"}}, "weight": 1.1},
			},
		}}
	case api.PublicSortResearch:
		return map[string]any{"function_score": map[string]any{
			"query":      rankingBaseQuery(boolQuery),
			"score_mode": "multiply",
			"boost_mode": "multiply",
			"functions": []any{
				map[string]any{"exp": map[string]any{"effective_published_at": map[string]any{"origin": origin, "offset": "30d", "scale": "180d", "decay": 0.85}}},
				map[string]any{"filter": terms("notice_type", []string{"award", "candidate", "contract"}), "weight": 2.5},
				map[string]any{"filter": terms("notice_type", []string{"tender", "amendment", "intent"}), "weight": 0.4},
				map[string]any{"filter": map[string]any{"bool": map[string]any{
					"should":               []any{map[string]any{"exists": map[string]any{"field": "winners"}}, map[string]any{"exists": map[string]any{"field": "candidates"}}},
					"minimum_should_match": 1,
				}}, "weight": 1.2},
				map[string]any{"filter": map[string]any{"exists": map[string]any{"field": "award_amount_cny"}}, "weight": 1.15},
				map[string]any{"filter": map[string]any{"exists": map[string]any{"field": "brands"}}, "weight": 1.15},
				map[string]any{"filter": map[string]any{"exists": map[string]any{"field": "decision_brief"}}, "weight": 1.1},
			},
		}}
	case api.PublicSortUrgent:
		return map[string]any{"function_score": map[string]any{
			"query":      rankingBaseQuery(boolQuery),
			"score_mode": "multiply",
			"boost_mode": "multiply",
			"functions": []any{
				map[string]any{
					"filter": map[string]any{"range": map[string]any{"bid_submission_at": map[string]any{"gt": origin}}},
					"exp":    map[string]any{"bid_submission_at": map[string]any{"origin": origin, "offset": "0s", "scale": "5d", "decay": 0.5}},
					"weight": 2.0,
				},
				map[string]any{"filter": map[string]any{"range": map[string]any{"bid_submission_at": map[string]any{"lte": origin}}}, "weight": 0.15},
				map[string]any{"filter": map[string]any{"bool": map[string]any{"must_not": []any{map[string]any{"exists": map[string]any{"field": "bid_submission_at"}}}}}, "weight": 0.15},
			},
		}}
	default:
		return map[string]any{"bool": boolQuery}
	}
}

func terms(field string, values []string) map[string]any {
	return map[string]any{"terms": map[string]any{field: values}}
}

func timeRange(from, before *time.Time) map[string]time.Time {
	r := map[string]time.Time{}
	if from != nil {
		r["gte"] = from.UTC()
	}
	if before != nil {
		r["lt"] = before.UTC()
	}
	return r
}

func amountRange(low, high *float64) map[string]float64 {
	r := map[string]float64{}
	if low != nil {
		r["gte"] = *low
	}
	if high != nil {
		r["lte"] = *high
	}
	return r
}

func (s *PublicOpenSearch) openPIT(ctx context.Context, generation string) (string, error) {
	var result struct {
		PIT    string `json:"pit_id"`
		Shards struct {
			Failed int `json:"failed"`
		} `json:"_shards"`
	}
	_, err := s.call(ctx, http.MethodPost, "/"+s.prefix+generation+"/_search/point_in_time",
		url.Values{"keep_alive": {publicPITLifetime}, "allow_partial_pit_creation": {"false"}}, nil, &result)
	if err == nil && (result.PIT == "" || len(result.PIT) > maxPublicCursor/2 || result.Shards.Failed != 0) {
		err = errors.New("search: invalid public snapshot")
	}
	return result.PIT, err
}

func (s *PublicOpenSearch) closePIT(ctx context.Context, pitID string) {
	if strings.TrimSpace(pitID) == "" {
		return
	}
	closeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Second)
	defer cancel()
	_, _ = s.call(closeCtx, http.MethodDelete, "/_search/point_in_time", nil, map[string]any{"pit_id": []string{pitID}}, nil)
}

type publicSearcher struct {
	index     *PublicOpenSearch
	authority api.PublicAuthority
	codec     cipher.AEAD
}

type publicPageToken struct {
	BoundTo       [32]byte
	Generation    string
	Activation    string
	Expires       time.Time
	AnchoredAt    *time.Time `json:"anchored_at,omitempty"`
	PIT           string
	After         []json.RawMessage
	Offset        int        `json:"offset,omitempty"`
	TotalHits     *int64     `json:"total_hits,omitempty"`
	TotalRelation string     `json:"total_relation,omitempty"`
	CovEarliest   *time.Time `json:"cov_earliest,omitempty"`
	CovLatest     *time.Time `json:"cov_latest,omitempty"`
	CovSources    int        `json:"cov_sources,omitempty"`
}

func NewPublicSearcher(index *PublicOpenSearch, authority api.PublicAuthority, cursorKey []byte) (api.PublicSearcher, error) {
	if index == nil || authority == nil || len(cursorKey) != 32 {
		return nil, errors.New("search: public query requires OpenSearch, an authority, and a 32-byte secret cursor key")
	}
	block, err := aes.NewCipher(cursorKey)
	if err != nil {
		return nil, err
	}
	codec, err := cipher.NewGCMWithRandomNonce(block)
	if err != nil {
		return nil, err
	}
	return &publicSearcher{index: index, authority: authority, codec: codec}, nil
}

func trimPublicQuery(q api.PublicQuery) api.PublicQuery {
	q.Text = strings.TrimSpace(q.Text)
	q.Buyer = strings.TrimSpace(q.Buyer)
	q.Agency = strings.TrimSpace(q.Agency)
	q.ProjectOwner = strings.TrimSpace(q.ProjectOwner)
	q.Winner = strings.TrimSpace(q.Winner)
	q.ConsortiumRole = strings.ToLower(strings.TrimSpace(q.ConsortiumRole))
	q.Candidate = strings.TrimSpace(q.Candidate)
	q.SingleSourceSupplier = strings.TrimSpace(q.SingleSourceSupplier)
	q.FundingSource = strings.TrimSpace(q.FundingSource)
	q.Brand = strings.TrimSpace(q.Brand)
	for _, sp := range []*[]string{&q.Brands, &q.Buyers, &q.Winners} {
		if len(*sp) > 0 {
			trimmed := make([]string, len(*sp))
			for i, s := range *sp {
				trimmed[i] = strings.TrimSpace(s)
			}
			*sp = trimmed
		}
	}
	q.Requirement = strings.TrimSpace(q.Requirement)
	q.SMEPolicy = strings.TrimSpace(q.SMEPolicy)
	q.Tag = strings.TrimSpace(q.Tag)
	q.ProjectID = strings.TrimSpace(q.ProjectID)
	q.ProjectStage = strings.TrimSpace(q.ProjectStage)
	if len(q.ExcludeProjectStages) > 0 {
		trimmed := make([]string, len(q.ExcludeProjectStages))
		for i, s := range q.ExcludeProjectStages {
			trimmed[i] = strings.TrimSpace(s)
		}
		q.ExcludeProjectStages = trimmed
	}
	if len(q.ExcludeCategories) > 0 {
		trimmed := make([]string, len(q.ExcludeCategories))
		for i, c := range q.ExcludeCategories {
			trimmed[i] = strings.TrimSpace(c)
		}
		q.ExcludeCategories = trimmed
	}
	if len(q.ExcludeMethods) > 0 {
		trimmed := make([]string, len(q.ExcludeMethods))
		for i, m := range q.ExcludeMethods {
			trimmed[i] = strings.TrimSpace(m)
		}
		q.ExcludeMethods = trimmed
	}
	return q
}

func (s *publicSearcher) Search(ctx context.Context, request api.PublicSearchRequest) (api.PublicSearchPage, error) {
	ctx, cancel := context.WithTimeout(ctx, publicQueryTimeout)
	defer cancel()
	scope, ok := reqctx.From(ctx)
	if !ok || scope.Validate() != nil || scope.Tenant == "" || scope.Purpose == "" ||
		(scope.Principal.Kind != "user" && scope.Principal.Kind != "service") {
		return api.PublicSearchPage{}, api.ErrPublicDenied
	}
	request.Query = trimPublicQuery(request.Query)
	if !validPublicQuery(request) {
		return api.PublicSearchPage{}, api.ErrPublicRequest
	}
	rawGroupBy := request.GroupBy
	request.GroupBy = normalizePublicGroupBy(request.GroupBy)
	defaultNoticeKind := shouldDefaultNoticeKind(request.Query, rawGroupBy, request.GroupBy)
	effectiveSort := normalizePublicSort(request.Sort)
	binding, err := json.Marshal(struct {
		Query             api.PublicQuery
		Sort              api.PublicSort
		GroupBy           api.PublicGroupBy
		DefaultNoticeKind bool
		Size              int
		Scope             reqctx.Context
	}{request.Query, effectiveSort, request.GroupBy, defaultNoticeKind, request.PageSize, scope})
	if err != nil {
		return api.PublicSearchPage{}, api.ErrPublicRequest
	}
	fingerprint := sha256.Sum256(binding)
	token := publicPageToken{BoundTo: fingerprint, Expires: time.Now().Add(publicCursorTTL).UTC()}
	if request.Cursor != "" {
		token, err = s.decode(request.Cursor)
		if err != nil || token.BoundTo != fingerprint || !time.Now().Before(token.Expires) {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
		if request.GroupBy == api.PublicGroupByProject {
			if token.Offset < 1 || token.Offset >= maxCollapseWindow || len(token.After) != 0 {
				return api.PublicSearchPage{}, api.ErrPublicCursor
			}
		} else if token.Offset != 0 {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
	}
	current, err := s.index.Current(ctx)
	if err != nil {
		return api.PublicSearchPage{}, api.ErrPublicUnavailable
	}
	if request.Cursor != "" && (token.Generation != current.Generation || token.Activation != current.Activation) {
		return api.PublicSearchPage{}, api.ErrPublicCursor
	}

	var openedPIT string
	keepPIT := false
	defer func() {
		if openedPIT != "" && !keepPIT {
			s.index.closePIT(ctx, openedPIT)
		}
	}()
	if request.Cursor == "" {
		anchored := time.Now().UTC().Truncate(time.Second)
		token.AnchoredAt = &anchored
		token.Generation, token.Activation = current.Generation, current.Activation
		// Skip CREATE_PIT / DELETE_PIT on cursorless page-1 queries; page 2+ lazily opens a PIT.
		token.PIT = ""
	} else {
		if token.AnchoredAt == nil {
			anchored := time.Now().UTC().Truncate(time.Second)
			token.AnchoredAt = &anchored
		}
		if token.PIT == "" {
			token.PIT, err = s.index.openPIT(ctx, current.Generation)
			if err != nil {
				return api.PublicSearchPage{}, api.ErrPublicUnavailable
			}
			openedPIT = token.PIT
		}
	}
	var allowedSources []string
	if provider, ok := s.authority.(api.PublicSourceScopeProvider); ok {
		allowedSources, err = provider.AllowedPublicSources(ctx)
		if errors.Is(err, api.ErrPublicDenied) {
			return api.PublicSearchPage{}, api.ErrPublicDenied
		}
		if err != nil {
			return api.PublicSearchPage{}, api.ErrPublicUnavailable
		}
		if allowedSources == nil {
			allowedSources = []string{}
		}
	}
	found, err := s.index.findInGeneration(ctx, current.Generation, token.PIT, request.Query, effectiveSort, request.GroupBy, defaultNoticeKind, *token.AnchoredAt, token.After, token.Offset, request.PageSize, allowedSources)
	if request.Cursor != "" && errors.Is(err, errPublicPIT) {
		freshPIT, pitErr := s.index.openPIT(ctx, current.Generation)
		if pitErr != nil {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
		openedPIT = freshPIT
		found, err = s.index.findInGeneration(ctx, current.Generation, freshPIT, request.Query, effectiveSort, request.GroupBy, defaultNoticeKind, *token.AnchoredAt, token.After, token.Offset, request.PageSize, allowedSources)
		if errors.Is(err, errPublicPIT) {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
		if err == nil {
			token.PIT = freshPIT
		}
	}
	if err != nil {
		return api.PublicSearchPage{}, api.ErrPublicUnavailable
	}
	// A changed alias stales the page before the final authorization call.
	recheck, err := s.index.Current(ctx)
	if err != nil {
		return api.PublicSearchPage{}, api.ErrPublicUnavailable
	}
	if recheck.Generation != current.Generation || recheck.Activation != current.Activation {
		if request.Cursor != "" {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
		return api.PublicSearchPage{}, api.ErrPublicUnavailable
	}
	current.IndexedAt = s.index.CachedIndexedAt(current)
	if request.Cursor == "" {
		token.CovEarliest = found.CovEarliest
		token.CovLatest = found.CovLatest
		token.CovSources = found.CovSources
	}
	page, err := s.authorizedPage(ctx, request, effectiveSort, defaultNoticeKind, token, current, found, allowedSources)
	if err == nil && page.NextCursor != "" {
		keepPIT = true
	}
	return page, err
}

func validPublicAmount(v *float64) bool {
	return v == nil || (!math.IsNaN(*v) && !math.IsInf(*v, 0) && *v >= 0 && *v <= maxPublicAmountCNY)
}

func validPublicQueryFilters(q api.PublicQuery) bool {
	if strings.TrimSpace(q.Text) != "" {
		if _, err := ParseTextExpr(q.Text); err != nil {
			return false
		}
	}
	if q.SMEReserved != nil && *q.SMEReserved && q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		return false
	}
	if (q.Kind != "" && !validPublicKind(q.Kind)) ||
		(q.From != nil && q.Before != nil && !q.From.Before(*q.Before)) ||
		(q.DeadlineFrom != nil && q.DeadlineBefore != nil && !q.DeadlineFrom.Before(*q.DeadlineBefore)) ||
		(q.DocObtainFrom != nil && q.DocObtainBefore != nil && !q.DocObtainFrom.Before(*q.DocObtainBefore)) ||
		!validPublicAmount(q.MinBudgetCNY) || !validPublicAmount(q.MaxBudgetCNY) ||
		!validPublicAmount(q.MinMaxPriceCNY) || !validPublicAmount(q.MaxMaxPriceCNY) ||
		!validPublicAmount(q.MinAwardCNY) || !validPublicAmount(q.MaxAwardCNY) ||
		!validPublicAmount(q.MinAmountCNY) || !validPublicAmount(q.MaxAmountCNY) ||
		(q.MinBudgetCNY != nil && q.MaxBudgetCNY != nil && *q.MinBudgetCNY > *q.MaxBudgetCNY) ||
		(q.MinMaxPriceCNY != nil && q.MaxMaxPriceCNY != nil && *q.MinMaxPriceCNY > *q.MaxMaxPriceCNY) ||
		(q.MinAwardCNY != nil && q.MaxAwardCNY != nil && *q.MinAwardCNY > *q.MaxAwardCNY) ||
		(q.MinAmountCNY != nil && q.MaxAmountCNY != nil && *q.MinAmountCNY > *q.MaxAmountCNY) {
		return false
	}
	if q.ConsortiumRole != "" && q.ConsortiumRole != "lead" && q.ConsortiumRole != "member" {
		return false
	}
	for _, value := range []string{
		q.Text, q.Identifier, q.Domain, q.Region, q.NoticeType,
		q.ProcurementCategory, q.Category, q.Method, q.TradingSystem,
		q.ProjectID, q.ProjectStage,
		q.Buyer, q.Agency, q.ProjectOwner, q.Winner, q.ConsortiumRole, q.Candidate, q.SingleSourceSupplier,
		q.FundingSource, q.Brand, q.Requirement, q.SMEPolicy, q.Tag, q.EvaluationMethod,
	} {
		if len(value) > 512 || !utf8.ValidString(value) {
			return false
		}
	}
	for _, list := range [][]string{
		q.KeywordsAny, q.KeywordsAll, q.ExcludeKeywords, q.TitleKeywords,
		q.Regions, q.NoticeTypes, q.ProcurementCategories,
		q.Brands, q.Buyers, q.Winners,
		q.Categories, q.ExcludeCategories, q.Methods, q.ExcludeMethods, q.TradingSystems, q.ProjectStages, q.ExcludeProjectStages, q.Tags, q.EvaluationMethods,
	} {
		if len(list) > maxPublicFilterItems {
			return false
		}
		for _, item := range list {
			if strings.TrimSpace(item) == "" || len(item) > 512 || !utf8.ValidString(item) {
				return false
			}
		}
	}
	return true
}

func validPublicQuery(request api.PublicSearchRequest) bool {
	q := request.Query
	if request.PageSize < 1 || request.PageSize > 50 || len(request.Cursor) > maxPublicCursor ||
		!validPublicSortMode(request.Sort) ||
		!validPublicGroupBy(request.GroupBy) ||
		(request.GroupBy == api.PublicGroupByProject && q.Kind != "" && q.Kind != api.PublicNotice) ||
		(q.ConsortiumRole != "" && q.Winner == "" && len(q.Winners) == 0) {
		return false
	}
	return validPublicQueryFilters(q)
}

func (s *publicSearcher) authorizedPage(ctx context.Context, request api.PublicSearchRequest, effectiveSort api.PublicSort, defaultNoticeKind bool, token publicPageToken, current PublicPublication, found publicFindResult, allowedSources []string) (api.PublicSearchPage, error) {
	candidates := found.Candidates
	cov := buildBaseCoverageContext(current, allowedSources, token.CovEarliest, token.CovLatest, token.CovSources, nil)
	page := api.PublicSearchPage{
		Hits:            make([]api.PublicHit, 0, request.PageSize),
		IndexedAt:       current.IndexedAt,
		TotalHits:       found.TotalHits,
		TotalRelation:   found.TotalRelation,
		Facets:          found.Facets,
		CoverageContext: cov,
	}
	if request.Cursor != "" && request.GroupBy == api.PublicGroupByProject && page.TotalHits == nil && token.TotalHits != nil {
		th := *token.TotalHits
		page.TotalHits = &th
		page.TotalRelation = token.TotalRelation
	}
	if len(candidates) == 0 {
		// Preserve single-call authority check even when OpenSearch returns zero candidates.
		verified, err := s.authority.AuthorizePublicSearch(ctx, request.Query, []api.PublicRef{})
		if errors.Is(err, api.ErrPublicDenied) {
			return api.PublicSearchPage{}, api.ErrPublicDenied
		}
		if err != nil || ctx.Err() != nil || len(verified) != 0 {
			return api.PublicSearchPage{}, api.ErrPublicUnavailable
		}
		if !time.Now().Before(token.Expires) {
			return api.PublicSearchPage{}, api.ErrPublicCursor
		}
		zero := int64(0)
		page.TotalHits = &zero
		page.TotalRelation = "eq"
		page.Facets = nil
		enrichCoverageContext(ctx, s.authority, page.CoverageContext, true)
		return page, nil
	}
	batchBaseOffset := token.Offset
	withheldAny := false
	seenHitRefs := make(map[api.PublicRef]bool, request.PageSize+8)
	stripUnverifiedAggs := func() {
		if withheldAny {
			page.Facets = nil
			page.TotalHits = nil
			page.TotalRelation = ""
		}
		enrichCoverageContext(ctx, s.authority, page.CoverageContext, withheldAny || len(page.Hits) == 0)
	}
	for refill := 0; ; refill++ {
		for offset := 0; offset < len(candidates); {
			// Authorize progressively in bounded chunks so small page_size requests
			// do not verify all 256 candidates when the first chunk already yields
			// page_size hits plus one verified lookahead for next_cursor.
			need := request.PageSize + 1 - len(page.Hits)
			chunkLen := max(need, minPublicAuthChunk)
			end := min(offset+chunkLen, len(candidates))
			chunk := candidates[offset:end]

			refs := make([]api.PublicRef, len(chunk))
			allowed := make(map[api.PublicRef]*api.PublicHit, len(chunk))
			for i, candidate := range chunk {
				refs[i] = candidate.Ref
				allowed[candidate.Ref] = nil
			}
			var verified []api.PublicHit
			var err error
			detailedAuth := false
			rightsDeniedOrStale := false
			if detailed, ok := s.authority.(api.PublicDetailedAuthority); ok {
				detailedAuth = true
				var batch api.PublicSearchAuthBatch
				batch, err = detailed.AuthorizePublicSearchDetailed(ctx, request.Query, refs)
				verified = batch.Hits
				rightsDeniedOrStale = batch.RightsDeniedOrStale
			} else {
				verified, err = s.authority.AuthorizePublicSearch(ctx, request.Query, refs)
			}
			if errors.Is(err, api.ErrPublicDenied) {
				return api.PublicSearchPage{}, api.ErrPublicDenied
			}
			if err != nil || ctx.Err() != nil {
				return api.PublicSearchPage{}, api.ErrPublicUnavailable
			}
			if !time.Now().Before(token.Expires) {
				return api.PublicSearchPage{}, api.ErrPublicCursor
			}
			if detailedAuth && rightsDeniedOrStale {
				withheldAny = true
			}
			for i := range verified {
				hit := verified[i]
				if prior, inBatch := allowed[hit.Ref]; !inBatch || prior != nil {
					return api.PublicSearchPage{}, api.ErrPublicUnavailable
				}
				allowed[hit.Ref] = &hit
			}
			for idxInChunk, candidate := range chunk {
				hit := allowed[candidate.Ref]
				if hit == nil {
					if !detailedAuth {
						withheldAny = true
					}
					continue
				}
				if seenHitRefs[hit.Ref] {
					continue
				}
				if len(page.Hits) == request.PageSize {
					if request.GroupBy == api.PublicGroupByProject && token.Offset >= maxCollapseWindow {
						stripUnverifiedAggs()
						return page, nil
					}
					if withheldAny {
						token.TotalHits = nil
						token.TotalRelation = ""
						token.CovEarliest = nil
						token.CovLatest = nil
						token.CovSources = 0
					} else if page.TotalHits != nil {
						th := *page.TotalHits
						token.TotalHits = &th
						token.TotalRelation = page.TotalRelation
					}
					token.Expires = time.Now().Add(publicCursorTTL).UTC()
					// The next request checks this lookahead again under current rights.
					page.NextCursor, err = s.encode(token)
					if err != nil {
						return api.PublicSearchPage{}, api.ErrPublicUnavailable
					}
					stripUnverifiedAggs()
					return page, nil
				}
				seenHitRefs[hit.Ref] = true
				page.Hits = append(page.Hits, *hit)
				if request.GroupBy == api.PublicGroupByProject {
					colOff := candidate.CollapseOffset
					if colOff == 0 && (batchBaseOffset > 0 || offset > 0 || idxInChunk > 0) {
						colOff = batchBaseOffset + offset + idxInChunk
					}
					token.Offset = colOff + 1
					token.After = nil
				} else {
					token.After = candidate.Sort
				}
			}
			offset = end
		}

		// Bounded cursor refill: if authority filtered out enough candidates that we have not
		// yet collected page_size + 1 verified hits, and OpenSearch returned a full batch, fetch
		// the next batch within the same generation/snapshot instead of truncating the page or cursor.
		if refill >= maxPublicAuthRefills || found.RequestedSize <= 0 || found.RawHitCount < found.RequestedSize || token.AnchoredAt == nil {
			break
		}
		var nextAfter []json.RawMessage
		nextFrom := 0
		if request.GroupBy == api.PublicGroupByProject {
			nextFrom = batchBaseOffset + found.RawHitCount
			if nextFrom >= maxCollapseWindow {
				break
			}
		} else {
			if len(found.LastSort) == 0 {
				break
			}
			nextAfter = found.LastSort
		}
		nextFound, err := s.index.findInGeneration(
			ctx, current.Generation, token.PIT, request.Query, effectiveSort,
			request.GroupBy, defaultNoticeKind, *token.AnchoredAt, nextAfter, nextFrom,
			request.PageSize, allowedSources,
		)
		if err != nil {
			if request.Cursor != "" && errors.Is(err, errPublicPIT) {
				return api.PublicSearchPage{}, api.ErrPublicCursor
			}
			return api.PublicSearchPage{}, api.ErrPublicUnavailable
		}
		recheck, err := s.index.Current(ctx)
		if err != nil {
			return api.PublicSearchPage{}, api.ErrPublicUnavailable
		}
		if recheck.Generation != current.Generation || recheck.Activation != current.Activation {
			if request.Cursor != "" {
				return api.PublicSearchPage{}, api.ErrPublicCursor
			}
			return api.PublicSearchPage{}, api.ErrPublicUnavailable
		}
		found = nextFound
		candidates = nextFound.Candidates
		batchBaseOffset = nextFrom
		if len(candidates) == 0 {
			break
		}
	}
	if len(page.Hits) == 0 {
		// Every raw candidate was withheld by authority; do not leak filtered-out index totals/facets.
		zero := int64(0)
		page.TotalHits = &zero
		page.TotalRelation = "eq"
		page.Facets = nil
		enrichCoverageContext(ctx, s.authority, page.CoverageContext, true)
	} else {
		stripUnverifiedAggs()
	}
	return page, nil
}

var publicCursorAAD = []byte("miaoqia/public-search/cursor/v1")

func (s *publicSearcher) encode(token publicPageToken) (string, error) {
	raw, err := json.Marshal(token)
	if err != nil {
		return "", err
	}
	encoded := base64.RawURLEncoding.EncodeToString(s.codec.Seal(nil, nil, raw, publicCursorAAD))
	if len(encoded) > maxPublicCursor {
		return "", errors.New("search: oversized public cursor")
	}
	return encoded, nil
}

func (s *publicSearcher) decode(encoded string) (publicPageToken, error) {
	var token publicPageToken
	raw, err := base64.RawURLEncoding.Strict().DecodeString(encoded)
	if err != nil || base64.RawURLEncoding.EncodeToString(raw) != encoded {
		return token, api.ErrPublicCursor
	}
	plain, err := s.codec.Open(nil, nil, raw, publicCursorAAD)
	if err != nil {
		return token, err
	}
	err = json.Unmarshal(plain, &token)
	return token, err
}

func buildSingleTextClauseRaw(clause string) any {
	multiMatch := map[string]any{"multi_match": map[string]any{
		"query":  clause,
		"fields": []string{"title^3", "lot_names^2", "item_names^2", "brands^2", "search_keywords^2", "semantic_tags^2", "flexible_attributes^1.5", "requirements^1.5", "buyer", "winners", "candidates", "decision_brief", "scopes", "item_specs", "text"},
		"type":   "phrase",
	}}
	if fields := strings.Fields(clause); len(fields) == 1 {
		return map[string]any{"bool": map[string]any{
			"should":               []any{multiMatch, termCaseInsensitive("identifiers", fields[0])},
			"minimum_should_match": 1,
		}}
	}
	return multiMatch
}

func buildSingleTextClause(clause string) any {
	aliases, excludes, isBrand := PositiveTextQuery(clause)
	if len(aliases) <= 1 && len(excludes) == 0 {
		return buildSingleTextClauseRaw(clause)
	}
	clauseLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(clause)))
	should := make([]any, 0, len(aliases)*2)
	for _, alias := range aliases {
		if isBrand {
			should = append(should, termCaseInsensitive("brands.raw", alias))
		}
		if strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) != clauseLow && IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		mm := map[string]any{"multi_match": map[string]any{
			"query":  alias,
			"fields": textSearchFields,
			"type":   "phrase",
		}}
		should = append(should, wrapAliasWithPrefixExcludes(mm, alias, excludes, textSearchFields))
	}
	if fields := strings.Fields(clause); len(fields) == 1 {
		should = append(should, termCaseInsensitive("identifiers", fields[0]))
	}
	return map[string]any{"bool": map[string]any{
		"should":               should,
		"minimum_should_match": 1,
	}}
}
