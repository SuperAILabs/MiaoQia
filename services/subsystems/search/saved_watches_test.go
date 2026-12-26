package search

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"go.yaml.in/yaml/v3"

	"github.com/jackc/pgx/v5"
	searchcontract "github.com/superailabs/miaoqia/services/contracts/apis/search"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func mountSearchRoutesForScope(handle *runtime.Env) *http.ServeMux {
	if handle.DataScope == "tenant" && handle.Bindings == nil {
		b := runtime.NewBindings()
		b.Provide(identityapi.AuthorizerBinding, waveAWatchAuthz{allow: true})
		handle.Bindings = b
	}
	mux := http.NewServeMux()
	m := Module()
	m.Routes(handle, mux, nil)
	return mux
}

func doWatchHTTP(mux http.Handler, ctx context.Context, withAuth bool, method, target string, body any) *httptest.ResponseRecorder {
	var buf bytes.Buffer
	if body != nil {
		_ = json.NewEncoder(&buf).Encode(body)
	}
	req := httptest.NewRequest(method, target, &buf)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if withAuth {
		req.Header.Set("Authorization", "Bearer test-token")
	}
	if ctx != nil {
		req = req.WithContext(ctx)
	}
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	return rec
}

func TestSearchModuleRoutesMountOnlyForTenantScope(t *testing.T) {
	pubMux := mountSearchRoutesForScope(&runtime.Env{DataScope: "public"})
	rec := doWatchHTTP(pubMux, context.Background(), true, http.MethodGet, "/v1/search/watches", nil)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("public scope mounted watch routes unexpectedly: status=%d", rec.Code)
	}
}

func TestSavedSearchWatchesHTTPCRUDHitsAndRLS(t *testing.T) {
	_, _, _, handle := setupSearchTestDB(t)
	mux := mountSearchRoutesForScope(&runtime.Env{DataScope: "tenant", Cell: "cell-01", DB: handle})

	tenantA := "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"
	tenantB := "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2"
	ctxA := reqctx.With(context.Background(), reqctx.Context{
		Tenant: tenantA, Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", Kind: "user"}, Purpose: "interactive",
	})
	ctxB := reqctx.With(context.Background(), reqctx.Context{
		Tenant: tenantB, Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JA8ZXXXXXXXXXXXXXXXXXXX2", Kind: "user"}, Purpose: "interactive",
	})

	// 1. Missing auth / context -> 401.
	rec := doWatchHTTP(mux, context.Background(), false, http.MethodGet, "/v1/search/watches", nil)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 without auth, got %d body=%s", rec.Code, rec.Body.String())
	}

	// 2. Empty filter rejected -> 400.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "空条件订阅",
		"query": map[string]any{"fact_types": []string{"tendering.bid_result"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for empty effective filter, got %d body=%s", rec.Code, rec.Body.String())
	}

	// 3. min > max rejected -> 400; >500亿 rejected -> 400 (ogen validator).
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "金额倒挂",
		"query": map[string]any{"min_amount_cny": 5000000, "max_amount_cny": 1000000},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for min > max, got %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "金额超500亿",
		"query": map[string]any{"max_amount_cny": 50000000001},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for >500e amount, got %d body=%s", rec.Code, rec.Body.String())
	}

	// 4. Create valid watch -> 201 + Cache-Control: no-store.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":        "安徽彩超监控",
		"description": "关注安徽医疗彩超中标结果",
		"query": map[string]any{
			"regions":          []string{"340000"},
			"notice_types":     []string{"award"},
			"keywords_any":     []string{"彩超"},
			"exclude_keywords": []string{"维保"},
			"min_amount_cny":   500000,
		},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create failed: %d body=%s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("missing Cache-Control: no-store header, got %q", rec.Header().Get("Cache-Control"))
	}
	var created searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(created.ID, "swt_") || created.Status != searchcontract.SavedSearchWatchStatusActive {
		t.Fatalf("unexpected created watch: %#v", created)
	}

	// 5. Cross-tenant GET/PATCH/DELETE/hits MUST fail with 404 watch_not_found.
	for _, tc := range []struct {
		method string
		path   string
		body   any
	}{
		{http.MethodGet, "/v1/search/watches/" + created.ID, nil},
		{http.MethodPatch, "/v1/search/watches/" + created.ID, map[string]any{"status": "paused"}},
		{http.MethodDelete, "/v1/search/watches/" + created.ID, nil},
		{http.MethodGet, "/v1/search/watches/" + created.ID + "/hits", nil},
	} {
		r := doWatchHTTP(mux, ctxB, true, tc.method, tc.path, tc.body)
		if r.Code != http.StatusNotFound {
			t.Fatalf("cross-tenant %s %s expected 404, got %d body=%s", tc.method, tc.path, r.Code, r.Body.String())
		}
	}

	// 6. List with status filter + GET + PATCH (pause -> resume + query replace).
	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches?status=active", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("list active failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var listed searchcontract.SavedSearchWatchList
	if err := json.Unmarshal(rec.Body.Bytes(), &listed); err != nil || len(listed.Watches) != 1 || listed.Watches[0].ID != created.ID {
		t.Fatalf("listed=%#v err=%v", listed, err)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+created.ID, map[string]any{
		"status": "paused",
		"name":   "已暂停彩超监控",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("patch failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var patched searchcontract.SavedSearchWatch
	_ = json.Unmarshal(rec.Body.Bytes(), &patched)
	if patched.Status != searchcontract.SavedSearchWatchStatusPaused || patched.Name != "已暂停彩超监控" || len(patched.Query.KeywordsAny) != 1 {
		t.Fatalf("patch did not preserve query cleanly: %#v", patched)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches?status=active", nil)
	_ = json.Unmarshal(rec.Body.Bytes(), &listed)
	if len(listed.Watches) != 0 {
		t.Fatalf("expected 0 active watches after pause, got %#v", listed)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+created.ID, map[string]any{
		"status": "active",
		"query": map[string]any{
			"regions":      []string{"340000"},
			"keywords_any": []string{"彩超", "MRI"},
		},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("resume patch failed: %d body=%s", rec.Code, rec.Body.String())
	}

	// 7. Record 3 hits via Percolator and verify limit/cursor/since/invalid_cursor pagination.
	perc := newPercolator(handle)
	detCtxA := percolatorContext(tenantA, "svc:detection", "service")
	for i := 1; i <= 3; i++ {
		amt := int64(800_000 + i*100_000)
		fact := api.Fact{
			Cell:    "cell-01",
			FactID:  fmt.Sprintf("ntc_01JA8ZXXXXXXXXXXXXXXXXXX%02d", i),
			Version: 1,
			Units: []api.FactUnit{{
				FactType:       "tendering.bid_result",
				Region:         "340100",
				Title:          fmt.Sprintf("合肥医院彩超项目第%d包", i),
				NoticeType:     "award",
				SearchKeywords: []string{"MRI"},
				AmountCNY:      &amt,
			}},
		}
		matches, err := perc.MatchWatches(detCtxA, fact)
		if err != nil || len(matches) != 1 {
			t.Fatalf("match %d err=%v matches=%#v", i, err, matches)
		}
		if err := perc.RecordSavedWatchHits(detCtxA, fact, matches); err != nil {
			t.Fatal(err)
		}
		time.Sleep(5 * time.Millisecond)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+created.ID+"/hits?limit=2", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("hits page1 failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var page1 searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(rec.Body.Bytes(), &page1)
	cursor, hasCursor := page1.NextCursor.Get()
	if len(page1.Hits) != 2 || !hasCursor || cursor == "" {
		t.Fatalf("page1 expected 2 hits + cursor, got %#v", page1)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+created.ID+"/hits?limit=2&cursor="+cursor, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("hits page2 failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var page2 searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(rec.Body.Bytes(), &page2)
	if len(page2.Hits) != 1 || page2.NextCursor.IsSet() {
		t.Fatalf("page2 expected 1 hit and no next_cursor, got %#v", page2)
	}

	// Invalid cursor -> 400 invalid_cursor.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+created.ID+"/hits?cursor=not-a-valid-cursor", nil)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid cursor, got %d body=%s", rec.Code, rec.Body.String())
	}

	// Future since -> 0 hits.
	futureSince := time.Now().Add(time.Hour).UTC().Format(time.RFC3339)
	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+created.ID+"/hits?since="+futureSince, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("hits with since failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var pageSince searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(rec.Body.Bytes(), &pageSince)
	if len(pageSince.Hits) != 0 {
		t.Fatalf("expected 0 hits for future since, got %#v", pageSince)
	}

	// 8. DELETE cascade cleans watch and hits -> subsequent GET returns 404.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodDelete, "/v1/search/watches/"+created.ID, nil)
	if rec.Code != http.StatusNoContent {
		t.Fatalf("delete failed: %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+created.ID, nil)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 after delete, got %d", rec.Code)
	}

	// 9. Wave 4B filter validation & roundtrip (procurement_categories, exclude_project_stages, consortium_allowed).
	// Negative-only exclude_project_stages without any positive filter -> 400.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "仅排除阶段",
		"query": map[string]any{"exclude_project_stages": []string{"failed", "terminated"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for negative-only exclude_project_stages, got %d body=%s", rec.Code, rec.Body.String())
	}
	// Invalid procurement_categories enum -> 400.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "非法采购大类",
		"query": map[string]any{"procurement_categories": []string{"hardware"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid procurement_categories, got %d body=%s", rec.Code, rec.Body.String())
	}
	// Invalid exclude_project_stages enum -> 400.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "非法排除阶段",
		"query": map[string]any{"procurement_categories": []string{"works"}, "exclude_project_stages": []string{"bogus_stage"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid exclude_project_stages, got %d body=%s", rec.Code, rec.Body.String())
	}

	// Valid create + patch + get roundtrip with new filters.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name": "工程总包联合体监控",
		"query": map[string]any{
			"procurement_categories": []string{"Works", "works"},
			"exclude_project_stages": []string{"Failed", "terminated"},
			"consortium_allowed":     true,
		},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("expected 201 creating Wave4B watch, got %d body=%s", rec.Code, rec.Body.String())
	}
	var w4b searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &w4b); err != nil {
		t.Fatal(err)
	}
	ca, ok := w4b.Query.ConsortiumAllowed.Get()
	if !ok || !ca || len(w4b.Query.ProcurementCategories) != 1 || w4b.Query.ProcurementCategories[0] != "works" ||
		len(w4b.Query.ExcludeProjectStages) != 2 || w4b.Query.ExcludeProjectStages[0] != "failed" || w4b.Query.ExcludeProjectStages[1] != "terminated" {
		t.Fatalf("unexpected Wave4B watch response: %+v", w4b)
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodGet, "/v1/search/watches/"+w4b.ID, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET Wave4B watch failed: %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w4b.ID, map[string]any{
		"query": map[string]any{
			"procurement_categories": []string{"services"},
			"exclude_project_stages": []string{"awarded"},
			"consortium_allowed":     false,
		},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("PATCH Wave4B watch failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var w4bPatched searchcontract.SavedSearchWatch
	_ = json.Unmarshal(rec.Body.Bytes(), &w4bPatched)
	caPatched, okPatched := w4bPatched.Query.ConsortiumAllowed.Get()
	if !okPatched || caPatched || len(w4bPatched.Query.ProcurementCategories) != 1 || w4bPatched.Query.ProcurementCategories[0] != "services" ||
		len(w4bPatched.Query.ExcludeProjectStages) != 1 || w4bPatched.Query.ExcludeProjectStages[0] != "awarded" {
		t.Fatalf("unexpected patched Wave4B watch: %+v", w4bPatched)
	}

	// 10. Wave 9A: exclude_categories validation & HTTP roundtrip.
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "仅排除品类",
		"query": map[string]any{"exclude_categories": []string{"property_service"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for negative-only exclude_categories, got %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "品类全冲突",
		"query": map[string]any{"categories": []string{"medical_equipment"}, "exclude_categories": []string{"medical_equipment"}},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for conflicting categories & exclude_categories, got %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "医疗软件排杂",
		"query": map[string]any{"categories": []string{"it_software"}, "exclude_categories": []string{"medical_equipment", "property_service"}},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("expected 201 creating watch with exclude_categories, got %d body=%s", rec.Code, rec.Body.String())
	}
	var w9a searchcontract.SavedSearchWatch
	_ = json.Unmarshal(rec.Body.Bytes(), &w9a)
	if len(w9a.Query.ExcludeCategories) != 2 || w9a.Query.ExcludeCategories[0] != "medical_equipment" {
		t.Fatalf("unexpected exclude_categories in created watch: %+v", w9a)
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w9a.ID, map[string]any{
		"query": map[string]any{"categories": []string{"it_software"}, "exclude_categories": []string{"property_service"}},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("PATCH exclude_categories watch failed: %d body=%s", rec.Code, rec.Body.String())
	}
	var w9aPatched searchcontract.SavedSearchWatch
	_ = json.Unmarshal(rec.Body.Bytes(), &w9aPatched)
	if len(w9aPatched.Query.ExcludeCategories) != 1 || w9aPatched.Query.ExcludeCategories[0] != "property_service" {
		t.Fatalf("unexpected exclude_categories after PATCH: %+v", w9aPatched)
	}

	// 11. Wave 10A: malformed JSON decode returns 400 with actionable Problem.Detail
	reqBad := httptest.NewRequest(http.MethodPost, "/v1/search/watches", strings.NewReader(`{"name": 123}`))
	reqBad.Header.Set("Content-Type", "application/json")
	reqBad.Header.Set("Authorization", "Bearer test-token")
	reqBad = reqBad.WithContext(ctxA)
	recBad := httptest.NewRecorder()
	mux.ServeHTTP(recBad, reqBad)
	if recBad.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for malformed watch payload, got %d body=%s", recBad.Code, recBad.Body.String())
	}
	var prob map[string]any
	if err := json.Unmarshal(recBad.Body.Bytes(), &prob); err != nil {
		t.Fatal(err)
	}
	if detail, _ := prob["detail"].(string); detail == "" {
		t.Fatalf("expected non-empty problem detail for 400 watch error, got %+v", prob)
	}

	// 12. Wave 11A-3: unknown field inside watch query returns allowed query field hint
	reqUnknown := httptest.NewRequest(http.MethodPost, "/v1/search/watches", strings.NewReader(`{"name":"hint-watch","query":{"unknown_filter":"abc"}}`))
	reqUnknown.Header.Set("Content-Type", "application/json")
	reqUnknown.Header.Set("Authorization", "Bearer test-token")
	reqUnknown = reqUnknown.WithContext(ctxA)
	recUnknown := httptest.NewRecorder()
	mux.ServeHTTP(recUnknown, reqUnknown)
	if recUnknown.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for unknown watch query field, got %d body=%s", recUnknown.Code, recUnknown.Body.String())
	}
	var probUnknown map[string]any
	if err := json.Unmarshal(recUnknown.Body.Bytes(), &probUnknown); err != nil {
		t.Fatal(err)
	}
	detailUnknown, _ := probUnknown["detail"].(string)
	for _, want := range []string{"unexpected field", "unknown_filter", "fact_types", "exclude_project_stages", "procurement_categories", "consortium_allowed"} {
		if !strings.Contains(detailUnknown, want) {
			t.Fatalf("expected %q in watch 400 detail without truncation, got %q", want, detailUnknown)
		}
	}

	// Top-level unknown field should not spuriously append SavedSearchWatchQuery field list
	reqTopUnknown := httptest.NewRequest(http.MethodPost, "/v1/search/watches", strings.NewReader(`{"name":"hint-watch","top_unknown":1}`))
	reqTopUnknown.Header.Set("Content-Type", "application/json")
	reqTopUnknown.Header.Set("Authorization", "Bearer test-token")
	reqTopUnknown = reqTopUnknown.WithContext(ctxA)
	recTopUnknown := httptest.NewRecorder()
	mux.ServeHTTP(recTopUnknown, reqTopUnknown)
	if recTopUnknown.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for top-level unknown field, got %d body=%s", recTopUnknown.Code, recTopUnknown.Body.String())
	}
	var probTop map[string]any
	if err := json.Unmarshal(recTopUnknown.Body.Bytes(), &probTop); err != nil {
		t.Fatal(err)
	}
	if d, _ := probTop["detail"].(string); strings.Contains(d, "query 可用字段") {
		t.Fatalf("did not expect watch query hint for top-level unknown field, got %q", d)
	}

	// Wave 13C: query_text + stages + stage HTTP roundtrip & invalid syntax / conflict rejection
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name": "Wave13C表达式阶段订阅",
		"query": map[string]any{
			"query_text": `(超声 OR 监护) AND -维修`,
			"stages":     []string{"announced", "中标候选人"},
			"stage":      "awarded",
		},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("expected 201 for Wave13C watch, got %d body=%s", rec.Code, rec.Body.String())
	}
	var w13 searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &w13); err != nil {
		t.Fatal(err)
	}
	qt, okQt := w13.Query.QueryText.Get()
	if !okQt || qt != "(超声 OR 监护) AND -维修" || len(w13.Query.Stages) != 3 {
		t.Fatalf("unexpected Wave13C watch query: %+v", w13.Query)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "非法表达式",
		"query": map[string]any{"query_text": "(超声 AND"},
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid query_text syntax, got %d", rec.Code)
	}

	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "未知字段提示",
		"query": map[string]any{"keywords": []string{"超声"}},
	})
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "query_text") {
		t.Fatalf("expected 400 with hint for unknown keywords field, got %d body=%s", rec.Code, rec.Body.String())
	}

	// Wave 14C: Preset-parity aliases (text, project_stages, kind, domain, min_budget_cny, sort, group_by, enabled)
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":     "Wave14C预设同源订阅",
		"enabled":  false,
		"sort":     "published_desc",
		"group_by": "project",
		"query": map[string]any{
			"kind":           "notice",
			"domain":         "INF-PROC",
			"text":           "彩超",
			"project_stages": []string{"announced", "amended"},
			"min_budget_cny": 100000,
		},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("expected 201 for Wave14C watch aliases, got %d body=%s", rec.Code, rec.Body.String())
	}
	var w14 searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &w14); err != nil {
		t.Fatal(err)
	}
	if w14.Status != searchcontract.SavedSearchWatchStatusPaused {
		t.Fatalf("expected paused from enabled=false, got %s", w14.Status)
	}
	if w14.Query.QueryText.Or("") != "彩超" || len(w14.Query.Stages) != 2 || w14.Query.MinBudgetCny.Or(0) != 100000 || w14.Query.MinAmountCny.Set {
		t.Fatalf("unexpected Wave14C canonicalized query (expected dedicated min_budget_cny=100000): %+v", w14.Query)
	}
	// Independent min_amount_cny + min_budget_cny round-trip & independent PATCH clear
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name": "独立金额与预算范围",
		"query": map[string]any{
			"query_text":     "CT",
			"min_amount_cny": 50000,
			"min_budget_cny": 200000,
		},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("expected 201 for independent min_amount_cny + min_budget_cny, got %d body=%s", rec.Code, rec.Body.String())
	}
	var wBudget searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &wBudget); err != nil {
		t.Fatal(err)
	}
	if wBudget.Query.MinAmountCny.Or(0) != 50000 || wBudget.Query.MinBudgetCny.Or(0) != 200000 {
		t.Fatalf("expected min_amount_cny=50000 and min_budget_cny=200000, got %+v", wBudget.Query)
	}
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+wBudget.ID, map[string]any{
		"query": map[string]any{"min_budget_cny": nil},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 clearing min_budget_cny, got %d body=%s", rec.Code, rec.Body.String())
	}
	var wBudgetClr searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &wBudgetClr); err != nil {
		t.Fatal(err)
	}
	if wBudgetClr.Query.MinBudgetCny.Set || wBudgetClr.Query.MinAmountCny.Or(0) != 50000 {
		t.Fatalf("expected min_budget_cny cleared and min_amount_cny=50000 preserved, got %+v", wBudgetClr.Query)
	}

	// PATCH enabled: true -> active, plus text=null clear and sort/group_by acceptance
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w14.ID, map[string]any{
		"enabled": true,
		"sort":    "deadline_asc",
		"query": map[string]any{
			"text": nil,
		},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on PATCH enabled=true, got %d body=%s", rec.Code, rec.Body.String())
	}
	var w14Upd searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &w14Upd); err != nil {
		t.Fatal(err)
	}
	if w14Upd.Status != searchcontract.SavedSearchWatchStatusActive || w14Upd.Query.QueryText.Set {
		t.Fatalf("unexpected Wave14C patched watch: %+v", w14Upd)
	}

	// Conflict between status and enabled must fail closed 400
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w14.ID, map[string]any{
		"status":  "paused",
		"enabled": true,
	})
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on status/enabled conflict, got %d", rec.Code)
	}

	// Unsupported domain="INF-ORG" and kind="entity" must fail closed 400 (never silently dropped)
	for name, badQuery := range map[string]map[string]any{
		"inf_org_domain": {"domain": "INF-ORG", "query_text": "迈瑞"},
		"entity_kind":    {"kind": "entity", "query_text": "迈瑞"},
		"chunk_kind":     {"kind": "chunk", "query_text": "迈瑞"},
		"fact_kind":      {"kind": "fact", "query_text": "迈瑞"},
	} {
		rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
			"name":  "拒绝_" + name,
			"query": badQuery,
		})
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "invalid_watch_query") {
			t.Fatalf("expected 400 invalid_watch_query for %s on POST, got %d body=%s", name, rec.Code, rec.Body.String())
		}
		rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w14.ID, map[string]any{
			"query": badQuery,
		})
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "invalid_watch_query") {
			t.Fatalf("expected 400 invalid_watch_query for %s on PATCH, got %d body=%s", name, rec.Code, rec.Body.String())
		}
	}

	// Wave 15B: PATCH enabled/status/query null-stripping regressions
	rec = doWatchHTTP(mux, ctxA, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "W15B_订阅",
		"query": map[string]any{"query_text": "迈瑞"},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create w15 watch failed: %d %s", rec.Code, rec.Body.String())
	}
	var w15 searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &w15); err != nil {
		t.Fatalf("unmarshal w15: %v", err)
	}

	for _, tc := range []struct {
		name       string
		body       map[string]any
		wantStatus searchcontract.SavedSearchWatchStatus
		wantMinAmt int64
	}{
		{"enabled_false_only", map[string]any{"enabled": false}, searchcontract.SavedSearchWatchStatusPaused, 0},
		{"enabled_false_with_nulls", map[string]any{"enabled": false, "status": nil, "query": nil, "name": nil}, searchcontract.SavedSearchWatchStatusPaused, 0},
		{"status_paused_enabled_null", map[string]any{"status": "paused", "enabled": nil}, searchcontract.SavedSearchWatchStatusPaused, 0},
		{"enabled_true_and_partial_query", map[string]any{"enabled": true, "query": map[string]any{"min_amount_cny": 500000}}, searchcontract.SavedSearchWatchStatusActive, 500000},
	} {
		rec = doWatchHTTP(mux, ctxA, true, http.MethodPatch, "/v1/search/watches/"+w15.ID, tc.body)
		if rec.Code != http.StatusOK {
			t.Fatalf("%s failed: %d %s", tc.name, rec.Code, rec.Body.String())
		}
		var upd searchcontract.SavedSearchWatch
		if err := json.Unmarshal(rec.Body.Bytes(), &upd); err != nil {
			t.Fatalf("unmarshal %s: %v", tc.name, err)
		}
		if upd.Status != tc.wantStatus {
			t.Fatalf("%s status=%s want %s", tc.name, upd.Status, tc.wantStatus)
		}
		if upd.Query.QueryText.Value != "迈瑞" {
			t.Fatalf("%s lost query_text: %+v", tc.name, upd.Query)
		}
		if tc.wantMinAmt > 0 && upd.Query.MinAmountCny.Value != tc.wantMinAmt {
			t.Fatalf("%s min_amount_cny=%d want %d", tc.name, upd.Query.MinAmountCny.Value, tc.wantMinAmt)
		}
	}
}

func TestWave18A6aAllSearchPresetsAcceptedByWatchAPI(t *testing.T) {
	rawYAML, err := os.ReadFile(filepath.Join("..", "..", "..", "packs", "application_domains", "tendering", "search_presets.yaml"))
	if err != nil {
		t.Fatalf("read search_presets.yaml: %v", err)
	}
	var doc struct {
		SearchPresets struct {
			Items []struct {
				ID            string         `yaml:"id"`
				Name          string         `yaml:"name"`
				Sort          string         `yaml:"sort"`
				GroupBy       string         `yaml:"group_by"`
				Query         map[string]any `yaml:"query"`
				RequiredSlots []string       `yaml:"required_slots"`
				TimeWindows   map[string]int `yaml:"time_windows"`
			} `yaml:"items"`
		} `yaml:"search_presets"`
	}
	if err := yaml.Unmarshal(rawYAML, &doc); err != nil {
		t.Fatalf("unmarshal search_presets.yaml: %v", err)
	}
	if len(doc.SearchPresets.Items) != 12 {
		t.Fatalf("expected 12 presets in search_presets.yaml, got %d", len(doc.SearchPresets.Items))
	}

	_, _, _, handle := setupSearchTestDB(t)
	mux := mountSearchRoutesForScope(&runtime.Env{DataScope: "tenant", Cell: "cell-01", DB: handle})
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Cell:      "cell-01",
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX3",
		Principal: reqctx.Principal{Kind: "user", ID: "usr_preset"},
	})

	now := time.Date(2026, 6, 15, 0, 0, 0, 0, time.UTC)
	slotFill := map[string]any{
		"winner":      "华为",
		"text":        "超声",
		"requirement": "三级甲等",
	}

	for _, item := range doc.SearchPresets.Items {
		query := make(map[string]any, len(item.Query)+len(item.RequiredSlots)+len(item.TimeWindows))
		for k, v := range item.Query {
			query[k] = v
		}
		for _, slot := range item.RequiredSlots {
			v, ok := slotFill[slot]
			if !ok {
				t.Fatalf("preset %s missing test fill for required_slot %q", item.ID, slot)
			}
			query[slot] = v
		}
		for wk, offsetDays := range item.TimeWindows {
			ts := now.AddDate(0, 0, offsetDays).Format(time.RFC3339)
			switch wk {
			case "from_offset_days":
				query["from"] = ts
			case "before_offset_days":
				query["before"] = ts
			case "deadline_from_offset_days":
				query["deadline_from"] = ts
			case "deadline_before_offset_days":
				query["deadline_before"] = ts
			case "doc_obtain_from_offset_days":
				query["doc_obtain_from"] = ts
			case "doc_obtain_before_offset_days":
				query["doc_obtain_before"] = ts
			default:
				t.Fatalf("preset %s unexpected time_window key %q", item.ID, wk)
			}
		}

		body := map[string]any{
			"name":  "预设_" + item.ID,
			"query": query,
		}
		if item.Sort != "" {
			body["sort"] = item.Sort
		}
		if item.GroupBy != "" {
			body["group_by"] = item.GroupBy
		}
		rec := doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", body)
		if rec.Code != http.StatusCreated {
			t.Fatalf("preset %s rejected by POST /v1/search/watches: status=%d body=%s", item.ID, rec.Code, rec.Body.String())
		}
	}
}

func TestWave18A6bSavedWatchSynchronousBackfill(t *testing.T) {
	_, _, _, handle := setupSearchTestDB(t)
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Cell:      "cell-01",
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX4",
		Principal: reqctx.Principal{Kind: "user", ID: "usr_backfill"},
	})

	var calls atomic.Int32
	var gotAuth atomic.Value
	var serverMode atomic.Int32 // 0=ok, 1=503, 2=slow
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		gotAuth.Store(r.Header.Get("Authorization"))
		switch serverMode.Load() {
		case 1:
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		case 2:
			time.Sleep(250 * time.Millisecond)
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"hits":[]}`))
			return
		}
		var reqBody map[string]any
		if err := json.NewDecoder(r.Body).Decode(&reqBody); err != nil {
			t.Fatalf("decode backfill search payload: %v", err)
		}
		q, _ := reqBody["query"].(map[string]any)
		if q["kind"] != "notice" || q["domain"] != "INF-PROC" {
			t.Fatalf("unexpected backfill search query: %+v", q)
		}
		buyerQ, _ := q["buyer"].(string)
		w.Header().Set("Content-Type", "application/json")
		if buyerQ == "中山大学附属第一医院" {
			_, _ = w.Write([]byte(`{
				"hits": [
					{
						"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01W18ABACKF122000000000002", "version": "1"},
						"title": "中山大学附属第一医院核磁采购中标公告",
						"summary": {
							"notice_type": "award",
							"region": "440100",
							"buyer": "中山大学附属第一医院",
							"project_id": "pp_01W18ABACKF122000000000002",
							"winners": ["西门子医疗系统有限公司"],
							"award_amount_cny": 5200000,
							"effective_amount_cny": 5200000,
							"decision_brief": "中标金额520万元",
							"published_at": "2026-06-02T08:00:00Z"
						}
					}
				]
			}`))
			return
		}
		_, _ = w.Write([]byte(`{
			"hits": [
				{
					"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01W18ABACKF122000000000001", "version": "3"},
					"title": "某人民医院彩超采购招标公告",
					"summary": {
						"notice_type": "tender",
						"region": "440100",
						"buyer": "广州市第一人民医院",
						"project_id": "pp_01W18ABACKF122000000000001",
						"winners": [],
						"budget_cny": 1800000,
						"effective_amount_cny": 1800000,
						"decision_brief": "预算180万元",
						"published_at": "2026-06-01T08:00:00Z"
					}
				}
			]
		}`))
	}))
	defer srv.Close()

	backfiller := newHTTPWatchBackfiller(srv.URL+"/v1/search", srv.Client(), nil)
	backfiller.timeout = 80 * time.Millisecond

	svc := newSavedWatchService(handle, withWatchBackfiller(backfiller), withWatchAuthorizer(waveAWatchAuthz{allow: true}))
	contractSrv, err := searchcontract.NewServer(
		&watchServer{svc: svc},
		watchSecurity{},
		searchcontract.WithErrorHandler(writeWatchProtocolError),
	)
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	wrappedSrv := wrapSavedWatchHandler(contractSrv)
	for _, pattern := range savedWatchRoutes {
		mux.Handle(pattern, wrappedSrv)
	}

	// 1. Active watch creation populates backfill hit immediately and forwards Bearer token
	rec := doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "同步回填测试",
		"query": map[string]any{"query_text": "彩超", "regions": []string{"440100"}},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create active watch failed: %d %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 1 || gotAuth.Load() != "Bearer test-token" {
		t.Fatalf("expected 1 backfill call with Bearer token, got calls=%d auth=%v", calls.Load(), gotAuth.Load())
	}
	var created searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}
	hitsRec := doWatchHTTP(mux, ctx, true, http.MethodGet, "/v1/search/watches/"+created.ID+"/hits", nil)
	if hitsRec.Code != http.StatusOK {
		t.Fatalf("list hits failed: %d %s", hitsRec.Code, hitsRec.Body.String())
	}
	var hitPage searchcontract.SavedSearchWatchHitPage
	if err := json.Unmarshal(hitsRec.Body.Bytes(), &hitPage); err != nil {
		t.Fatal(err)
	}
	if len(hitPage.Hits) != 1 || hitPage.Hits[0].FactID != "ntc_01W18ABACKF122000000000001" || hitPage.Hits[0].FactVersion != 3 {
		t.Fatalf("expected 1 backfilled hit immediately after Create, got %+v", hitPage.Hits)
	}
	h0 := hitPage.Hits[0]
	if !h0.Region.Set || h0.Region.Value != "440100" ||
		!h0.BuyerName.Set || h0.BuyerName.Value != "广州市第一人民医院" ||
		!h0.NoticeType.Set || h0.NoticeType.Value != "tender" ||
		!h0.AmountCny.Set || h0.AmountCny.Value != 1800000 ||
		!h0.DecisionBrief.Set || h0.DecisionBrief.Value != "预算180万元" ||
		!h0.ProcurementProjectID.Set || h0.ProcurementProjectID.Value != "pp_01W18ABACKF122000000000001" {
		t.Fatalf("expected nested PublicHitSummary fields to be hydrated on backfilled hit, got %+v", h0)
	}

	// 2. Paused watch must NOT call backfiller
	rec = doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":   "暂停订阅不回填",
		"status": "paused",
		"query":  map[string]any{"query_text": "MRI"},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create paused watch failed: %d %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("expected paused watch not to trigger backfill, calls=%d", calls.Load())
	}

	// 3a. Bounded multi-value singular-only public search filter (buyers len == 2 <= 5) fans out & deduplicates cleanly
	rec = doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "双采购人扇出回填",
		"query": map[string]any{"buyers": []string{"广州市第一人民医院", "中山大学附属第一医院"}},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create 2-buyer watch failed: %d %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 3 {
		t.Fatalf("expected 2-buyer watch to fan out 2 backfill searches (total calls=3), got calls=%d", calls.Load())
	}
	var fanWatch searchcontract.SavedSearchWatch
	if err := json.Unmarshal(rec.Body.Bytes(), &fanWatch); err != nil {
		t.Fatal(err)
	}
	fanHitsRec := doWatchHTTP(mux, ctx, true, http.MethodGet, "/v1/search/watches/"+fanWatch.ID+"/hits", nil)
	if fanHitsRec.Code != http.StatusOK {
		t.Fatalf("list fanout hits failed: %d %s", fanHitsRec.Code, fanHitsRec.Body.String())
	}
	var fanHitsPage searchcontract.SavedSearchWatchHitPage
	if err := json.Unmarshal(fanHitsRec.Body.Bytes(), &fanHitsPage); err != nil {
		t.Fatal(err)
	}
	if len(fanHitsPage.Hits) != 2 || fanHitsPage.Hits[0].FactID != "ntc_01W18ABACKF122000000000002" {
		t.Fatalf("expected 2 deduped fanout hits sorted published_desc, got %+v", fanHitsPage.Hits)
	}

	// 3b. Over-cap multi-value singular-only public search filter (buyers len == 6 > 5) skips synchronous backfill cleanly
	rec = doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "超限采购人跳过回填",
		"query": map[string]any{"buyers": []string{"A", "B", "C", "D", "E", "F"}},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create 6-buyer watch failed: %d %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 3 {
		t.Fatalf("expected 6-buyer watch (>5) to skip backfill, calls=%d", calls.Load())
	}

	// 4. Slow/failing backfill must fail-open and still return 201 Created
	for _, mode := range []int32{1, 2} {
		serverMode.Store(mode)
		rec = doWatchHTTP(mux, ctx, true, http.MethodPost, "/v1/search/watches", map[string]any{
			"name":  fmt.Sprintf("失败降级_%d", mode),
			"query": map[string]any{"query_text": "DR"},
		})
		if rec.Code != http.StatusCreated {
			t.Fatalf("backfill failure mode=%d should fail-open 201, got %d %s", mode, rec.Code, rec.Body.String())
		}
	}
}

func TestMilestoneB2WatchBackfillParallelAndTimeout(t *testing.T) {
	if defaultWatchBackfillTimeout != 8*time.Second {
		t.Fatalf("expected defaultWatchBackfillTimeout=8s, got %s", defaultWatchBackfillTimeout)
	}
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		time.Sleep(40 * time.Millisecond)
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"hits":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01W18ABACKF12200000000000%d","version":"1"},"title":"parallel-%d","summary":{"published_at":"2026-06-0%dT08:00:00Z"}}]}`, n, n, n)
	}))
	defer srv.Close()

	backfiller := newHTTPWatchBackfiller(srv.URL+"/v1/search", srv.Client(), nil)
	backfiller.timeout = 130 * time.Millisecond
	ctx := withWatchBackfillAuth(reqctx.With(context.Background(), reqctx.Context{
		Cell:      "cell-01",
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX4",
		Principal: reqctx.Principal{Kind: "user", ID: "usr_parallel"},
	}), "Bearer test-token")

	start := time.Now()
	hits, err := backfiller.Backfill(ctx, savedWatchQuery{
		Buyers: []string{"医院A", "医院B", "医院C", "医院D"},
	})
	elapsed := time.Since(start)
	if err != nil {
		t.Fatalf("expected bounded parallel 4-buyer backfill (4x40ms < 130ms timeout) to succeed, got err=%v elapsed=%s", err, elapsed)
	}
	if len(hits) != 4 || calls.Load() != 4 {
		t.Fatalf("expected 4 hits from 4 parallel searches, got len=%d calls=%d", len(hits), calls.Load())
	}
}

func TestSavedWatchPatchQueryChangeClearsStaleHitsAndUnretractsBackfill(t *testing.T) {
	_, _, _, handle := setupSearchTestDB(t)
	ctx := context.Background()
	tenant := "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9"
	userCtx := reqctx.With(ctx, reqctx.Context{
		Cell: "cell-01", Tenant: tenant,
		Principal: reqctx.Principal{Kind: "user", ID: "usr_patch"}, Purpose: "interactive",
	})

	backfillID := "ntc_01JA8ZXXXXXXXXXXXXXXXXXX81"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{
			"hits": [{
				"ref": {"kind": "notice", "domain": "INF-PROC", "id": %q, "version": "1"},
				"title": "新条件命中的彩超采购",
				"summary": {"notice_type": "tender", "region": "330100", "published_at": "2026-06-01T08:00:00Z"}
			}]
		}`, backfillID)
	}))
	defer srv.Close()

	backfiller := newHTTPWatchBackfiller(srv.URL+"/v1/search", srv.Client(), nil)
	svc := newSavedWatchService(handle, withWatchBackfiller(backfiller), withWatchAuthorizer(waveAWatchAuthz{allow: true}))
	contractSrv, err := searchcontract.NewServer(&watchServer{svc: svc}, watchSecurity{}, searchcontract.WithErrorHandler(writeWatchProtocolError))
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	wrappedSrv := wrapSavedWatchHandler(contractSrv)
	for _, pattern := range savedWatchRoutes {
		mux.Handle(pattern, wrappedSrv)
	}

	// 1. Create watch -> gets backfill hit, plus record an old hit matching old query.
	rec := doWatchHTTP(mux, userCtx, true, http.MethodPost, "/v1/search/watches", map[string]any{
		"name":  "旧条件订阅",
		"query": map[string]any{"keywords_any": []string{"MRI"}},
	})
	if rec.Code != http.StatusCreated {
		t.Fatalf("create failed: %d %s", rec.Code, rec.Body.String())
	}
	var w searchcontract.SavedSearchWatch
	_ = json.Unmarshal(rec.Body.Bytes(), &w)

	oldHitID := "ntc_01JA8ZXXXXXXXXXXXXXXXXXX80"
	amt := int64(500000)
	if err := newPercolator(handle).RecordSavedWatchHits(
		percolatorContext(tenant, "svc:det", "service"),
		api.Fact{
			Cell: "cell-01", FactID: oldHitID, Version: 1,
			Units: []api.FactUnit{{
				FactType: "tendering.bid_notice", Region: "330100",
				Title: "旧MRI公告", NoticeType: "tender", AmountCNY: &amt,
			}},
		},
		[]api.WatchMatch{{Kind: api.WatchKindSavedSearch, TenantID: tenant, WatchID: w.ID}},
	); err != nil {
		t.Fatal(err)
	}
	preRec := doWatchHTTP(mux, userCtx, true, http.MethodGet, "/v1/search/watches/"+w.ID+"/hits", nil)
	var prePage searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(preRec.Body.Bytes(), &prePage)
	if len(prePage.Hits) != 2 {
		t.Fatalf("expected 2 initial hits before patch, got %+v", prePage.Hits)
	}

	// 1b. No-op PATCH with identical query must NOT purge recorded hits.
	rec = doWatchHTTP(mux, userCtx, true, http.MethodPatch, "/v1/search/watches/"+w.ID, map[string]any{
		"name":  "旧条件订阅-重命名",
		"query": map[string]any{"keywords_any": []string{"MRI"}},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("no-op patch failed: %d %s", rec.Code, rec.Body.String())
	}
	noopPageRec := doWatchHTTP(mux, userCtx, true, http.MethodGet, "/v1/search/watches/"+w.ID+"/hits", nil)
	var noopPage searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(noopPageRec.Body.Bytes(), &noopPage)
	if len(noopPage.Hits) != 2 {
		t.Fatalf("expected no-op patch to preserve both hits, got %+v", noopPage.Hits)
	}

	// 2. Patch query -> oldHitID must be deleted inside tx and backfillID retained/inserted.
	rec = doWatchHTTP(mux, userCtx, true, http.MethodPatch, "/v1/search/watches/"+w.ID, map[string]any{
		"query": map[string]any{"keywords_any": []string{"彩超"}},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("patch failed: %d %s", rec.Code, rec.Body.String())
	}
	pageRec := doWatchHTTP(mux, userCtx, true, http.MethodGet, "/v1/search/watches/"+w.ID+"/hits", nil)
	if pageRec.Code != http.StatusOK {
		t.Fatalf("get hits failed: %d %s", pageRec.Code, pageRec.Body.String())
	}
	var page searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(pageRec.Body.Bytes(), &page)
	if len(page.Hits) != 1 || page.Hits[0].FactID != backfillID {
		t.Fatalf("expected stale hit purged and only %s retained, got %+v", backfillID, page.Hits)
	}

	// 3. Mark the hit retracted and re-trigger resume/backfill -> must restore status='active'.
	if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
		_, err := tx.Exec(userCtx, `UPDATE sea_watch_hits SET status = 'retracted' WHERE watch_id = $1 AND fact_id = $2`, w.ID, backfillID)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	_ = doWatchHTTP(mux, userCtx, true, http.MethodPatch, "/v1/search/watches/"+w.ID, map[string]any{"status": "paused"})
	_ = doWatchHTTP(mux, userCtx, true, http.MethodPatch, "/v1/search/watches/"+w.ID, map[string]any{"status": "active"})
	pageRec = doWatchHTTP(mux, userCtx, true, http.MethodGet, "/v1/search/watches/"+w.ID+"/hits", nil)
	var page2 searchcontract.SavedSearchWatchHitPage
	_ = json.Unmarshal(pageRec.Body.Bytes(), &page2)
	if len(page2.Hits) != 1 || page2.Hits[0].FactID != backfillID {
		t.Fatalf("expected retracted backfill hit reactivated, got %+v", page2.Hits)
	}

	// 4. PATCH with explicit JSON null on top-level sort and group_by succeeds without 400.
	rec = doWatchHTTP(mux, userCtx, true, http.MethodPatch, "/v1/search/watches/"+w.ID, map[string]any{
		"name":     "测试空字段补丁",
		"sort":     nil,
		"group_by": nil,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("expected PATCH with null sort/group_by to succeed (200), got %d %s", rec.Code, rec.Body.String())
	}
}

type waveAWatchAuthz struct {
	allow bool
	err   error
}

func (a waveAWatchAuthz) Check(_ context.Context, r authz.Request) (bool, error) {
	if r.Relation != "can_search_public" {
		return false, fmt.Errorf("unexpected relation: %s", r.Relation)
	}
	return a.allow, a.err
}

func TestSavedWatchEnforcesCanSearchPublic(t *testing.T) {
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_ext_collab", Kind: "user"},
	})
	svcDenied := newSavedWatchService(nil, withWatchAuthorizer(waveAWatchAuthz{allow: false}))
	if _, err := svcDenied.List(userCtx, ""); err == nil {
		t.Fatal("expected List denied without can_search_public")
	} else if we, ok := err.(*watchError); !ok || we.Status != http.StatusForbidden {
		t.Fatalf("expected 403 watchError, got %#v", err)
	}
	svcNil := newSavedWatchService(nil)
	if _, err := svcNil.List(userCtx, ""); err == nil {
		t.Fatal("expected List fail-closed with nil authorizer")
	} else if we, ok := err.(*watchError); !ok || we.Status != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 watchError for nil authorizer, got %#v", err)
	}
	svcDown := newSavedWatchService(nil, withWatchAuthorizer(waveAWatchAuthz{err: fmt.Errorf("fga down")}))
	if _, err := svcDown.List(userCtx, ""); err == nil {
		t.Fatal("expected List fail-closed on authorizer error")
	} else if we, ok := err.(*watchError); !ok || we.Status != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 watchError, got %#v", err)
	}

	// Stage F5 DX: passing notice_type ("tender") in watch stages returns actionable hint explaining query.notice_types
	_, stageErr := normalizeSavedWatchQuery(savedWatchQuery{Stages: []string{"tender"}})
	if stageErr == nil {
		t.Fatal("expected stages=['tender'] to fail validation")
	}
	if we, ok := stageErr.(*watchError); !ok || we.Status != http.StatusBadRequest || !strings.Contains(we.Detail, "query.notice_types") {
		t.Fatalf("expected 400 watchError with query.notice_types hint, got %#v", stageErr)
	}
}
