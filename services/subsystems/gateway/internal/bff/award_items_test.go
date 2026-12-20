package bff

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	gw "github.com/superailabs/miaoqia/services/contracts/apis/gateway"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

type stubAwardItemSearcher struct {
	lastQuery api.AwardItemSearchQuery
	calls     int
	fn        func(context.Context, api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error)
}

func (s *stubAwardItemSearcher) SearchAwardItems(ctx context.Context, req api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
	s.calls++
	s.lastQuery = req
	return s.fn(ctx, req)
}

type stubAwardEntitlements struct {
	fn func(context.Context, api.Object) (bool, error)
}

func (s stubAwardEntitlements) Covered(ctx context.Context, obj api.Object) (bool, error) {
	return s.fn(ctx, obj)
}

func awardTestUserCtx(userID string) context.Context {
	return reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_1",
		Cell:      "cn",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: userID, Kind: "user"},
	})
}

func allowMemberAuthz(allow bool) authz.Decider {
	return decider(func(authz.Request) (bool, error) {
		return allow, nil
	})
}

func sampleAwardItemPage(unitPrice float64) *api.AwardItemSearchPage {
	now := time.Date(2026, 12, 17, 10, 0, 0, 0, time.UTC)
	qty := 2.0
	tp := unitPrice * qty
	arithOK := true
	return &api.AwardItemSearchPage{
		TotalQuotes:          2,
		ComparableQuotes:     2,
		DistinctProjectCount: 2,
		MatchedSourceCount:   2,
		QuoteSourceBreakdown: map[string]int64{"body_item": 1, "boq_attachment": 1},
		UnitDistribution:     map[string]int64{"台": 2},
		DateBounds: api.AwardItemDateBounds{
			EarliestPublishedAt: &now,
			LatestPublishedAt:   &now,
		},
		RegionBounds: []string{"330000", "440000"},
		PriceGroups: []api.AwardItemPriceGroup{
			{
				BrandCanonical:       "迈瑞",
				ModelNorm:            "N15",
				Unit:                 "台",
				ComparableCount:      2,
				DistinctProjectCount: 2,
				MinUnitPriceCNY:      unitPrice,
				P25UnitPriceCNY:      unitPrice,
				P50UnitPriceCNY:      unitPrice,
				P75UnitPriceCNY:      unitPrice,
				MaxUnitPriceCNY:      unitPrice,
				TaxRegimeMix:         map[string]int64{"tax_included": 2},
			},
		},
		Items: []api.AwardItemQuoteItem{
			{
				QuoteID:               "aiq_01JAAAAAAAAAAAAAAAAAAAAAAA",
				NoticeID:              "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA",
				NoticeType:            "award",
				ProjectID:             "pp_01JAAAAAAAAAAAAAAAAAAAAAAA",
				LotKeyNorm:            "1",
				QuoteSource:           "body_item",
				ItemName:              "多参数监护仪",
				BrandRaw:              "迈瑞",
				BrandCanonical:        "迈瑞",
				ModelRaw:              "N15",
				ModelNorm:             "N15",
				RegionCode:            "330100",
				ProvinceCode:          "330000",
				Categories:            []string{"medical_equipment"},
				PublishedAt:           &now,
				ObservedAt:            now,
				QuantityValue:         &qty,
				QuantityUnitRaw:       "台",
				QuantityUnitNorm:      "台",
				UnitPriceCNY:          &unitPrice,
				UnitPriceUnitRaw:      "台",
				UnitPriceUnitNorm:     "台",
				TotalPriceCNY:         &tp,
				TaxRegime:             "tax_included",
				PriceBasis:            "explicit_unit_price",
				IsComparableUnitPrice: true,
				ComparabilityReason:   "explicit_discrete_unit_price",
				ArithmeticChecked:     true,
				ArithmeticConsistent:  &arithOK,
				EvidenceRefs: &api.AwardItemEvidenceRefs{
					Item:      "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
					UnitPrice: "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
				},
			},
		},
		HasMore: true,
	}
}

func TestSearchAwardItemsAuthEntitlementsCursorsRegionFilterAndSerialization(t *testing.T) {
	key := []byte("0123456789abcdef0123456789abcdef")
	now := time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)

	searcher := &stubAwardItemSearcher{
		fn: func(_ context.Context, _ api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
			return sampleAwardItemPage(120000), nil
		},
	}
	caps := &stubCapReader{
		fn: func(_ context.Context) (*api.CapabilitiesSnapshot, error) {
			return &api.CapabilitiesSnapshot{
				GeneratedAt: now,
				Sources: api.CapabilitiesSources{
					ConfiguredActive: 147,
					CurrentlyHealthy: 135,
					Degraded:         5,
					Unavailable:      7,
					Revoked:          0,
				},
				Coverage: api.CapabilitiesCoverage{FillRates: map[string]float64{}},
			}, nil
		},
	}

	svc := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, obj api.Object) (bool, error) {
				if obj.Region == "440000" {
					return false, nil
				}
				return true, nil
			},
		},
		Capabilities: caps,
		AwardItems:   searcher,
		CursorKey:    key,
		Now:          func() time.Time { return now },
	}
	user := awardTestUserCtx("usr_1")

	// 1. Fail-closed on unauthenticated caller & denied entitlement.
	if _, err := svc.SearchAwardItems(context.Background(), AwardItemSearchInput{}); err == nil {
		t.Fatal("expected error without session context")
	}
	svcDenied := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, _ api.Object) (bool, error) { return false, nil },
		},
		AwardItems: searcher,
		CursorKey:  key,
	}
	if code, c := status(t, func() error { _, err := svcDenied.SearchAwardItems(user, AwardItemSearchInput{Brand: "迈瑞"}); return err }()); code != 403 || c != "entitlement.coverage_insufficient" {
		t.Fatalf("expected 403 entitlement.coverage_insufficient, got %d %s", code, c)
	}

	// 2. Happy path + HMAC cursor round-trip + capabilities enrichment + zero inline evidence leak.
	//    When all provinces in region_bounds and returned items are covered, price_groups are preserved.
	searcherHappy := &stubAwardItemSearcher{
		fn: func(_ context.Context, _ api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
			p := sampleAwardItemPage(120000)
			p.RegionBounds = []string{"330000"}
			return p, nil
		},
	}
	svcHappy := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, obj api.Object) (bool, error) {
				if obj.Region == "440000" {
					return false, nil
				}
				return true, nil
			},
		},
		Capabilities: caps,
		AwardItems:   searcherHappy,
		CursorKey:    key,
		Now:          func() time.Time { return now },
	}
	srv := &Server{Service: svcHappy}
	res, err := srv.SearchAwardItems(user, &gw.AwardItemSearchRequest{
		Brand:          gw.NewOptString("迈瑞"),
		ComparableOnly: gw.NewOptBool(true),
	})
	if err != nil {
		t.Fatalf("happy SearchAwardItems failed: %v", err)
	}
	rawJSON, _ := json.Marshal(res)
	sJSON := string(rawJSON)
	for _, forbidden := range []string{"inline_evidence", "snippet", "rights_tags", "snapshot_ref", "source_id"} {
		if strings.Contains(sJSON, forbidden) {
			t.Fatalf("unexpected forbidden field %q in gateway response: %s", forbidden, sJSON)
		}
	}
	if !strings.Contains(sJSON, "ev_01JAAAAAAAAAAAAAAAAAAAAAAA") {
		t.Fatalf("expected ev_* ref preserved, got: %s", sJSON)
	}
	if len(res.PriceGroups) != 1 || res.PriceGroups[0].P50UnitPriceCny != 120000 {
		t.Fatalf("expected 1 preserved price group, got %+v", res.PriceGroups)
	}
	if !res.NextCursor.Set || len(res.RegionBounds) != 1 || res.RegionBounds[0] != "330000" {
		t.Fatalf("expected next_cursor and region bounds [330000], got cursor=%v regions=%v", res.NextCursor, res.RegionBounds)
	}
	if asc, ok := res.CoverageContext.ActiveSourceCount.Get(); !ok || asc != 147 {
		t.Fatalf("expected dynamic active_source_count=147 from Capabilities, got %+v", res.CoverageContext)
	}
	shs, ok := res.CoverageContext.SourceHealthSummary.Get()
	if !ok || shs["configured_active"] != 147 || shs["currently_healthy"] != 135 || shs["degraded"] != 5 || shs["unavailable"] != 7 || shs["revoked"] != 0 {
		t.Fatalf("unexpected unified source_health_summary keys: ok=%v map=%+v", ok, shs)
	}
	if _, hasOldKey := shs["healthy"]; hasOldKey {
		t.Fatalf("legacy 'healthy' key must not be emitted: %+v", shs)
	}

	// Cursor tampering, filter change, and cross-user reuse must all return 400 invalid_cursor.
	cur := res.NextCursor.Value
	if _, err := svcHappy.SearchAwardItems(user, AwardItemSearchInput{Brand: "迈瑞", ComparableOnly: true, Cursor: cur}); err != nil {
		t.Fatalf("valid cursor pagination failed: %v", err)
	}
	if searcherHappy.lastQuery.Offset != 1 {
		t.Fatalf("expected offset=1 after 1 item page, got %d", searcherHappy.lastQuery.Offset)
	}
	if code, c := status(t, func() error {
		_, err := svcHappy.SearchAwardItems(user, AwardItemSearchInput{Brand: "迈瑞", ComparableOnly: true, Cursor: cur + "x"})
		return err
	}()); code != 400 || c != "invalid_cursor" {
		t.Fatalf("tampered cursor expected 400 invalid_cursor, got %d %s", code, c)
	}
	if code, c := status(t, func() error {
		_, err := svcHappy.SearchAwardItems(user, AwardItemSearchInput{Brand: "GE", ComparableOnly: true, Cursor: cur})
		return err
	}()); code != 400 || c != "invalid_cursor" {
		t.Fatalf("changed filter cursor expected 400 invalid_cursor, got %d %s", code, c)
	}
	if code, c := status(t, func() error {
		_, err := svcHappy.SearchAwardItems(awardTestUserCtx("usr_2"), AwardItemSearchInput{Brand: "迈瑞", ComparableOnly: true, Cursor: cur})
		return err
	}()); code != 400 || c != "invalid_cursor" {
		t.Fatalf("cross-user cursor expected 400 invalid_cursor, got %d %s", code, c)
	}

	// Depth cap (offset >= 200) -> 422 limit.safety_cap.
	bind := bindingOf("tnt_1", "usr_1", "award_items_search", "", "迈瑞", "", "", "", "", "", "", "", []string(nil), int64(0), int64(0), true, false, "published_desc")
	capTok, _ := svcHappy.sealCursor(sectionCursor{Binding: bind, Offset: depthCap, Inner: "200"})
	if code, c := status(t, func() error {
		_, err := svcHappy.SearchAwardItems(user, AwardItemSearchInput{Brand: "迈瑞", ComparableOnly: true, Cursor: capTok})
		return err
	}()); code != 422 || c != "limit.safety_cap" {
		t.Fatalf("expected 422 limit.safety_cap at offset=200, got %d %s", code, c)
	}

	// 2b. Uncovered province in region_bounds also clears cross-region price_groups & converges aggregates even when page 1 items are covered.
	viewBoundsClipped, err := svc.SearchAwardItems(user, AwardItemSearchInput{Brand: "迈瑞"})
	if err != nil {
		t.Fatalf("SearchAwardItems with uncovered region_bounds failed: %v", err)
	}
	if len(viewBoundsClipped.Items) != 1 || len(viewBoundsClipped.RegionBounds) != 1 || viewBoundsClipped.RegionBounds[0] != "330000" || len(viewBoundsClipped.PriceGroups) != 0 {
		t.Fatalf("expected uncovered region_bounds to clear price_groups, got items=%d bounds=%v groups=%d", len(viewBoundsClipped.Items), viewBoundsClipped.RegionBounds, len(viewBoundsClipped.PriceGroups))
	}
	if viewBoundsClipped.TotalQuotes != 1 || viewBoundsClipped.ComparableQuotes != 1 || viewBoundsClipped.DistinctProjectCount != 1 || viewBoundsClipped.CoverageContext.MatchedSourceCount != 0 || viewBoundsClipped.QuoteSourceBreakdown["body_item"] != 1 || len(viewBoundsClipped.QuoteSourceBreakdown) != 1 || viewBoundsClipped.UnitDistribution["台"] != 1 {
		t.Fatalf("expected converged region-clipped aggregates without cross-region leakage, got view=%+v", viewBoundsClipped)
	}

	// 3. Defense-in-depth region filter strips uncovered items, clears price_groups & zeroes cross-region aggregates, even with Capabilities nil.
	svc2 := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, obj api.Object) (bool, error) {
				if obj.Region == "330100" || obj.Region == "330000" {
					return false, nil
				}
				return true, nil
			},
		},
		AwardItems: &stubAwardItemSearcher{
			fn: func(_ context.Context, _ api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
				p := sampleAwardItemPage(99000)
				p.HasMore = false
				return p, nil
			},
		},
		CursorKey: key,
	}
	view2, err := svc2.SearchAwardItems(user, AwardItemSearchInput{})
	if err != nil {
		t.Fatalf("SearchAwardItems without Capabilities failed: %v", err)
	}
	if len(view2.Items) != 0 || len(view2.PriceGroups) != 0 || view2.CoverageContext.RegionFilteredCount == nil || *view2.CoverageContext.RegionFilteredCount != 1 {
		t.Fatalf("expected defense-in-depth region strip + cleared price_groups + region_filtered_count=1, got items=%d groups=%d cov=%+v", len(view2.Items), len(view2.PriceGroups), view2.CoverageContext)
	}
	if view2.TotalQuotes != 0 || view2.ComparableQuotes != 0 || view2.DistinctProjectCount != 0 || view2.CoverageContext.MatchedSourceCount != 0 || len(view2.QuoteSourceBreakdown) != 0 || len(view2.UnitDistribution) != 0 || view2.DateBounds.EarliestPublishedAt != nil || view2.DateBounds.LatestPublishedAt != nil {
		t.Fatalf("expected zeroed global aggregates when all returned items filtered by region, got view=%+v", view2)
	}

	// Fail-closed when AwardItems returns ErrNotWired -> 503.
	svcNW := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, _ api.Object) (bool, error) { return true, nil },
		},
		AwardItems: &stubAwardItemSearcher{
			fn: func(_ context.Context, _ api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
				return nil, errors.Join(api.ErrNotWired)
			},
		},
		CursorKey: key,
	}
	if code, c := status(t, func() error { _, err := svcNW.SearchAwardItems(user, AwardItemSearchInput{}); return err }()); code != 503 || c != "public_data_unavailable" {
		t.Fatalf("expected 503 public_data_unavailable, got %d %s", code, c)
	}

	// Region alias normalization: "浙江省" -> "330000" (200), "NOT_A_REGION" -> 400 (never 503), "长三角" -> 400.
	var seenCovRegion, seenQueryRegion string
	svcReg := &Service{
		Authz: allowMemberAuthz(true),
		Entitlements: stubAwardEntitlements{
			fn: func(_ context.Context, obj api.Object) (bool, error) {
				if seenCovRegion == "" {
					seenCovRegion = obj.Region
				}
				return true, nil
			},
		},
		AwardItems: &stubAwardItemSearcher{
			fn: func(_ context.Context, q api.AwardItemSearchQuery) (*api.AwardItemSearchPage, error) {
				seenQueryRegion = q.Region
				p := sampleAwardItemPage(10000)
				p.HasMore = false
				return p, nil
			},
		},
		CursorKey: key,
	}
	if _, err := svcReg.SearchAwardItems(user, AwardItemSearchInput{Region: "浙江省"}); err != nil {
		t.Fatalf("expected 浙江省 to normalize and succeed, got %v", err)
	}
	if seenCovRegion != "330000" || seenQueryRegion != "330000" {
		t.Fatalf("expected normalized region 330000 for both entitlement and query, got cov=%q query=%q", seenCovRegion, seenQueryRegion)
	}
	if code, c := status(t, func() error {
		_, err := svcReg.SearchAwardItems(user, AwardItemSearchInput{Region: "NOT_A_REGION"})
		return err
	}()); code != 400 || c != "invalid_request" {
		t.Fatalf("expected 400 invalid_request for NOT_A_REGION, got %d %s", code, c)
	}
	if code, c := status(t, func() error {
		_, err := svcReg.SearchAwardItems(user, AwardItemSearchInput{Region: "长三角"})
		return err
	}()); code != 400 || c != "invalid_request" {
		t.Fatalf("expected 400 invalid_request for multi-province alias 长三角, got %d %s", code, c)
	}
}
