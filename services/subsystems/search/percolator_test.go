package search

import (
	"context"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestPercolatorFiltersByCellFactTypeRegionAndCategory(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	if err := p.Register(ctx, api.WatchQuery{ID: "watch-a", Tenant: "tnt_a", Cell: "cell-01",
		FactTypes: []string{"tendering.bid_result"}, Regions: []string{"330000"}, Categories: []string{"15-01"}}); err != nil {
		t.Fatal(err)
	}
	if err := p.Register(ctx, api.WatchQuery{ID: "watch-b", Tenant: "tnt_b", Cell: "cell-02"}); err != nil {
		t.Fatal(err)
	}
	matched, err := p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_1", Version: 1, Units: []api.FactUnit{{
		FactType: "tendering.bid_result", Region: "330100", Categories: []string{"15-01-03"},
	}}})
	if err != nil || len(matched) != 1 || matched[0] != "tnt_a" {
		t.Fatalf("matched=%v err=%v", matched, err)
	}
	matched, err = p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_2", Version: 1, Units: []api.FactUnit{{
		FactType: "tendering.bid_result", Region: "310000", Categories: []string{"15-01-03"},
	}}})
	if err != nil || len(matched) != 0 {
		t.Fatalf("mismatched region returned=%v err=%v", matched, err)
	}
	// Coarse candidates use only the cell; no unit content is supplied.
	matched, err = p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_2", Version: 1})
	if err != nil || len(matched) != 1 || matched[0] != "tnt_a" {
		t.Fatalf("coarse matched=%v err=%v", matched, err)
	}
	// An empty but non-nil unit list is a filtered read that matched nothing.
	matched, err = p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_2", Version: 1, Units: []api.FactUnit{}})
	if err != nil || len(matched) != 0 {
		t.Fatalf("empty units matched=%v err=%v", matched, err)
	}
}

func TestPercolatorFailsClosedBeforeAnyQueryIsRegistered(t *testing.T) {
	_, err := newPercolator().Percolate(context.Background(), api.Fact{Cell: "cell-01"})
	if err != ErrPercolatorNotReady {
		t.Fatalf("err=%v", err)
	}
}

func TestPercolatorSearchParityFilters(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	minAmt := int64(500_000)
	maxAmt := int64(5_000_000)
	authReq := true

	// Watch for tenant A using SavedSearchWatch (strict fail-closed semantics) —
	// Anqing (340800), award, medical_equipment,
	// keywords_any=[彩超,MRI], keywords_all=[三甲,GE], exclude=[维保], brands=[GE],
	// buyers=[人民医院], winners=[恒信医疗], 50w..500w, authorization_required=true.
	if err := p.Register(ctx, api.WatchQuery{
		ID:                    "swt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		Tenant:                "tnt_a",
		Cell:                  "cell-01",
		FactTypes:             []string{"tendering.bid_result"},
		Regions:               []string{"340800"},
		Categories:            []string{"medical_equipment"},
		NoticeTypes:           []string{"award"},
		KeywordsAny:           []string{"彩超", "MRI"},
		KeywordsAll:           []string{"三甲", "GE"},
		ExcludeKeywords:       []string{"维保"},
		Brands:                []string{"GE"},
		Buyers:                []string{"人民医院"},
		Winners:               []string{"恒信医疗"},
		MinAmountCNY:          &minAmt,
		MaxAmountCNY:          &maxAmt,
		AuthorizationRequired: &authReq,
	}); err != nil {
		t.Fatal(err)
	}
	// Watch for tenant B using yellow mountains city 341000 — must NOT match Chuzhou 341100!
	if err := p.Register(ctx, api.WatchQuery{
		ID:      "obj_01JA8ZXXXXXXXXXXXXXXXXXXX2",
		Tenant:  "tnt_b",
		Cell:    "cell-01",
		Regions: []string{"341000"},
	}); err != nil {
		t.Fatal(err)
	}
	// Watch for tenant C with national wildcard 000000 and candidate winner match.
	if err := p.Register(ctx, api.WatchQuery{
		ID:          "obj_01JA8ZXXXXXXXXXXXXXXXXXXX3",
		Tenant:      "tnt_c",
		Cell:        "cell-01",
		Regions:     []string{"000000"},
		NoticeTypes: []string{"candidate"},
		Winners:     []string{"候选中标甲"},
	}); err != nil {
		t.Fatal(err)
	}

	amt := int64(1_800_000)
	baseUnit := api.FactUnit{
		FactType:              "tendering.bid_result",
		Region:                "340800",
		Categories:            []string{"medical_equipment-imaging"},
		Title:                 "某市人民医院彩超采购中标公告",
		NoticeType:            "award",
		BuyerName:             "某市第一人民医院",
		WinnerName:            "安徽恒信医疗器械有限公司",
		Brands:                []string{"GE医疗"},
		SearchKeywords:        []string{"GE", "彩色多普勒超声"},
		SemanticTags:          []string{"三甲医院", "医学影像"},
		DecisionBrief:         "三甲医院采购GE彩超",
		AmountCNY:             &amt,
		AuthorizationRequired: &authReq,
	}
	assertMatch := func(name string, u api.FactUnit, want []string) {
		t.Helper()
		got, err := p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_1", Version: 1, Units: []api.FactUnit{u}})
		if err != nil {
			t.Fatalf("%s err=%v", name, err)
		}
		if len(got) != len(want) {
			t.Fatalf("%s got=%v want=%v", name, got, want)
		}
		for i := range want {
			if got[i] != want[i] {
				t.Fatalf("%s got=%v want=%v", name, got, want)
			}
		}
	}

	assertMatch("all dimensions match", baseUnit, []string{"tnt_a"})

	// Short ASCII word boundary guard: "page" must NOT match "GE"!
	badBoundary := baseUnit
	badBoundary.Brands = []string{"page"}
	badBoundary.SearchKeywords = []string{"package"}
	badBoundary.DecisionBrief = "三甲医院采购彩超"
	assertMatch("short ASCII boundary rejected", badBoundary, nil)

	// Exclude keyword blocks match.
	excluded := baseUnit
	excluded.Title = "某市人民医院彩超维保服务中标公告"
	assertMatch("exclude keyword rejected", excluded, nil)

	// NoticeType mismatch fails.
	wrongNotice := baseUnit
	wrongNotice.NoticeType = "candidate"
	assertMatch("notice_type mismatch rejected", wrongNotice, nil)

	// Amount missing fails closed when MinAmountCNY is set.
	noAmt := baseUnit
	noAmt.AmountCNY = nil
	assertMatch("missing amount fails closed", noAmt, nil)

	// Amount out of range fails.
	lowAmt := int64(200_000)
	tooLow := baseUnit
	tooLow.AmountCNY = &lowAmt
	assertMatch("below min_amount_cny rejected", tooLow, nil)

	// AuthorizationRequired missing or false fails closed.
	noAuth := baseUnit
	noAuth.AuthorizationRequired = nil
	assertMatch("missing authorization_required fails closed", noAuth, nil)

	// GB/T 2260 bug regression: 341000 (Huangshan) must NOT match 341100 (Chuzhou)!
	chuzhou := api.FactUnit{FactType: "tendering.bid_result", Region: "341100", NoticeType: "tender"}
	assertMatch("341000 does not match 341100", chuzhou, nil)

	// Wave A: losing candidates must NOT trigger winners watches (only actual winners match).
	candUnit := api.FactUnit{
		FactType:   "tendering.bid_result",
		Region:     "440100",
		NoticeType: "candidate",
		Candidates: []string{"候选中标甲公司", "候选中标乙公司"},
	}
	assertMatch("wildcard region + candidate-only does not match winners watch", candUnit, nil)

	// Unit.Fields fallback when display fields aren't set directly.
	fieldsFallback := api.FactUnit{
		FactType:              "tendering.bid_result",
		AuthorizationRequired: &authReq,
		Fields: map[string]any{
			"result_type": "awarded",
			"location":    "340800",
			"categories":  []string{"medical_equipment"},
			"buyer":       map[string]any{"name_raw": "安庆市人民医院"},
			"winner":      map[string]any{"name_raw": "恒信医疗公司"},
			"amount":      map[string]any{"value": "1500000", "currency": "CNY"},
			"awarded_items": []any{
				map[string]any{
					"name":  map[string]any{"value": "三甲GE彩超"},
					"brand": map[string]any{"value": "GE"},
				},
			},
		},
	}
	assertMatch("fields fallback matches", fieldsFallback, []string{"tnt_a"})
}

func TestPercolatorRejectsInvalidAmountBounds(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	neg := int64(-1)
	if err := p.Register(ctx, api.WatchQuery{ID: "obj_1", Tenant: "tnt_a", Cell: "cell-01", MinAmountCNY: &neg}); err == nil {
		t.Fatal("negative min_amount_cny accepted")
	}
	lo, hi := int64(200), int64(100)
	if err := p.Register(ctx, api.WatchQuery{ID: "obj_1", Tenant: "tnt_a", Cell: "cell-01", MinAmountCNY: &lo, MaxAmountCNY: &hi}); err == nil {
		t.Fatal("min > max accepted")
	}
}

func TestPercolatorObjectivePermissiveVsSavedSearchStrict(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	minAmt := int64(500_000)

	// Objective watch: must pass missing region/categories/amount through to A01 CEL, and must ignore SubjectCategories.
	if err := p.Register(ctx, api.WatchQuery{
		ID:           "obj_01JA8ZXXXXXXXXXXXXXXXXXXX9",
		Tenant:       "tnt_obj",
		Cell:         "cell-01",
		FactTypes:    []string{"tendering.lot_opportunity"},
		Regions:      []string{"330000"},
		Categories:   []string{"CAT-MED"},
		MinAmountCNY: &minAmt,
	}); err != nil {
		t.Fatal(err)
	}
	// SavedSearch watch: must stay fail-closed on missing region/categories/amount, match SubjectCategories, and read items/budget/notice_type from Fields.
	if err := p.Register(ctx, api.WatchQuery{
		ID:           "swt_01JA8ZXXXXXXXXXXXXXXXXXXX9",
		Tenant:       "tnt_swt",
		Cell:         "cell-01",
		FactTypes:    []string{"tendering.lot_opportunity"},
		Regions:      []string{"330000"},
		Categories:   []string{"medical_equipment"},
		NoticeTypes:  []string{"tender"},
		KeywordsAny:  []string{"超声诊断仪"},
		Brands:       []string{"迈瑞"},
		MinAmountCNY: &minAmt,
	}); err != nil {
		t.Fatal(err)
	}

	// Sparse opportunity unit (no region, no categories, no amount): hits Objective ONLY.
	sparseOpp := api.FactUnit{
		FactType: "tendering.lot_opportunity",
		Domain:   "INF-PROC",
		Fields:   map[string]any{"notice_type": "tender"},
	}
	got, err := p.Percolate(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_s1", Version: 1, Units: []api.FactUnit{sparseOpp}})
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 || got[0] != "tnt_obj" {
		t.Fatalf("expected sparse unit to pass through to tnt_obj only, got %v", got)
	}

	// Objective watch configured only for SubjectCategories code must NOT treat SubjectCategories as CAT-* match when wrong CAT-* is present,
	// whereas full tender unit with SubjectCategories + Fields.items + Fields.budget matches SavedSearchWatch!
	fullOpp := api.FactUnit{
		FactType:          "tendering.lot_opportunity",
		Domain:            "INF-PROC",
		Region:            "330106",
		SubjectCategories: []string{"medical_equipment"},
		Fields: map[string]any{
			"notice_type": "tender",
			"budget":      map[string]any{"value": "1200000", "currency": "CNY"},
			"categories":  []any{map[string]any{"scheme": "industry:med", "code": "CAT-MED"}},
			"items": []any{map[string]any{
				"name":           map[string]any{"value": "高端超声诊断仪"},
				"brand_required": map[string]any{"value": "迈瑞"},
			}},
			"requirements": []any{map[string]any{"kind": "qualification", "text": "具备二类医疗器械经营备案"}},
		},
	}
	matches, err := p.MatchWatches(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_s2", Version: 1, Units: []api.FactUnit{fullOpp}})
	if err != nil {
		t.Fatal(err)
	}
	if len(matches) != 2 {
		t.Fatalf("expected both tnt_obj and tnt_swt to match fullOpp, got %#v", matches)
	}

	// Budget absent + max_price below min_budget_cny (even when Display.AmountCNY mirrors max_price via views.py):
	// Objective MUST NOT be dropped (A01 checks fact.budget only), whereas SavedSearchWatch rejects it.
	lowMaxCNY := int64(200_000)
	maxPriceLow := api.FactUnit{
		FactType:          "tendering.lot_opportunity",
		Domain:            "INF-PROC",
		Region:            "330106",
		Categories:        []string{"CAT-MED"},
		SubjectCategories: []string{"medical_equipment"},
		AmountCNY:         &lowMaxCNY,
		Fields: map[string]any{
			"notice_type": "tender",
			"max_price":   map[string]any{"value": "200000", "currency": "CNY"},
			"items": []any{map[string]any{
				"name":           map[string]any{"value": "高端超声诊断仪"},
				"brand_required": map[string]any{"value": "迈瑞"},
			}},
		},
	}
	maxMatches, err := p.MatchWatches(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_s3", Version: 1, Units: []api.FactUnit{maxPriceLow}})
	if err != nil {
		t.Fatal(err)
	}
	if len(maxMatches) != 1 || maxMatches[0].TenantID != "tnt_obj" || maxMatches[0].Kind != api.WatchKindObjective {
		t.Fatalf("expected max_price<min_budget to pass through to tnt_obj only, got %#v", maxMatches)
	}
}

func TestPercolatorLifecycleNoticeWatchUnits(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	minAmt := int64(1_000_000)
	if err := p.Register(ctx, api.WatchQuery{
		ID:           "swt_01JA8ZXXXXXXXXXXXXXXXXXXC1",
		Tenant:       "tnt_c",
		Cell:         "cell-01",
		NoticeTypes:  []string{"contract"},
		Winners:      []string{"迈瑞代理商"},
		MinAmountCNY: &minAmt,
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.Register(ctx, api.WatchQuery{
		ID:          "swt_01JA8ZXXXXXXXXXXXXXXXXXXT1",
		Tenant:      "tnt_t",
		Cell:        "cell-01",
		NoticeTypes: []string{"termination", "failure", "acceptance"},
		KeywordsAny: []string{"不足三家", "部分验收"},
	}); err != nil {
		t.Fatal(err)
	}

	contractMatches, err := p.MatchWatches(ctx, api.Fact{
		Cell: "cell-01", FactID: "ntc_c1", Version: 1,
		Units: []api.FactUnit{{
			FactType:   "tendering.notice",
			NoticeType: "contract",
			WinnerName: "杭州迈瑞代理商",
			Fields: map[string]any{
				"notice_type": "contract",
				"amount":      map[string]any{"value": "1650000", "currency": "CNY"},
			},
		}},
	})
	if err != nil || len(contractMatches) != 1 || contractMatches[0].TenantID != "tnt_c" {
		t.Fatalf("contract watch match mismatch: matches=%#v err=%v", contractMatches, err)
	}

	termMatches, err := p.MatchWatches(ctx, api.Fact{
		Cell: "cell-01", FactID: "ntc_t1", Version: 1,
		Units: []api.FactUnit{{
			FactType: "tendering.notice",
			Fields:   map[string]any{"notice_type": "termination", "summary": "有效投标人不足三家"},
		}},
	})
	if err != nil || len(termMatches) != 1 || termMatches[0].TenantID != "tnt_t" {
		t.Fatalf("termination summary watch match mismatch: matches=%#v err=%v", termMatches, err)
	}
}

func TestPercolatorWave4BProcStageAndConsortiumFilters(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	consortiumTrue := true
	consortiumFalse := false

	if err := p.Register(ctx, api.WatchQuery{
		ID:                    "swt_01JA8ZXXXXXXXXXXXXXXXXXXW1",
		Tenant:                "tnt_epc",
		Cell:                  "cell-01",
		ProcurementCategories: []string{"works"},
		ExcludeProjectStages:  []string{"terminated", "failed", "awarded"},
		ConsortiumAllowed:     &consortiumTrue,
	}); err != nil {
		t.Fatal(err)
	}

	hitFact := api.Fact{
		Cell: "cell-01", FactID: "ntc_w1", Version: 1,
		Units: []api.FactUnit{{
			FactType:            "tendering.lot_opportunity",
			NoticeType:          "tender",
			ProcurementCategory: "works",
			ProjectStage:        "announced",
			ConsortiumAllowed:   &consortiumTrue,
		}},
	}
	matches, err := p.MatchWatches(ctx, hitFact)
	if err != nil || len(matches) != 1 || matches[0].TenantID != "tnt_epc" {
		t.Fatalf("expected Wave4B filters match, got matches=%#v err=%v", matches, err)
	}

	// Wrong procurement_category -> miss.
	wrongCat := hitFact
	wrongCat.Units = []api.FactUnit{{ProcurementCategory: "goods", ProjectStage: "announced", ConsortiumAllowed: &consortiumTrue}}
	if m, _ := p.MatchWatches(ctx, wrongCat); len(m) != 0 {
		t.Fatalf("expected goods to miss works filter, got %#v", m)
	}

	// Excluded project_stage -> miss (also test Fields fallback).
	exclStage := hitFact
	exclStage.Units = []api.FactUnit{{ProcurementCategory: "works", Fields: map[string]any{"stage": "terminated"}, ConsortiumAllowed: &consortiumTrue}}
	if m, _ := p.MatchWatches(ctx, exclStage); len(m) != 0 {
		t.Fatalf("expected terminated stage to be excluded, got %#v", m)
	}

	// consortium_allowed=false or nil -> miss.
	noConsortium := hitFact
	noConsortium.Units = []api.FactUnit{{ProcurementCategory: "works", ProjectStage: "announced", ConsortiumAllowed: &consortiumFalse}}
	if m, _ := p.MatchWatches(ctx, noConsortium); len(m) != 0 {
		t.Fatalf("expected consortium=false to miss, got %#v", m)
	}
	nilConsortium := hitFact
	nilConsortium.Units = []api.FactUnit{{ProcurementCategory: "works", ProjectStage: "announced"}}
	if m, _ := p.MatchWatches(ctx, nilConsortium); len(m) != 0 {
		t.Fatalf("expected consortium=nil to miss, got %#v", m)
	}

	// Wave 9A: exclude_categories rejects SavedSearchWatch hits matching excluded categories or subject_categories.
	if err := p.Register(ctx, api.WatchQuery{
		ID:                "swt_01JA8ZXXXXXXXXXXXXXXXXXXW2",
		Tenant:            "tnt_it",
		Cell:              "cell-01",
		Categories:        []string{"it_software"},
		ExcludeCategories: []string{"medical_equipment", "property_service"},
	}); err != nil {
		t.Fatal(err)
	}
	exclHit := api.Fact{
		Cell: "cell-01", FactID: "ntc_w2", Version: 1,
		Units: []api.FactUnit{{
			FactType:          "tendering.lot_opportunity",
			Categories:        []string{"it_software"},
			SubjectCategories: []string{"medical_equipment"},
		}},
	}
	if m, err := p.MatchWatches(ctx, exclHit); err != nil || len(m) != 0 {
		t.Fatalf("expected exclude_categories to filter medical_equipment, got %#v err=%v", m, err)
	}
	okHit := api.Fact{
		Cell: "cell-01", FactID: "ntc_w3", Version: 1,
		Units: []api.FactUnit{{
			FactType:          "tendering.lot_opportunity",
			Categories:        []string{"it_software"},
			SubjectCategories: []string{"security_weak_current"},
		}},
	}
	if m, err := p.MatchWatches(ctx, okHit); err != nil || len(m) != 1 || m[0].TenantID != "tnt_it" {
		t.Fatalf("expected non-excluded category unit to match, got %#v err=%v", m, err)
	}

	// Commit 2B: percolator bidirectional Brand & Org alias expansion and strict brand isolation.
	if err := p.Register(ctx, api.WatchQuery{
		ID:      "swt_01JA8ZXXXXXXXXXXXXXXXXXX2B",
		Tenant:  "tnt_alias",
		Cell:    "cell-01",
		Brands:  []string{"Mindray"},
		Buyers:  []string{"安医一附院"},
		Winners: []string{"中建三局"},
	}); err != nil {
		t.Fatal(err)
	}
	if err := p.Register(ctx, api.WatchQuery{
		ID:     "swt_01JA8ZXXXXXXXXXXXXXXXXXXKY",
		Tenant: "tnt_kylin",
		Cell:   "cell-01",
		Brands: []string{"麒麟"},
	}); err != nil {
		t.Fatal(err)
	}
	aliasHit := api.Fact{
		Cell: "cell-01", FactID: "ntc_2b", Version: 1,
		Units: []api.FactUnit{{
			FactType:   "tendering.bid_result",
			Brands:     []string{"迈瑞"},
			BuyerName:  "安徽医科大学第一附属医院",
			WinnerName: "中国建筑第三工程局有限公司",
			Title:      "麒麟水厂及麒麟复烤厂保洁服务",
		}},
	}
	aliasMatches, err := p.MatchWatches(ctx, aliasHit)
	if err != nil {
		t.Fatal(err)
	}
	matchedTenants := make([]string, 0, len(aliasMatches))
	for _, m := range aliasMatches {
		matchedTenants = append(matchedTenants, m.TenantID)
	}
	if len(matchedTenants) != 1 || matchedTenants[0] != "tnt_alias" {
		t.Fatalf("expected only tnt_alias to match bidirectional aliases without 麒麟 false positive, got %#v", aliasMatches)
	}

	// ExcludeKeywords must NOT expand aliases ("Mindray" must not exclude Brands: ["迈瑞"]),
	// and positive keyword alias expansion must match short ASCII alias ("GE") only in Brands, not in free text.
	if err := p.Register(ctx, api.WatchQuery{
		ID:              "swt_01JA8ZXXXXXXXXXXXXXXXXXNE",
		Tenant:          "tnt_noexpand",
		Cell:            "cell-01",
		KeywordsAny:     []string{"通用电气"},
		ExcludeKeywords: []string{"Mindray"},
	}); err != nil {
		t.Fatal(err)
	}
	hasTenant := func(matches []api.WatchMatch, tenant string) bool {
		for _, m := range matches {
			if m.TenantID == tenant {
				return true
			}
		}
		return false
	}
	noExpandBrandHit := api.Fact{
		Cell: "cell-01", FactID: "ntc_2b_ne", Version: 1,
		Units: []api.FactUnit{{
			FactType: "tendering.bid_result",
			Brands:   []string{"GE", "迈瑞"},
			Title:    "某医院超声设备采购中标公告",
		}},
	}
	neMatches, err := p.MatchWatches(ctx, noExpandBrandHit)
	if err != nil {
		t.Fatal(err)
	}
	if !hasTenant(neMatches, "tnt_noexpand") {
		t.Fatalf("expected KeywordsAny=通用电气 to match Brands=[GE] and ExcludeKeywords=[Mindray] NOT to expand to 迈瑞, got %#v", neMatches)
	}
	shortTextNoHit := api.Fact{
		Cell: "cell-01", FactID: "ntc_2b_ge", Version: 1,
		Units: []api.FactUnit{{
			FactType: "tendering.bid_result",
			Title:    "GE water filter cartridge maintenance service",
		}},
	}
	geMatches, err := p.MatchWatches(ctx, shortTextNoHit)
	if err != nil {
		t.Fatal(err)
	}
	if hasTenant(geMatches, "tnt_noexpand") {
		t.Fatalf("expected <=2-rune ASCII alias GE NOT to match unfielded Title text via KeywordsAny=通用电气, got %#v", geMatches)
	}
}

func TestPercolatorWave13CQueryTextAndStagesEvaluation(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()

	if err := p.Register(ctx, api.WatchQuery{
		ID:        "swt_01W13CXXXXXXXXXXXXXXXXX1",
		Tenant:    "tnt_w13",
		Cell:      "cell-01",
		QueryText: `(超声 OR MRI) AND -维保`,
		Stages:    []string{"announced", "candidate_published"},
	}); err != nil {
		t.Fatal(err)
	}

	hitFact := api.Fact{
		Cell: "cell-01", FactID: "ntc_w13_hit", Version: 1,
		Units: []api.FactUnit{{
			FactType:     "tendering.lot_opportunity",
			NoticeType:   "tender",
			Title:        "某三甲医院彩超（超声）采购招标公告",
			ProjectStage: "announced",
		}},
	}
	if matches, err := p.MatchWatches(ctx, hitFact); err != nil || len(matches) != 1 || matches[0].WatchID != "swt_01W13CXXXXXXXXXXXXXXXXX1" {
		t.Fatalf("expected query_text + stages watch to match, got %#v err=%v", matches, err)
	}

	negatedFact := hitFact
	negatedFact.Units = []api.FactUnit{{
		FactType:     "tendering.lot_opportunity",
		Title:        "某医院超声设备维保服务招标公告",
		ProjectStage: "announced",
	}}
	if m, _ := p.MatchWatches(ctx, negatedFact); len(m) != 0 {
		t.Fatalf("expected -维保 in query_text to exclude unit, got %#v", m)
	}

	wrongStage := hitFact
	wrongStage.Units = []api.FactUnit{{
		FactType:     "tendering.lot_opportunity",
		Title:        "某三甲医院超声采购中标公告",
		ProjectStage: "awarded",
	}}
	if m, _ := p.MatchWatches(ctx, wrongStage); len(m) != 0 {
		t.Fatalf("expected awarded stage to miss announced/candidate_published stages filter, got %#v", m)
	}

	// Wave 15H: Tier-A brand filter in percolator must use exact fold matching (no CJK substring collisions).
	if matchExpandedBrandFilter([]string{"达梦", "人大金仓"}, "大金") {
		t.Fatalf("expected 大金 not to substring-match 人大金仓")
	}
	if matchExpandedBrandFilter([]string{"富士施乐"}, "富士") {
		t.Fatalf("expected 富士 not to substring-match 富士施乐")
	}
	if !matchExpandedBrandFilter([]string{"大金"}, "Daikin") {
		t.Fatalf("expected Daikin alias to match exact 大金")
	}
}

func TestPercolatorWave18A6aFilterParityEvaluation(t *testing.T) {
	p := newPercolator()
	ctx := context.Background()
	ddlFrom := time.Date(2026, 6, 15, 0, 0, 0, 0, time.UTC)
	docBefore := time.Date(2026, 6, 20, 0, 0, 0, 0, time.UTC)
	minBudget := int64(1_000_000)

	if err := p.Register(ctx, api.WatchQuery{
		ID:              "swt_01W18APARITY000000000001",
		Tenant:          "tnt_w18",
		Cell:            "cell-01",
		ExcludeMethods:  []string{"e_mall"},
		TradingSystems:  []string{"government_procurement"},
		SMEPolicy:       "中小企业",
		Candidates:      []string{"迈瑞医疗"},
		MinBudgetCNY:    &minBudget,
		DeadlineFrom:    &ddlFrom,
		DocObtainBefore: &docBefore,
	}); err != nil {
		t.Fatal(err)
	}

	matchingUnit := api.FactUnit{
		FactType:    "tendering.lot_opportunity",
		NoticeType:  "tender",
		Method:      "open_tender",
		SMEReserved: boolPtr(true),
		DeadlineAt:  "2026-06-18T09:00:00Z",
		Candidates:  []string{"深圳迈瑞生物医疗电子股份有限公司"},
		Fields: map[string]any{
			"trading_system": "government_procurement",
			"budget":         map[string]any{"currency": "CNY", "value": "1500000"},
			"deadlines": []map[string]any{
				{"type": "doc_obtain_end", "at": "2026-06-17T17:00:00Z"},
			},
		},
	}
	matches, err := p.MatchWatches(ctx, api.Fact{
		Cell: "cell-01", FactID: "ntc_w18_match", Version: 1,
		Units: []api.FactUnit{matchingUnit},
	})
	if err != nil || len(matches) != 1 || matches[0].WatchID != "swt_01W18APARITY000000000001" {
		t.Fatalf("expected parity watch to match, got %#v err=%v", matches, err)
	}

	// ExcludeMethods must reject e_mall
	emallUnit := matchingUnit
	emallUnit.Method = "e_mall"
	if m, _ := p.MatchWatches(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_w18_emall", Version: 1, Units: []api.FactUnit{emallUnit}}); len(m) != 0 {
		t.Fatalf("expected exclude_methods=[e_mall] to exclude unit, got %#v", m)
	}

	// Past doc_obtain_before must be rejected
	lateDocUnit := matchingUnit
	lateDocUnit.Fields = map[string]any{
		"trading_system": "government_procurement",
		"budget":         map[string]any{"currency": "CNY", "value": "1500000"},
		"deadlines": []map[string]any{
			{"type": "doc_obtain_end", "at": "2026-06-21T17:00:00Z"},
		},
	}
	if m, _ := p.MatchWatches(ctx, api.Fact{Cell: "cell-01", FactID: "ntc_w18_latedoc", Version: 1, Units: []api.FactUnit{lateDocUnit}}); len(m) != 0 {
		t.Fatalf("expected doc_obtain_end after doc_obtain_before to miss, got %#v", m)
	}
}

func boolPtr(v bool) *bool { return &v }

func TestWatchWinnersDoesNotMatchLosingCandidates(t *testing.T) {
	unit := api.FactUnit{
		WinnerName: "实际中标公司",
		Candidates: []string{"落选候选甲", "落选候选乙"},
		Fields: map[string]any{
			"winner": map[string]any{"name_raw": "实际中标公司"},
			"candidates": []map[string]any{
				{"bidder": map[string]any{"name_raw": "落选候选丙"}},
			},
		},
	}
	names := unitWinnerNames(unit)
	if len(names) != 1 || names[0] != "实际中标公司" {
		t.Fatalf("expected only actual winner in unitWinnerNames, got %v", names)
	}
	candOnly := api.FactUnit{
		Candidates: []string{"落选候选甲"},
		Fields: map[string]any{
			"candidates": []any{map[string]any{"bidder": map[string]any{"name_raw": "落选候选乙"}}},
		},
	}
	if got := unitWinnerNames(candOnly); len(got) != 0 {
		t.Fatalf("expected candidate-only unit to have zero winner names, got %v", got)
	}
}
