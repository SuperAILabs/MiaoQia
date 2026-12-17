package api_test

import (
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestBasisSameChecksPinnedCanonically(t *testing.T) {
	cutoff := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)
	a := api.Basis{
		View:           api.ViewSignalTime,
		RecordedCutoff: cutoff,
		Pinned: []api.Pinned{
			{Name: "buyer", ID: "org_B", Version: 2},
			{Name: "project", ID: "pp_A", Version: 5},
		},
	}
	reordered := api.Basis{
		View:           api.ViewSignalTime,
		RecordedCutoff: cutoff,
		Pinned: []api.Pinned{
			{Name: "project", ID: "pp_A", Version: 5},
			{Name: "buyer", ID: "org_B", Version: 2},
		},
	}
	if !a.Same(reordered) {
		t.Fatalf("expected reordered identical Pinned to match")
	}

	diffVersion := api.Basis{
		View:           api.ViewSignalTime,
		RecordedCutoff: cutoff,
		Pinned: []api.Pinned{
			{Name: "buyer", ID: "org_B", Version: 3},
			{Name: "project", ID: "pp_A", Version: 5},
		},
	}
	if a.Same(diffVersion) {
		t.Fatalf("expected different Pinned Version to fail Basis.Same")
	}

	diffID := api.Basis{
		View:           api.ViewSignalTime,
		RecordedCutoff: cutoff,
		Pinned: []api.Pinned{
			{Name: "buyer", ID: "org_C", Version: 2},
			{Name: "project", ID: "pp_A", Version: 5},
		},
	}
	if a.Same(diffID) {
		t.Fatalf("expected different Pinned ID to fail Basis.Same")
	}
}
