package detection

import (
	"context"
	"errors"
	"slices"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type searchCandidates struct{ percolator searchapi.Percolator }

func (c searchCandidates) Tenants(ctx context.Context, cell string, ref api.FactRef) ([]string, error) {
	return c.percolator.Percolate(ctx, searchapi.Fact{Cell: cell, FactID: ref.ID, Version: ref.Version,
		ObjectType: ref.ObjectType, InfoDomain: ref.InfoDomain})
}

func projectFactUnits(units []api.Unit) []searchapi.FactUnit {
	projected := make([]searchapi.FactUnit, 0, len(units))
	for _, unit := range units {
		projected = append(projected, searchapi.FactUnit{
			FactType:              unit.FactType,
			Domain:                unit.Domain,
			Fields:                unit.Fields,
			Region:                unit.Display.Location,
			Categories:            unit.Display.Categories,
			SubjectCategories:     unit.Display.SubjectCategories,
			Title:                 unit.Display.Title,
			NoticeType:            unit.Display.NoticeType,
			BuyerName:             unit.Display.BuyerName,
			WinnerName:            unit.Display.WinnerName,
			Candidates:            unit.Display.Candidates,
			Brands:                unit.Display.Brands,
			SearchKeywords:        unit.Display.SearchKeywords,
			SemanticTags:          unit.Display.SemanticTags,
			DecisionBrief:         unit.Display.DecisionBrief,
			AmountCNY:             unit.Display.AmountCNY,
			AuthorizationRequired: unit.Display.AuthorizationRequired,
			ProcurementProjectID:  unit.Display.ProcurementProjectID,
		})
	}
	return projected
}

func (c searchCandidates) TenantsFor(ctx context.Context, cell string, ref api.FactRef, units []api.Unit) ([]string, error) {
	return c.percolator.Percolate(ctx, searchapi.Fact{Cell: cell, FactID: ref.ID, Version: ref.Version,
		ObjectType: ref.ObjectType, InfoDomain: ref.InfoDomain, Units: projectFactUnits(units)})
}

func (c searchCandidates) MatchAndRecordWatches(ctx context.Context, cell string, ref api.FactRef, units []api.Unit) (bool, error) {
	rc, _ := reqctx.From(ctx)
	fact := searchapi.Fact{
		Cell:       cell,
		FactID:     ref.ID,
		Version:    ref.Version,
		ObjectType: ref.ObjectType,
		InfoDomain: ref.InfoDomain,
		Units:      projectFactUnits(units),
	}
	if wp, ok := c.percolator.(searchapi.WatchPercolator); ok {
		matches, err := wp.MatchWatches(ctx, fact)
		if errors.Is(err, searchapi.ErrPercolatorNotReady) {
			return false, nil
		}
		if err != nil {
			return false, err
		}
		var hasObjective bool
		var savedMatches []searchapi.WatchMatch
		for _, m := range matches {
			if rc.Tenant != "" && m.TenantID != rc.Tenant {
				continue
			}
			switch m.Kind {
			case searchapi.WatchKindObjective:
				hasObjective = true
			case searchapi.WatchKindSavedSearch:
				savedMatches = append(savedMatches, m)
			}
		}
		if len(savedMatches) > 0 {
			if err := wp.RecordSavedWatchHits(ctx, fact, savedMatches); err != nil {
				return false, err
			}
		}
		return hasObjective, nil
	}
	matched, err := c.percolator.Percolate(ctx, fact)
	if err != nil {
		return false, err
	}
	if rc.Tenant == "" {
		return len(matched) > 0, nil
	}
	return slices.Contains(matched, rc.Tenant), nil
}
