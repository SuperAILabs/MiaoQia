package gateway

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/propagation"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/kernel/transportsecurity"
)

const (
	maxSearchProxyRequestBytes  = 1 << 20
	maxSearchProxyResponseBytes = 8 << 20
	searchProxyTimeout          = 30 * time.Second
)

var searchProxyCopiedResponseHeaders = []string{
	"Content-Type",
	"Cache-Control",
	"Retry-After",
	"X-Request-Id",
}

func writeGatewayProblem(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/problem+json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(struct {
		Type   string `json:"type"`
		Title  string `json:"title"`
		Status int    `json:"status"`
		Code   string `json:"code"`
	}{
		Type:   "https://errors.miaoqia.com/" + code,
		Title:  code,
		Status: status,
		Code:   code,
	})
}

func resolvePublicSearchCA(env *runtime.Env) string {
	for _, v := range []string{
		strings.TrimSpace(env.Config("PUBLIC_SEARCH_CA_FILE")),
		strings.TrimSpace(os.Getenv("MIAOQIA_INTERNAL_TLS_CA")),
		strings.TrimSpace(os.Getenv("MIAOQIA_GATEWAY_CA_FILE")),
	} {
		if v != "" {
			return v
		}
	}
	return ""
}

func newPublicSearchProxy(env *runtime.Env) (http.Handler, error) {
	rawURL := strings.TrimSpace(env.Config("PUBLIC_SEARCH_URL"))
	if rawURL == "" {
		if env.Log != nil {
			env.Log.Warn("gateway：未配置 MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL，公共检索代理未接入")
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			writeGatewayProblem(w, http.StatusServiceUnavailable, "search_unavailable")
		}), nil
	}
	u, err := url.Parse(rawURL)
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" ||
		(u.Path != "" && u.Path != "/") ||
		(u.Scheme != "https" && !(transportsecurity.Plaintext() && u.Scheme == "http")) {
		return nil, errors.New("gateway：MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL 配置无效或生产环境未使用 HTTPS")
	}

	transport := http.DefaultTransport.(*http.Transport).Clone()
	if u.Scheme == "https" {
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		if caPath := resolvePublicSearchCA(env); caPath != "" {
			pemBytes, err := os.ReadFile(caPath)
			if err != nil {
				return nil, fmt.Errorf("gateway：读取公共检索 CA 证书失败: %w", err)
			}
			if !roots.AppendCertsFromPEM(pemBytes) {
				return nil, errors.New("gateway：公共检索 CA 证书无效")
			}
		}
		// Never load OpenSearch or internal mTLS client certificates in api gateway role;
		// trust upstream public-search-api server TLS via CA verification only.
		transport.TLSClientConfig = &tls.Config{
			MinVersion: tls.VersionTLS13,
			RootCAs:    roots,
		}
	}

	client := &http.Client{
		Timeout:   searchProxyTimeout,
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	targetBase := strings.TrimRight(u.Scheme+"://"+u.Host, "/")

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || (r.URL.Path != "/v1/search" && r.URL.Path != "/v1/search/analytics") {
			writeGatewayProblem(w, http.StatusMethodNotAllowed, "method_not_allowed")
			return
		}
		if _, ok := reqctx.From(r.Context()); !ok {
			writeGatewayProblem(w, http.StatusUnauthorized, "unauthenticated")
			return
		}
		authz := strings.TrimSpace(r.Header.Get("Authorization"))
		if len(authz) <= len("Bearer ") || !strings.EqualFold(authz[:len("Bearer ")], "Bearer ") ||
			strings.TrimSpace(authz[len("Bearer "):]) == "" {
			writeGatewayProblem(w, http.StatusUnauthorized, "unauthenticated")
			return
		}

		r.Body = http.MaxBytesReader(w, r.Body, maxSearchProxyRequestBytes)
		body, err := io.ReadAll(r.Body)
		if err != nil {
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				writeGatewayProblem(w, http.StatusRequestEntityTooLarge, "request_too_large")
				return
			}
			writeGatewayProblem(w, http.StatusBadRequest, "invalid_request")
			return
		}

		upstreamURL := targetBase + r.URL.Path
		req, err := http.NewRequestWithContext(r.Context(), http.MethodPost, upstreamURL, bytes.NewReader(body))
		if err != nil {
			writeGatewayProblem(w, http.StatusBadGateway, "search_upstream_error")
			return
		}
		req.Header.Set("Authorization", authz)
		ct := strings.TrimSpace(r.Header.Get("Content-Type"))
		if ct == "" {
			ct = "application/json"
		}
		req.Header.Set("Content-Type", ct)
		if accept := strings.TrimSpace(r.Header.Get("Accept")); accept != "" {
			req.Header.Set("Accept", accept)
		}
		otel.GetTextMapPropagator().Inject(r.Context(), propagation.HeaderCarrier(req.Header))
		req.Header.Del(reqctx.Header)

		resp, err := client.Do(req)
		if err != nil {
			if env.Log != nil {
				env.Log.Warn("gateway：公共检索上游请求失败", "path", r.URL.Path, "error", err.Error())
			}
			writeGatewayProblem(w, http.StatusBadGateway, "search_upstream_error")
			return
		}
		defer resp.Body.Close()

		for _, key := range searchProxyCopiedResponseHeaders {
			if val := resp.Header.Get(key); val != "" {
				w.Header().Set(key, val)
			}
		}
		if w.Header().Get("Cache-Control") == "" {
			w.Header().Set("Cache-Control", "no-store")
		}
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, io.LimitReader(resp.Body, maxSearchProxyResponseBytes))
	}), nil
}
