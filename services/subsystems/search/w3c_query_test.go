package search

import (
	"context"
	"testing"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestW3CShouldDefaultNoticeKind(t *testing.T) {
	if !shouldDefaultNoticeKind(api.PublicQuery{}, api.PublicGroupByNone, "") {
		t.Fatal("expected defaultNoticeKind=true for group_by=none without pp_/org_ identifier")
	}
	if shouldDefaultNoticeKind(api.PublicQuery{Identifier: "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"}, api.PublicGroupByNone, "") {
		t.Fatal("expected defaultNoticeKind=false for pp_ identifier")
	}
	if shouldDefaultNoticeKind(api.PublicQuery{Identifier: "org_01JAAAAAAAAAAAAAAAAAAAAAAA"}, api.PublicGroupByNone, "") {
		t.Fatal("expected defaultNoticeKind=false for org_ identifier")
	}
	if shouldDefaultNoticeKind(api.PublicQuery{Domain: "INF-ORG"}, api.PublicGroupByNone, "") {
		t.Fatal("expected defaultNoticeKind=false for INF-ORG domain")
	}
	if !shouldDefaultNoticeKind(api.PublicQuery{}, api.PublicGroupByProject, api.PublicGroupByProject) {
		t.Fatal("expected defaultNoticeKind=true for group_by=project")
	}
}

func TestW3CCollapseInnerHitsSort(t *testing.T) {
	hv := collapseInnerHitsSort(api.PublicSortHighValue)
	if len(hv) != 3 {
		t.Fatalf("expected 3 sort keys for high_value, got %d", len(hv))
	}
	firstHV := hv[0].(map[string]any)
	if _, ok := firstHV["effective_amount_cny"]; !ok {
		t.Fatalf("expected effective_amount_cny first for high_value, got %+v", firstHV)
	}

	bd := collapseInnerHitsSort(api.PublicSortBudgetDesc)
	if _, ok := bd[0].(map[string]any)["effective_amount_cny"]; !ok {
		t.Fatalf("expected effective_amount_cny first for budget_desc, got %+v", bd[0])
	}

	rel := collapseInnerHitsSort(api.PublicSortRelevance)
	if _, ok := rel[0].(map[string]any)["is_cluster_rep"]; !ok {
		t.Fatalf("expected is_cluster_rep first for relevance, got %+v", rel[0])
	}
}

type stubW3CHealthAuth struct {
	health *api.PublicCoverageSourceHealth
}

func (s stubW3CHealthAuth) SourceHealth(context.Context) (*api.PublicCoverageSourceHealth, int) {
	return s.health, 0
}

func TestW3CEnrichCoverageContextClampsActiveSourceCount(t *testing.T) {
	cov := &api.PublicCoverageContext{ActiveSourceCount: 58, MatchedSourceCount: 20}
	enrichCoverageContext(context.Background(), stubW3CHealthAuth{
		health: &api.PublicCoverageSourceHealth{ConfiguredActive: 50, CurrentlyHealthy: 48},
	}, cov, false)
	if cov.ActiveSourceCount != 50 {
		t.Fatalf("expected ActiveSourceCount clamped to 50, got %d", cov.ActiveSourceCount)
	}
	covSmaller := &api.PublicCoverageContext{ActiveSourceCount: 12}
	enrichCoverageContext(context.Background(), stubW3CHealthAuth{
		health: &api.PublicCoverageSourceHealth{ConfiguredActive: 50},
	}, covSmaller, false)
	if covSmaller.ActiveSourceCount != 12 {
		t.Fatalf("expected ActiveSourceCount preserved at 12, got %d", covSmaller.ActiveSourceCount)
	}
}
