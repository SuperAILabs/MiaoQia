package remote

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
)

func TestFactsReadsAndValidatesBidResultUnits(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/v1/data/fact-units" || r.Method != http.MethodPost {
			t.Fatalf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"basis":       map[string]any{"view": "current", "recorded_cutoff": nil},
			"next_cursor": nil,
			"items": []any{map[string]any{
				"key": "tendering.bid_result:pp_abc:bdr_1", "fact_type": "tendering.bid_result", "domain": "INF-PROC",
				"subject": map[string]any{"id": "pp_abc", "version": 2, "part_id": "bdr_1"}, "event": "tendering.result.published.v1",
				"fields": map[string]any{"result_type": "awarded", "candidates": []any{}, "winner": map[string]any{"name_raw": "示例公司"}}, "items": map[string]any{}, "item_domains": map[string]string{},
				"item_refs": []any{}, "evidence": map[string]any{"fact.winner": map[string]any{"confidence": 0.99, "method": "rule", "suspect": false}},
				"display": map[string]any{
					"title": "示例项目", "winner_name": "示例公司", "lot_key": "1",
					"notice_type": "award", "categories": []string{"medical_equipment"}, "brands": []string{"迈瑞"},
					"search_keywords": []string{"监护仪"}, "semantic_tags": []string{"三甲医院"},
					"decision_brief": "采购迈瑞监护仪", "candidates": []string{"示例公司"}, "authorization_required": true,
				},
			}}})
	}))
	defer server.Close()
	facts, err := NewFactsWithHTTPClient(server.URL, http.DefaultClient)
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_a", Kind: "user"}, Purpose: "interactive"})
	units, err := facts.Units(ctx, api.FactRef{ID: "pp_abc", Version: 2, ObjectType: "tendering.notice"})
	if err != nil {
		t.Fatal(err)
	}
	if len(units) != 1 || units[0].Display.WinnerName != "示例公司" || units[0].Evidence["fact.winner"].Confidence != 0.99 {
		t.Fatalf("unexpected units: %#v", units)
	}
	d := units[0].Display
	if d.NoticeType != "award" || len(d.Brands) != 1 || d.Brands[0] != "迈瑞" || len(d.SearchKeywords) != 1 || len(d.SemanticTags) != 1 ||
		d.DecisionBrief != "采购迈瑞监护仪" || len(d.Candidates) != 1 || d.AuthorizationRequired == nil || !*d.AuthorizationRequired {
		t.Fatalf("enriched display not decoded: %#v", d)
	}
}

func TestFactsRejectsMismatchedSubject(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"basis":{"view":"current","recorded_cutoff":null},"next_cursor":null,"items":[{"key":"x","fact_type":"tendering.bid_result","domain":"INF-PROC","event":"tendering.result.published.v1","subject":{"id":"pp_other","version":1,"part_id":"bdr_1"},"fields":{"result_type":"awarded","winner":{"name_raw":"测试"},"candidates":[]},"items":{},"item_domains":{},"item_refs":[],"evidence":{},"display":{"title":"","winner_name":"测试","lot_key":"1"}}]}`))
	}))
	defer server.Close()
	facts, err := NewFactsWithHTTPClient(server.URL, http.DefaultClient)
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_a", Kind: "user"}, Purpose: "interactive"})
	if _, err := facts.Units(ctx, api.FactRef{ID: "pp_abc", Version: 1}); err == nil {
		t.Fatal("mismatched subject accepted")
	}
}

func TestFactsMapsForbiddenToReadDeniedAndKeepsUnavailableRetryable(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   string
		denied bool
	}{
		{http.StatusForbidden, "source_rights_denied", true},
		{http.StatusForbidden, "delegation_denied", false},
		{http.StatusServiceUnavailable, "", false},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(tc.status)
			_, _ = fmt.Fprintf(w, `{"title":"request rejected","status":%d,"code":%q}`, tc.status, tc.code)
		}))
		facts, err := NewFactsWithHTTPClient(server.URL, http.DefaultClient)
		if err != nil {
			t.Fatal(err)
		}
		ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "svc:detection", Kind: "service"}, Purpose: "monitoring"})
		_, err = facts.Units(ctx, api.FactRef{ID: "pp_abc", Version: 1})
		server.Close()
		if err == nil || errors.Is(err, api.ErrReadDenied) != tc.denied {
			t.Fatalf("status=%d code=%s: err=%v (want denied=%v)", tc.status, tc.code, err, tc.denied)
		}
	}
}

func TestFactsReadsLotOpportunityWithEmptyPartID(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/v1/data/fact-units" || r.Method != http.MethodPost {
			t.Fatalf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"basis":       map[string]any{"view": "current", "recorded_cutoff": nil},
			"next_cursor": nil,
			"items": []any{map[string]any{
				"key": "tendering.lot_opportunity:ntc_abc:lot-1", "fact_type": "tendering.lot_opportunity", "domain": "INF-PROC",
				"subject": map[string]any{"id": "ntc_abc", "version": 1}, "event": "tendering.notice.published.v1",
				"fields": map[string]any{"notice_type": "tender", "categories": []any{map[string]any{"scheme": "industry:med", "code": "CAT-MED"}}},
				"items":  map[string]any{}, "item_domains": map[string]string{},
				"item_refs": []any{}, "evidence": map[string]any{"fact.bid_deadline": map[string]any{"confidence": 0.96, "method": "rule", "suspect": false}},
				"display": map[string]any{
					"title": "超声采购招标公告", "lot_key": "lot-1",
					"notice_type": "tender", "stage": "announced", "method": "open_tender",
					"deadline_at": "2026-12-20T09:30:00+08:00",
					"categories":  []string{"CAT-MED"}, "subject_categories": []string{"medical_equipment"},
					"procurement_category": "goods", "project_stage": "announced", "consortium_allowed": true,
				},
			}}})
	}))
	defer server.Close()
	facts, err := NewFactsWithHTTPClient(server.URL, http.DefaultClient)
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "svc:detection", Kind: "service"}, Purpose: "monitoring"})
	units, err := facts.Units(ctx, api.FactRef{ID: "ntc_abc", Version: 1, ObjectType: "tendering.notice"})
	if err != nil {
		t.Fatal(err)
	}
	if len(units) != 1 || units[0].Subject.PartID != "" || units[0].FactType != "tendering.lot_opportunity" ||
		units[0].Display.Stage != "announced" || units[0].Display.DeadlineAt != "2026-12-20T09:30:00+08:00" ||
		len(units[0].Display.SubjectCategories) != 1 || units[0].Display.SubjectCategories[0] != "medical_equipment" ||
		units[0].Display.ProcurementCategory != "goods" || units[0].Display.ProjectStage != "announced" ||
		units[0].Display.ConsortiumAllowed == nil || !*units[0].Display.ConsortiumAllowed {
		t.Fatalf("unexpected lot_opportunity unit: %#v", units)
	}
}
