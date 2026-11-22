package domain

import (
	"slices"
	"testing"
)

func boolPtr(v bool) *bool { return &v }
func intPtr(v int) *int    { return &v }
func i64Ptr(v int64) *int64 {
	return &v
}

func TestEvaluateTenderSupplyAllPassPursue(t *testing.T) {
	ev := EvaluateTenderSupply(SupplyInputs{
		WinnerOrgID:                "org_01HAAAAAAAAAAAAAAAAAAAAAAA",
		WinnerName:                 "新兴铸管股份有限公司",
		WinnerEvidenceRef:          "ev_01HAAAAAAAAAAAAAAAAAAAAAAA",
		SelfOrgIDs:                 []string{"org_01HSELFAAAAAAAAAAAAAAAAAAA"},
		BlockedOrgIDs:              []string{},
		FactCategories:             []string{"pipes"},
		TargetCategories:           []string{"pipes", "valves"},
		FactRegion:                 "330881",
		TargetRegions:              []string{"330000"},
		AmountCNY:                  i64Ptr(3186000),
		AmountCurrency:             "CNY",
		LargeAmountCNY:             1000000,
		WinnerAwardCount:           i64Ptr(5),
		EventType:                  "tendering.contract.published.v1",
		WinnerCreditRiskCount:      intPtr(0),
		WinnerUsesCompetitorBrands: boolPtr(false),
	})

	if ev.FrameworkID != FrameworkTenderSupply || ev.FrameworkVersion != FrameworkTenderSupplyVersion {
		t.Fatalf("unexpected framework metadata: %s %s", ev.FrameworkID, ev.FrameworkVersion)
	}
	if ev.HardGateStatus != StatusPass || ev.Recommendation != RecPursue {
		t.Fatalf("got hard_gate_status=%q rec=%q, want pass/pursue", ev.HardGateStatus, ev.Recommendation)
	}
	if len(ev.UnknownDimensions) != 0 {
		t.Fatalf("expected 0 unknowns, got %v", ev.UnknownDimensions)
	}
	if len(ev.HardGates) != 3 || len(ev.RuleFeatures) != 7 {
		t.Fatalf("expected 3 hard gates and 7 rule features, got %d/%d", len(ev.HardGates), len(ev.RuleFeatures))
	}
}

func TestEvaluateTenderSupplyHardGateFailForcesDrop(t *testing.T) {
	ev := EvaluateTenderSupply(SupplyInputs{
		WinnerOrgID:      "org_01HBLOCKEDAAAAAAAAAAAAAAAA",
		WinnerName:       "禁合作企业",
		SelfOrgIDs:       []string{},
		BlockedOrgIDs:    []string{"org_01HBLOCKEDAAAAAAAAAAAAAAAA"},
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
		FactRegion:       "330100",
		TargetRegions:    []string{"330000"},
		AmountCNY:        i64Ptr(5000000),
		LargeAmountCNY:   1000000,
	})
	if ev.HardGateStatus != StatusFail || ev.Recommendation != RecDrop {
		t.Fatalf("got hard_gate_status=%q rec=%q, want fail/drop", ev.HardGateStatus, ev.Recommendation)
	}
	if ev.HardGates[2].ID != "winner_not_blocked" || ev.HardGates[2].Status != StatusFail {
		t.Fatalf("expected winner_not_blocked fail, got %+v", ev.HardGates[2])
	}
}

func TestEvaluateTenderSupplyUnknownHardGateForcesHold(t *testing.T) {
	// SelfOrgIDs and BlockedOrgIDs are nil (unobserved) -> hard gates unknown -> hold
	ev := EvaluateTenderSupply(SupplyInputs{
		WinnerName:       "新兴铸管股份有限公司",
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
		FactRegion:       "330100",
		TargetRegions:    []string{"330000"},
	})
	if ev.HardGateStatus != StatusUnknown || ev.Recommendation != RecHold {
		t.Fatalf("got hard_gate_status=%q rec=%q, want unknown/hold", ev.HardGateStatus, ev.Recommendation)
	}
	for _, want := range []string{"winner_not_self", "winner_not_blocked", "scale", "winner_value", "contact_window", "payment_risk", "competitor_brand"} {
		if !slices.Contains(ev.UnknownDimensions, want) {
			t.Fatalf("expected %q in UnknownDimensions, got %v", want, ev.UnknownDimensions)
		}
	}
	if !slices.IsSorted(ev.UnknownDimensions) {
		t.Fatalf("UnknownDimensions must be sorted: %v", ev.UnknownDimensions)
	}
}

func TestEvaluateTenderSupplyFeatureFailOrInsufficientPassesForcesReview(t *testing.T) {
	// Hard gates pass, 2 features pass, but payment_risk fails -> review (not pursue!)
	evFail := EvaluateTenderSupply(SupplyInputs{
		WinnerName:            "新兴铸管股份有限公司",
		SelfOrgIDs:            []string{},
		BlockedOrgIDs:         []string{},
		FactCategories:        []string{"pipes"},
		TargetCategories:      []string{"pipes"},
		FactRegion:            "330100",
		TargetRegions:         []string{"330000"},
		WinnerCreditRiskCount: intPtr(2),
	})
	if evFail.HardGateStatus != StatusPass || evFail.Recommendation != RecReview {
		t.Fatalf("expected pass/review when a feature fails, got %q/%q", evFail.HardGateStatus, evFail.Recommendation)
	}

	// Hard gates pass, only 1 feature passes -> review
	evOne := EvaluateTenderSupply(SupplyInputs{
		WinnerName:       "新兴铸管股份有限公司",
		SelfOrgIDs:       []string{},
		BlockedOrgIDs:    []string{},
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
	})
	if evOne.HardGateStatus != StatusPass || evOne.Recommendation != RecReview {
		t.Fatalf("expected pass/review with <2 passed features, got %q/%q", evOne.HardGateStatus, evOne.Recommendation)
	}
}

func TestEvaluateTenderSupplyNonCNYAndExplicitMissingWinner(t *testing.T) {
	ev := EvaluateTenderSupply(SupplyInputs{
		WinnerIdentified: boolPtr(false),
		SelfOrgIDs:       []string{},
		BlockedOrgIDs:    []string{},
		AmountCNY:        i64Ptr(5000000),
		AmountCurrency:   "USD",
		LargeAmountCNY:   1000000,
	})
	if ev.HardGateStatus != StatusFail || ev.Recommendation != RecDrop {
		t.Fatalf("expected fail/drop when winner explicitly not identified, got %q/%q", ev.HardGateStatus, ev.Recommendation)
	}
	if ev.RuleFeatures[2].ID != "scale" || ev.RuleFeatures[2].Status != StatusUnknown {
		t.Fatalf("non-CNY currency must keep scale unknown, got %+v", ev.RuleFeatures[2])
	}
}

func TestEvaluateTenderSupplyUnresolvedWinnerOrgIDFailsClosedAgainstOrgIDLists(t *testing.T) {
	// Unresolved WinnerOrgID + org_... in BlockedOrgIDs -> winner_not_blocked=unknown -> hold
	evBlocked := EvaluateTenderSupply(SupplyInputs{
		WinnerName:       "新兴铸管股份有限公司",
		SelfOrgIDs:       []string{},
		BlockedOrgIDs:    []string{"org_01HBLOCKEDAAAAAAAAAAAAAAAA"},
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
		FactRegion:       "330100",
		TargetRegions:    []string{"330000"},
	})
	if evBlocked.HardGates[2].Status != StatusUnknown || evBlocked.HardGateStatus != StatusUnknown || evBlocked.Recommendation != RecHold {
		t.Fatalf("expected winner_not_blocked=unknown/hold, got gate=%+v status=%q rec=%q",
			evBlocked.HardGates[2], evBlocked.HardGateStatus, evBlocked.Recommendation)
	}

	// Unresolved WinnerOrgID + org_... in SelfOrgIDs -> winner_not_self=unknown -> hold
	evSelf := EvaluateTenderSupply(SupplyInputs{
		WinnerName:       "新兴铸管股份有限公司",
		SelfOrgIDs:       []string{"org_01HSELFAAAAAAAAAAAAAAAAAAA"},
		BlockedOrgIDs:    []string{},
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
		FactRegion:       "330100",
		TargetRegions:    []string{"330000"},
	})
	if evSelf.HardGates[1].Status != StatusUnknown || evSelf.HardGateStatus != StatusUnknown || evSelf.Recommendation != RecHold {
		t.Fatalf("expected winner_not_self=unknown/hold, got gate=%+v status=%q rec=%q",
			evSelf.HardGates[1], evSelf.HardGateStatus, evSelf.Recommendation)
	}

	// Explicitly empty lists allow pass even without WinnerOrgID
	evEmpty := EvaluateTenderSupply(SupplyInputs{
		WinnerName:       "新兴铸管股份有限公司",
		SelfOrgIDs:       []string{},
		BlockedOrgIDs:    []string{},
		FactCategories:   []string{"pipes"},
		TargetCategories: []string{"pipes"},
		FactRegion:       "330100",
		TargetRegions:    []string{"330000"},
	})
	if evEmpty.HardGateStatus != StatusPass || evEmpty.Recommendation != RecPursue {
		t.Fatalf("expected pass/pursue for explicitly empty self/blocked lists, got %q/%q",
			evEmpty.HardGateStatus, evEmpty.Recommendation)
	}

	// Negative AmountCNY -> scale=unknown
	evNeg := EvaluateTenderSupply(SupplyInputs{
		WinnerName:     "新兴铸管股份有限公司",
		SelfOrgIDs:     []string{},
		BlockedOrgIDs:  []string{},
		AmountCNY:      i64Ptr(-500),
		AmountCurrency: "CNY",
		LargeAmountCNY: 1000000,
	})
	if evNeg.RuleFeatures[2].ID != "scale" || evNeg.RuleFeatures[2].Status != StatusUnknown {
		t.Fatalf("negative amount must keep scale unknown, got %+v", evNeg.RuleFeatures[2])
	}
}
