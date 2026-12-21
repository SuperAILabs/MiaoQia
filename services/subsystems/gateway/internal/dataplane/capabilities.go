package dataplane

import (
	"context"
	"maps"

	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

// CapabilitiesAdapter 把 data-api 的能力与覆盖快照适配为 gateway 领域模型。
type CapabilitiesAdapter struct {
	Data dataread.CapabilitiesReader
}

var _ api.CapabilitiesReader = CapabilitiesAdapter{}

func (a CapabilitiesAdapter) ReadCapabilities(ctx context.Context) (*api.CapabilitiesSnapshot, error) {
	if a.Data == nil {
		return nil, api.ErrNotWired
	}
	res, err := a.Data.ReadCapabilities(ctx)
	if err != nil {
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotWired
	}

	var reasons map[string]int
	if m, ok := res.Sources.DeferredBlockerReasons.Get(); ok && len(m) > 0 {
		reasons = maps.Clone(m)
	}
	var degradedReasons map[string]int
	if m, ok := res.Sources.DegradedReasons.Get(); ok && len(m) > 0 {
		degradedReasons = maps.Clone(m)
	}
	sources := api.CapabilitiesSources{
		ConfiguredActive:       res.Sources.ConfiguredActive,
		Staged:                 res.Sources.Staged,
		DeferredAccessReview:   res.Sources.DeferredAccessReview,
		Decommissioned:         res.Sources.Decommissioned,
		FetchSucceeded7d:       res.Sources.FetchSucceeded7d,
		NoticesProduced7d:      res.Sources.NoticesProduced7d,
		CurrentlyHealthy:       res.Sources.CurrentlyHealthy,
		Degraded:               res.Sources.Degraded,
		Unavailable:            res.Sources.Unavailable,
		Revoked:                res.Sources.Revoked,
		HealthStatus:           res.Sources.HealthStatus.Or(""),
		DeferredBlockerReasons: reasons,
		DegradedReasons:        degradedReasons,
	}

	byTrack := make([]api.TrackCoverage, 0, len(res.Coverage.ByTrack))
	for _, tr := range res.Coverage.ByTrack {
		item := api.TrackCoverage{
			Track:       tr.Track,
			NoticeCount: tr.NoticeCount,
		}
		if v, ok := tr.EarliestPublishedAt.Get(); ok {
			t := v
			item.EarliestPublishedAt = &t
		}
		if v, ok := tr.LatestPublishedAt.Get(); ok {
			t := v
			item.LatestPublishedAt = &t
		}
		if v, ok := tr.DenseWindowStart.Get(); ok {
			t := v
			item.DenseWindowStart = &t
		}
		byTrack = append(byTrack, item)
	}

	byProvince := make([]api.ProvinceCoverage, 0, len(res.Coverage.ByProvince))
	for _, pr := range res.Coverage.ByProvince {
		item := api.ProvinceCoverage{
			ProvinceCode: pr.ProvinceCode,
			NoticeCount:  pr.NoticeCount,
		}
		if v, ok := pr.EarliestPublishedAt.Get(); ok {
			t := v
			item.EarliestPublishedAt = &t
		}
		if v, ok := pr.LatestPublishedAt.Get(); ok {
			t := v
			item.LatestPublishedAt = &t
		}
		byProvince = append(byProvince, item)
	}

	byCategory := make([]api.CategoryCoverage, 0, len(res.Coverage.ByCategory))
	for _, cr := range res.Coverage.ByCategory {
		item := api.CategoryCoverage{
			Category:          cr.Category,
			NoticeCount:       cr.NoticeCount,
			ResultNoticeCount: cr.ResultNoticeCount,
		}
		if v, ok := cr.EarliestPublishedAt.Get(); ok {
			t := v
			item.EarliestPublishedAt = &t
		}
		if v, ok := cr.LatestPublishedAt.Get(); ok {
			t := v
			item.LatestPublishedAt = &t
		}
		if v, ok := cr.DenseWindowStart.Get(); ok {
			t := v
			item.DenseWindowStart = &t
		}
		byCategory = append(byCategory, item)
	}

	fillRates := make(map[string]float64, len(res.Coverage.FillRates))
	for k, v := range res.Coverage.FillRates {
		fillRates[k] = v
	}
	var allocMix map[string]int64
	if m, ok := res.Coverage.AllocationMethodMix.Get(); ok && len(m) > 0 {
		allocMix = maps.Clone(m)
	}

	cov := api.CapabilitiesCoverage{
		TotalNotices:        res.Coverage.TotalNotices,
		TotalProjects:       res.Coverage.TotalProjects,
		ByTrack:             byTrack,
		ByProvince:          byProvince,
		ByCategory:          byCategory,
		FillRates:           fillRates,
		AllocationMethodMix: allocMix,
	}
	if v, ok := res.Coverage.EarliestPublishedAt.Get(); ok {
		t := v
		cov.EarliestPublishedAt = &t
	}
	if v, ok := res.Coverage.LatestPublishedAt.Get(); ok {
		t := v
		cov.LatestPublishedAt = &t
	}
	if v, ok := res.Coverage.DenseWindowStart.Get(); ok {
		t := v
		cov.DenseWindowStart = &t
	}

	return &api.CapabilitiesSnapshot{
		GeneratedAt: res.GeneratedAt,
		Sources:     sources,
		Coverage:    cov,
	}, nil
}
