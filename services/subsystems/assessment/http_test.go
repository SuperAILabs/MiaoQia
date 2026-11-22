package assessment

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/api"
)

type fakeAssessmentService struct {
	createErr error
	getErr    error
	listErr   error
	decErr    error
}

func (f fakeAssessmentService) CreateAssessment(context.Context, api.CreateAssessmentRequest) (*api.Assessment, error) {
	return nil, f.createErr
}
func (f fakeAssessmentService) GetAssessment(context.Context, string) (*api.Assessment, error) {
	return nil, f.getErr
}
func (f fakeAssessmentService) ListAssessments(context.Context, int) ([]api.Assessment, error) {
	return nil, f.listErr
}
func (f fakeAssessmentService) RecordDecision(context.Context, api.RecordDecisionRequest) (*api.Decision, error) {
	return nil, f.decErr
}

func TestAssessmentHTTPNegativeResponses(t *testing.T) {
	// 1. Unwired service returns 503 + Cache-Control: no-store
	unwiredMux := http.NewServeMux()
	mountRoutes(&runtime.Env{Bindings: runtime.NewBindings()}, unwiredMux)
	for _, tc := range []struct {
		method, path, body string
	}{
		{http.MethodPost, "/v1/assessments", `{}`},
		{http.MethodGet, "/v1/assessments", ""},
		{http.MethodGet, "/v1/assessments/asm_01HAAAAAAAAAAAAAAAAAAAAAAA", ""},
		{http.MethodPost, "/v1/assessments/asm_01HAAAAAAAAAAAAAAAAAAAAAAA/decisions", `{}`},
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

	// 2. Wired error mappings: 400, 403, 404, 503 (override_approval_unavailable), body/path mismatch
	b := runtime.NewBindings()
	b.Provide(api.ServiceBinding, fakeAssessmentService{
		createErr: api.ErrAccessDenied,
		getErr:    api.ErrNotFound,
		listErr:   api.ErrAdmissionUnavailable,
		decErr:    api.ErrOverrideApprovalUnavailable,
	})
	mux := http.NewServeMux()
	mountRoutes(&runtime.Env{Bindings: b}, mux)

	cases := []struct {
		name, method, path, ct, body string
		wantCode                     int
	}{
		{"bad json", http.MethodPost, "/v1/assessments", "application/json", `{"unknown_field":1}`, http.StatusBadRequest},
		{"bad limit", http.MethodGet, "/v1/assessments?limit=9999", "", "", http.StatusBadRequest},
		{"forbidden create", http.MethodPost, "/v1/assessments", "application/json", `{"org_unit_id":"root","subject_id":"pp_1"}`, http.StatusForbidden},
		{"not found get", http.MethodGet, "/v1/assessments/asm_01HAAAAAAAAAAAAAAAAAAAAAAA", "", "", http.StatusNotFound},
		{"unavailable list", http.MethodGet, "/v1/assessments", "", "", http.StatusServiceUnavailable},
		{"mismatched assessment_id", http.MethodPost, "/v1/assessments/asm_01HAAAAAAAAAAAAAAAAAAAAAA1/decisions", "application/json",
			`{"assessment_id":"asm_01HAAAAAAAAAAAAAAAAAAAAAA2","action":"pursue","rationale":"x"}`, http.StatusBadRequest},
		{"override approval unavailable", http.MethodPost, "/v1/assessments/asm_01HAAAAAAAAAAAAAAAAAAAAAA1/decisions", "application/json",
			`{"action":"pursue","rationale":"override","request_approval":true}`, http.StatusServiceUnavailable},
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
