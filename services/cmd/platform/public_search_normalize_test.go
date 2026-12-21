package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestNormalizePublicSearchRequestChineseAliasesAndMacroRegions(t *testing.T) {
	req := searchapi.PublicSearchRequest{
		PageSize: 10,
		Query: searchapi.PublicQuery{
			NoticeType:          "中标结果",
			ProcurementCategory: "货物",
			Category:            "信息化",
			Method:              "public_tender",
			TradingSystem:       "政府采购",
			EvaluationMethod:    "综合评分法",
		},
	}
	got, conflict := normalizePublicSearchRequest(req)
	if conflict != "" {
		t.Fatalf("unexpected conflict: %s", conflict)
	}
	q := got.Query
	if q.NoticeType != "award" || q.ProcurementCategory != "goods" || q.Category != "it_software" ||
		q.Method != "open_tender" || q.TradingSystem != "government_procurement" || q.EvaluationMethod != "comprehensive_scoring" {
		t.Fatalf("unexpected normalized scalar enums: %+v", q)
	}

	reqList := searchapi.PublicSearchRequest{
		PageSize: 10,
		Query: searchapi.PublicQuery{
			Regions:               []string{"华东", "合肥"},
			Methods:               []string{"竞争性磋商", "单一来源"},
			TradingSystems:        []string{"工程建设", "国企采购"},
			ProcurementCategories: []string{"服务类"},
		},
	}
	gotList, listConflict := normalizePublicSearchRequest(reqList)
	if listConflict != "" {
		t.Fatalf("unexpected list conflict: %s", listConflict)
	}
	ql := gotList.Query
	wantRegions := []string{"310000", "320000", "330000", "340000", "350000", "360000", "370000", "340100"}
	if !slices.Equal(ql.Regions, wantRegions) {
		t.Fatalf("Regions: want %v, got %v", wantRegions, ql.Regions)
	}
	if !slices.Equal(ql.Methods, []string{"consultation", "single_source"}) ||
		!slices.Equal(ql.TradingSystems, []string{"construction_bidding", "soe_procurement"}) ||
		!slices.Equal(ql.ProcurementCategories, []string{"services"}) {
		t.Fatalf("unexpected normalized list enums: %+v", ql)
	}

	huazhong, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Region: "华中"},
	})
	if conflict != "" || huazhong.Query.Region != "" || !slices.Equal(huazhong.Query.Regions, []string{"410000", "420000", "430000"}) {
		t.Fatalf("macro-region expansion failed: conflict=%q %+v", conflict, huazhong.Query)
	}

	// Macro-region + regions intersection preserves AND semantics.
	intersected, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Region: "华东", Regions: []string{"合肥", "430100"}},
	})
	if conflict != "" || intersected.Query.Region != "" || !slices.Equal(intersected.Query.Regions, []string{"340100"}) {
		t.Fatalf("macro-region intersection failed: conflict=%q %+v", conflict, intersected.Query)
	}

	// Disjoint macro-region + regions reports actionable conflict detail.
	_, disjointDetail := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Region: "华东", Regions: []string{"430100"}},
	})
	if !strings.Contains(disjointDetail, "无交集") {
		t.Fatalf("expected disjoint region detail, got %q", disjointDetail)
	}
}

type stubPublicSearcher func(context.Context, searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error)

func (f stubPublicSearcher) Search(ctx context.Context, req searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
	return f(ctx, req)
}

func TestPublicSearchHandlerNormalizesAndReturnsActionable400Details(t *testing.T) {
	var captured searchapi.PublicSearchRequest
	handler := publicSearchHandler(stubPublicSearcher(func(_ context.Context, req searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
		captured = req
		return searchapi.PublicSearchPage{Hits: []searchapi.PublicHit{}}, nil
	}), &waveADenyAuthorizer{allow: true})
	userCtx := reqctx.With(t.Context(), reqctx.Context{
		Tenant:    "t1",
		Cell:      "cell-1",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})
	send := func(payload string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(payload)).WithContext(userCtx)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		return w
	}

	// 1. Friendly Chinese query translates cleanly before reaching searcher.
	okResp := send(`{"query":{"region":"华东","category":"医疗","method":"public_tender","trading_system":"政府采购","evaluation_method":"综合评分法"},"page_size":10}`)
	if okResp.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", okResp.Code, okResp.Body.String())
	}
	if captured.Query.Region != "" || !slices.Equal(captured.Query.Regions, []string{"310000", "320000", "330000", "340000", "350000", "360000", "370000"}) ||
		captured.Query.Category != "" || !slices.Equal(captured.Query.Categories, []string{"medical_equipment", "medical_consumables"}) ||
		captured.Query.Method != "open_tender" ||
		captured.Query.TradingSystem != "government_procurement" || captured.Query.EvaluationMethod != "comprehensive_scoring" {
		t.Fatalf("unexpected captured normalized request: %+v", captured.Query)
	}
	if medSingle, cErr := normalizePublicQuery(searchapi.PublicQuery{Category: "医疗设备"}); cErr != "" || medSingle.Category != "medical_equipment" || len(medSingle.Categories) != 0 {
		t.Fatalf("expected 医疗设备 -> single medical_equipment, got %+v err=%q", medSingle, cErr)
	}
	if medCons, cErr := normalizePublicQuery(searchapi.PublicQuery{Category: "检测试剂"}); cErr != "" || medCons.Category != "medical_consumables" || len(medCons.Categories) != 0 {
		t.Fatalf("expected 检测试剂 -> single medical_consumables, got %+v err=%q", medCons, cErr)
	}
	if medMacro, cErr := normalizePublicQuery(searchapi.PublicQuery{Category: "医疗卫生"}); cErr != "" || medMacro.Category != "" || !slices.Equal(medMacro.Categories, []string{"medical_equipment", "medical_consumables"}) {
		t.Fatalf("expected 医疗卫生 -> [medical_equipment medical_consumables], got %+v err=%q", medMacro, cErr)
	}

	// 2. Invalid requests return 400 with field-specific Problem.detail.
	cases := []struct {
		body       string
		wantSubstr string
	}{
		{`{"query":{},"page_size":99}`, "page_size=99"},
		{`{"query":{"from":"2026-11-20T00:00:00Z","before":"2026-11-19T00:00:00Z"},"page_size":10}`, "query.from"},
		{`{"query":{"min_budget_cny":500,"max_budget_cny":100},"page_size":10}`, "min_budget_cny"},
		{`{"query":{},"sort":"bad_sort","page_size":10}`, `sort="bad_sort"`},
		{`{"query":{"notice_types":[""]},"page_size":10}`, "query.notice_types[0]"},
		{`{"query":{"tags":["  "]},"page_size":10}`, "query.tags[0]"},
		{`{"query":{"regions":["  "]},"page_size":10}`, "query.regions[0]"},
		{`{"query":{"region":"华东","regions":["430100"]},"page_size":10}`, "无交集"},
		{`{"query":{"unknown_slot":1},"page_size":10}`, "unknown field"},
	}
	for _, tc := range cases {
		w := send(tc.body)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("body=%s: want 400, got %d (%s)", tc.body, w.Code, w.Body.String())
		}
		var prob map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &prob); err != nil {
			t.Fatalf("decode problem JSON: %v", err)
		}
		detail, _ := prob["detail"].(string)
		if !strings.Contains(detail, tc.wantSubstr) {
			t.Fatalf("body=%s: detail=%q missing %q", tc.body, detail, tc.wantSubstr)
		}
	}

	// 3. Slice 2C fixes: fullwidth identifier, 询比采购/公开比选, 长三角 macro region, evaluation_methods plural, and facet Chinese labels.
	slice2cReq, slice2cConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query: searchapi.PublicQuery{
			Identifier:        "ＺＷＫ２６００８３",
			Regions:           []string{"长三角"},
			Methods:           []string{"询比采购", "询比", "公开比选"},
			EvaluationMethods: []string{"综合评分法", "最低评标价法"},
		},
	})
	if slice2cConflict != "" || slice2cReq.Query.Identifier != "ZWK260083" ||
		!slices.Equal(slice2cReq.Query.Regions, []string{"310000", "320000", "330000", "340000"}) ||
		!slices.Equal(slice2cReq.Query.Methods, []string{"inquiry", "comparison"}) ||
		!slices.Equal(slice2cReq.Query.EvaluationMethods, []string{"comprehensive_scoring", "lowest_price"}) {
		t.Fatalf("unexpected slice2c normalization: conflict=%q query=%+v", slice2cConflict, slice2cReq.Query)
	}
	if got := regionCodeToName("340100"); got != "合肥市" {
		t.Fatalf("regionCodeToName(340100) = %q, want 合肥市", got)
	}
	page := searchapi.PublicSearchPage{
		Facets: &searchapi.PublicSearchFacets{
			Regions:               []searchapi.PublicFacetBucket{{Value: "340100", Count: 5}},
			NoticeTypes:           []searchapi.PublicFacetBucket{{Value: "candidate", Count: 3}},
			ProcurementCategories: []searchapi.PublicFacetBucket{{Value: "goods", Count: 2}},
			Categories:            []searchapi.PublicFacetBucket{{Value: "medical_equipment", Count: 4}},
		},
	}
	enrichPublicSearchPageLabels(&page)
	if page.Facets.Regions[0].Label != "合肥市" ||
		page.Facets.NoticeTypes[0].Label != "中标候选人公示" ||
		page.Facets.ProcurementCategories[0].Label != "货物" ||
		page.Facets.Categories[0].Label != "医疗器械设备" {
		t.Fatalf("unexpected enriched facet labels: %+v", page.Facets)
	}

	// Every UI facet label must round-trip cleanly back into canonical query codes.
	for code, label := range subjectCategoryCodeLabels {
		norm, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
			PageSize: 10,
			Query:    searchapi.PublicQuery{Categories: []string{label}},
		})
		if conflict != "" || len(norm.Query.Categories) != 1 || norm.Query.Categories[0] != code {
			t.Fatalf("subject category label %q did not round-trip to %q: %+v (%s)", label, code, norm.Query.Categories, conflict)
		}
	}
	for code, label := range noticeTypeCodeLabels {
		norm, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
			PageSize: 10,
			Query:    searchapi.PublicQuery{NoticeTypes: []string{label}},
		})
		if len(norm.Query.NoticeTypes) != 1 || norm.Query.NoticeTypes[0] != code {
			t.Fatalf("notice type label %q did not round-trip to %q: %+v", label, code, norm.Query.NoticeTypes)
		}
	}
	// 询比 / 询比采购 expand to both inquiry and comparison.
	normXunbi, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Methods: []string{"询比采购"}},
	})
	if len(normXunbi.Query.Methods) != 2 || normXunbi.Query.Methods[0] != "inquiry" || normXunbi.Query.Methods[1] != "comparison" {
		t.Fatalf("expected 询比采购 to expand to [inquiry, comparison], got %+v", normXunbi.Query.Methods)
	}
	normXunbiScalar, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Method: "询比"},
	})
	if normXunbiScalar.Query.Method != "" || len(normXunbiScalar.Query.Methods) != 2 || normXunbiScalar.Query.Methods[0] != "inquiry" {
		t.Fatalf("expected scalar Method=询比 to expand to Methods=[inquiry, comparison], got Method=%q Methods=%+v",
			normXunbiScalar.Query.Method, normXunbiScalar.Query.Methods)
	}
	normXunbiOverlap, xunbiOverlapConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Method: "询比", Methods: []string{"inquiry", "open_tender"}},
	})
	if xunbiOverlapConflict != "" || normXunbiOverlap.Query.Method != "" || !slices.Equal(normXunbiOverlap.Query.Methods, []string{"inquiry"}) {
		t.Fatalf("expected scalar Method=询比 + Methods=[inquiry, open_tender] intersection [inquiry], got Method=%q Methods=%+v conflict=%q",
			normXunbiOverlap.Query.Method, normXunbiOverlap.Query.Methods, xunbiOverlapConflict)
	}
	_, xunbiDisjointConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Method: "询比", Methods: []string{"open_tender"}},
	})
	if !strings.Contains(xunbiDisjointConflict, "无交集") {
		t.Fatalf("expected disjoint Method=询比 + Methods=[open_tender] conflict, got %q", xunbiDisjointConflict)
	}
	// Newly added cities & counties resolve to canonical codes and display names.
	for name, wantCode := range map[string]string{
		"内江市":     "511000",
		"江门市":     "440700",
		"永顺县":     "433127",
		"城步苗族自治县": "430529",
		"昆山市":     "320583",
		"太仓市":     "320585",
		"包河区":     "340111",
		"北川羌族自治县": "510726",
		"北川县":     "510726",
		"胡杨河市":    "659010",
		"呼伦贝尔":    "150700",
		"赤峰":      "150400",
		"吐鲁番":     "650400",
		"肥东县":     "340122",
		"郎溪县":     "341821",
		"江阴市":     "320281",
		"义乌市":     "330782",
	} {
		norm, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
			PageSize: 10,
			Query:    searchapi.PublicQuery{Region: name},
		})
		if conflict != "" || norm.Query.Region != wantCode {
			t.Fatalf("Region(%q) -> (%q, %q), want %q", name, norm.Query.Region, conflict, wantCode)
		}
		if regionCodeToName(wantCode) == "" {
			t.Fatalf("regionCodeToName(%q) empty", wantCode)
		}
	}

	// competitive_consultation maps to consultation; single-vs-plural disjoint fields trigger 400 conflict.
	normConsult, consultConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Methods: []string{"competitive_consultation"}},
	})
	if consultConflict != "" || len(normConsult.Query.Methods) != 1 || normConsult.Query.Methods[0] != "consultation" {
		t.Fatalf("competitive_consultation -> (%+v, %q), want [consultation]", normConsult.Query.Methods, consultConflict)
	}
	for _, tc := range []struct {
		name         string
		query        searchapi.PublicQuery
		wantConflict bool
	}{
		{"disjoint_method", searchapi.PublicQuery{Method: "inquiry", Methods: []string{"open_tender"}}, true},
		{"disjoint_region", searchapi.PublicQuery{Region: "北京市", Regions: []string{"上海市"}}, true},
		{"disjoint_notice_type", searchapi.PublicQuery{NoticeType: "tender", NoticeTypes: []string{"award"}}, true},
		{"disjoint_proc_cat", searchapi.PublicQuery{ProcurementCategory: "goods", ProcurementCategories: []string{"works"}}, true},
		{"disjoint_trading_sys", searchapi.PublicQuery{TradingSystem: "government_procurement", TradingSystems: []string{"soe_procurement"}}, true},
		{"nested_region_ok", searchapi.PublicQuery{Region: "320000", Regions: []string{"320500"}}, false},
		{"multi_category_ok", searchapi.PublicQuery{Category: "it_software", Categories: []string{"security_weak_current"}}, false},
	} {
		_, c := normalizePublicSearchRequest(searchapi.PublicSearchRequest{PageSize: 10, Query: tc.query})
		if tc.wantConflict && c == "" {
			t.Fatalf("%s: expected conflict detail, got empty", tc.name)
		}
		if !tc.wantConflict && c != "" {
			t.Fatalf("%s: unexpected conflict %q", tc.name, c)
		}
	}

	// Keyword lists trim + fullwidth ASCII -> halfwidth + deduplicate, while keeping empty item for 400 validation,
	// and all 4 intent sort modes pass validation cleanly.
	kwReq := searchapi.PublicSearchRequest{
		PageSize: 10,
		Sort:     searchapi.PublicSortOpportunity,
		Query: searchapi.PublicQuery{
			KeywordsAny:     []string{" ＭＲＩ ", "MRI", "磁共振"},
			KeywordsAll:     []string{" 医院 "},
			ExcludeKeywords: []string{" 保安 ", "保洁"},
			TitleKeywords:   []string{"　设备采购　"},
		},
	}
	normKW, conflictKW := normalizePublicSearchRequest(kwReq)
	if conflictKW != "" {
		t.Fatalf("unexpected conflict normalizing keyword lists: %q", conflictKW)
	}
	if len(normKW.Query.KeywordsAny) != 2 || normKW.Query.KeywordsAny[0] != "MRI" || normKW.Query.KeywordsAny[1] != "磁共振" ||
		len(normKW.Query.KeywordsAll) != 1 || normKW.Query.KeywordsAll[0] != "医院" ||
		len(normKW.Query.TitleKeywords) != 1 || normKW.Query.TitleKeywords[0] != "设备采购" {
		t.Fatalf("unexpected normalized keyword lists: %+v", normKW.Query)
	}
	if detail := validatePublicSearchRequestDetail(normKW); detail != "" {
		t.Fatalf("unexpected validation failure for normalized keyword request: %s", detail)
	}
	for _, s := range []searchapi.PublicSort{
		searchapi.PublicSortOpportunity,
		searchapi.PublicSortResearch,
		searchapi.PublicSortUrgent,
		searchapi.PublicSortHighValue,
	} {
		if d := validatePublicSearchRequestDetail(searchapi.PublicSearchRequest{PageSize: 10, Sort: s}); d != "" {
			t.Fatalf("valid sort %s failed validation: %s", s, d)
		}
	}
	blankKW, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{KeywordsAny: []string{"超声", "   "}},
	})
	if detail := validatePublicSearchRequestDetail(blankKW); detail == "" {
		t.Fatal("expected blank element in keywords_any to fail detail validation")
	}

	// Unknown enum codes or unmapped region strings return self-healing 400 validation details.
	for _, tc := range []struct {
		name       string
		query      searchapi.PublicQuery
		wantSubstr string
	}{
		{"unknown_categories", searchapi.PublicQuery{Categories: []string{"security_monitoring"}}, "security_weak_current"},
		{"unknown_category", searchapi.PublicQuery{Category: "bad_cat"}, "query.category="},
		{"unknown_notice_type", searchapi.PublicQuery{NoticeType: "bad_notice"}, "query.notice_type="},
		{"unknown_notice_types", searchapi.PublicQuery{NoticeTypes: []string{"tender", "bad_notice"}}, "query.notice_types[1]="},
		{"unknown_proc_cat", searchapi.PublicQuery{ProcurementCategory: "software"}, "goods, services, works"},
		{"unknown_method", searchapi.PublicQuery{Method: "magic_bid"}, "open_tender"},
		{"unknown_trading_system", searchapi.PublicQuery{TradingSystem: "private_bid"}, "government_procurement"},
		{"unknown_eval_method", searchapi.PublicQuery{EvaluationMethod: "random"}, "comprehensive_scoring"},
		{"unknown_region", searchapi.PublicQuery{Region: "火星省"}, "query.region="},
		{"unknown_regions", searchapi.PublicQuery{Regions: []string{"340100", "火星市"}}, "query.regions[1]="},
	} {
		normInvalid, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{PageSize: 10, Query: tc.query})
		detail := validatePublicSearchRequestDetail(normInvalid)
		if detail == "" || !strings.Contains(detail, tc.wantSubstr) {
			t.Fatalf("%s: expected validation error containing %q, got %q", tc.name, tc.wantSubstr, detail)
		}
	}

	// Stage 1: group_by=project & project_stage Chinese alias normalization, validation, and facet labels.
	projReq, projConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		GroupBy:  "project",
		Query: searchapi.PublicQuery{
			ProjectID:     "  pp_01JXYZ00000000000000000001  ",
			ProjectStage:  "已中标",
			ProjectStages: []string{"已中标", "候选人公示"},
		},
	})
	if projConflict != "" {
		t.Fatalf("unexpected project stage conflict: %s", projConflict)
	}
	if projReq.Query.Kind != searchapi.PublicNotice ||
		projReq.Query.ProjectID != "pp_01JXYZ00000000000000000001" ||
		projReq.Query.ProjectStage != "awarded" ||
		!slices.Equal(projReq.Query.ProjectStages, []string{"awarded", "candidate_published"}) {
		t.Fatalf("unexpected normalized project request: %+v", projReq)
	}
	if detail := validatePublicSearchRequestDetail(projReq); detail != "" {
		t.Fatalf("valid project request failed detail check: %s", detail)
	}
	_, disjointStageConflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{ProjectStage: "已中标", ProjectStages: []string{"招标中"}},
	})
	if !strings.Contains(disjointStageConflict, "无交集") {
		t.Fatalf("expected disjoint project_stage conflict, got %q", disjointStageConflict)
	}
	if d := validatePublicSearchRequestDetail(searchapi.PublicSearchRequest{
		PageSize: 10, GroupBy: "invalid",
	}); !strings.Contains(d, "group_by=") {
		t.Fatalf("expected invalid group_by detail, got %q", d)
	}
	if d := validatePublicSearchRequestDetail(searchapi.PublicSearchRequest{
		PageSize: 10, Query: searchapi.PublicQuery{ProjectID: "ntc_123"},
	}); !strings.Contains(d, "query.project_id=") {
		t.Fatalf("expected invalid project_id detail, got %q", d)
	}
	stagePage := searchapi.PublicSearchPage{
		Facets: &searchapi.PublicSearchFacets{
			ProjectStages: []searchapi.PublicFacetBucket{{Value: "awarded", Count: 4}},
		},
	}
	enrichPublicSearchPageLabels(&stagePage)
	if stagePage.Facets.ProjectStages[0].Label != "已中标/成交" {
		t.Fatalf("unexpected project_stage facet label: %+v", stagePage.Facets.ProjectStages[0])
	}
}

type stubPublicAnalyzer func(context.Context, searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error)

func (f stubPublicAnalyzer) Analyze(ctx context.Context, req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error) {
	return f(ctx, req)
}

func TestPublicAnalyticsHandlerNormalizationValidationAndLabels(t *testing.T) {
	var captured searchapi.PublicAnalyticsRequest
	handler := publicAnalyticsHandler(stubPublicAnalyzer(func(_ context.Context, req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error) {
		captured = req
		return searchapi.PublicAnalyticsResponse{
			TotalNotices:        10,
			TotalProjects:       8,
			AmountField:         req.AmountField,
			Interval:            req.Interval,
			RankBy:              req.RankBy,
			TopProvinces:        []searchapi.PublicAnalyticsBucket{{Value: "340000", NoticeCount: 6, ProjectCount: 5, AmountSumCNY: 1200000}},
			TopCities:           []searchapi.PublicAnalyticsBucket{{Value: "340100", NoticeCount: 4, ProjectCount: 4, AmountSumCNY: 900000}},
			TopCategories:       []searchapi.PublicAnalyticsBucket{{Value: "medical_equipment", NoticeCount: 10, ProjectCount: 8, AmountSumCNY: 1200000}},
			StageBreakdown:      []searchapi.PublicAnalyticsBucket{{Value: "awarded", NoticeCount: 5, ProjectCount: 4, AmountSumCNY: 600000}},
			NoticeTypeBreakdown: []searchapi.PublicAnalyticsBucket{{Value: "award", NoticeCount: 5, ProjectCount: 4, AmountSumCNY: 600000}},
		}, nil
	}), &waveADenyAuthorizer{allow: true})

	scopeCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01ARZ3NDEKTSV4RRFFQ69G5FAV",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
	})

	doReq := func(payload string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(payload)).WithContext(scopeCtx)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		return rec
	}

	// Happy path with Chinese aliases + default options + Chinese label enrichment.
	rec := doReq(`{"query":{"category":"医疗器械","region":"安徽省","project_stage":"已中标","keywords_any":["超声"]}}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}
	if captured.Query.Kind != searchapi.PublicNotice || captured.Query.Category != "medical_equipment" ||
		captured.Query.Region != "340000" || captured.Query.ProjectStage != "awarded" ||
		captured.AmountField != searchapi.PublicAmountEffective || captured.Interval != searchapi.PublicIntervalMonth ||
		captured.RankBy != searchapi.PublicRankByCount || captured.TopN != 10 {
		t.Fatalf("unexpected normalized analytics request: %+v", captured)
	}
	var gotResp searchapi.PublicAnalyticsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &gotResp); err != nil {
		t.Fatal(err)
	}
	if gotResp.TopProvinces[0].Label != "安徽省" || gotResp.TopCities[0].Label != "合肥市" ||
		gotResp.TopCategories[0].Label != "医疗器械设备" || gotResp.StageBreakdown[0].Label != "已中标/成交" ||
		gotResp.NoticeTypeBreakdown[0].Label != "中标公告" {
		t.Fatalf("expected enriched Chinese labels, got %+v", gotResp)
	}

	// Macro region expansion + explicit analytics knobs.
	rec = doReq(`{"query":{"region":"长三角","consortium_role":"牵头人"},"amount_field":"AWARD","interval":"WEEK","rank_by":"AMOUNT","top_n":100}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 OK with top_n=100, got %d: %s", rec.Code, rec.Body.String())
	}
	if !slices.Equal(captured.Query.Regions, []string{"310000", "320000", "330000", "340000"}) ||
		captured.Query.ConsortiumRole != "lead" ||
		captured.AmountField != searchapi.PublicAmountAward || captured.Interval != searchapi.PublicIntervalWeek ||
		captured.RankBy != searchapi.PublicRankByAmount || captured.TopN != 100 {
		t.Fatalf("unexpected explicit analytics options: %+v", captured)
	}
	for rawRole, wantRole := range map[string]string{
		"牵头方":   "lead",
		"LEAD":  "lead",
		"成员":    "member",
		"联合体成员": "member",
	} {
		roleRec := doReq(`{"query":{"region":"340000","consortium_role":"` + rawRole + `"}}`)
		if roleRec.Code != http.StatusOK || captured.Query.ConsortiumRole != wantRole {
			t.Fatalf("consortium_role %q normalize failed: code=%d got=%q", rawRole, roleRec.Code, captured.Query.ConsortiumRole)
		}
	}

	// Error & validation matrix.
	for _, tc := range []struct {
		name string
		body string
		want string
	}{
		{"missing_query", `{}`, "缺少必填字段 query"},
		{"unknown_field", `{"query":{"region":"340000"},"tenant":"forged"}`, "请求 JSON 无效"},
		{"top_n_zero", `{"query":{"region":"340000"},"top_n":0}`, "top_n=0 超出范围"},
		{"top_n_overflow", `{"query":{"region":"340000"},"top_n":101}`, "top_n=101 超出范围"},
		{"bad_consortium_role", `{"query":{"region":"340000","consortium_role":"solo"}}`, "query.consortium_role="},
		{"bad_amount_field", `{"query":{"region":"340000"},"amount_field":"bad"}`, "amount_field="},
		{"bad_interval", `{"query":{"region":"340000"},"interval":"year"}`, "interval="},
		{"bad_rank_by", `{"query":{"region":"340000"},"rank_by":"bad"}`, "rank_by="},
		{"bad_dedup_mode", `{"query":{"region":"340000"},"dedup_mode":"bad"}`, "dedup_mode="},
		{"non_notice_kind", `{"query":{"kind":"entity"}}`, `仅支持 query.kind=`},
		{"conflict_stage", `{"query":{"project_stage":"已中标","project_stages":["招标中"]}}`, "无交集"},
		{"conflict_exclude_scalar", `{"query":{"project_stage":"已中标","exclude_project_stages":["已中标"]}}`, "exclude_project_stages 冲突"},
		{"conflict_exclude_all", `{"query":{"project_stages":["招标中","已中标"],"exclude_project_stages":["已公告","已中标"]}}`, "全部冲突"},
		{"bad_exclude_stage", `{"query":{"exclude_project_stages":["不存在阶段"]}}`, "query.exclude_project_stages[0]"},
		{"over_500b_budget", `{"query":{"min_budget_cny":60000000000}}`, "min_budget_cny"},
	} {
		errRec := doReq(tc.body)
		if errRec.Code != http.StatusBadRequest || !strings.Contains(errRec.Body.String(), tc.want) {
			t.Fatalf("%s: expected 400 containing %q, got %d: %s", tc.name, tc.want, errRec.Code, errRec.Body.String())
		}
	}

	// exclude_project_stages Chinese alias normalization.
	exRec := doReq(`{"query":{"exclude_project_stages":["已中标","已签合同","流标","已终止"]}}`)
	if exRec.Code != http.StatusOK || !slices.Equal(captured.Query.ExcludeProjectStages, []string{"awarded", "contracted", "failed", "terminated"}) {
		t.Fatalf("exclude_project_stages normalize failed: code=%d got=%v", exRec.Code, captured.Query.ExcludeProjectStages)
	}
}

func TestCommit3BNormalizeDefaultsGroupByProjectAndDedupMode(t *testing.T) {
	// Empty group_by + empty kind + empty identifier/project_id -> defaults to group_by=project + kind=notice.
	defReq, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Region: "340000"},
	})
	if conflict != "" || defReq.GroupBy != searchapi.PublicGroupByProject || defReq.Query.Kind != searchapi.PublicNotice {
		t.Fatalf("expected default group_by=project & kind=notice, got %+v conflict=%q", defReq, conflict)
	}

	// Explicit group_by=none must stay "none" without forcing kind=notice.
	noneReq, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		GroupBy:  searchapi.PublicGroupByNone,
		Query:    searchapi.PublicQuery{Region: "340000"},
	})
	if conflict != "" || noneReq.GroupBy != searchapi.PublicGroupByNone || noneReq.Query.Kind != "" {
		t.Fatalf("expected group_by=none preserved and kind empty, got %+v conflict=%q", noneReq, conflict)
	}
	if detail := validatePublicSearchRequestDetail(noneReq); detail != "" {
		t.Fatalf("expected group_by=none to pass validation, got %q", detail)
	}

	// Identifier or ProjectID lookup skips default collapsing.
	idReq, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{Identifier: "AH-001"},
	})
	if idReq.GroupBy != "" || idReq.Query.Kind != "" {
		t.Fatalf("expected identifier lookup not to force group_by/kind, got %+v", idReq)
	}
	projReq, _ := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		PageSize: 10,
		Query:    searchapi.PublicQuery{ProjectID: "pp_01JAAAAAAAAAAAAAAAAAAAAA01"},
	})
	if projReq.GroupBy != "" || projReq.Query.Kind != "" {
		t.Fatalf("expected project_id lookup not to force group_by/kind, got %+v", projReq)
	}

	// Analytics dedup_mode normalization.
	aDefault, aErr := normalizePublicAnalyticsRequest(searchapi.PublicAnalyticsRequest{Query: searchapi.PublicQuery{Region: "340000"}})
	if aErr != "" || aDefault.DedupMode != searchapi.PublicDedupModeAuto {
		t.Fatalf("expected analytics default dedup_mode=auto, got %q err=%q", aDefault.DedupMode, aErr)
	}
	aProject, aErr := normalizePublicAnalyticsRequest(searchapi.PublicAnalyticsRequest{
		Query:     searchapi.PublicQuery{Region: "340000"},
		DedupMode: " PROJECT ",
	})
	if aErr != "" || aProject.DedupMode != searchapi.PublicDedupModeProject {
		t.Fatalf("expected normalized dedup_mode=project, got %q err=%q", aProject.DedupMode, aErr)
	}
}

func TestWave14CSearchDefaultPageSizeAndAnalyticsAliases(t *testing.T) {
	var gotSearchReq searchapi.PublicSearchRequest
	searchSrv := publicSearchHandler(stubPublicSearcher(func(_ context.Context, req searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
		gotSearchReq = req
		return searchapi.PublicSearchPage{Hits: []searchapi.PublicHit{}}, nil
	}), &waveADenyAuthorizer{allow: true})
	userCtx := reqctx.With(t.Context(), reqctx.Context{
		Principal: reqctx.Principal{ID: "usr_01", Kind: "user"},
		Tenant:    "tnt_01",
		Cell:      "cell-01",
		Purpose:   "interactive",
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"text":"医疗设备"}}`)).WithContext(userCtx)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	searchSrv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 when page_size omitted, got %d body=%s", rec.Code, rec.Body.String())
	}
	if gotSearchReq.PageSize != 20 {
		t.Fatalf("expected default page_size=20, got %d", gotSearchReq.PageSize)
	}

	reqZero := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"text":"医疗设备"},"page_size":0}`)).WithContext(userCtx)
	reqZero.Header.Set("Content-Type", "application/json")
	recZero := httptest.NewRecorder()
	searchSrv.ServeHTTP(recZero, reqZero)
	if recZero.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for explicit page_size=0, got %d", recZero.Code)
	}

	var gotAnalyticsReq searchapi.PublicAnalyticsRequest
	anSrv := publicAnalyticsHandler(stubPublicAnalyzer(func(_ context.Context, req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error) {
		gotAnalyticsReq = req
		return searchapi.PublicAnalyticsResponse{
			AmountField: req.AmountField,
			Interval:    req.Interval,
			RankBy:      req.RankBy,
			DedupMode:   req.DedupMode,
		}, nil
	}), &waveADenyAuthorizer{allow: true})
	for alias, want := range map[string]searchapi.PublicAmountField{
		"effective_amount_cny":       searchapi.PublicAmountEffective,
		"budget_cny":                 searchapi.PublicAmountBudget,
		"max_price_cny":              searchapi.PublicAmountMaxPrice,
		"award_amount_cny":           searchapi.PublicAmountAward,
		"candidate_rank1_amount_cny": searchapi.PublicAmountCandidateBid,
	} {
		ar := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{"kind":"notice"},"amount_field":"`+alias+`"}`)).WithContext(userCtx)
		ar.Header.Set("Content-Type", "application/json")
		arec := httptest.NewRecorder()
		anSrv.ServeHTTP(arec, ar)
		if arec.Code != http.StatusOK {
			t.Fatalf("alias %s failed: %d %s", alias, arec.Code, arec.Body.String())
		}
		if gotAnalyticsReq.AmountField != want {
			t.Fatalf("alias %s mapped to %q, want %q", alias, gotAnalyticsReq.AmountField, want)
		}
	}
}

func TestSearchRejectsConsortiumRoleWithoutWinnerButAnalyticsAllows(t *testing.T) {
	userCtx := reqctx.With(t.Context(), reqctx.Context{
		Tenant: "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", Cell: "cell-01", Purpose: "interactive",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	searchSrv := publicSearchHandler(stubPublicSearcher(func(_ context.Context, _ searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
		return searchapi.PublicSearchPage{}, nil
	}), &waveADenyAuthorizer{allow: true})

	badReq := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"kind":"notice","consortium_role":"lead"}}`)).WithContext(userCtx)
	badReq.Header.Set("Content-Type", "application/json")
	badRec := httptest.NewRecorder()
	searchSrv.ServeHTTP(badRec, badReq)
	if badRec.Code != http.StatusBadRequest || !strings.Contains(badRec.Body.String(), "consortium_role") || !strings.Contains(badRec.Body.String(), "analytics") {
		t.Fatalf("expected 400 actionable error on /v1/search consortium_role without winner, got %d: %s", badRec.Code, badRec.Body.String())
	}

	okReq := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"kind":"notice","consortium_role":"lead","winner":"某建筑公司"}}`)).WithContext(userCtx)
	okReq.Header.Set("Content-Type", "application/json")
	okRec := httptest.NewRecorder()
	searchSrv.ServeHTTP(okRec, okReq)
	if okRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on /v1/search consortium_role with winner, got %d: %s", okRec.Code, okRec.Body.String())
	}

	anSrv := publicAnalyticsHandler(stubPublicAnalyzer(func(_ context.Context, _ searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error) {
		return searchapi.PublicAnalyticsResponse{}, nil
	}), &waveADenyAuthorizer{allow: true})
	anReq := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{"kind":"notice","consortium_role":"lead"}}`)).WithContext(userCtx)
	anReq.Header.Set("Content-Type", "application/json")
	anRec := httptest.NewRecorder()
	anSrv.ServeHTTP(anRec, anReq)
	if anRec.Code != http.StatusOK {
		t.Fatalf("expected 200 on /v1/search/analytics consortium_role without winner, got %d: %s", anRec.Code, anRec.Body.String())
	}
}
