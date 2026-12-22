package gateway

import (
	"bytes"
	"context"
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
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

const (
	maxSearchProxyRequestBytes   = 1 << 20
	maxSearchProxyResponseBytes  = 8 << 20
	maxSearchIndexResponseBytes  = 64 << 10
	searchProxyTimeout           = 30 * time.Second
	searchIndexStatusTimeout     = 2 * time.Second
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

func newPublicSearchClient(env *runtime.Env, timeout time.Duration) (string, *http.Client, error) {
	rawURL := strings.TrimSpace(env.Config("PUBLIC_SEARCH_URL"))
	if rawURL == "" {
		return "", nil, nil
	}
	u, err := url.Parse(rawURL)
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" ||
		(u.Path != "" && u.Path != "/") ||
		(u.Scheme != "https" && !(transportsecurity.Plaintext() && u.Scheme == "http")) {
		return "", nil, errors.New("gateway：MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL 配置无效或生产环境未使用 HTTPS")
	}

	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConns = 64
	transport.MaxIdleConnsPerHost = 32
	transport.IdleConnTimeout = 90 * time.Second
	if u.Scheme == "https" {
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		if caPath := resolvePublicSearchCA(env); caPath != "" {
			pemBytes, err := os.ReadFile(caPath)
			if err != nil {
				return "", nil, fmt.Errorf("gateway：读取公共检索 CA 证书失败: %w", err)
			}
			if !roots.AppendCertsFromPEM(pemBytes) {
				return "", nil, errors.New("gateway：公共检索 CA 证书无效")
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
		Timeout:   timeout,
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	targetBase := strings.TrimRight(u.Scheme+"://"+u.Host, "/")
	return targetBase, client, nil
}

type publicSearchIndexReader struct {
	targetBase string
	client     *http.Client
}

func (r *publicSearchIndexReader) SearchIndexStatus(ctx context.Context) (*api.SearchIndexStatus, error) {
	if r == nil || r.client == nil || r.targetBase == "" {
		return nil, api.ErrNotWired
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, r.targetBase+"/v1/search/index-status", nil)
	if err != nil {
		return nil, err
	}
	if authz := api.ForwardedAuth(ctx); authz != "" {
		req.Header.Set("Authorization", authz)
	}
	req.Header.Set("Accept", "application/json")
	otel.GetTextMapPropagator().Inject(ctx, propagation.HeaderCarrier(req.Header))
	req.Header.Del(reqctx.Header)

	resp, err := r.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return nil, fmt.Errorf("%w: HTTP %d", api.ErrSearchIndexUnauthorized, resp.StatusCode)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("search index status HTTP %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxSearchIndexResponseBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > maxSearchIndexResponseBytes {
		return nil, errors.New("search index status response exceeds limit")
	}
	var out api.SearchIndexStatus
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

func newSearchIndexReader(env *runtime.Env) (api.SearchIndexReader, error) {
	targetBase, client, err := newPublicSearchClient(env, searchIndexStatusTimeout)
	if err != nil || client == nil {
		return nil, err
	}
	return &publicSearchIndexReader{targetBase: targetBase, client: client}, nil
}

func newPublicSearchProxy(env *runtime.Env) (http.Handler, error) {
	targetBase, client, err := newPublicSearchClient(env, searchProxyTimeout)
	if err != nil {
		return nil, err
	}
	if client == nil {
		if env.Log != nil {
			env.Log.Warn("gateway：未配置 MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL，公共检索代理未接入")
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			writeGatewayProblem(w, http.StatusServiceUnavailable, "search_unavailable")
		}), nil
	}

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
