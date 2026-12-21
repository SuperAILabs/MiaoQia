package search

import (
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestWS6AnalyticsPrimaryDedupRoleTenderBooleans(t *testing.T) {
	tr := true
	ts := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{AuthorizationRequired: &tr}); got != "stage_rep" {
		t.Fatalf("expected stage_rep for authorization_required in project mode, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{ConsortiumAllowed: &tr}); got != "stage_rep" {
		t.Fatalf("expected stage_rep for consortium_allowed in project mode, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{SMEReserved: &tr}); got != "stage_rep" {
		t.Fatalf("expected stage_rep for sme_reserved in project mode, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{From: &ts}); got != "stage_rep" {
		t.Fatalf("expected stage_rep for windowed From query in project mode, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{ExcludeCategories: []string{"works"}}); got != "stage_rep" {
		t.Fatalf("expected stage_rep for ExcludeCategories in project mode, got %q", got)
	}
	if got := analyticsPrimaryDedupRole(api.PublicDedupModeProject, "", api.PublicQuery{}); got != "cluster_rep" {
		t.Fatalf("expected cluster_rep for unfiltered project mode, got %q", got)
	}
}
