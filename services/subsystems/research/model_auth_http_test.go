package research

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	aiapi "github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
	"github.com/superailabs/miaoqia/services/subsystems/research/api"
)

type testDeciderFunc func(context.Context, authz.Request) (bool, error)

func (f testDeciderFunc) Check(ctx context.Context, req authz.Request) (bool, error) {
	return f(ctx, req)
}

func TestA02ModelAuthorizerFailClosed(t *testing.T) {
	validCtx := withResearchOrgUnit(reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst", Kind: "user"},
	}), "root")

	validUse := A02ModelUse{
		Task:           a02ModelTask,
		Template:       api.A02Template,
		Classification: aiapi.Internal,
		Notice:         api.NoticeVersion{ID: "ntc_01HAAAAAAAAAAAAAAAAAAAAAAA", Version: 1},
		Sources: []A02ModelSource{{
			Field:       "/lots/0/bid_results/0/bidder/name_raw",
			EvidenceRef: "ev_01HAAAAAAAAAAAAAAAAAAAAAAA",
			SnapshotRef: "snp_01HAAAAAAAAAAAAAAAAAAAAAAA",
		}},
	}

	allowDecider := testDeciderFunc(func(_ context.Context, req authz.Request) (bool, error) {
		return req.Relation == "can_start_research" && req.Object == "org_unit:root", nil
	})
	denyDecider := testDeciderFunc(func(context.Context, authz.Request) (bool, error) {
		return false, nil
	})

	// 1. Disabled by default (MODEL_USE_ENABLED != "true") -> denied
	if err := newA02ModelAuthorizer(false, allowDecider)(validCtx, validUse); err == nil {
		t.Fatal("expected denial when MODEL_USE_ENABLED is false")
	}

	authFn := newA02ModelAuthorizer(true, allowDecider)

	// 2. Valid request allowed
	if err := authFn(validCtx, validUse); err != nil {
		t.Fatalf("expected valid model use to be allowed, got %v", err)
	}

	// 3. Sensitive classification rejected
	sensitiveUse := validUse
	sensitiveUse.Classification = aiapi.Sensitive
	if err := authFn(validCtx, sensitiveUse); err == nil {
		t.Fatal("expected Sensitive classification to be rejected")
	}

	// 4. Invalid evidence_ref / snapshot_ref rejected
	badEvUse := validUse
	badEvUse.Sources = []A02ModelSource{{Field: "/a", EvidenceRef: "bad_ev", SnapshotRef: "snp_01HAAAAAAAAAAAAAAAAAAAAAAA"}}
	if err := authFn(validCtx, badEvUse); err == nil {
		t.Fatal("expected invalid evidence_ref to be rejected")
	}
	badSnpUse := validUse
	badSnpUse.Sources = []A02ModelSource{{Field: "/a", EvidenceRef: "ev_01HAAAAAAAAAAAAAAAAAAAAAAA", SnapshotRef: "bad_snp"}}
	if err := authFn(validCtx, badSnpUse); err == nil {
		t.Fatal("expected invalid snapshot_ref to be rejected")
	}

	// 5. Missing org_unit in context rejected
	noUnitCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst", Kind: "user"},
	})
	if err := authFn(noUnitCtx, validUse); err == nil {
		t.Fatal("expected missing org_unit context to be rejected")
	}

	// 6. Unauthorized org_unit rejected by OpenFGA decider
	if err := newA02ModelAuthorizer(true, denyDecider)(validCtx, validUse); err == nil {
		t.Fatal("expected OpenFGA denial to reject model use")
	}
}

type fakeCaseService struct {
	createErr error
	getErr    error
	listErr   error
}

func (f fakeCaseService) CreateOrReuseA02Case(context.Context, api.CreateA02CaseRequest) (*api.ResearchCase, error) {
	return nil, f.createErr
}
func (f fakeCaseService) GetCase(context.Context, string) (*api.ResearchCase, error) {
	return nil, f.getErr
}
func (f fakeCaseService) ListCases(context.Context, int) ([]api.ResearchCase, error) {
	return nil, f.listErr
}

func TestResearchCasesHTTPNegativeResponses(t *testing.T) {
	unwiredMux := http.NewServeMux()
	mountRoutes(&runtime.Env{Bindings: runtime.NewBindings()}, unwiredMux)
	for _, tc := range []struct {
		method, path, body string
	}{
		{http.MethodPost, "/v1/research/cases", `{}`},
		{http.MethodGet, "/v1/research/cases", ""},
		{http.MethodGet, "/v1/research/cases/rsc_01HAAAAAAAAAAAAAAAAAAAAAAA", ""},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		unwiredMux.ServeHTTP(rec, req)
		if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Cache-Control") != "no-store" ||
			rec.Header().Get("Content-Type") != "application/problem+json" {
			t.Fatalf("%s %s unwired = %d ct=%q cc=%q", tc.method, tc.path, rec.Code, rec.Header().Get("Content-Type"), rec.Header().Get("Cache-Control"))
		}
	}

	b := runtime.NewBindings()
	b.Provide(api.CaseServiceBinding, fakeCaseService{
		createErr: api.ErrA02AccessDenied,
		getErr:    api.ErrCaseNotFound,
		listErr:   api.ErrA02AdmissionUnavailable,
	})
	mux := http.NewServeMux()
	mountRoutes(&runtime.Env{Bindings: b}, mux)

	cases := []struct {
		name, method, path, ct, body string
		wantCode                     int
	}{
		{"bad json", http.MethodPost, "/v1/research/cases", "application/json", `{"unknown":1}`, http.StatusBadRequest},
		{"bad limit", http.MethodGet, "/v1/research/cases?limit=0", "", "", http.StatusBadRequest},
		{"forbidden create", http.MethodPost, "/v1/research/cases", "application/json", `{"org_unit_id":"root","notice":{"id":"ntc_01HAAAAAAAAAAAAAAAAAAAAAAA","version":1}}`, http.StatusForbidden},
		{"not found get", http.MethodGet, "/v1/research/cases/rsc_01HAAAAAAAAAAAAAAAAAAAAAAA", "", "", http.StatusNotFound},
		{"unavailable list", http.MethodGet, "/v1/research/cases", "", "", http.StatusServiceUnavailable},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
			if tc.ct != "" {
				req.Header.Set("Content-Type", tc.ct)
			}
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			if rec.Code != tc.wantCode || rec.Header().Get("Cache-Control") != "no-store" {
				t.Fatalf("got %d (cc=%q, body=%s), want %d", rec.Code, rec.Header().Get("Cache-Control"), rec.Body.String(), tc.wantCode)
			}
		})
	}
}
