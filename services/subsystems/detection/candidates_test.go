package detection

import (
	"context"
	"errors"
	"slices"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func ctxWithTenant(tenant string) context.Context {
	return reqctx.With(context.Background(), reqctx.Context{
		Tenant:    tenant,
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "svc:detection", Kind: "service"},
		Purpose:   "monitoring",
	})
}

type spyPercolator struct {
	facts        []searchapi.Fact
	percolateErr error
}

func (s *spyPercolator) Register(context.Context, searchapi.WatchQuery) error { return nil }
func (s *spyPercolator) Remove(context.Context, string) error                 { return nil }
func (s *spyPercolator) Percolate(_ context.Context, fact searchapi.Fact) ([]string, error) {
	s.facts = append(s.facts, fact)
	if s.percolateErr != nil {
		return nil, s.percolateErr
	}
	return []string{"tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"}, nil
}

type spyWatchPercolator struct {
	spyPercolator
	matches      []searchapi.WatchMatch
	matchErr     error
	recordedFact []searchapi.Fact
	recordedHits [][]searchapi.WatchMatch
	recordErr    error
}

func (s *spyWatchPercolator) MatchWatches(_ context.Context, fact searchapi.Fact) ([]searchapi.WatchMatch, error) {
	s.facts = append(s.facts, fact)
	if s.matchErr != nil {
		return nil, s.matchErr
	}
	return s.matches, nil
}

func (s *spyWatchPercolator) RecordSavedWatchHits(_ context.Context, fact searchapi.Fact, matches []searchapi.WatchMatch) error {
	if s.recordErr != nil {
		return s.recordErr
	}
	s.recordedFact = append(s.recordedFact, fact)
	s.recordedHits = append(s.recordedHits, matches)
	return nil
}

func TestSearchCandidatesMatchAndRecordWatches(t *testing.T) {
	const (
		tntA = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"
		tntB = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2"
	)
	spy := &spyWatchPercolator{
		matches: []searchapi.WatchMatch{
			{TenantID: tntA, WatchID: "swt_01JA8ZXXXXXXXXXXXXXXXXXXX1", Kind: searchapi.WatchKindSavedSearch, UnitIndex: 0},
			{TenantID: tntB, WatchID: "obj_01JA8ZXXXXXXXXXXXXXXXXXXX2", Kind: searchapi.WatchKindObjective, UnitIndex: 0},
		},
	}
	c := searchCandidates{percolator: spy}
	ref := api.FactRef{ID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1", Version: 1, ObjectType: "tendering.notice", InfoDomain: "INF-PROC"}
	consortiumTrue := true
	units := []api.Unit{{
		FactType: "tendering.bid_result",
		Domain:   "INF-PROC",
		Display: api.Display{
			Title:                "SavedWatch 命中测试",
			ProcurementProjectID: "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1",
			ProcurementCategory:  "works",
			ProjectStage:         "announced",
			ConsortiumAllowed:    &consortiumTrue,
		},
	}}
	// Using tenantA context: must record only tenantA's SavedSearchWatch hit, ignore tenantB's objective, and return empty objectiveIDs.
	ctxA := ctxWithTenant(tntA)
	objIDs, err := c.MatchAndRecordWatches(ctxA, "cell-01", ref, units)
	if err != nil {
		t.Fatal(err)
	}
	if objIDs == nil || len(objIDs) != 0 {
		t.Fatalf("expected non-nil empty objectiveIDs for SavedSearchWatch-only tenant, got %#v", objIDs)
	}
	if len(spy.recordedHits) != 1 || len(spy.recordedHits[0]) != 1 || spy.recordedHits[0][0].WatchID != "swt_01JA8ZXXXXXXXXXXXXXXXXXXX1" {
		t.Fatalf("unexpected recorded hits: %#v", spy.recordedHits)
	}
	projUnit := spy.recordedFact[0].Units[0]
	if projUnit.ProcurementProjectID != "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1" ||
		projUnit.ProcurementCategory != "works" || projUnit.ProjectStage != "announced" ||
		projUnit.ConsortiumAllowed == nil || !*projUnit.ConsortiumAllowed {
		t.Fatalf("expected Watch filter display fields to be projected, got %#v", projUnit)
	}

	// Using tenantB context: has Objective match, no SavedSearchWatch hits -> objectiveIDs=["obj_...2"], RecordSavedWatchHits still called (empty) for v2 retraction!
	objIDs, err = c.MatchAndRecordWatches(ctxWithTenant(tntB), "cell-01", ref, units)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(objIDs, []string{"obj_01JA8ZXXXXXXXXXXXXXXXXXXX2"}) || len(spy.recordedHits) != 2 || len(spy.recordedHits[1]) != 0 {
		t.Fatalf("expected objectiveIDs=[obj_...2] and empty retraction RecordSavedWatchHits call, objIDs=%v hits=%#v", objIDs, spy.recordedHits)
	}

	// ErrPercolatorNotReady returns (empty, nil) cleanly.
	spy.matchErr = searchapi.ErrPercolatorNotReady
	objIDs, err = c.MatchAndRecordWatches(ctxA, "cell-01", ref, units)
	if err != nil || objIDs == nil || len(objIDs) != 0 {
		t.Fatalf("expected (empty, nil) on ErrPercolatorNotReady, got (%v, %v)", objIDs, err)
	}

	// Empty units still calls RecordSavedWatchHits(..., nil) for v2 retraction.
	spy.matchErr = nil
	objIDs, err = c.MatchAndRecordWatches(ctxA, "cell-01", ref, nil)
	if err != nil || len(objIDs) != 0 || len(spy.recordedHits) != 3 || len(spy.recordedHits[2]) != 0 {
		t.Fatalf("expected empty units to trigger retraction, objIDs=%v hits=%#v err=%v", objIDs, spy.recordedHits, err)
	}
}

func TestSearchCandidatesTenantsForProjectsRichDisplayFields(t *testing.T) {
	spy := &spyPercolator{}
	c := searchCandidates{percolator: spy}
	amt := int64(1800000)
	authReq := true
	units := []api.Unit{{
		FactType: "tendering.bid_result",
		Domain:   "INF-PROC",
		Fields:   map[string]any{"result_type": "awarded"},
		Display: api.Display{
			Title:                 "某院彩超采购中标结果",
			WinnerName:            "杭州示例医疗",
			BuyerName:             "某市第一人民医院",
			Location:              "330100",
			Categories:            []string{"CAT-MED"},
			SubjectCategories:     []string{"medical_equipment"},
			AmountCNY:             &amt,
			NoticeType:            "award",
			Brands:                []string{"迈瑞"},
			SearchKeywords:        []string{"彩超"},
			SemanticTags:          []string{"三甲医院"},
			DecisionBrief:         "三甲医院采购迈瑞彩超",
			Candidates:            []string{"杭州示例医疗", "候选乙公司"},
			AuthorizationRequired: &authReq,
		},
	}}
	tenants, err := c.TenantsFor(context.Background(), "cell-01", api.FactRef{
		ID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1", Version: 2, ObjectType: "tendering.notice", InfoDomain: "INF-PROC",
	}, units)
	if err != nil || len(tenants) != 1 || len(spy.facts) != 1 || len(spy.facts[0].Units) != 1 {
		t.Fatalf("tenants=%v err=%v facts=%#v", tenants, err, spy.facts)
	}
	u := spy.facts[0].Units[0]
	if u.Title != "某院彩超采购中标结果" || u.NoticeType != "award" || u.BuyerName != "某市第一人民医院" ||
		!slices.Equal(u.Categories, []string{"CAT-MED"}) || !slices.Equal(u.SubjectCategories, []string{"medical_equipment"}) ||
		u.WinnerName != "杭州示例医疗" || !slices.Equal(u.Candidates, []string{"杭州示例医疗", "候选乙公司"}) ||
		!slices.Equal(u.Brands, []string{"迈瑞"}) || !slices.Equal(u.SearchKeywords, []string{"彩超"}) ||
		!slices.Equal(u.SemanticTags, []string{"三甲医院"}) || u.DecisionBrief != "三甲医院采购迈瑞彩超" ||
		u.AmountCNY == nil || *u.AmountCNY != 1800000 || u.AuthorizationRequired == nil || !*u.AuthorizationRequired {
		t.Fatalf("projected FactUnit mismatch: %#v", u)
	}
}

func TestSearchCandidatesEmptyCellPercolatorNotReady(t *testing.T) {
	spy := &spyPercolator{percolateErr: searchapi.ErrPercolatorNotReady}
	c := searchCandidates{percolator: spy}
	ref := api.FactRef{ID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX9", Version: 1, ObjectType: "tendering.notice", InfoDomain: "INF-PROC"}
	units := []api.Unit{{FactType: "tendering.notice", Domain: "INF-PROC", Display: api.Display{Title: "空租户订阅测试"}}}

	if got, err := c.Tenants(context.Background(), "cell-01", ref); err != nil || len(got) != 0 {
		t.Fatalf("Tenants on ErrPercolatorNotReady = (%v, %v), want ([], nil)", got, err)
	}
	if got, err := c.TenantsFor(context.Background(), "cell-01", ref, units); err != nil || len(got) != 0 {
		t.Fatalf("TenantsFor on ErrPercolatorNotReady = (%v, %v), want ([], nil)", got, err)
	}
	if got, err := c.MatchAndRecordWatches(ctxWithTenant("tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"), "cell-01", ref, units); err != nil || got == nil || len(got) != 0 {
		t.Fatalf("fallback MatchAndRecordWatches on ErrPercolatorNotReady = (%v, %v), want ([], nil)", got, err)
	}

	dbErr := errors.New("db unavailable")
	spy.percolateErr = dbErr
	if _, err := c.Tenants(context.Background(), "cell-01", ref); !errors.Is(err, dbErr) {
		t.Fatalf("Tenants must fail closed on non-not-ready errors, got %v", err)
	}
	if _, err := c.TenantsFor(context.Background(), "cell-01", ref, units); !errors.Is(err, dbErr) {
		t.Fatalf("TenantsFor must fail closed on non-not-ready errors, got %v", err)
	}
	if _, err := c.MatchAndRecordWatches(ctxWithTenant("tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"), "cell-01", ref, units); !errors.Is(err, dbErr) {
		t.Fatalf("fallback MatchAndRecordWatches must fail closed on non-not-ready errors, got %v", err)
	}
}
