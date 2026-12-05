package gateway

import (
	"crypto/tls"
	"encoding/json"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
)

func gatewayTestEnv(cfg map[string]string) *runtime.Env {
	return &runtime.Env{
		Config: func(k string) string {
			return cfg[k]
		},
	}
}

func gatewayTestCtx() reqctx.Context {
	return reqctx.Context{
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr-01", Kind: "user"},
	}
}

func TestPublicSearchProxyUnconfiguredReturns503(t *testing.T) {
	t.Setenv("MIAOQIA_ENV", "production")
	h, err := newPublicSearchProxy(gatewayTestEnv(map[string]string{}))
	if err != nil {
		t.Fatalf("unconfigured proxy returned startup error: %v", err)
	}
	for _, path := range []string{"/v1/search", "/v1/search/analytics"} {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{"query":{},"page_size":10}`))
		req = req.WithContext(reqctx.With(req.Context(), gatewayTestCtx()))
		req.Header.Set("Authorization", "Bearer tok-123")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if w.Code != http.StatusServiceUnavailable {
			t.Fatalf("%s: status=%d, want 503", path, w.Code)
		}
		if ct := w.Header().Get("Content-Type"); !strings.Contains(ct, "application/problem+json") {
			t.Fatalf("%s: content-type=%q, want problem+json", path, ct)
		}
		var problem map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &problem); err != nil || problem["code"] != "search_unavailable" {
			t.Fatalf("%s: unexpected problem payload: %s (%v)", path, w.Body.String(), err)
		}
	}
}

func TestPublicSearchProxyValidatesConfig(t *testing.T) {
	t.Setenv("MIAOQIA_ENV", "production")
	t.Setenv("MIAOQIA_INTERNAL_TLS_CERT", "")
	for _, bad := range []string{
		"http://127.0.0.1:8095",
		"https://127.0.0.1:8095/v1/search",
		"https://user:pass@127.0.0.1:8095",
		"https://127.0.0.1:8095?foo=bar",
		"not-a-url",
	} {
		if _, err := newPublicSearchProxy(gatewayTestEnv(map[string]string{"PUBLIC_SEARCH_URL": bad})); err == nil {
			t.Fatalf("expected startup error for invalid URL %q", bad)
		}
	}
	if _, err := newPublicSearchProxy(gatewayTestEnv(map[string]string{
		"PUBLIC_SEARCH_URL":     "https://127.0.0.1:8095",
		"PUBLIC_SEARCH_CA_FILE": "/nonexistent/ca.crt",
	})); err == nil {
		t.Fatal("expected startup error for unreadable CA file")
	}

	// Development plaintext mode allows http:// and proxy enforces 401/405.
	t.Setenv("MIAOQIA_ENV", "development")
	devUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"hits":[]}`))
	}))
	defer devUpstream.Close()
	devHandler, err := newPublicSearchProxy(gatewayTestEnv(map[string]string{
		"PUBLIC_SEARCH_URL": devUpstream.URL,
	}))
	if err != nil {
		t.Fatalf("development http:// URL failed: %v", err)
	}
	for _, tc := range []struct {
		name, method, path, auth string
		withCtx                  bool
		wantCode                 int
	}{
		{"wrong_method", http.MethodGet, "/v1/search", "Bearer tok", true, http.StatusMethodNotAllowed},
		{"wrong_path", http.MethodPost, "/v1/search/other", "Bearer tok", true, http.StatusMethodNotAllowed},
		{"missing_ctx", http.MethodPost, "/v1/search", "Bearer tok", false, http.StatusUnauthorized},
		{"missing_auth", http.MethodPost, "/v1/search", "", true, http.StatusUnauthorized},
		{"non_bearer_auth", http.MethodPost, "/v1/search", "Basic abc", true, http.StatusUnauthorized},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(`{}`))
		if tc.withCtx {
			req = req.WithContext(reqctx.With(req.Context(), gatewayTestCtx()))
		}
		if tc.auth != "" {
			req.Header.Set("Authorization", tc.auth)
		}
		w := httptest.NewRecorder()
		devHandler.ServeHTTP(w, req)
		if w.Code != tc.wantCode {
			t.Fatalf("%s: got status=%d want=%d", tc.name, w.Code, tc.wantCode)
		}
	}
}

func TestPublicSearchProxyHTTPSForwardsAuthStripsReqCtxAndAvoidsClientCert(t *testing.T) {
	t.Setenv("MIAOQIA_ENV", "production")
	var (
		gotPath     atomic.Value
		gotAuth     atomic.Value
		gotCtxHdr   atomic.Value
		gotBody     atomic.Value
		gotClientCA atomic.Bool
	)
	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS != nil && len(r.TLS.PeerCertificates) > 0 {
			gotClientCA.Store(true)
		}
		gotPath.Store(r.URL.Path)
		gotAuth.Store(r.Header.Get("Authorization"))
		gotCtxHdr.Store(r.Header.Get(reqctx.Header))
		raw, _ := io.ReadAll(r.Body)
		gotBody.Store(string(raw))
		if r.URL.Path == "/v1/search/analytics" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"type":"https://errors.miaoqia.com/invalid_query","status":400}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"hits":[],"total_hits":0}`))
	}))
	upstream.TLS = &tls.Config{
		ClientAuth: tls.RequestClientCert,
		MinVersion: tls.VersionTLS13,
	}
	upstream.StartTLS()
	defer upstream.Close()

	caFile := filepath.Join(t.TempDir(), "upstream-ca.crt")
	pemData := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: upstream.Certificate().Raw})
	if err := os.WriteFile(caFile, pemData, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MIAOQIA_INTERNAL_TLS_CA", caFile)

	h, err := newPublicSearchProxy(gatewayTestEnv(map[string]string{
		"PUBLIC_SEARCH_URL": upstream.URL,
	}))
	if err != nil {
		t.Fatalf("newPublicSearchProxy failed: %v", err)
	}

	// 1) POST /v1/search -> 200, Bearer forwarded, X-Miaoqia-Context stripped, zero client cert.
	req := httptest.NewRequest(http.MethodPost, "/v1/search?ignored=1", strings.NewReader(`{"query":{"text":"超声"},"page_size":5}`))
	req = req.WithContext(reqctx.With(req.Context(), gatewayTestCtx()))
	req.Header.Set("Authorization", "Bearer user-jwt-abc")
	req.Header.Set(reqctx.Header, "forged-internal-context")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusOK || strings.TrimSpace(w.Body.String()) != `{"hits":[],"total_hits":0}` {
		t.Fatalf("/v1/search unexpected response: code=%d body=%s", w.Code, w.Body.String())
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("missing Cache-Control: no-store, got %q", w.Header().Get("Cache-Control"))
	}
	if gotPath.Load() != "/v1/search" || gotAuth.Load() != "Bearer user-jwt-abc" || gotCtxHdr.Load() != "" {
		t.Fatalf("unexpected upstream headers/path: path=%v auth=%v ctx=%v", gotPath.Load(), gotAuth.Load(), gotCtxHdr.Load())
	}
	if gotBody.Load() != `{"query":{"text":"超声"},"page_size":5}` {
		t.Fatalf("unexpected upstream body: %v", gotBody.Load())
	}
	if gotClientCA.Load() {
		t.Fatal("proxy presented a client certificate to upstream public-search-api")
	}

	// 2) POST /v1/search/analytics passes through upstream 400 status + body.
	req2 := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{}}`))
	req2 = req2.WithContext(reqctx.With(req2.Context(), gatewayTestCtx()))
	req2.Header.Set("Authorization", "Bearer user-jwt-abc")
	w2 := httptest.NewRecorder()
	h.ServeHTTP(w2, req2)
	if w2.Code != http.StatusBadRequest || !strings.Contains(w2.Body.String(), "invalid_query") {
		t.Fatalf("/v1/search/analytics unexpected response: code=%d body=%s", w2.Code, w2.Body.String())
	}

	// 3) Oversized body (> 1 MiB) -> 413 Problem JSON.
	oversized := strings.Repeat("a", maxSearchProxyRequestBytes+10)
	req3 := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(oversized))
	req3 = req3.WithContext(reqctx.With(req3.Context(), gatewayTestCtx()))
	req3.Header.Set("Authorization", "Bearer user-jwt-abc")
	w3 := httptest.NewRecorder()
	h.ServeHTTP(w3, req3)
	if w3.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized request: code=%d, want 413", w3.Code)
	}

	// 4) Unreachable upstream -> 502 Problem JSON.
	upstream.Close()
	req4 := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{},"page_size":5}`))
	req4 = req4.WithContext(reqctx.With(req4.Context(), gatewayTestCtx()))
	req4.Header.Set("Authorization", "Bearer user-jwt-abc")
	w4 := httptest.NewRecorder()
	h.ServeHTTP(w4, req4)
	if w4.Code != http.StatusBadGateway {
		t.Fatalf("closed upstream: code=%d, want 502", w4.Code)
	}
}
