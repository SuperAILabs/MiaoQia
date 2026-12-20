package gateway

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestMountPublicRoutesSetsNoStore(t *testing.T) {
	mux := http.NewServeMux()
	var gotForwardedAuth string
	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotForwardedAuth = api.ForwardedAuth(r.Context())
		w.WriteHeader(http.StatusOK)
	})
	mountPublicRoutes(mux, upstream)

	cases := []struct {
		method, path, auth string
		wantForward        string
	}{
		{http.MethodGet, "/v1/objects/pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "Bearer tok-obj", ""},
		{http.MethodGet, "/v1/organizations/lookup", "Bearer tok-org", ""},
		{http.MethodGet, "/v1/capabilities", "Bearer tok-cap", "Bearer tok-cap"},
		{http.MethodGet, "/v1/search/presets", "Bearer tok-pre", ""},
		{http.MethodPost, "/v1/award-items/search", "Bearer tok-sku", "Bearer tok-sku"},
	}
	for _, tc := range cases {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			gotForwardedAuth = ""
			req := httptest.NewRequest(tc.method, tc.path, nil)
			req.Header.Set("Authorization", tc.auth)
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d", rec.Code)
			}
			if cc := rec.Header().Get("Cache-Control"); cc != "no-store" {
				t.Fatalf("expected Cache-Control=no-store on %s %s, got %q", tc.method, tc.path, cc)
			}
			if gotForwardedAuth != tc.wantForward {
				t.Fatalf("forwarded auth=%q want %q", gotForwardedAuth, tc.wantForward)
			}
		})
	}
}
