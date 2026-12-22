package bff

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

const (
	awardItemsDefaultLimit = 20
	awardItemsMaxLimit     = 50
)

// AwardItemSearchInput 是 POST /v1/award-items/search 的经 BFF 校验输入。
type AwardItemSearchInput struct {
	Query          string
	Brand          string
	Model          string
	Category       string
	Region         string
	Buyer          string
	Winner         string
	Unit           string
	TaxRegime      string
	QuoteSources   []string
	DateFrom        *time.Time
	DateTo          *time.Time
	ComparableOnly  bool
	IncludeUnpriced bool
	Sort            string
	Limit          int
	Cursor         string
}

// AwardItemCoverageContext 描述本次 SKU 单价检索结果的数据范围、覆盖状态与区域裁剪计数。
type AwardItemCoverageContext struct {
	GeneratedAt             time.Time      `json:"generated_at"`
	MatchedSourceCount      int64          `json:"matched_source_count"`
	TotalQuotesInScope      int64          `json:"total_quotes_in_scope"`
	ComparableQuotesInScope int64          `json:"comparable_quotes_in_scope"`
	DistinctProjectCount    int64          `json:"distinct_project_count"`
	RegionBounds            []string       `json:"region_bounds"`
	ActiveSourceCount       *int           `json:"active_source_count,omitempty"`
	EarliestPublishedAt     *time.Time     `json:"earliest_published_at,omitempty"`
	LatestPublishedAt       *time.Time     `json:"latest_published_at,omitempty"`
	SourceHealthSummary     map[string]int `json:"source_health_summary,omitempty"`
	RegionFilteredCount     *int           `json:"region_filtered_count,omitempty"`
}

// AwardItemSearchView 是 POST /v1/award-items/search 的对外响应模型。
type AwardItemSearchView struct {
	TotalQuotes          int64                    `json:"total_quotes"`
	ComparableQuotes     int64                    `json:"comparable_quotes"`
	ComparableQuoteRows  int64                    `json:"comparable_quote_rows"`
	ComparableProjects   int64                    `json:"comparable_projects"`
	DistinctProjectCount int64                    `json:"distinct_project_count"`
	QuoteSourceBreakdown map[string]int64         `json:"quote_source_breakdown"`
	UnitDistribution     map[string]int64         `json:"unit_distribution"`
	DateBounds           api.AwardItemDateBounds  `json:"date_bounds"`
	RegionBounds         []string                 `json:"region_bounds"`
	PriceGroups          []api.AwardItemPriceGroup `json:"price_groups"`
	Items                []api.AwardItemQuoteItem `json:"items"`
	CoverageContext      AwardItemCoverageContext `json:"coverage_context"`
	NextCursor           string                   `json:"next_cursor,omitempty"`
	Capped               bool                     `json:"capped,omitempty"`
}

func validateAwardItemSort(sort string) (string, error) {
	s := strings.TrimSpace(sort)
	if s == "" {
		return "published_desc", nil
	}
	switch s {
	case "published_desc", "unit_price_asc", "unit_price_desc":
		return s, nil
	case "price_asc":
		return "unit_price_asc", nil
	case "price_desc":
		return "unit_price_desc", nil
	default:
		return "", &Error{Status: 400, Code: "invalid_request", Detail: "不支持的 sort 排序方式，支持: published_desc, unit_price_asc, unit_price_desc"}
	}
}

func validateAwardItemTaxRegime(regime string) (string, error) {
	r := strings.TrimSpace(regime)
	if r == "" {
		return "", nil
	}
	switch r {
	case "tax_included", "tax_excluded", "vat_rate_stated", "unknown":
		return r, nil
	default:
		return "", &Error{Status: 400, Code: "invalid_request", Detail: "不支持的 tax_regime 口径"}
	}
}

func normalizeQuoteSources(sources []string) ([]string, error) {
	if len(sources) == 0 {
		return nil, nil
	}
	seen := make(map[string]struct{}, len(sources))
	out := make([]string, 0, len(sources))
	for _, raw := range sources {
		s := strings.TrimSpace(raw)
		switch s {
		case "body_item", "contract_item", "boq_attachment":
			if _, ok := seen[s]; !ok {
				seen[s] = struct{}{}
				out = append(out, s)
			}
		default:
			return nil, &Error{Status: 400, Code: "invalid_request", Detail: "不支持的 quote_sources 来源类型"}
		}
	}
	slices.Sort(out)
	return out, nil
}

func normalizeAwardItemRegion(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", nil
	}
	if trimmed == "000000" || trimmed == "100000" || trimmed == "全国" {
		return "", nil
	}
	normSingle, normList, conflict := canon.NormalizeRegionsSlice(trimmed, nil)
	if conflict != "" {
		return "", &Error{Status: 400, Code: "invalid_request", Detail: "region 参数无效: " + conflict}
	}
	if len(normList) > 1 {
		return "", &Error{Status: 400, Code: "invalid_request", Detail: "SKU 单价检索的 region 仅支持单个省市代码或名称，不支持多省区域别名"}
	}
	code := strings.TrimSpace(normSingle)
	if code == "" && len(normList) == 1 {
		code = strings.TrimSpace(normList[0])
	}
	if code == "" || code == "000000" || code == "100000" {
		return "", nil
	}
	if !canon.IsValidRegionCode6(code) {
		return "", &Error{Status: 400, Code: "invalid_request", Detail: "region 参数无效，请传入有效的 6 位 GB/T 2260 行政区划代码或省市名称（如 330000、浙江、浙江省）"}
	}
	return code, nil
}

// SearchAwardItems 通过独立 SKU 报价平面检索可比单价分位与明细，强制租户权限、区域覆盖、游标签名与只返回 ev_* 引用。
func (s *Service) SearchAwardItems(ctx context.Context, req AwardItemSearchInput) (*AwardItemSearchView, error) {
	rc, err := s.member(ctx)
	if err != nil {
		return nil, err
	}
	if s.Entitlements == nil {
		return nil, failure(503, "entitlement_unavailable")
	}

	sortVal, err := validateAwardItemSort(req.Sort)
	if err != nil {
		return nil, err
	}
	taxRegimeVal, err := validateAwardItemTaxRegime(req.TaxRegime)
	if err != nil {
		return nil, err
	}
	quoteSources, err := normalizeQuoteSources(req.QuoteSources)
	if err != nil {
		return nil, err
	}
	if req.DateFrom != nil && req.DateTo != nil && req.DateFrom.After(*req.DateTo) {
		return nil, &Error{Status: 400, Code: "invalid_request", Detail: "date_from 不能晚于 date_to"}
	}

	limit := req.Limit
	if limit <= 0 {
		limit = awardItemsDefaultLimit
	}
	if limit > awardItemsMaxLimit {
		limit = awardItemsMaxLimit
	}

	regionVal, err := normalizeAwardItemRegion(req.Region)
	if err != nil {
		return nil, err
	}
	covered, err := s.Entitlements.Covered(ctx, api.Object{
		ID:         "pp_00000000000000000000000000",
		Type:       "procurement_project",
		InfoDomain: "INF-PROC",
		Region:     regionVal,
	})
	if err != nil {
		return nil, failure(503, "entitlement_unavailable")
	}
	if !covered {
		return nil, failure(403, "entitlement.coverage_insufficient")
	}

	qVal := strings.TrimSpace(req.Query)
	bVal := strings.TrimSpace(req.Brand)
	mVal := strings.TrimSpace(req.Model)
	cVal := strings.TrimSpace(req.Category)
	if cVal != "" {
		normSingle, normList, _ := canon.NormalizeCategoriesSlice(cVal, nil)
		if normSingle == "" && len(normList) > 0 {
			normSingle = normList[0]
		}
		if normSingle == "" || canon.SubjectCategoryCodeLabel(normSingle) == "" {
			return nil, &Error{Status: 400, Code: "invalid_request", Detail: fmt.Sprintf("不支持的 category=%q", cVal)}
		}
		cVal = normSingle
	}
	buyerVal := strings.TrimSpace(req.Buyer)
	winnerVal := strings.TrimSpace(req.Winner)
	unitVal := strings.TrimSpace(req.Unit)
	var dfNano, dtNano int64
	if req.DateFrom != nil {
		dfNano = req.DateFrom.UTC().UnixNano()
	}
	if req.DateTo != nil {
		dtNano = req.DateTo.UTC().UnixNano()
	}

	bind := bindingOf(
		rc.Tenant,
		rc.Principal.ID,
		"award_items_search",
		qVal, bVal, mVal, cVal, regionVal, buyerVal, winnerVal, unitVal,
		taxRegimeVal, quoteSources, dfNano, dtNano, req.ComparableOnly, req.IncludeUnpriced, sortVal,
	)
	var pos sectionCursor
	if cur := strings.TrimSpace(req.Cursor); cur != "" {
		if pos, err = s.openCursor(cur, bind); err != nil {
			return nil, err
		}
	}
	if pos.Offset >= depthCap {
		return nil, &Error{Status: 422, Code: "limit.safety_cap", Detail: "SKU 报价列表最多翻到 200 条，请缩小筛选条件"}
	}
	effectiveLimit := min(limit, depthCap-pos.Offset)

	if s.AwardItems == nil {
		return nil, failure(503, "public_data_unavailable")
	}
	page, err := s.AwardItems.SearchAwardItems(ctx, api.AwardItemSearchQuery{
		Query:          qVal,
		Brand:          bVal,
		Model:          mVal,
		Category:       cVal,
		Region:         regionVal,
		Buyer:          buyerVal,
		Winner:         winnerVal,
		Unit:           unitVal,
		TaxRegime:      taxRegimeVal,
		QuoteSources:   quoteSources,
		DateFrom:       req.DateFrom,
		DateTo:         req.DateTo,
		ComparableOnly:  req.ComparableOnly,
		IncludeUnpriced: req.IncludeUnpriced,
		Sort:            sortVal,
		Limit:          effectiveLimit,
		Offset:         pos.Offset,
	})
	if err != nil {
		if !errors.Is(err, api.ErrNotWired) {
			s.logger().WarnContext(ctx, "gateway：SKU 单价检索失败", "error", err)
		}
		return nil, failure(503, "public_data_unavailable")
	}
	if page == nil {
		return nil, failure(503, "public_data_unavailable")
	}

	// Defense-in-depth region entitlement check across returned items and region_bounds.
	regCache := make(map[string]bool)
	if regionVal != "" {
		regCache[regionVal] = true
	}
	checkRegionCovered := func(reg string) (bool, error) {
		r := strings.TrimSpace(reg)
		if ok, cached := regCache[r]; cached {
			return ok, nil
		}
		allowed, err := s.Entitlements.Covered(ctx, api.Object{
			ID:         "pp_00000000000000000000000000",
			Type:       "procurement_project",
			InfoDomain: "INF-PROC",
			Region:     r,
		})
		if err != nil {
			return false, failure(503, "entitlement_unavailable")
		}
		regCache[r] = allowed
		return allowed, nil
	}

	filteredItems := make([]api.AwardItemQuoteItem, 0, len(page.Items))
	regionFiltered := 0
	for _, it := range page.Items {
		itemReg := strings.TrimSpace(it.RegionCode)
		if itemReg == "" {
			itemReg = strings.TrimSpace(it.ProvinceCode)
		}
		if itemReg != "" {
			allowed, err := checkRegionCovered(itemReg)
			if err != nil {
				return nil, err
			}
			if !allowed {
				regionFiltered++
				continue
			}
		}
		if it.Categories == nil {
			it.Categories = []string{}
		}
		filteredItems = append(filteredItems, it)
	}

	filteredRegions := make([]string, 0, len(page.RegionBounds))
	regionBoundsFiltered := 0
	for _, prov := range page.RegionBounds {
		p := strings.TrimSpace(prov)
		if p == "" {
			continue
		}
		allowed, err := checkRegionCovered(p)
		if err != nil {
			return nil, err
		}
		if allowed {
			filteredRegions = append(filteredRegions, p)
		} else {
			regionBoundsFiltered++
		}
	}

	priceGroups := page.PriceGroups
	if priceGroups == nil {
		priceGroups = []api.AwardItemPriceGroup{}
	}
	qsBreakdown := page.QuoteSourceBreakdown
	if qsBreakdown == nil {
		qsBreakdown = map[string]int64{}
	}
	unitDist := page.UnitDistribution
	if unitDist == nil {
		unitDist = map[string]int64{}
	}
	totalQuotes := page.TotalQuotes
	comparableQuotes := page.ComparableQuotes
	distinctProjects := page.DistinctProjectCount
	matchedSources := page.MatchedSourceCount
	dateBounds := page.DateBounds

	if regionFiltered > 0 || regionBoundsFiltered > 0 {
		// Prevent uncovered regions' prices, counts, distributions, or bounds from leaking via global aggregates.
		priceGroups = []api.AwardItemPriceGroup{}
		matchedSources = 0
		totalQuotes = int64(len(filteredItems))
		comparableQuotes = 0
		projSeen := make(map[string]struct{}, len(filteredItems))
		qsBreakdown = make(map[string]int64)
		unitDist = make(map[string]int64)
		var minPub, maxPub *time.Time
		for _, it := range filteredItems {
			if it.IsComparableUnitPrice {
				comparableQuotes++
			}
			pk := strings.TrimSpace(it.ProjectID)
			if pk == "" {
				pk = strings.TrimSpace(it.NoticeID)
			}
			if pk != "" {
				projSeen[pk] = struct{}{}
			}
			if qs := strings.TrimSpace(it.QuoteSource); qs != "" {
				qsBreakdown[qs]++
			}
			if un := strings.TrimSpace(it.UnitPriceUnitNorm); un != "" {
				unitDist[un]++
			}
			ts := it.PublishedAt
			if ts == nil {
				obs := it.ObservedAt
				ts = &obs
			}
			if !ts.IsZero() {
				v := ts.UTC()
				if minPub == nil || v.Before(*minPub) {
					c := v
					minPub = &c
				}
				if maxPub == nil || v.After(*maxPub) {
					c := v
					maxPub = &c
				}
			}
		}
		distinctProjects = int64(len(projSeen))
		dateBounds = api.AwardItemDateBounds{
			EarliestPublishedAt: minPub,
			LatestPublishedAt:   maxPub,
		}
	}

	var nextCursor string
	var capped bool
	if page.HasMore {
		next := pos.Offset + len(page.Items)
		switch {
		case next >= depthCap:
			capped = true
		case len(page.Items) > 0:
			nextCursor, err = s.sealCursor(sectionCursor{
				Binding: bind,
				Offset:  next,
				Inner:   strconv.Itoa(next),
			})
			if err != nil {
				return nil, err
			}
		}
	}

	covCtx := AwardItemCoverageContext{
		GeneratedAt:             s.now(),
		MatchedSourceCount:      matchedSources,
		TotalQuotesInScope:      totalQuotes,
		ComparableQuotesInScope: comparableQuotes,
		DistinctProjectCount:    distinctProjects,
		RegionBounds:            filteredRegions,
		EarliestPublishedAt:     dateBounds.EarliestPublishedAt,
		LatestPublishedAt:       dateBounds.LatestPublishedAt,
	}
	if regionFiltered > 0 {
		rf := regionFiltered
		covCtx.RegionFilteredCount = &rf
	}
	if s.Capabilities != nil {
		if caps, err := s.GetCapabilities(ctx); err == nil && caps != nil {
			activeCnt := caps.Sources.ConfiguredActive
			covCtx.ActiveSourceCount = &activeCnt
			covCtx.SourceHealthSummary = map[string]int{
				"configured_active": caps.Sources.ConfiguredActive,
				"currently_healthy": caps.Sources.CurrentlyHealthy,
				"degraded":          caps.Sources.Degraded,
				"unavailable":       caps.Sources.Unavailable,
				"revoked":           caps.Sources.Revoked,
			}
		}
	}

	return &AwardItemSearchView{
		TotalQuotes:          totalQuotes,
		ComparableQuotes:     comparableQuotes,
		ComparableQuoteRows:  page.ComparableQuoteRows,
		ComparableProjects:   page.ComparableProjects,
		DistinctProjectCount: distinctProjects,
		QuoteSourceBreakdown: qsBreakdown,
		UnitDistribution:     unitDist,
		DateBounds:           dateBounds,
		RegionBounds:         filteredRegions,
		PriceGroups:          priceGroups,
		Items:                filteredItems,
		CoverageContext:      covCtx,
		NextCursor:           nextCursor,
		Capped:               capped,
	}, nil
}
