package dataplane

import (
	"context"
	"maps"
	"slices"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

// AwardItemSearcherAdapter 将 data-api SKU 报价检索接口适配为 gateway 领域端口。
type AwardItemSearcherAdapter struct {
	Data dataread.AwardItemSearcher
}

var _ api.AwardItemSearcher = AwardItemSearcherAdapter{}

func (a AwardItemSearcherAdapter) SearchAwardItems(ctx context.Context, q api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
	if a.Data == nil {
		return nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, err
	}

	var req dataapi.AwardItemSearchRequest
	if q.Query != "" {
		req.Query.SetTo(q.Query)
	}
	if q.Brand != "" {
		req.Brand.SetTo(q.Brand)
	}
	if q.Model != "" {
		req.Model.SetTo(q.Model)
	}
	if q.Category != "" {
		req.Category.SetTo(q.Category)
	}
	if q.Region != "" {
		req.Region.SetTo(q.Region)
	}
	if q.Buyer != "" {
		req.Buyer.SetTo(q.Buyer)
	}
	if q.Winner != "" {
		req.Winner.SetTo(q.Winner)
	}
	if q.Unit != "" {
		req.Unit.SetTo(q.Unit)
	}
	if q.TaxRegime != "" {
		req.TaxRegime.SetTo(dataapi.AwardItemSearchRequestTaxRegime(q.TaxRegime))
	}
	if len(q.QuoteSources) > 0 {
		qs := make([]dataapi.AwardItemSearchRequestQuoteSourcesItem, 0, len(q.QuoteSources))
		for _, src := range q.QuoteSources {
			qs = append(qs, dataapi.AwardItemSearchRequestQuoteSourcesItem(src))
		}
		req.QuoteSources = qs
	}
	if q.DateFrom != nil {
		req.DateFrom.SetTo(q.DateFrom.UTC())
	}
	if q.DateTo != nil {
		req.DateTo.SetTo(q.DateTo.UTC())
	}
	if q.ComparableOnly {
		req.ComparableOnly.SetTo(true)
	}
	if q.IncludeUnpriced {
		req.IncludeUnpriced.SetTo(true)
	}
	if q.Sort != "" {
		req.Sort.SetTo(dataapi.AwardItemSearchRequestSort(q.Sort))
	}
	if q.Limit > 0 {
		req.Limit.SetTo(q.Limit)
	}
	if q.Offset > 0 {
		req.Offset.SetTo(q.Offset)
	}

	res, err := a.Data.SearchAwardItems(ctx, req)
	if err != nil {
		if isRouteNotWired(err) {
			return nil, api.ErrNotWired
		}
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotWired
	}

	var db api.AwardItemDateBounds
	if v, ok := res.DateBounds.EarliestPublishedAt.Get(); ok {
		t := v.UTC()
		db.EarliestPublishedAt = &t
	}
	if v, ok := res.DateBounds.LatestPublishedAt.Get(); ok {
		t := v.UTC()
		db.LatestPublishedAt = &t
	}

	groups := make([]api.AwardItemPriceGroup, 0, len(res.PriceGroups))
	for _, g := range res.PriceGroups {
		entry := api.AwardItemPriceGroup{
			BrandCanonical:       g.BrandCanonical.Or(""),
			ModelNorm:            g.ModelNorm.Or(""),
			Unit:                 g.Unit,
			ComparableCount:      g.ComparableCount,
			DistinctProjectCount: g.DistinctProjectCount,
			MinUnitPriceCNY:      g.MinUnitPriceCny,
			P25UnitPriceCNY:      g.P25UnitPriceCny,
			P50UnitPriceCNY:      g.P50UnitPriceCny,
			P75UnitPriceCNY:      g.P75UnitPriceCny,
			MaxUnitPriceCNY:      g.MaxUnitPriceCny,
		}
		if mix, ok := g.TaxRegimeMix.Get(); ok && len(mix) > 0 {
			entry.TaxRegimeMix = maps.Clone(mix)
		}
		groups = append(groups, entry)
	}

	items := make([]api.AwardItemQuoteItem, 0, len(res.Items))
	for _, it := range res.Items {
		cats := slices.Clone(it.Categories)
		if cats == nil {
			cats = []string{}
		}
		entry := api.AwardItemQuoteItem{
			QuoteID:               it.QuoteID,
			NoticeID:              it.NoticeID,
			NoticeType:            string(it.NoticeType),
			ProjectID:             it.ProjectID.Or(""),
			LotKeyNorm:            it.LotKeyNorm,
			QuoteSource:           string(it.QuoteSource),
			AttachmentName:        it.AttachmentName.Or(""),
			ItemName:              it.ItemName,
			BrandRaw:              it.BrandRaw.Or(""),
			BrandCanonical:        it.BrandCanonical.Or(""),
			ModelRaw:              it.ModelRaw.Or(""),
			ModelNorm:             it.ModelNorm.Or(""),
			SpecRaw:               it.SpecRaw.Or(""),
			ManufacturerName:      it.ManufacturerName.Or(""),
			ManufacturerOrgID:     it.ManufacturerOrgID.Or(""),
			WinnerName:            it.WinnerName.Or(""),
			WinnerOrgID:           it.WinnerOrgID.Or(""),
			BuyerName:             it.BuyerName.Or(""),
			BuyerOrgID:            it.BuyerOrgID.Or(""),
			RegionCode:            it.RegionCode.Or(""),
			ProvinceCode:          it.ProvinceCode.Or(""),
			Categories:            cats,
			ObservedAt:            it.ObservedAt.UTC(),
			QuantityUnitRaw:       it.QuantityUnitRaw.Or(""),
			QuantityUnitNorm:      it.QuantityUnitNorm,
			UnitPriceUnitRaw:      it.UnitPriceUnitRaw.Or(""),
			UnitPriceUnitNorm:     it.UnitPriceUnitNorm,
			TaxRegime:             string(it.TaxRegime),
			DeliveryScope:         it.DeliveryScope.Or(""),
			PriceBasis:            string(it.PriceBasis),
			IsComparableUnitPrice: it.IsComparableUnitPrice,
			ComparabilityReason:   it.ComparabilityReason,
			ArithmeticChecked:     it.ArithmeticChecked,
		}
		if v, ok := it.PublishedAt.Get(); ok {
			t := v.UTC()
			entry.PublishedAt = &t
		}
		if v, ok := it.QuantityValue.Get(); ok {
			f := v
			entry.QuantityValue = &f
		}
		if v, ok := it.UnitPriceCny.Get(); ok {
			f := v
			entry.UnitPriceCNY = &f
		}
		if v, ok := it.TotalPriceCny.Get(); ok {
			f := v
			entry.TotalPriceCNY = &f
		}
		if v, ok := it.ArithmeticConsistent.Get(); ok {
			b := v
			entry.ArithmeticConsistent = &b
		}
		if ev, ok := it.EvidenceRefs.Get(); ok {
			refs := &api.AwardItemEvidenceRefs{
				Item:       ev.Item.Or(""),
				Brand:      ev.Brand.Or(""),
				Model:      ev.Model.Or(""),
				UnitPrice:  ev.UnitPrice.Or(""),
				TotalPrice: ev.TotalPrice.Or(""),
				Winner:     ev.Winner.Or(""),
			}
			if refs.Item != "" || refs.Brand != "" || refs.Model != "" ||
				refs.UnitPrice != "" || refs.TotalPrice != "" || refs.Winner != "" {
				entry.EvidenceRefs = refs
			}
		}
		items = append(items, entry)
	}

	regBounds := slices.Clone(res.RegionBounds)
	if regBounds == nil {
		regBounds = []string{}
	}
	qsBreakdown := map[string]int64{}
	if len(res.QuoteSourceBreakdown) > 0 {
		qsBreakdown = maps.Clone(res.QuoteSourceBreakdown)
	}
	unitDist := map[string]int64{}
	if len(res.UnitDistribution) > 0 {
		unitDist = maps.Clone(res.UnitDistribution)
	}

	return &api.AwardItemSearchPage{
		TotalQuotes:          res.TotalQuotes,
		ComparableQuotes:     res.ComparableQuotes,
		ComparableQuoteRows:  res.ComparableQuoteRows.Or(0),
		ComparableProjects:   res.ComparableProjects.Or(0),
		DistinctProjectCount: res.DistinctProjectCount,
		MatchedSourceCount:   res.MatchedSourceCount,
		QuoteSourceBreakdown: qsBreakdown,
		UnitDistribution:     unitDist,
		DateBounds:           db,
		RegionBounds:         regBounds,
		PriceGroups:          groups,
		Items:                items,
		HasMore:              res.HasMore,
	}, nil
}
