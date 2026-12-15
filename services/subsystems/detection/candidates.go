package detection

import (
	"context"
	"errors"
	"slices"
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type searchCandidates struct{ percolator searchapi.Percolator }

func (c searchCandidates) percolateTenants(ctx context.Context, fact searchapi.Fact) ([]string, error) {
	tenants, err := c.percolator.Percolate(ctx, fact)
	if errors.Is(err, searchapi.ErrPercolatorNotReady) {
		return []string{}, nil
	}
	if err != nil {
		return nil, err
	}
	return tenants, nil
}

func (c searchCandidates) Tenants(ctx context.Context, cell string, ref api.FactRef) ([]string, error) {
	return c.percolateTenants(ctx, searchapi.Fact{Cell: cell, FactID: ref.ID, Version: ref.Version,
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
			Method:                unit.Display.Method,
			BuyerName:             unit.Display.BuyerName,
			WinnerName:            unit.Display.WinnerName,
			Candidates:            unit.Display.Candidates,
			Brands:                unit.Display.Brands,
			SearchKeywords:        unit.Display.SearchKeywords,
			SemanticTags:          unit.Display.SemanticTags,
			DecisionBrief:         unit.Display.DecisionBrief,
			AmountCNY:             unit.Display.AmountCNY,
			AuthorizationRequired: unit.Display.AuthorizationRequired,
			ProcurementCategory:   unit.Display.ProcurementCategory,
			ProjectStage:          unit.Display.ProjectStage,
			ConsortiumAllowed:     unit.Display.ConsortiumAllowed,
			ProcurementProjectID:  unit.Display.ProcurementProjectID,
			DeadlineAt:            unit.Display.DeadlineAt,
		})
	}
	return projected
}

func (c searchCandidates) TenantsFor(ctx context.Context, cell string, ref api.FactRef, units []api.Unit) ([]string, error) {
	return c.percolateTenants(ctx, searchapi.Fact{Cell: cell, FactID: ref.ID, Version: ref.Version,
		ObjectType: ref.ObjectType, InfoDomain: ref.InfoDomain, Units: projectFactUnits(units)})
}

func (c searchCandidates) MatchAndRecordWatches(ctx context.Context, cell string, ref api.FactRef, units []api.Unit) ([]string, error) {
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
		if len(units) == 0 {
			if err := wp.RecordSavedWatchHits(ctx, fact, nil); err != nil {
				return nil, err
			}
			return []string{}, nil
		}
		matches, err := wp.MatchWatches(ctx, fact)
		if errors.Is(err, searchapi.ErrPercolatorNotReady) {
			return []string{}, nil
		}
		if err != nil {
			return nil, err
		}
		objectiveIDs := []string{}
		seenObj := make(map[string]struct{})
		var savedMatches []searchapi.WatchMatch
		for _, m := range matches {
			if rc.Tenant != "" && m.TenantID != rc.Tenant {
				continue
			}
			switch m.Kind {
			case searchapi.WatchKindObjective:
				wid := strings.TrimSpace(m.WatchID)
				if wid == "" {
					continue
				}
				if _, exists := seenObj[wid]; !exists {
					seenObj[wid] = struct{}{}
					objectiveIDs = append(objectiveIDs, wid)
				}
			case searchapi.WatchKindSavedSearch:
				savedMatches = append(savedMatches, m)
			}
		}
		if err := wp.RecordSavedWatchHits(ctx, fact, savedMatches); err != nil {
			return nil, err
		}
		slices.Sort(objectiveIDs)
		return objectiveIDs, nil
	}
	if len(units) == 0 {
		return []string{}, nil
	}
	matched, err := c.percolateTenants(ctx, fact)
	if err != nil {
		return nil, err
	}
	if (rc.Tenant == "" && len(matched) > 0) || (rc.Tenant != "" && slices.Contains(matched, rc.Tenant)) {
		return nil, nil
	}
	return []string{}, nil
}

func (c searchCandidates) RetractWatchHits(ctx context.Context, cell string, ref api.FactRef) error {
	if wr, ok := c.percolator.(searchapi.WatchHitRetractor); ok {
		return wr.RetractSavedWatchHits(ctx, ref.ID, ref.Version)
	}
	if wp, ok := c.percolator.(searchapi.WatchPercolator); ok {
		return wp.RecordSavedWatchHits(ctx, searchapi.Fact{
			Cell:       cell,
			FactID:     ref.ID,
			Version:    ref.Version,
			ObjectType: ref.ObjectType,
			InfoDomain: ref.InfoDomain,
		}, nil)
	}
	return nil
}
