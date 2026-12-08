package search

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	searchcontract "github.com/superailabs/miaoqia/services/contracts/apis/search"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestCommit1BTextExprASTAndSplitKeywordsAny(t *testing.T) {
	node, err := ParseTextExpr(`（CT OR MRI） AND “软件 维护” -运维`)
	if err != nil {
		t.Fatalf("ParseTextExpr unexpected err: %v", err)
	}
	if node == nil || node.Op != "and" {
		t.Fatalf("expected root AND node, got %+v", node)
	}

	match := func(text string) bool {
		return EvalTextExpr(node, func(val string, isPhrase bool) bool {
			return strings.Contains(strings.ToLower(text), strings.ToLower(val))
		})
	}
	if !match("某医院CT及软件 维护采购") {
		t.Fatal("expected CT + 软件 维护 without 运维 to match")
	}
	if !match("MRI设备 软件 维护项目") {
		t.Fatal("expected MRI + 软件 维护 without 运维 to match")
	}
	if match("CT设备 软件 维护及运维服务") {
		t.Fatal("expected -运维 to exclude notice containing 运维")
	}
	if match("CT设备 维护与软件") {
		t.Fatal("expected quoted phrase \"软件 维护\" not to match reversed words")
	}

	// Paren + trailing unary NOT: `(CT OR MRI) -耗材`
	parenNeg, err := ParseTextExpr(`(CT OR MRI) -耗材`)
	if err != nil {
		t.Fatalf("ParseTextExpr paren neg err: %v", err)
	}
	matchNeg := func(text string) bool {
		return EvalTextExpr(parenNeg, func(val string, isPhrase bool) bool {
			return strings.Contains(text, val)
		})
	}
	if !matchNeg("医院CT采购") || matchNeg("医院CT耗材采购") {
		t.Fatal("expected `(CT OR MRI) -耗材` to match CT and exclude 耗材")
	}

	// Mid-word hyphen MR-2026-01 must remain a single word token, while standalone `-` is skipped cleanly.
	hyphenNode, err := ParseTextExpr(`医院 - MR-2026-01`)
	if err != nil {
		t.Fatalf("ParseTextExpr mid-word hyphen err: %v", err)
	}
	dslBytes, _ := json.Marshal(CompileTextExprOpenSearch(hyphenNode))
	if !strings.Contains(string(dslBytes), `"MR-2026-01"`) {
		t.Fatalf("expected mid-word hyphen token MR-2026-01 in OpenSearch DSL, got %s", dslBytes)
	}

	for _, badExpr := range []string{`(CT OR`, `()`, `CT AND`, `"unclosed`, `a AND b OR )`} {
		if _, err := ParseTextExpr(badExpr); err == nil {
			t.Fatalf("expected ParseTextExpr(%q) to fail", badExpr)
		}
	}

	split, err := SplitKeywordsAny([]string{"CT OR MRI", "DR｜核磁"})
	if err != nil || !slices.Equal(split, []string{"CT", "MRI", "DR", "核磁"}) {
		t.Fatalf("unexpected SplitKeywordsAny result: %v err=%v", split, err)
	}
	for _, badKW := range [][]string{{"(CT OR MRI)"}, {"CT AND 维保"}, {"NOT 耗材"}, {"-运维"}} {
		if _, err := SplitKeywordsAny(badKW); err == nil {
			t.Fatalf("expected SplitKeywordsAny(%v) to reject compound/boolean operator", badKW)
		}
	}
}

func TestCommit1BTemporalClampSortAndSMEAndRegions(t *testing.T) {
	obs := time.Date(2026, 12, 5, 10, 0, 0, 0, time.UTC)
	pubOK := obs.Add(23 * time.Hour)
	pubBad := obs.Add(25 * time.Hour)
	if got, ok := SanitizePublishedAt(&pubOK, &obs); !ok || !got.Equal(pubOK) {
		t.Fatalf("expected +23h published_at accepted, got (%v, %v)", got, ok)
	}
	if _, ok := SanitizePublishedAt(&pubBad, &obs); ok {
		t.Fatal("expected +25h future published_at rejected by +24h clamp")
	}

	effBody, srcBody, estBody, dayBody, rankBody := ResolveEffectivePublishedAt(&pubOK, PublishedAtSourceNoticeBody, &obs)
	if !effBody.Equal(pubOK) || srcBody != PublishedAtSourceNoticeBody || estBody || dayBody != 20261206 || rankBody != 2 {
		t.Fatalf("unexpected ResolveEffectivePublishedAt notice_body: eff=%v src=%s est=%v day=%d rank=%d", effBody, srcBody, estBody, dayBody, rankBody)
	}
	effPortal, srcPortal, estPortal, _, rankPortal := ResolveEffectivePublishedAt(&pubOK, PublishedAtSourcePortalList, &obs)
	if !effPortal.Equal(pubOK) || srcPortal != PublishedAtSourcePortalList || estPortal || rankPortal != 1 {
		t.Fatalf("unexpected ResolveEffectivePublishedAt portal_list: src=%s est=%v rank=%d", srcPortal, estPortal, rankPortal)
	}
	effObs, srcObs, estObs, dayObs, rankObs := ResolveEffectivePublishedAt(&pubBad, PublishedAtSourceNoticeBody, &obs)
	if !effObs.Equal(obs) || srcObs != PublishedAtSourceObservedFallback || !estObs || dayObs != 20261205 || rankObs != 0 {
		t.Fatalf("unexpected ResolveEffectivePublishedAt observed_fallback: eff=%v src=%s est=%v day=%d rank=%d", effObs, srcObs, estObs, dayObs, rankObs)
	}

	// OpenSearch mutation document populates 4-tuple published sort fields + 100000/000000 regions.
	ref := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000100", Version: "1"}
	docCentral, err := (PublicMutation{
		Ref:               ref,
		Revision:          1,
		SourceIDs:         []string{"ccgp"},
		Region:            "100000",
		PublishedAt:       &pubBad, // clamped -> observed_fallback
		PublishedAtSource: PublishedAtSourceNoticeBody,
		ObservedAt:        &obs,
	}).document()
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(docCentral.Region, []string{"100000"}) {
		t.Fatalf("expected central 100000 region hierarchy, got %v", docCentral.Region)
	}
	if docCentral.PublishedAtSource != PublishedAtSourceObservedFallback || docCentral.PublishedAtEstimated == nil || !*docCentral.PublishedAtEstimated ||
		docCentral.PublishedDayCST == nil || *docCentral.PublishedDayCST != 20261205 ||
		docCentral.PublishedProvenanceRank == nil || *docCentral.PublishedProvenanceRank != 0 {
		t.Fatalf("unexpected fallback doc temporal fields: %+v", docCentral)
	}
	docWild, err := (PublicMutation{Ref: ref, Revision: 1, SourceIDs: []string{"ccgp"}, Region: "000000"}).document()
	if err != nil || docWild.Region != nil {
		t.Fatalf("expected 000000 mutation region to omit filter terms, got %v err=%v", docWild.Region, err)
	}

	// Validating 4-tuple published_desc sort vs 2-tuple invalid.
	key := publicKey(ref)
	sortKeyRaw, _ := json.Marshal(key)
	if !validPublicSort([]json.RawMessage{json.RawMessage(`20261205`), json.RawMessage(`2`), json.RawMessage(`1796464800000`), sortKeyRaw}, api.PublicSortPublishedDesc, key) {
		t.Fatal("expected 4-tuple published_desc sort to be accepted")
	}
	if validPublicSort([]json.RawMessage{json.RawMessage(`1796464800000`), sortKeyRaw}, api.PublicSortPublishedDesc, key) {
		t.Fatal("expected legacy 2-tuple published_desc sort to be rejected")
	}

	// Region normalizers and code labels.
	if RegionCodeToName("100000") != "中央本级/全国集采" {
		t.Fatalf("unexpected 100000 label: %q", RegionCodeToName("100000"))
	}
	s, l, conf := NormalizeRegionsSlice("中央本级", nil)
	if conf != "" || s != "100000" || l != nil {
		t.Fatalf("expected 中央本级 -> 100000, got s=%q l=%v conf=%q", s, l, conf)
	}
	s, l, conf = NormalizeRegionsSlice("全国", nil)
	if conf != "" || s != "" || l != nil {
		t.Fatalf("expected 全国 wildcard cleared to match all regions, got s=%q l=%v conf=%q", s, l, conf)
	}
	if !RegionMatches("", "000000") || !RegionMatches("100000", "100000") || RegionMatches("110100", "100000") {
		t.Fatal("unexpected RegionMatches behavior for 000000/100000")
	}

	// Strict tri-state SME conflict validation in OpenSearch query filters.
	smeTrue := true
	if validPublicQueryFilters(api.PublicQuery{SMEReserved: &smeTrue, ExcludeSMEReserved: &smeTrue}) {
		t.Fatal("expected sme_reserved=true && exclude_sme_reserved=true to fail validation")
	}
}

func TestCommit1BAnalyticsCandidateBidAndNestedTopCandidates(t *testing.T) {
	generation := randomPublicID()
	physical := "mq-public-cand-" + generation
	alias := "mq-public-cand-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000001", Version: "1"}
	var lastReq map[string]any

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search":
			_ = json.NewDecoder(r.Body).Decode(&lastReq)
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"total": map[string]any{"value": 5, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": ref1}}},
				},
				"aggregations": map[string]any{
					"total_projects":     map[string]any{"value": 4},
					"amount_stats":       map[string]any{"count": 3, "min": 100000.0, "max": 900000.0, "avg": 500000.0, "sum": 1500000.0},
					"amount_percentiles": map[string]any{"values": map[string]any{"50.0": 500000.0}},
					"top_candidates": map[string]any{
						"rank1": map[string]any{
							"bidders": map[string]any{
								"buckets": []map[string]any{
									{
										"key": "第一中标候选公司",
										"notices": map[string]any{
											"doc_count":     3,
											"project_count": map[string]any{"value": 2},
										},
										"total_price": map[string]any{
											"amount_sum": map[string]any{"value": 1200000.556},
										},
									},
								},
							},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "cand", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewPublicAnalyzer(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}))
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(t.Context(), publicUser())
	resp, err := analyzer.Analyze(ctx, api.PublicAnalyticsRequest{
		Query:       api.PublicQuery{Kind: api.PublicNotice},
		AmountField: api.PublicAmountCandidateBid,
		RankBy:      api.PublicRankByAmount,
		TopN:        5,
	})
	if err != nil {
		t.Fatalf("Analyze candidate_bid failed: %v", err)
	}
	rawReq, _ := json.Marshal(lastReq)
	if !strings.Contains(string(rawReq), `"field":"candidate_rank1_amount_cny"`) {
		t.Fatalf("expected candidate_rank1_amount_cny stats field in request: %s", rawReq)
	}
	if resp.AmountField != api.PublicAmountCandidateBid || len(resp.TopCandidates) != 1 ||
		resp.TopCandidates[0].Value != "第一中标候选公司" ||
		resp.TopCandidates[0].NoticeCount != 3 ||
		resp.TopCandidates[0].ProjectCount != 2 ||
		resp.TopCandidates[0].AmountSumCNY != 1200000.56 {
		t.Fatalf("unexpected nested top_candidates response: %+v", resp)
	}
}

func TestCommit1BSavedWatchHTTPMergePatchAndPercolator(t *testing.T) {
	_, _, _, handle := setupSearchTestDB(t)
	mux := mountSearchRoutesForScope(&runtime.Env{DataScope: "tenant", Cell: "cell-01", DB: handle})

	tenant := "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9"
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Tenant: tenant, Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JA8ZXXXXXXXXXXXXXXXXXXX9", Kind: "user"}, Purpose: "interactive",
	})

	// 1. Create watch using singular aliases, Chinese region/category/method/brand, sme_reserved, title_keywords, tags.
	recCreate := doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name": "央企及华东询比订阅",
		"query": map[string]any{
			"region":         "中央本级",
			"category":       "医疗器械",
			"method":         "询比",
			"brand":          "迈瑞医疗",
			"title_keywords": []string{"CT 维保"},
			"tags":           []string{"三甲医院"},
			"sme_reserved":   true,
			"min_amount_cny": 100000,
		},
	})
	if recCreate.Code != http.StatusCreated {
		t.Fatalf("expected 201 Created, got %d: %s", recCreate.Code, recCreate.Body.String())
	}
	var created searchcontract.SavedSearchWatch
	if err := json.Unmarshal(recCreate.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(created.Query.Regions, []string{"100000"}) ||
		!slices.Equal(created.Query.Categories, []string{"medical_equipment"}) ||
		!slices.Equal(created.Query.Methods, []string{"inquiry", "comparison"}) ||
		!slices.Equal(created.Query.Brands, []string{"迈瑞"}) ||
		!slices.Equal(created.Query.TitleKeywords, []string{"CT 维保"}) ||
		!slices.Equal(created.Query.Tags, []string{"三甲医院"}) ||
		!created.Query.SmeReserved.Value || created.Query.MinAmountCny.Value != 100000 {
		t.Fatalf("unexpected normalized watch: %+v", created.Query)
	}

	// Reject boolean operators in keywords_any.
	recBadKW := doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "bad-kw",
		"query": map[string]any{"keywords_any": []string{"(CT AND MRI)"}},
	})
	if recBadKW.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on compound keywords_any, got %d: %s", recBadKW.Code, recBadKW.Body.String())
	}

	// 2. PATCH Merge Patch: updating only min_amount_cny preserves regions/categories/sme_reserved.
	recPatch1 := doWatchHTTP(mux, ctx, true, http.MethodPatch, "/v1/search/watches/"+created.ID, map[string]any{
		"query": map[string]any{"min_amount_cny": 250000},
	})
	if recPatch1.Code != http.StatusOK {
		t.Fatalf("expected 200 on PATCH partial min_amount_cny, got %d: %s", recPatch1.Code, recPatch1.Body.String())
	}
	var p1 searchcontract.SavedSearchWatch
	_ = json.Unmarshal(recPatch1.Body.Bytes(), &p1)
	if p1.Query.MinAmountCny.Value != 250000 ||
		!slices.Equal(p1.Query.Regions, []string{"100000"}) ||
		!slices.Equal(p1.Query.Categories, []string{"medical_equipment"}) ||
		!p1.Query.SmeReserved.Value {
		t.Fatalf("expected PATCH merge to preserve omitted fields, got %+v", p1.Query)
	}

	// 3. PATCH Merge Patch: clear slice via [] and clear scalars via explicit JSON null.
	recPatch2 := doWatchHTTP(mux, ctx, true, http.MethodPatch, "/v1/search/watches/"+created.ID, map[string]any{
		"query": map[string]any{
			"brands":         []string{},
			"min_amount_cny": nil,
			"sme_reserved":   nil,
		},
	})
	if recPatch2.Code != http.StatusOK {
		t.Fatalf("expected 200 on PATCH clearing [] and null, got %d: %s", recPatch2.Code, recPatch2.Body.String())
	}
	var p2 searchcontract.SavedSearchWatch
	_ = json.Unmarshal(recPatch2.Body.Bytes(), &p2)
	if len(p2.Query.Brands) != 0 || p2.Query.MinAmountCny.IsSet() || p2.Query.SmeReserved.IsSet() ||
		!slices.Equal(p2.Query.Regions, []string{"100000"}) {
		t.Fatalf("expected brands/min_amount_cny/sme_reserved cleared and regions preserved, got %+v", p2.Query)
	}

	// Unknown field even with explicit JSON null must still fail 400 (additionalProperties: false).
	recUnknownNull := doWatchHTTP(mux, ctx, true, http.MethodPatch, "/v1/search/watches/"+created.ID, map[string]any{
		"query": map[string]any{"unknown_filter": nil},
	})
	if recUnknownNull.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on unknown null field in PATCH, got %d: %s", recUnknownNull.Code, recUnknownNull.Body.String())
	}

	// 4. Percolator unit matching with 100000, 000000 (empty region), methods, tags, title_keywords, strict sme_reserved, exclude_sme_reserved.
	perc := newPercolator(handle)
	smeTrue, smeFalse := true, false
	objID := ids.New("obj")
	if err := perc.Register(ctx, api.WatchQuery{
		ID:            objID,
		Tenant:        tenant,
		Cell:          "cell-01",
		FactTypes:     []string{"tendering.notice"},
		Regions:       []string{"000000"},
		TitleKeywords: []string{"维保"},
		Methods:       []string{"inquiry", "comparison"},
		Tags:          []string{"三甲医院"},
		SMEReserved:   &smeFalse,
	}); err != nil {
		t.Fatalf("Register obj watch failed: %v", err)
	}
	matches, err := perc.MatchWatches(ctx, api.Fact{
		Cell:   "cell-01",
		FactID: "ntc_01JXYZ00000000000000000009",
		Units: []api.FactUnit{{
			FactType:     "tendering.notice",
			Region:       "", // empty region still matches 000000 wildcard
			Title:        "CT 维保服务采购",
			Method:       "comparison",
			SemanticTags: []string{"三甲医院"},
			SMEReserved:  &smeFalse,
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(matches) != 1 || matches[0].WatchID != objID {
		t.Fatalf("expected %s match on 000000 + smeFalse + method + tag + title, got %+v", objID, matches)
	}
	// Unstated SMEReserved must NOT match strict SMEReserved=false watch.
	unstatedMatches, err := perc.MatchWatches(ctx, api.Fact{
		Cell:   "cell-01",
		FactID: "ntc_01TEST000000000000000010",
		Units: []api.FactUnit{{
			FactType:     "tendering.notice",
			Title:        "CT 维保服务采购",
			Method:       "comparison",
			SemanticTags: []string{"三甲医院"},
		}},
	})
	if err != nil || len(unstatedMatches) != 0 {
		t.Fatalf("expected unstated sme_reserved not to match strict sme_reserved=false watch, got %+v err=%v", unstatedMatches, err)
	}
	// SavedSearch watch created earlier (100000, medical_equipment, methods, tags, title_keywords) matches central 100000 notice!
	centralMatches, err := perc.MatchWatches(ctx, api.Fact{
		Cell:   "cell-01",
		FactID: "ntc_01TEST000000000000000011",
		Units: []api.FactUnit{{
			FactType:          "tendering.notice",
			Region:            "100000",
			Title:             "部委医院 CT 维保采购",
			SubjectCategories: []string{"medical_equipment"},
			Method:            "inquiry",
			SemanticTags:      []string{"三甲医院"},
			SMEReserved:       &smeTrue,
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	var matchedIDs []string
	for _, m := range centralMatches {
		matchedIDs = append(matchedIDs, m.WatchID)
	}
	if !slices.Contains(matchedIDs, created.ID) {
		t.Fatalf("expected central saved watch %s to match 100000 notice, got %v", created.ID, matchedIDs)
	}
}
