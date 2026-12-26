package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/big"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-faster/jx"
	"github.com/superailabs/miaoqia/services/contracts"
	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/internal/testissuer"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/binding"
	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/kernel/transportsecurity"
	"github.com/superailabs/miaoqia/services/subsystems/search"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	testPublicTenant   = "tnt_01ARZ3NDEKTSV4RRFFQ69G5FAV"
	testPublicNotice   = "ntc_01ARZ3NDEKTSV4RRFFQ69G5FAV"
	testPublicFact     = "pp_01ARZ3NDEKTSV4RRFFQ69G5FAV"
	testPublicChunk    = testPublicNotice + "~00"
	testPublicSnapshot = "snp_01ARZ3NDEKTSV4RRFFQ69G5FAV"
	testPublicOrg      = "org_01ARZ3NDEKTSV4RRFFQ69G5FAV"
	testPublicUSCC     = "91000000000000000K"
	testPublicSubject  = "public-search-test-user"
	testGeneration     = "00000000000000000000000000000001"
)

var testSearchLog = slog.New(slog.NewTextHandler(io.Discard, nil))

func configureSearchTest(t *testing.T) {
	t.Helper()
	t.Setenv("MIAOQIA_ENV", "production")
	t.Setenv("MIAOQIA_DEPLOY_DIR", filepath.Join("..", "..", "..", "deploy"))
	t.Setenv(publicSearchPrefix+"NAMESPACE", "test")
	t.Setenv("MIAOQIA_BINDING_IDENTITY", "local")
	t.Setenv("MIAOQIA_SEARCH_DB_DSN", "postgres://sea_app@127.0.0.1:1/sea?sslmode=disable")
}

type searchTLSFixture struct {
	t   *testing.T
	dir string
}

func newSearchTLS(t *testing.T) searchTLSFixture {
	t.Helper()
	dir := t.TempDir()
	runSearchCertTool(t, "bash", filepath.Join("..", "..", "..", "tools", "dev", "m0_test_certificates.sh"), dir)
	return searchTLSFixture{t, dir}
}

func runSearchCertTool(t *testing.T, name string, args ...string) {
	t.Helper()
	if out, err := exec.Command(name, args...).CombinedOutput(); err != nil {
		t.Fatalf("%s: %v: %s", name, err, out)
	}
}

func (f searchTLSFixture) peer(name string) (string, string) {
	f.t.Helper()
	base := filepath.Join(f.dir, name)
	if err := os.WriteFile(base+".ext", []byte("subjectAltName=DNS:localhost,IP:127.0.0.1,URI:spiffe://miaoqia/service/"+name+
		"\nextendedKeyUsage=clientAuth,serverAuth\n"), 0600); err != nil {
		f.t.Fatal(err)
	}
	runSearchCertTool(f.t, "openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
		"-nodes", "-keyout", base+".key", "-out", base+".csr", "-subj", "/CN="+name)
	runSearchCertTool(f.t, "openssl", "x509", "-req", "-in", base+".csr", "-CA", filepath.Join(f.dir, "ca.crt"),
		"-CAkey", filepath.Join(f.dir, "ca.key"), "-CAcreateserial", "-out", base+".crt", "-days", "1", "-extfile", base+".ext")
	return base + ".crt", base + ".key"
}

func (f searchTLSFixture) configure(prefix, peer string) {
	f.t.Helper()
	cert, key := f.peer(peer)
	f.t.Setenv(prefix+"_CA", filepath.Join(f.dir, "ca.crt"))
	f.t.Setenv(prefix+"_CERT", cert)
	f.t.Setenv(prefix+"_KEY", key)
}

func (f searchTLSFixture) server(peer, clientPeer string, handler http.Handler) *httptest.Server {
	f.t.Helper()
	certPath, keyPath := f.peer(peer)
	cert, err := tls.LoadX509KeyPair(certPath, keyPath)
	if err != nil {
		f.t.Fatal(err)
	}
	roots, err := transportsecurity.Roots(filepath.Join(f.dir, "ca.crt"))
	if err != nil {
		f.t.Fatal(err)
	}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ids := r.TLS.PeerCertificates[0].URIs
		if len(r.TLS.VerifiedChains) == 0 || len(ids) != 1 || ids[0].String() != "spiffe://miaoqia/service/"+clientPeer {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		handler.ServeHTTP(w, r)
	}))
	server.TLS = &tls.Config{
		MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{cert},
		ClientCAs: roots, ClientAuth: tls.RequireAndVerifyClientCert,
	}
	server.StartTLS()
	f.t.Cleanup(server.Close)
	return server
}

func replySearchJSON(w http.ResponseWriter, body any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(body)
}

func checkSearchFixtureContext(t *testing.T, ctx context.Context) {
	t.Helper()
	rc, ok := reqctx.From(ctx)
	if !ok || rc != (reqctx.Context{
		Tenant: testPublicTenant, Cell: "cell-01", Purpose: "interactive",
		Principal: reqctx.Principal{ID: testPublicSubject, Kind: "user"},
	}) {
		t.Errorf("outbound reqctx = %+v", rc)
	}
}

func searchRouteFixture(t *testing.T, refs []searchapi.PublicRef, queries *atomic.Int64) http.Handler {
	t.Helper()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/mq-public-test-current/_alias/mq-public-test-current":
			_, _ = io.WriteString(w, `{"mq-public-test-`+testGeneration+`":{"aliases":{"mq-public-test-current":{"filter":{"match_all":{"_name":"`+testGeneration+`:1795068000000"}}}}}}`)
		case "/mq-public-test-" + testGeneration + "/_search/point_in_time":
			replySearchJSON(w, map[string]string{"pit_id": "search-pit"})
		case "/_search/point_in_time":
			if r.Method != http.MethodDelete {
				t.Errorf("unexpected method %s on /_search/point_in_time", r.Method)
				w.WriteHeader(http.StatusMethodNotAllowed)
				return
			}
			replySearchJSON(w, map[string]any{"succeeded": true, "num_freed": 1})
		case "/_search", "/mq-public-test-" + testGeneration + "/_search":
			queries.Add(1)
			var body struct {
				Source []string `json:"_source"`
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Source) != 1 || body.Source[0] != "ref" {
				t.Error("OpenSearch should receive _source=[ref]")
			}
			hits := make([]any, 0, len(refs))
			for _, ref := range refs {
				identity, _ := json.Marshal([]string{string(ref.Kind), ref.Domain, ref.ID})
				key := sha256.Sum256(identity)
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": ref, "text": "index-only-private-term", "title": "index-private-title"},
					"sort":    []any{1, hex.EncodeToString(key[:])},
				})
			}
			replySearchJSON(w, map[string]any{"hits": map[string]any{"hits": hits}})
		default:
			t.Errorf("unexpected OpenSearch call %s", r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	})
}

func TestPublicSearchAuthenticatedRoute(t *testing.T) {
	configureSearchTest(t)
	certs := newSearchTLS(t)
	certs.configure("MIAOQIA_INTERNAL_TLS", "platform-public-search-api")
	certs.configure(publicSearchPrefix+"OPENSEARCH_TLS", "public-index-reader")
	t.Setenv("MIAOQIA_INTERNAL_ALLOWED_PEERS", "spiffe://miaoqia/service/platform-public-search-api")
	t.Setenv(publicSearchPrefix+"CURSOR_KEY", base64.StdEncoding.EncodeToString(make([]byte, 32)))
	t.Setenv(publicSearchPrefix+"DISCOVERY_SOURCES", `["synthetic"]`)

	issuer := testissuer.New(t)
	t.Setenv("MIAOQIA_GATEWAY_ISSUER", issuer.Server.URL)
	t.Setenv("MIAOQIA_GATEWAY_AUDIENCE", "miaoqia-api")
	token := issuer.Token(t, testPublicSubject, testPublicTenant, "cell-01", false)
	var membershipRemoved atomic.Bool
	identity := certs.server("platform-api", "platform-public-search-api", binding.InternalServer("identity", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		checkSearchFixtureContext(t, r.Context())
		if r.URL.Path == "/internal/v1/authz:check" {
			replySearchJSON(w, map[string]any{"allowed": !membershipRemoved.Load()})
			return
		}
		if r.URL.Path != "/internal/v1/identity/session" {
			t.Errorf("unexpected identity route: %s", r.URL.Path)
		}
		state := "active"
		if membershipRemoved.Load() {
			state = "removed"
		}
		replySearchJSON(w, map[string]any{
			"tenant": testPublicTenant, "cell": "cell-01", "subject": testPublicSubject, "roles": []string{},
			"state": state, "tenant_version": 1, "member_version": 1,
		})
	})))
	t.Setenv(publicSearchPrefix+"IDENTITY_URL", identity.URL+"/internal")

	var ownerMode atomic.Value
	ownerMode.Store("allowed")
	var callsMu sync.Mutex
	calls := make(map[string][]int64)
	read := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/v1/data/capabilities" {
			rc, ok := reqctx.From(r.Context())
			if !ok || rc.Principal.Kind != "service" || rc.Principal.ID != "svc:"+publicSearchAPI || rc.Purpose != "monitoring" {
				t.Errorf("capabilities outbound reqctx = %+v (ok=%v)", rc, ok)
			}
		} else {
			checkSearchFixtureContext(t, r.Context())
		}
		switch r.URL.Path {
		case "/internal/v1/data/capabilities":
			if ownerMode.Load() == "unexpected-peer" {
				t.Error("untrusted data-api received an authenticated request")
			}
			replySearchJSON(w, map[string]any{
				"generated_at": "2026-12-01T00:00:00Z",
				"sources": map[string]any{
					"configured_active":      1,
					"staged":                 0,
					"deferred_access_review": 0,
					"decommissioned":         0,
					"fetch_succeeded_7d":     1,
					"notices_produced_7d":    1,
					"currently_healthy":      1,
					"degraded":               0,
					"unavailable":            0,
					"revoked":                0,
					"health_status":          "ok",
				},
				"coverage": map[string]any{
					"total_notices":  1,
					"total_projects": 1,
					"by_track":       []any{},
					"by_province":    []any{},
					"fill_rates":     map[string]float64{},
				},
			})
			return
		case "/internal/v1/data/get-notice-chunk":
			readSearchChunk(t, w, r, ownerMode.Load().(string))
			return
		case "/internal/v1/data/get-public-organization":
			readSearchOrganization(t, w, r, ownerMode.Load().(string))
			return
		case "/internal/v1/data/get-facts-batch":
			var req struct {
				Basis struct {
					View   string `json:"view"`
					Cutoff any    `json:"recorded_cutoff"`
				} `json:"basis"`
				Items []struct {
					FactID  string `json:"fact_id"`
					Version int64  `json:"version"`
				} `json:"items"`
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Basis.View != "current" || req.Basis.Cutoff != nil || len(req.Items) == 0 {
				t.Errorf("unexpected get-facts-batch request: %v %+v", err, req)
			}
			mode := ownerMode.Load().(string)
			switch mode {
			case "revoked":
				w.Header().Set("Content-Type", "application/problem+json")
				w.WriteHeader(http.StatusForbidden)
				_, _ = io.WriteString(w, `{"title":"request rejected","status":403}`)
				return
			case "unavailable":
				w.Header().Set("Content-Type", "application/problem+json")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = io.WriteString(w, `{"title":"unavailable","status":503}`)
				return
			case "null":
				replySearchJSON(w, map[string]any{
					"basis": map[string]any{"view": "current", "recorded_cutoff": nil},
					"items": []any{},
				})
				return
			case "unexpected-peer":
				t.Error("untrusted data-api received an authenticated request")
			}
			tags := []string{"public:synthetic"}
			if mode == "private" {
				tags = []string{"restricted:synthetic"}
			}
			if mode == "outside-discovery" {
				tags = []string{"public:synthetic", "public:unapproved-source"}
			}
			items := make([]map[string]any, 0, len(req.Items))
			for _, it := range req.Items {
				callsMu.Lock()
				calls[it.FactID] = append(calls[it.FactID], it.Version)
				callsMu.Unlock()
				if mode == "stale" && it.FactID == testPublicNotice {
					continue
				}
				items = append(items, map[string]any{
					"id": it.FactID, "version": it.Version, "classification": "public", "info_domain": "INF-PROC",
					"title": map[string]string{"value": "合成安徽工程公告"}, "rights_tags": tags,
					"location": map[string]string{"code": "340000"}, "notice_type": "award",
					"notice_code": map[string]string{"value": "AH-001"}, "project_code": map[string]string{"value": "AH-002"},
					"published_at": map[string]string{"value": "2026-11-19T00:00:00Z"},
				})
			}
			replySearchJSON(w, map[string]any{
				"basis": map[string]any{"view": "current", "recorded_cutoff": nil},
				"items": items,
			})
			return
		}
		var request struct {
			ID      string `json:"fact_id"`
			Version *int64 `json:"version"`
			Basis   struct {
				View   string `json:"view"`
				Cutoff any    `json:"recorded_cutoff"`
			} `json:"basis"`
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil || request.Basis.View != "current" ||
			request.Basis.Cutoff != nil || r.URL.Path != "/internal/v1/data/get-fact" ||
			(request.ID != testPublicNotice && request.ID != testPublicFact) {
			t.Errorf("unexpected data-api request: %v %s %+v", err, r.URL.Path, request)
		}
		version := int64(0)
		if request.Version != nil {
			version = *request.Version
		}
		callsMu.Lock()
		calls[request.ID] = append(calls[request.ID], version)
		callsMu.Unlock()
		switch mode := ownerMode.Load(); mode {
		case "revoked":
			if version == 0 {
				w.Header().Set("Content-Type", "application/problem+json")
				w.WriteHeader(http.StatusForbidden)
				_, _ = io.WriteString(w, `{"title":"request rejected","status":403}`)
				return
			}
		case "unavailable":
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = io.WriteString(w, `{"title":"unavailable","status":503}`)
			return
		case "null":
			replySearchJSON(w, nil)
			return
		case "unexpected-peer":
			t.Error("untrusted data-api received an authenticated request")
		}
		returnedVersion := int64(1)
		if ownerMode.Load() == "stale" && version == 0 && request.ID == testPublicNotice {
			returnedVersion = 2
		}
		tags := []string{"public:synthetic"}
		if ownerMode.Load() == "private" {
			tags = []string{"restricted:synthetic"}
		}
		if ownerMode.Load() == "outside-discovery" {
			tags = []string{"public:synthetic", "public:unapproved-source"}
		}
		replySearchJSON(w, map[string]any{
			"basis": map[string]any{"view": "current", "recorded_cutoff": nil},
			"fact": map[string]any{
				"id": request.ID, "version": returnedVersion, "classification": "public", "info_domain": "INF-PROC",
				"title": map[string]string{"value": "合成安徽工程公告"}, "rights_tags": tags,
				"location": map[string]string{"code": "340000"}, "notice_type": "award",
				"notice_code": map[string]string{"value": "AH-001"}, "project_code": map[string]string{"value": "AH-002"},
				"published_at": map[string]string{"value": "2026-11-19T00:00:00Z"},
			},
		})
	})
	owner := certs.server("data-api", "platform-public-search-api", binding.InternalServer("data-api", read))
	t.Setenv(publicSearchPrefix+"DATA_API_URL", owner.URL)
	refs := []searchapi.PublicRef{
		{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"},
		{Kind: searchapi.PublicFact, Domain: "INF-PROC", ID: testPublicFact, Version: "1"},
		{Kind: searchapi.PublicChunk, Domain: "INF-PROC", ID: testPublicChunk, Version: "1"},
		{Kind: searchapi.PublicEntity, Domain: "INF-ORG", ID: testPublicOrg, Version: "1"},
	}
	var queries atomic.Int64
	index := certs.server("mock-opensearch", "public-index-reader", searchRouteFixture(t, refs, &queries))
	t.Setenv(publicSearchPrefix+"OPENSEARCH_URL", index.URL)

	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	buildHandler := func() http.Handler {
		t.Helper()
		modules, envs, closeAll, err := assemble(ctx, testSearchLog, publicSearchAPI, nil)
		t.Cleanup(closeAll)
		if err != nil {
			t.Fatal(err)
		}
		if len(modules) != 1 || envs[0].DB != nil || envs[0].Cell != "" || envs[0].DataScope != "public" {
			t.Fatalf("unexpected public API modules and storage: %v", len(modules))
		}
		if _, ok := runtime.Lookup[searchapi.Percolator](envs[0].Bindings, searchapi.PercolatorBinding); ok {
			t.Fatal("public API loaded Cell percolation")
		}
		public, internal, err := apiHandlers(ctx, modules, envs, false)
		if err != nil {
			t.Fatal(err)
		}
		w := httptest.NewRecorder()
		internal.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/v1/search", nil))
		if w.Code != http.StatusNotFound {
			t.Fatal("public search leaked onto the internal mux")
		}
		return public
	}
	handler := buildHandler()
	call := func(handler http.Handler, bearer, payload string) *httptest.ResponseRecorder {
		t.Helper()
		r := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(payload))
		r.Header.Set("Content-Type", "application/json")
		if bearer != "" {
			r.Header.Set("Authorization", "Bearer "+bearer)
		}
		r.Header.Set(reqctx.Header, reqctx.Encode(reqctx.Context{
			Tenant: "forged-tenant", Cell: "cell-99", Purpose: "monitoring", Principal: reqctx.Principal{ID: "svc:detection", Kind: "service"},
		}))
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		return w
	}

	valid := `{"group_by":"none","query":{"text":"安徽工程","region":"340000","from":"2026-11-19T00:00:00Z","before":"2026-11-20T00:00:00Z"},"page_size":10}`
	invalid := `{"query":{},"page_size":10,"tenant":"forged-tenant"}`
	expectSearchStatus(t, call(handler, "", valid), http.StatusUnauthorized, "unauthenticated")
	expectSearchStatus(t, call(handler, token+"tampered", valid), http.StatusUnauthorized, "unauthenticated")
	noTenant := issuer.Token(t, testPublicSubject, "", "", false)
	expectSearchStatus(t, call(handler, noTenant, valid), http.StatusForbidden, "search_denied")
	membershipRemoved.Store(true)
	expectSearchStatus(t, call(handler, token, valid), http.StatusForbidden, "invalid_tenant_context")
	membershipRemoved.Store(false)
	for _, body := range []string{invalid, `{"query":null,"page_size":1}`, `{"query":{},"page_size":"1"}`,
		`{"query":{},"page_size":1} {}`, `{"query":{},"page_size":0}`, `{"query":{"principal":"svc:detection"},"page_size":1}`} {
		expectSearchStatus(t, call(handler, token, body), http.StatusBadRequest, "invalid_search_request")
	}
	if queries.Load() != 0 {
		t.Fatal("rejected requests reached the index")
	}
	w := call(handler, token, valid)
	assertSearchHits(t, w, testPublicNotice, testPublicFact)
	callsMu.Lock()
	for _, id := range []string{testPublicNotice, testPublicFact} {
		values := calls[id]
		if len(values) != 1 || values[0] != 1 {
			t.Errorf("%s owner batch reads = %v, want [1]", id, values)
		}
	}
	callsMu.Unlock()

	assertSearchHits(t, call(handler, token, `{"query":{"text":"index-only-private-term"},"page_size":10}`))
	assertSearchHits(t, call(handler, token, `{"query":{"identifier":"index-only-code"},"page_size":10}`))
	assertSearchHits(t, call(handler, token, `{"query":{"identifier":"AH-001","kind":"notice"},"page_size":10}`), testPublicNotice)
	chunkQuery := `{"query":{"text":"证据片段","kind":"chunk","identifier":"AH-001","region":"340000","notice_type":"award"},"page_size":10}`
	chunk := call(handler, token, chunkQuery)
	var chunkPage searchapi.PublicSearchPage
	if err := json.Unmarshal(chunk.Body.Bytes(), &chunkPage); err != nil || chunk.Code != http.StatusOK || len(chunkPage.Hits) != 1 {
		t.Fatalf("chunk response (%d): %s", chunk.Code, chunk.Body)
	}
	hit := chunkPage.Hits[0]
	if hit.Ref.ID != testPublicChunk || hit.SnapshotRef != testPublicSnapshot || hit.Text != "证据片段" ||
		hit.Locator == nil || hit.Locator.Block != 1 || hit.Locator.CharStart != 2 || hit.Locator.CharEnd != 6 ||
		strings.Contains(chunk.Body.String(), "index-") {
		t.Fatalf("unexpected confirmed chunk: %+v", hit)
	}
	orgQuery := `{"query":{"text":"登记企业","identifier":"` + testPublicUSCC + `","kind":"entity","domain":"INF-ORG"},"page_size":10}`
	org := call(handler, token, orgQuery)
	var orgPage searchapi.PublicSearchPage
	if err := json.Unmarshal(org.Body.Bytes(), &orgPage); err != nil || org.Code != http.StatusOK || len(orgPage.Hits) != 1 ||
		orgPage.Hits[0] != (searchapi.PublicHit{Ref: refs[3], Title: "合成登记企业"}) || strings.Contains(org.Body.String(), "index-") {
		t.Fatalf("unexpected organization response (%d): %s", org.Code, org.Body)
	}
	// Case-insensitive identifier & single-token text parity on entity and chunk.
	for _, tc := range []struct {
		payload string
		wantID  string
	}{
		{`{"query":{"identifier":"` + strings.ToLower(testPublicUSCC) + `","kind":"entity","domain":"INF-ORG"},"page_size":10}`, testPublicOrg},
		{`{"query":{"text":"` + strings.ToLower(testPublicUSCC) + `","kind":"entity","domain":"INF-ORG"},"page_size":10}`, testPublicOrg},
		{`{"query":{"text":"ah-001","kind":"chunk","region":"340000"},"page_size":10}`, testPublicChunk},
		{`{"query":{"identifier":"ah-001","kind":"chunk","region":"340000"},"page_size":10}`, testPublicChunk},
	} {
		resp := call(handler, token, tc.payload)
		var p searchapi.PublicSearchPage
		if err := json.Unmarshal(resp.Body.Bytes(), &p); err != nil || resp.Code != http.StatusOK || len(p.Hits) != 1 || p.Hits[0].Ref.ID != tc.wantID {
			t.Fatalf("parity query %s failed (%d): %s", tc.payload, resp.Code, resp.Body)
		}
	}
	ownerMode.Store("stale")
	assertSearchHits(t, call(handler, token, valid), testPublicFact)
	assertSearchHits(t, call(handler, token, chunkQuery))
	assertSearchHits(t, call(handler, token, orgQuery))
	ownerMode.Store("null")
	assertSearchHits(t, call(handler, token, valid))
	ownerMode.Store("private")
	assertSearchHits(t, call(handler, token, valid))
	ownerMode.Store("outside-discovery")
	assertSearchHits(t, call(handler, token, valid))
	assertSearchHits(t, call(handler, token, chunkQuery))
	assertSearchHits(t, call(handler, token, orgQuery))
	ownerMode.Store("revoked")
	expectSearchStatus(t, call(handler, token, valid), http.StatusForbidden, "search_denied")
	expectSearchStatus(t, call(handler, token, chunkQuery), http.StatusForbidden, "search_denied")
	expectSearchStatus(t, call(handler, token, orgQuery), http.StatusForbidden, "search_denied")
	ownerMode.Store("invalid-chunk")
	expectSearchStatus(t, call(handler, token, chunkQuery), http.StatusServiceUnavailable, "search_unavailable")
	ownerMode.Store("unavailable")
	expectSearchStatus(t, call(handler, token, valid), http.StatusServiceUnavailable, "search_unavailable")
	ownerMode.Store("allowed")

	wrongOwner := certs.server("incorrect-data-owner", "platform-public-search-api", read)
	t.Setenv(publicSearchPrefix+"DATA_API_URL", wrongOwner.URL)
	ownerMode.Store("unexpected-peer")
	expectSearchStatus(t, call(buildHandler(), token, valid), http.StatusServiceUnavailable, "search_unavailable")
	ownerMode.Store("allowed")
	t.Setenv(publicSearchPrefix+"DATA_API_URL", owner.URL)
	for _, configKey := range []string{"DATA_API_URL", "DISCOVERY_SOURCES"} {
		t.Run("missing_"+configKey, func(t *testing.T) {
			t.Setenv(publicSearchPrefix+configKey, "")
			_, _, closeAll, err := assemble(ctx, testSearchLog, publicSearchAPI, nil)
			defer closeAll()
			if err == nil {
				t.Fatalf("missing %s allowed public search startup", configKey)
			}
		})
	}
}

func readSearchOrganization(t *testing.T, w http.ResponseWriter, r *http.Request, mode string) {
	t.Helper()
	var request struct {
		OrgID   string `json:"org_id"`
		Version int    `json:"version"`
	}
	if err := decodeStrictJSON(r.Body, &request); err != nil || request.OrgID != testPublicOrg || request.Version != 1 {
		t.Errorf("unexpected organization request: %+v %v", request, err)
	}
	tags := []string{"public:synthetic"}
	switch mode {
	case "stale", "null", "private":
		replySearchJSON(w, nil)
		return
	case "outside-discovery":
		tags = []string{"public:unapproved-source"}
	case "revoked", "unavailable":
		status := http.StatusForbidden
		if mode == "unavailable" {
			status = http.StatusServiceUnavailable
		}
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(map[string]any{"title": "test error", "status": status})
		return
	}
	replySearchJSON(w, map[string]any{
		"org_id": request.OrgID, "version": request.Version, "name": "合成登记企业", "uscc": testPublicUSCC, "rights_tags": tags,
	})
}

func readSearchChunk(t *testing.T, w http.ResponseWriter, r *http.Request, mode string) {
	t.Helper()
	var request struct {
		FactID  string `json:"fact_id"`
		Version int    `json:"version"`
		Ordinal int    `json:"ordinal"`
	}
	if err := decodeStrictJSON(r.Body, &request); err != nil || request.FactID != testPublicNotice || request.Version != 1 || request.Ordinal != 0 {
		t.Errorf("unexpected chunk request: %+v %v", request, err)
	}
	tags, end := []string{"public:synthetic"}, 6
	switch mode {
	case "stale", "null", "private":
		replySearchJSON(w, nil)
		return
	case "outside-discovery":
		tags = []string{"public:unapproved-source"}
	case "invalid-chunk":
		end++
	case "revoked", "unavailable":
		status := http.StatusForbidden
		if mode == "unavailable" {
			status = http.StatusServiceUnavailable
		}
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(map[string]any{"title": "test error", "status": status})
		return
	}
	replySearchJSON(w, map[string]any{
		"fact_id": request.FactID, "version": request.Version, "ordinal": request.Ordinal,
		"snapshot_ref": testPublicSnapshot, "locator": map[string]int{"block": 1, "char_start": 2, "char_end": end},
		"text": "证据片段", "rights_tags": tags,
		"metadata": map[string]any{"identifiers": []string{testPublicNotice, "AH-001"}, "region": "340000", "notice_type": "award"},
	})
}

func expectSearchStatus(t *testing.T, w *httptest.ResponseRecorder, status int, code string) {
	t.Helper()
	if w.Code != status || w.Header().Get("Content-Type") != "application/problem+json" ||
		!strings.Contains(w.Body.String(), `"code":"`+code+`"`) || strings.Contains(w.Body.String(), "index-private") {
		t.Fatalf("status=%d body=%s, want %d %s", w.Code, w.Body, status, code)
	}
}

func assertSearchHits(t *testing.T, w *httptest.ResponseRecorder, ids ...string) {
	t.Helper()
	var page searchapi.PublicSearchPage
	if err := json.Unmarshal(w.Body.Bytes(), &page); err != nil || w.Code != http.StatusOK ||
		w.Header().Get("Cache-Control") != "no-store" || page.Hits == nil || page.IndexedAt.IsZero() ||
		len(page.Hits) != len(ids) || page.NextCursor != "" {
		t.Fatalf("unexpected search response (%d): %s", w.Code, w.Body)
	}
	for i, hit := range page.Hits {
		if hit.Ref.ID != ids[i] || hit.Title != "合成安徽工程公告" || hit.Summary == nil ||
			hit.Summary.NoticeType != "award" || hit.Summary.Region != "340000" {
			t.Fatalf("unexpected authority result: %+v", hit)
		}
	}
	if strings.Contains(w.Body.String(), "index-") {
		t.Fatalf("search leaked index text: %s", w.Body)
	}
}

func TestPublicSearchAuthorityRichMetadataAndDecoder(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	discovery := map[string]bool{"public:synthetic": true}
	rawFact := `{
		"id": "` + testPublicNotice + `",
		"version": 1,
		"classification": "public",
		"info_domain": "INF-PROC",
		"rights_tags": ["public:synthetic"],
		"title": {"value": "衡阳市中心医院智慧医疗弱电系统招标公告"},
		"notice_code": {"value": "HY-2026-001"},
		"project_code": {"value": "PRJ-2026-888"},
		"approval_code": {"value": "2601-430400-04-01-123456"},
		"location": {"code": "430406"},
		"notice_type": "award",
		"procurement_category": "services",
		"method": "open_tender",
		"trading_system": "government_procurement",
		"buyer": {"name_raw": "衡阳市中心医院", "uscc": "12430400445339123X"},
		"agency": {"name_raw": "湖南测试招标代理有限公司", "uscc": "91430400MA4L00001A"},
		"project_owner": {"name_raw": "衡阳市卫健建设中心"},
		"funding_source": {"value": "市级财政资金"},
		"budget": {"value": "2500000.00", "currency": "CNY"},
		"subject_categories": [{"category": {"code": "education_research"}}],
		"published_at": {"value": "2026-11-20T08:00:00Z"},
		"lots": [{
			"items": [{"categories": [{"code": "security_weak_current"}]}],
			"deadlines": [{"type": "bid_submission", "at": {"value": "2026-12-10T01:30:00Z"}}],
			"bid_results": [{
				"stage": "award",
				"is_winner": true,
				"price_kind": "total",
				"price": {"value": "2380000.50", "currency": "CNY"},
				"bidder": {"name_raw": "中软国际科技服务有限公司", "uscc": "91110108700000001B"}
			}]
		}]
	}`
	var fields publicFactFields
	if err := json.Unmarshal([]byte(rawFact), &fields); err != nil {
		t.Fatal(err)
	}
	minB, maxB := 2000000.0, 3000000.0
	minA, maxA := 2300000.0, 2400000.0
	ddlFrom := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	ddlBefore := time.Date(2026, 12, 20, 0, 0, 0, 0, time.UTC)
	fullQuery := searchapi.PublicQuery{
		Text:                "智慧医疗",
		Identifier:          "91110108700000001B",
		Region:              "430000", // province matches district 430406
		NoticeType:          "award",
		ProcurementCategory: "services",
		Category:            "security_weak_current",
		Method:              "open_tender",
		TradingSystem:       "government_procurement",
		Buyer:               "中心医院",
		Agency:              "测试招标代理",
		ProjectOwner:        "卫健建设",
		Winner:              "中软国际",
		FundingSource:       "财政",
		MinBudgetCNY:        &minB,
		MaxBudgetCNY:        &maxB,
		MinAwardCNY:         &minA,
		MaxAwardCNY:         &maxA,
		DeadlineFrom:        &ddlFrom,
		DeadlineBefore:      &ddlBefore,
	}
	if !fields.matches(fullQuery, ref, discovery) {
		t.Fatal("expected full cleaned metadata query to match authoritative fact")
	}
	// Approval code and city-level region must match; mismatched province/category/budget/winner must reject.
	byApproval := searchapi.PublicQuery{Identifier: "2601-430400-04-01-123456", Region: "430400"}
	if !fields.matches(byApproval, ref, discovery) {
		t.Fatal("expected approval_code and city region to match")
	}
	tooHigh := 2600000.0
	for name, mismatch := range map[string]searchapi.PublicQuery{
		"wrong province":    {Region: "340000"},
		"wrong category":    {Category: "vehicles_fuel"},
		"wrong buyer":       {Buyer: "协和医院"},
		"wrong winner":      {Winner: "华为"},
		"budget above fact": {MinBudgetCNY: &tooHigh},
		"award above fact":  {MinAwardCNY: &tooHigh},
	} {
		if fields.matches(mismatch, ref, discovery) {
			t.Fatalf("%s unexpectedly matched authoritative fact", name)
		}
	}

	// decodePublicMutationPage accepts rich metadata on active notices and rejects metadata on withdrawn tombstones.
	goodPayload := `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"1"},"revision":1,"withdrawn":false,"source_ids":["synthetic"],"identifiers":["` + testPublicNotice + `"],"region":"430406","notice_type":"award","procurement_category":"services","categories":["security_weak_current"],"method":"open_tender","trading_system":"government_procurement","buyer":"衡阳市中心医院","winners":["中软国际科技服务有限公司"],"budget_cny":2500000,"award_amount_cny":2380000.5,"bid_submission_at":"2026-12-10T01:30:00Z","title":"标题"}]}`
	page, err := decodePublicMutationPage(strings.NewReader(goodPayload), "")
	if err != nil || len(page.Mutations) != 1 || page.Mutations[0].Buyer != "衡阳市中心医院" || page.Mutations[0].BudgetCNY == nil || *page.Mutations[0].BudgetCNY != 2500000 || len(page.Mutations[0].SourceIDs) != 1 {
		t.Fatalf("decode rich metadata mutation: page=%+v err=%v", page, err)
	}
	missingSource := `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicNotice + `"],"title":"标题"}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(missingSource), ""); err == nil {
		t.Fatal("active mutation missing source_ids was accepted")
	}
	withdrawnSource := `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"1"},"revision":2,"withdrawn":true,"source_ids":["synthetic"]}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(withdrawnSource), ""); err == nil {
		t.Fatal("withdrawn tombstone with source_ids was accepted")
	}
	leakedTombstone := `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"1"},"revision":2,"withdrawn":true,"buyer":"leaked"}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(leakedTombstone), ""); err == nil {
		t.Fatal("withdrawn tombstone with buyer metadata was accepted")
	}
	leakedChunk := `{"mutations":[{"ref":{"kind":"chunk","domain":"INF-PROC","id":"` + testPublicChunk + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicNotice + `","` + testPublicChunk + `"],"buyer":"leaked","text":"正文片段"}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(leakedChunk), ""); err == nil {
		t.Fatal("chunk mutation with procurement metadata was accepted")
	}
	leakedOrg := `{"mutations":[{"ref":{"kind":"entity","domain":"INF-ORG","id":"` + testPublicOrg + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicOrg + `","91340100MA2ABCDEFG"],"title":"合成企业","buyer":"leaked"}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(leakedOrg), ""); err == nil {
		t.Fatal("organization mutation with procurement metadata was accepted")
	}

	// Verify exact sum-before-round (1000.004 + 1000.004 = 2000.01), cumulative 50_000_000_000 (500亿) cap, >=100亿 wanyuan typo guard, and result_details_pending suppression.
	sumBeforeRound := publicFactFields{
		NoticeType: "award",
		Lots: []publicLotFields{{
			BidResults: []publicBidResultFields{
				{Stage: "award", PriceKind: "total", Price: &publicMoneyField{Value: "1000.004", Currency: "CNY"}},
				{Stage: "award", PriceKind: "total", Price: &publicMoneyField{Value: "1000.004", Currency: "CNY"}},
			},
		}},
	}
	if amt, ok := sumBeforeRound.deriveAwardCNY(); !ok || amt != 2000.01 {
		t.Fatalf("sum-before-round mismatch: got (%v, %v), want (2000.01, true)", amt, ok)
	}
	sumBeforeRound.ResultDetailsPending = true
	if _, ok := sumBeforeRound.deriveAwardCNY(); ok {
		t.Fatal("result_details_pending did not suppress derived award amount")
	}
	sumBeforeRound.ResultDetailsPending = false
	sumBeforeRound.Lots[0].BidResults[0].Price.Value = "30000000000"
	sumBeforeRound.Lots[0].BidResults[1].Price.Value = "30000000000"
	if _, ok := sumBeforeRound.deriveAwardCNY(); ok {
		t.Fatal("derived award sum exceeding 50_000_000_000 was accepted")
	}
	if _, ok := parseCNYAmount(&publicMoneyField{Value: "152445376900", Currency: "CNY", Raw: "15244537.69万元"}); ok {
		t.Fatal("wanyuan typo >=100亿 was accepted")
	}
	if amt, ok := parseCNYAmount(&publicMoneyField{Value: "12000000000", Currency: "CNY", Raw: "120亿元"}); !ok || amt != 12_000_000_000 {
		t.Fatalf("valid 120亿元 failed: (%v, %v)", amt, ok)
	}

	// Verify Slice 2 rich fields: lot-sum budget/max_price fallback, effective amount, doc_obtain_end,
	// brand/requirement/sme_policy/single_source/evaluation_method/booleans, multi-value OR, and cross-field q.Text.
	slice2FactJSON := `{
		"id": "` + testPublicNotice + `",
		"version": 2,
		"classification": "public",
		"info_domain": "INF-PROC",
		"rights_tags": ["public:synthetic"],
		"title": {"value": "某市三甲医院高端超声设备采购中标公告"},
		"location": {"code": "430406"},
		"notice_type": "award",
		"method": "single_source",
		"trading_system": "government_procurement",
		"single_source_supplier": {"name_raw": "迈瑞医疗国际有限公司", "uscc": "914403007084678371"},
		"lots": [
			{
				"name": {"value": "超声影像核心包"},
				"procurement_category": "goods",
				"budget": {"value": "1500000.004", "currency": "CNY"},
				"max_price": {"value": "1400000.00", "currency": "CNY"},
				"evaluation_method": "comprehensive_scoring",
				"consortium_allowed": false,
				"authorization_required": true,
				"items": [{"name": {"value": "便携式彩超"}, "spec": {"value": "全身应用型"}, "brand_required": {"value": "GE"}, "model_required": {"value": "LOGIQ"}}],
				"requirements": [{"kind": "qualification", "text": {"value": "具备医疗器械经营许可证"}, "grade_required": {"value": "二级及以上"}}],
				"conditions": {"scope": {"value": "全院超声主机供货安装调试"}, "sme_policy": {"value": "专门面向中小企业采购"}},
				"deadlines": [{"type": "doc_obtain_end", "at": {"value": "2026-12-05T09:00:00Z"}}],
				"bid_results": [{
					"stage": "award",
					"is_winner": true,
					"price_kind": "total",
					"price": {"value": "2800000.00", "currency": "CNY"},
					"bidder": {"name_raw": "迈瑞医疗国际有限公司"},
					"awarded_items": [{"name": {"value": "彩色多普勒超声诊断仪"}, "brand": {"value": "迈瑞"}, "model": {"value": "Resona R9"}}]
				}]
			},
			{
				"procurement_category": "goods",
				"budget": {"value": "1500000.004", "currency": "CNY"},
				"max_price": {"value": "1450000.00", "currency": "CNY"},
				"consortium_allowed": false
			}
		]
	}`
	var s2 publicFactFields
	if err := json.Unmarshal([]byte(slice2FactJSON), &s2); err != nil {
		t.Fatal(err)
	}
	// Lot-sum fallback: 1500000.004 + 1500000.004 = 3000000.01; max_price sum = 2850000.00
	if b, ok := s2.deriveBudgetCNY(); !ok || b != 3000000.01 {
		t.Fatalf("lot-sum budget mismatch: got (%v, %v), want (3000000.01, true)", b, ok)
	}
	if mp, ok := s2.deriveMaxPriceCNY(); !ok || mp != 2850000.0 {
		t.Fatalf("lot-sum max_price mismatch: got (%v, %v), want (2850000, true)", mp, ok)
	}
	if eff, ok := s2.deriveEffectiveAmountCNY(); !ok || eff != 2800000.0 {
		t.Fatalf("effective amount mismatch: got (%v, %v), want (2800000.0, true)", eff, ok)
	}
	// Top-level non-CNY budget must NOT fall through to CNY lot budgets (Python parity).
	usdTop := publicFactFields{
		Budget: &publicMoneyField{Value: "100000", Currency: "USD"},
		Lots:   []publicLotFields{{Budget: &publicMoneyField{Value: "700000", Currency: "CNY"}}},
	}
	if _, ok := usdTop.deriveBudgetCNY(); ok {
		t.Fatal("top-level USD budget unexpectedly fell through to CNY lot budget")
	}
	minMP, maxMP := 2800000.0, 2900000.0
	minAmt, maxAmt := 2750000.0, 2850000.0
	docFrom := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	docBefore := time.Date(2026, 12, 10, 0, 0, 0, 0, time.UTC)
	consortiumFalse := false
	authTrue := true
	richS2Query := searchapi.PublicQuery{
		Text:                  "超声 迈瑞 Resona", // cross-field: title + brand + model!
		Identifier:            "914403007084678371",
		Regions:               []string{"340000", "430000"},
		NoticeTypes:           []string{"tender", "award"},
		ProcurementCategories: []string{"goods", "services"},
		Methods:               []string{"open_tender", "single_source"},
		TradingSystems:        []string{"government_procurement", "soe_procurement"},
		SingleSourceSupplier:  "迈瑞医疗",
		Brand:                 "迈瑞",
		Requirement:           "医疗器械经营许可证 二级及以上",
		SMEPolicy:             "中小企业",
		EvaluationMethod:      "comprehensive_scoring",
		ConsortiumAllowed:     &consortiumFalse,
		AuthorizationRequired: &authTrue,
		MinMaxPriceCNY:        &minMP,
		MaxMaxPriceCNY:        &maxMP,
		MinAmountCNY:          &minAmt,
		MaxAmountCNY:          &maxAmt,
		DocObtainFrom:         &docFrom,
		DocObtainBefore:       &docBefore,
	}
	if !s2.matches(richS2Query, ref, discovery) {
		t.Fatal("expected Slice 2 rich query to match authoritative fact")
	}
	consortiumTrue := true
	authFalse := false
	for name, mismatch := range map[string]searchapi.PublicQuery{
		"wrong regions OR":      {Regions: []string{"340000", "330000"}},
		"wrong brand":           {Brand: "飞利浦"},
		"wrong requirement":     {Requirement: "建筑工程施工总承包"},
		"wrong sme":             {SMEPolicy: "大型企业"},
		"wrong eval method":     {EvaluationMethod: "lowest_price"},
		"wrong consortium bool": {ConsortiumAllowed: &consortiumTrue},
		"wrong auth bool":       {AuthorizationRequired: &authFalse},
		"wrong single_source":   {SingleSourceSupplier: "西门子"},
		"wrong cross-field txt": {Text: "超声 不存在的关键词"},
	} {
		if s2.matches(mismatch, ref, discovery) {
			t.Fatalf("%s unexpectedly matched Slice 2 fact", name)
		}
	}

	// Verify decodePublicMutationPage accepts Slice 2 rich fields on notices and rejects them on tombstones/chunks/orgs.
	s2Payload := `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"2"},"revision":2,"withdrawn":false,"source_ids":["synthetic"],"identifiers":["` + testPublicNotice + `"],"single_source_supplier":"迈瑞医疗国际有限公司","lot_names":["超声影像核心包"],"item_names":["彩色多普勒超声诊断仪"],"item_specs":["Resona R9"],"brands":["迈瑞"],"requirements":["具备医疗器械经营许可证"],"scopes":["全院超声主机供货安装调试"],"sme_policies":["专门面向中小企业采购"],"sme_reserved":true,"evaluation_methods":["comprehensive_scoring"],"consortium_allowed":false,"authorization_required":true,"effective_amount_cny":3000000.01,"doc_obtain_end_at":"2026-12-05T09:00:00Z","title":"标题"}]}`
	s2Page, err := decodePublicMutationPage(strings.NewReader(s2Payload), "")
	if err != nil || len(s2Page.Mutations) != 1 || len(s2Page.Mutations[0].Brands) != 1 || s2Page.Mutations[0].AuthorizationRequired == nil || !*s2Page.Mutations[0].AuthorizationRequired || s2Page.Mutations[0].SMEReserved == nil || !*s2Page.Mutations[0].SMEReserved {
		t.Fatalf("decode Slice 2 mutation failed: page=%+v err=%v", s2Page, err)
	}
	for label, leaked := range map[string]string{
		"tombstone brands": `{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"` + testPublicNotice + `","version":"2"},"revision":3,"withdrawn":true,"brands":["迈瑞"]}]}`,
		"chunk brands":     `{"mutations":[{"ref":{"kind":"chunk","domain":"INF-PROC","id":"` + testPublicChunk + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicNotice + `","` + testPublicChunk + `"],"brands":["迈瑞"],"text":"正文片段"}]}`,
		"org auth bool":    `{"mutations":[{"ref":{"kind":"entity","domain":"INF-ORG","id":"` + testPublicOrg + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicOrg + `","91340100MA2ABCDEFG"],"title":"合成企业","authorization_required":true}]}`,
	} {
		if _, err := decodePublicMutationPage(strings.NewReader(leaked), ""); err == nil {
			t.Fatalf("%s unexpectedly accepted by decodePublicMutationPage", label)
		}
	}

	// confirmOrganization and confirmChunk must reject procurement-only metadata filters cleanly.
	auth := publicSearchAuthority{discovery: discovery}
	orgRef := searchapi.PublicRef{Kind: searchapi.PublicEntity, Domain: "INF-ORG", ID: testPublicOrg, Version: "1"}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{Buyer: "医院"}, orgRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("confirmOrganization accepted procurement filter: %+v %v", hit, err)
	}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{Regions: []string{"340000"}}, orgRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("confirmOrganization accepted regions filter: %+v %v", hit, err)
	}
	chunkRef := searchapi.PublicRef{Kind: searchapi.PublicChunk, Domain: "INF-PROC", ID: testPublicChunk, Version: "1"}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{ProcurementCategory: "services"}, chunkRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("confirmChunk accepted procurement filter: %+v %v", hit, err)
	}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{Brand: "迈瑞"}, chunkRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("confirmChunk accepted brand filter: %+v %v", hit, err)
	}

	// Negated SME policy phrases must never match sme_policy="中小企业" or surface in hit summary.
	for _, phrase := range []string{"本项目非专门面向中小企业采购", "是否专门面向中小企业采购：否", "不面向中小企业"} {
		negatedSMEFact := strings.Replace(slice2FactJSON, `"专门面向中小企业采购"`, `"`+phrase+`"`, 1)
		if !strings.Contains(negatedSMEFact, phrase) {
			t.Fatal("test setup replacement failed")
		}
		var negFields publicFactFields
		if err := json.Unmarshal([]byte(negatedSMEFact), &negFields); err != nil {
			t.Fatal(err)
		}
		if negFields.matches(searchapi.PublicQuery{SMEPolicy: "中小企业"}, ref, discovery) {
			t.Fatalf("negated SME policy %q unexpectedly matched", phrase)
		}
		if negHit := buildNoticeHit(ref, negFields); negHit.Summary == nil || negHit.Summary.SMEPolicy != "" {
			t.Fatalf("negated SME policy %q leaked into hit summary: %+v", phrase, negHit.Summary)
		}
	}
	if emptyHit := buildNoticeHit(ref, publicFactFields{}); emptyHit.Summary != nil {
		t.Fatalf("expected nil Summary when all fields are empty, got %+v", emptyHit.Summary)
	}
	hitSummary := buildNoticeHit(ref, s2)
	if hitSummary.Title != "某市三甲医院高端超声设备采购中标公告" || hitSummary.Excerpt == "" || hitSummary.Summary == nil ||
		hitSummary.Summary.EffectiveAmountCNY == nil || *hitSummary.Summary.EffectiveAmountCNY != 2800000.0 ||
		len(hitSummary.Summary.Winners) != 1 || hitSummary.Summary.SMEPolicy != "专门面向中小企业采购" {
		t.Fatalf("unexpected buildNoticeHit summary: %+v", hitSummary)
	}
}

type stubBatchFactReader func(context.Context, dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error)

func (f stubBatchFactReader) ReadFactsBatch(ctx context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
	return f(ctx, req)
}

func TestFetchBatchFactsSplitHandles413AndDoesNotSplit403Or503(t *testing.T) {
	calls := 0
	splitOn413 := stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
		calls++
		if len(req.Items) > 1 {
			return nil, &dataread.Error{Status: http.StatusRequestEntityTooLarge, Code: "invalid_request"}
		}
		return &dataapi.FactBatchRead{
			Basis: req.Basis,
			Items: []dataapi.Fact{{ID: req.Items[0].FactID, Version: req.Items[0].Version}},
		}, nil
	})
	got, _, _, _, err := fetchBatchFactsSplit(t.Context(), splitOn413, []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 1}}, []string{"synthetic"})
	if err != nil || len(got) != 2 || calls != 3 {
		t.Fatalf("splitOn413: got=%+v err=%v calls=%d", got, err, calls)
	}

	calls = 0
	noSplit503 := stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
		calls++
		return nil, &dataread.Error{Status: http.StatusServiceUnavailable, Code: "unavailable"}
	})
	if _, _, _, _, err := fetchBatchFactsSplit(t.Context(), noSplit503, []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 1}}, []string{"synthetic"}); !errors.Is(err, searchapi.ErrPublicUnavailable) || calls != 1 {
		t.Fatalf("expected 1 call -> ErrPublicUnavailable on 503, got err=%v calls=%d", err, calls)
	}

	calls = 0
	noSplit403 := stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
		calls++
		return nil, &dataread.Error{Status: http.StatusForbidden, Code: "forbidden"}
	})
	if _, _, _, _, err := fetchBatchFactsSplit(t.Context(), noSplit403, []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 1}}, []string{"synthetic"}); !errors.Is(err, searchapi.ErrPublicDenied) || calls != 1 {
		t.Fatalf("expected 1 call -> ErrPublicDenied on 403, got err=%v calls=%d", err, calls)
	}
}

func TestFetchBatchFactsSplitBisectsChildDeadlineNotParentCanceled(t *testing.T) {
	calls := 0
	childDeadline := stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
		calls++
		if len(req.Items) > 1 {
			return nil, context.DeadlineExceeded
		}
		return &dataapi.FactBatchRead{
			Basis: req.Basis,
			Items: []dataapi.Fact{{ID: req.Items[0].FactID, Version: req.Items[0].Version}},
		}, nil
	})
	got, _, _, _, err := fetchBatchFactsSplit(t.Context(), childDeadline, []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 1}}, []string{"synthetic"})
	if err != nil || len(got) != 2 || calls != 3 {
		t.Fatalf("childDeadline: got=%+v err=%v calls=%d", got, err, calls)
	}

	calls = 0
	parentCtx, cancel := context.WithCancel(t.Context())
	cancel()
	parentCanceled := stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
		calls++
		return nil, context.DeadlineExceeded
	})
	if _, _, _, _, err := fetchBatchFactsSplit(parentCtx, parentCanceled, []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 1}}, []string{"synthetic"}); !errors.Is(err, searchapi.ErrPublicUnavailable) || calls != 1 {
		t.Fatalf("expected 1 call -> ErrPublicUnavailable when parent canceled, got err=%v calls=%d", err, calls)
	}
}

func TestPublicSearchAuthoritySlice2ANormalizationAndJunkFiltering(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000021"}
	raw := `{
		"classification": "public",
		"info_domain": "INF-PROC",
		"notice_type": "award",
		"title": {"value": "华东理工大学(徐汇校区)智慧实验室采购中标公告"},
		"project_code": {"value": "AHCG-2026-0099"},
		"buyer": {"name_raw": "名称"},
		"flexible_attributes": [
			{"key": "质保期", "value": "3年原厂全保"},
			{"key": "属性2", "value": "值2"},
			{"key": "属性3", "value": "值3"},
			{"key": "属性4", "value": "值4"},
			{"key": "属性5", "value": "值5"},
			{"key": "属性6", "value": "值6"},
			{"key": "属性7", "value": "值7"},
			{"key": "属性8", "value": "值8"},
			{"key": "第9条交付周期", "value": "合同签订后45日内"},
			{"key": "第10条驻场人数", "value": "不少于5名工程师"}
		],
		"semantic_tags": [{"tag": "三甲医院"}, {"tag": "智慧医疗"}],
		"decision_brief": {"summary": "华东理工大学采购智慧实验室，要求3年原厂全保。"},
		"lots": [{
			"lot_key": "1",
			"bid_results": [{
				"stage": "award",
				"bidder": {"name_raw": "包件号；安徽康健医疗科技有限公司;合肥联创信息有限公司"}
			}]
		}]
	}`
	var fields publicFactFields
	if err := json.Unmarshal([]byte(raw), &fields); err != nil {
		t.Fatal(err)
	}

	// 1. Fullwidth parentheses/ASCII in query match halfwidth stored text (and vice versa).
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "华东理工大学（徐汇校区）"}, ref, nil) {
		t.Fatal("expected fullwidth parentheses query to match halfwidth stored title")
	}

	// 2. Lowercase identifier & single-token text query match uppercase ProjectCode.
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Identifier: "ahcg-2026-0099"}, ref, nil) {
		t.Fatal("expected lowercase identifier to match uppercase project_code")
	}
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "ahcg-2026-0099"}, ref, nil) {
		t.Fatal("expected single-token lowercase text query to match uppercase project_code")
	}

	// 3. Junk header labels rejected by buyer filter and omitted from summary; semicolon-joined winners split cleanly.
	if fields.matches(searchapi.PublicQuery{Buyer: "名称"}, ref, nil) {
		t.Fatal("expected junk buyer '名称' not to match Buyer query")
	}
	hit := buildNoticeHit(ref, fields)
	if hit.Summary == nil || hit.Summary.Buyer != "" {
		t.Fatalf("expected junk buyer '名称' to be omitted, got %+v", hit.Summary)
	}
	if len(hit.Summary.Winners) != 2 || hit.Summary.Winners[0] != "安徽康健医疗科技有限公司" || hit.Summary.Winners[1] != "合肥联创信息有限公司" {
		t.Fatalf("expected split clean winners, got %#v", hit.Summary.Winners)
	}
	// 4. Slice 2B tag/tags filtering, flexible_attributes text search, and decision_brief summary/excerpt.
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tag: "三甲医院", Tags: []string{"智慧医疗", "其他"}}, ref, nil) {
		t.Fatal("expected Tag & Tags query to match semantic_tags")
	}
	if fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tag: "不存在标签"}, ref, nil) {
		t.Fatal("expected unknown Tag not to match")
	}
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "3年原厂全保"}, ref, nil) {
		t.Fatal("expected Text query to match flexible_attributes")
	}
	if !fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "合同签订后45日内"}, ref, nil) {
		t.Fatal("expected Text query to match flexible_attributes item #9 beyond 8-item summary cap")
	}
	if hit.Excerpt != "华东理工大学采购智慧实验室，要求3年原厂全保。" ||
		hit.Summary.DecisionBrief != "华东理工大学采购智慧实验室，要求3年原厂全保。" ||
		len(hit.Summary.SemanticTags) != 2 || len(hit.Summary.FlexibleAttributes) != 8 ||
		hit.Summary.FlexibleAttributes[0].Key != "质保期" {
		t.Fatalf("unexpected Slice 2B summary/excerpt fields: %+v %+v", hit.Excerpt, hit.Summary)
	}

	// 5. Slice 2C: requirements in searchableTexts (ISO9001), evaluation_methods plural,
	//    multi-brand splitting, region_name population, and ranked candidate extraction.
	candRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "candidate",
		"title": {"value": "某市智能安防项目候选人公示"},
		"location": {"code": "340100", "name_raw": "合肥市"},
		"lots": [{
			"lot_key": "1",
			"evaluation_method": "comprehensive_scoring",
			"items": [{"name": {"value": "管材"}, "brand_required": {"value": "联塑、中财管道、顾地"}}],
			"requirements": [{"text": {"value": "须具备ISO9001质量管理体系认证"}}],
			"bid_results": [
				{"stage": "candidate", "rank": 2, "bidder": {"name_raw": "第二候选公司（统一社会信用代码：91340100MA2U00002B）"}},
				{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "联合体牵头人：第一候选公司"}}
			]
		}]
	}`
	var candFields publicFactFields
	if err := json.Unmarshal([]byte(candRaw), &candFields); err != nil {
		t.Fatal(err)
	}
	disc := map[string]bool{"public:anhui": true}
	if !candFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "ISO9001"}, ref, disc) {
		t.Fatal("expected Text query 'ISO9001' to match lot requirements")
	}
	if !candFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, EvaluationMethods: []string{"comprehensive_scoring"}}, ref, disc) {
		t.Fatal("expected plural EvaluationMethods query to match")
	}
	candHit := buildNoticeHit(ref, candFields)
	if candHit.Summary == nil || candHit.Summary.RegionName != "合肥市" ||
		len(candHit.Summary.Brands) != 3 || candHit.Summary.Brands[0] != "联塑" ||
		len(candHit.Summary.Winners) != 0 ||
		len(candHit.Summary.Candidates) != 2 || candHit.Summary.Candidates[0] != "第一候选公司" || candHit.Summary.Candidates[1] != "第二候选公司" {
		t.Fatalf("unexpected Slice 2C candidate hit: %+v", candHit.Summary)
	}

	// 6. Slice 2D: exact q.Tags match prevents 不接受联合体 from matching 接受联合体,
	//    junk brand/candidate placeholders stripped, consortium winners split cleanly, SME noise filtered.
	d2Raw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "award",
		"title": {"value": "某工程联合体中标结果公告"},
		"semantic_tags": [{"tag": "不接受联合体"}],
		"lots": [{
			"lot_key": "1",
			"items": [{"name": {"value": "管材"}, "brand_required": {"value": "详见清单、联塑、国产品牌、油品需与中国石油提供油品相同"}}],
			"conditions": {"sme_policy": {"value": "£ 专门面向中小企业采购"}},
			"bid_results": [{
				"stage": "award",
				"bidder": {"name_raw": "中国建筑第八工程局有限公司，联合体成员：合肥建工集团有限公司"}
			}]
		}]
	}`
	var d2Fields publicFactFields
	if err := json.Unmarshal([]byte(d2Raw), &d2Fields); err != nil {
		t.Fatal(err)
	}
	if d2Fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tags: []string{"接受联合体"}}, ref, disc) {
		t.Fatal("exact q.Tags='接受联合体' unexpectedly matched '不接受联合体'")
	}
	if !d2Fields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tags: []string{"不接受联合体"}}, ref, disc) {
		t.Fatal("exact q.Tags='不接受联合体' failed to match")
	}
	d2Hit := buildNoticeHit(ref, d2Fields)
	if len(d2Hit.Summary.Brands) != 1 || d2Hit.Summary.Brands[0] != "联塑" {
		t.Fatalf("expected junk brands filtered leaving only '联塑', got %+v", d2Hit.Summary.Brands)
	}
	if len(d2Hit.Summary.Winners) != 2 || d2Hit.Summary.Winners[0] != "中国建筑第八工程局有限公司" || d2Hit.Summary.Winners[1] != "合肥建工集团有限公司" {
		t.Fatalf("expected consortium winners split cleanly, got %+v", d2Hit.Summary.Winners)
	}
	nonReservedSME := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"title": {"value": "某货物采购项目"},
		"lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "预留采购份额或价格折扣"}}}]
	}`
	var nonResFields publicFactFields
	_ = json.Unmarshal([]byte(nonReservedSME), &nonResFields)
	if nonResFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, SMEPolicy: "中小企业"}, ref, disc) {
		t.Fatal("price-discount SME policy unexpectedly matched strictly reserved SME query")
	}

	// 7. Slice 2E: singular q.Tag exact match, unit-price max_price guard, Wingdings/unchecked SME cleanup,
	//    title-leak SME rejection, consortium wrapper dedup + bracket trim, paren-safe brand split + junk brand rejection.
	eRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "award",
		"title": {"value": "某智慧实验室设备采购中标公告"},
		"budget": {"value": "1119800", "currency": "CNY"},
		"max_price": {"value": "6193.8", "currency": "CNY"},
		"semantic_tags": [{"tag": "不接受联合体"}],
		"lots": [{
			"lot_key": "1",
			"items": [{"name": {"value": "试剂"}, "brand_required": {"value": "英潍捷基（Invitrogen/Thermo Fisher）、按附件要求、华为"}}],
			"conditions": {"sme_policy": {"value": "þ专门面向：þ中小企业 ¨小微企业 ¨监狱企业 ¨福利性单位。"}},
			"bid_results": [{
				"stage": "award",
				"bidder": {"name_raw": "龙邦建设股份有限公司和合肥工业大学设计院（集团）有限公司联合体"},
				"consortium_members": [
					{"name_raw": "龙邦建设股份有限公司"},
					{"name_raw": "合肥工业大学设计院（集团）有限公司"}
				]
			}, {
				"stage": "award",
				"bidder": {"name_raw": "【润建股份有限公司（联合体单位：河南华兴勘测设计有限公司）"}
			}]
		}]
	}`
	var eFields publicFactFields
	if err := json.Unmarshal([]byte(eRaw), &eFields); err != nil {
		t.Fatal(err)
	}
	if eFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tag: "接受联合体"}, ref, disc) {
		t.Fatal("singular exact q.Tag='接受联合体' unexpectedly matched '不接受联合体'")
	}
	if !eFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Tag: "不接受联合体"}, ref, disc) {
		t.Fatal("singular exact q.Tag='不接受联合体' failed to match")
	}
	eHit := buildNoticeHit(ref, eFields)
	if eHit.Summary.MaxPriceCNY != nil {
		t.Fatalf("expected unit-price max_price=6193.8 vs budget=1119800 to be suppressed, got %v", *eHit.Summary.MaxPriceCNY)
	}
	if eHit.Summary.SMEPolicy != "专门面向：中小企业。" {
		t.Fatalf("expected cleaned SMEPolicy '专门面向：中小企业。', got %q", eHit.Summary.SMEPolicy)
	}
	if len(eHit.Summary.Brands) != 2 || eHit.Summary.Brands[0] != "赛默飞" || eHit.Summary.Brands[1] != "华为" {
		t.Fatalf("unexpected paren-safe brands: %+v", eHit.Summary.Brands)
	}
	wantWinners := []string{"龙邦建设股份有限公司", "合肥工业大学设计院(集团)有限公司", "润建股份有限公司", "河南华兴勘测设计有限公司"}
	if !slices.Equal(eHit.Summary.Winners, wantWinners) {
		t.Fatalf("unexpected deduped/split winners: got %+v, want %+v", eHit.Summary.Winners, wantWinners)
	}
	titleLeakRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"title": {"value": "西宁神鹰复合材料科技有限公司2026年度中小企业数字化转型项目询比公告"},
		"lots": [{"lot_key": "1", "conditions": {"sme_policy": {"value": "西宁神鹰复合材料科技有限公司2026年度中小企业数字化转型项目询比公告"}}}]
	}`
	var tlFields publicFactFields
	_ = json.Unmarshal([]byte(titleLeakRaw), &tlFields)
	if len(tlFields.smePolicies()) != 0 {
		t.Fatalf("expected title-leak sme_policy to be rejected, got %+v", tlFields.smePolicies())
	}

	// 8. Slice 3A: keyword list primitives parity (keywords_any, keywords_all, exclude_keywords, title_keywords),
	//    search_keywords projection & matching, and expanded 1536-byte decision_brief.
	longBrief := strings.Repeat("核心设备磁共振MRI支持原厂授权及三年质保。", 20) // ~1000+ UTF-8 bytes (>512, <1536)
	raw3A := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"title": {"value": "某三甲医院医疗影像设备公开招标公告"},
		"search_keywords": [
			{"keyword": "核磁共振"},
			{"keyword": "MRI"},
			{"keyword": "磁共振成像"},
			{"keyword": "MRI"}
		],
		"decision_brief": {"summary": "` + longBrief + `"},
		"lots": [{"lot_key": "1"}]
	}`
	var fields3A publicFactFields
	if err := json.Unmarshal([]byte(raw3A), &fields3A); err != nil {
		t.Fatal(err)
	}
	hit3A := buildNoticeHit(ref, fields3A)
	if len(hit3A.Summary.SearchKeywords) != 3 || hit3A.Summary.SearchKeywords[0] != "核磁共振" || hit3A.Summary.SearchKeywords[1] != "MRI" {
		t.Fatalf("unexpected deduped search_keywords summary: %+v", hit3A.Summary.SearchKeywords)
	}
	if len(hit3A.Summary.DecisionBrief) <= 512 || len(hit3A.Summary.DecisionBrief) > 1536 {
		t.Fatalf("expected decision_brief preserved up to 1536 bytes (>512), got %d bytes", len(hit3A.Summary.DecisionBrief))
	}
	if !fields3A.matches(searchapi.PublicQuery{
		Kind:            searchapi.PublicNotice,
		KeywordsAny:     []string{"CT", "ｍｒｉ"},
		KeywordsAll:     []string{"核磁共振", "医疗影像"},
		TitleKeywords:   []string{"医疗影像设备"},
		ExcludeKeywords: []string{"物业保洁"},
	}, ref, disc) {
		t.Fatal("Slice 3A keyword list query failed to match valid notice")
	}
	if fields3A.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ExcludeKeywords: []string{"核磁共振"}}, ref, disc) {
		t.Fatal("exclude_keywords matched in search_keywords should reject notice")
	}
	if fields3A.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TitleKeywords: []string{"核磁共振"}}, ref, disc) {
		t.Fatal("title_keywords unexpectedly matched search_keywords outside title")
	}
	if fields3A.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, KeywordsAll: []string{"核磁共振", "不存在的词"}}, ref, disc) {
		t.Fatal("keywords_all matched despite missing required term")
	}

	// Inverted cross-year deadline (>180d before published_at) must be ignored in summary and DeadlineFrom filtering.
	invRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"title": {"value": "跨年日期测试公告"},
		"published_at": {"value": "2026-12-01T00:00:00Z"},
		"lots": [{"lot_key": "1", "deadlines": [
			{"type": "bid_submission", "at": {"value": "2026-01-04T01:00:00Z"}}
		]}]
	}`
	var invFields publicFactFields
	if err := json.Unmarshal([]byte(invRaw), &invFields); err != nil {
		t.Fatal(err)
	}
	invHit := buildNoticeHit(ref, invFields)
	if invHit.Summary != nil && invHit.Summary.DeadlineAt != nil {
		t.Fatalf("expected inverted deadline_at (>180d before published_at) suppressed, got %+v", *invHit.Summary.DeadlineAt)
	}
}

func TestDecodePublicMutationPageSlice3A(t *testing.T) {
	brief1000 := strings.Repeat("甲", 350) // 1050 bytes (<1536, >512)
	okJSON := `{
		"mutations": [{
			"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01M89W00000000000000000001", "version": "1"},
			"revision": 1,
			"withdrawn": false,
			"source_ids": ["synthetic"],
			"search_keywords": ["MRI", "核磁共振"],
			"decision_brief": "` + brief1000 + `"
		}]
	}`
	page, err := decodePublicMutationPage(strings.NewReader(okJSON), "")
	if err != nil || len(page.Mutations) != 1 || len(page.Mutations[0].SearchKeywords) != 2 || len(page.Mutations[0].DecisionBrief) != len(brief1000) {
		t.Fatalf("decodePublicMutationPage valid 3A failed: page=%+v err=%v", page, err)
	}
	tooLongBrief := strings.Repeat("甲", 513) // 1539 bytes (>1536)
	badBriefJSON := strings.ReplaceAll(okJSON, brief1000, tooLongBrief)
	if _, err := decodePublicMutationPage(strings.NewReader(badBriefJSON), ""); err == nil {
		t.Fatal("expected decision_brief > 1536 bytes to be rejected")
	}
	tooManyKWs := make([]string, 33)
	for i := range tooManyKWs {
		tooManyKWs[i] = `"kw"`
	}
	badKWJSON := `{
		"mutations": [{
			"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01M89W00000000000000000001", "version": "1"},
			"revision": 1,
			"withdrawn": false,
			"search_keywords": [` + strings.Join(tooManyKWs, ",") + `]
		}]
	}`
	if _, err := decodePublicMutationPage(strings.NewReader(badKWJSON), ""); err == nil {
		t.Fatal("expected >32 search_keywords to be rejected")
	}
}

type stubOrgChunkReader struct {
	dataread.Reader
	org   *dataapi.PublicOrganizationRead
	chunk *dataapi.NoticeChunkRead
}

func (s stubOrgChunkReader) ReadPublicOrganization(context.Context, dataapi.PublicOrganizationRequest) (*dataapi.PublicOrganizationRead, error) {
	return s.org, nil
}

func (s stubOrgChunkReader) ReadNoticeChunk(context.Context, dataapi.NoticeChunkRequest) (*dataapi.NoticeChunkRead, error) {
	return s.chunk, nil
}

func TestConfirmOrganizationAndChunkKeywordFilterParity(t *testing.T) {
	pubTime := time.Date(2026, 11, 20, 0, 0, 0, 0, time.UTC)
	orgRef := searchapi.PublicRef{Kind: searchapi.PublicEntity, Domain: "INF-ORG", ID: testPublicOrg, Version: "1"}
	chunkRef := searchapi.PublicRef{Kind: searchapi.PublicChunk, Domain: "INF-PROC", ID: testPublicChunk, Version: "1"}
	reader := stubOrgChunkReader{
		org: &dataapi.PublicOrganizationRead{
			OrgID:      testPublicOrg,
			Version:    1,
			Name:       "深圳迈瑞生物医疗电子股份有限公司",
			Uscc:       "91440300618900000X",
			RightsTags: []string{"public:anhui"},
		},
		chunk: &dataapi.NoticeChunkRead{
			FactID:      testPublicNotice,
			Version:     1,
			Ordinal:     0,
			SnapshotRef: "snp_01M89W00000000000000000001",
			RightsTags:  []string{"public:anhui"},
			Text:        "本项目采购3.0T磁共振设备，支持原厂授权。",
			Metadata: dataapi.NoticeChunkReadMetadata{
				Identifiers: []string{testPublicNotice},
				Title:       dataapi.NewOptString("某三甲医院医疗影像采购"),
				PublishedAt: dataapi.NewOptDateTime(pubTime),
			},
		},
	}
	auth := publicSearchAuthority{
		reader:    reader,
		discovery: map[string]bool{"public:anhui": true},
	}

	// Entity parity: matches keywords_any/all/title_keywords, rejects exclude_keywords.
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{
		KeywordsAny:   []string{"联影", "迈瑞"},
		KeywordsAll:   []string{"医疗电子"},
		TitleKeywords: []string{"深圳迈瑞"},
	}, orgRef); err != nil || hit.Ref.ID != testPublicOrg {
		t.Fatalf("org keyword parity positive failed: hit=%+v err=%v", hit, err)
	}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{
		KeywordsAny:     []string{"迈瑞"},
		ExcludeKeywords: []string{"生物医疗"},
	}, orgRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("org keyword exclude parity failed: hit=%+v err=%v", hit, err)
	}

	// Chunk parity: matches keywords_any on text + title_keywords on metadata.title, rejects title_keywords only in body and exclude_keywords.
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{
		KeywordsAny:   []string{"MRI", "磁共振"},
		KeywordsAll:   []string{"原厂授权"},
		TitleKeywords: []string{"医疗影像"},
	}, chunkRef); err != nil || hit.Ref.ID != testPublicChunk {
		t.Fatalf("chunk keyword parity positive failed: hit=%+v err=%v", hit, err)
	}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{
		TitleKeywords: []string{"磁共振"},
	}, chunkRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("chunk title_keywords unexpectedly matched body text: hit=%+v err=%v", hit, err)
	}
	if hit, err := auth.confirmRef(t.Context(), searchapi.PublicQuery{
		KeywordsAny:     []string{"磁共振"},
		ExcludeKeywords: []string{"原厂授权"},
	}, chunkRef); err != nil || hit.Ref.ID != "" {
		t.Fatalf("chunk keyword exclude parity failed: hit=%+v err=%v", hit, err)
	}

	// Slice 4A parity: Winner filter matches candidate notice's ranked bidders,
	// observed_at satisfies From/Before when published_at is absent without leaking into Summary.PublishedAt,
	// and mutation decode retains candidates + observed_at.
	obsTime := time.Date(2026, 12, 3, 4, 0, 0, 0, time.UTC)
	obsRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "candidate",
		"observed_at": "2026-12-03T04:00:00Z",
		"title": {"value": "某医院信息化项目候选人公示"},
		"lots": [{
			"lot_key": "1",
			"bid_results": [
				{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "山西一建集团有限公司"}}
			]
		}]
	}`
	var obsFields publicFactFields
	if err := json.Unmarshal([]byte(obsRaw), &obsFields); err != nil {
		t.Fatal(err)
	}
	fromCut := obsTime.Add(-time.Hour)
	beforeCut := obsTime.Add(time.Hour)
	obsRef := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	obsDisc := map[string]bool{"public:anhui": true}
	if obsFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Winner: "山西一建集团有限公司", From: &fromCut, Before: &beforeCut}, obsRef, obsDisc) {
		t.Fatal("expected strict Winner query NOT to match candidate-only notice")
	}
	if !obsFields.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Candidate: "山西一建集团有限公司", From: &fromCut, Before: &beforeCut}, obsRef, obsDisc) {
		t.Fatal("expected Candidate query to match candidate notice with observed_at From/Before fallback")
	}
	obsHit := buildNoticeHit(obsRef, obsFields)
	if obsHit.Summary == nil || obsHit.Summary.PublishedAt == nil || !obsHit.Summary.PublishedAt.Equal(obsFields.ObservedAt.UTC()) ||
		obsHit.Summary.PublishedAtSource != search.PublishedAtSourceObservedFallback ||
		obsHit.Summary.PublishedAtEstimated == nil || !*obsHit.Summary.PublishedAtEstimated ||
		len(obsHit.Summary.Candidates) != 1 {
		t.Fatalf("expected Summary.PublishedAt fallback to observed_at with provenance: %+v", obsHit.Summary)
	}
	mutJSON := `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01M89W00000000000000000001","version":"1"},"revision":1,"withdrawn":false,"source_ids":["synthetic"],"notice_type":"candidate","candidates":["山西一建集团有限公司"],"observed_at":"2026-12-03T04:00:00Z","title":"候选人公示"}]}`
	decodedPage, err := decodePublicMutationPage(strings.NewReader(mutJSON), "")
	if err != nil || len(decodedPage.Mutations) != 1 || len(decodedPage.Mutations[0].Candidates) != 1 || decodedPage.Mutations[0].ObservedAt == nil {
		t.Fatalf("expected decodePublicMutationPage to retain candidates & observed_at: %+v err=%v", decodedPage, err)
	}
	tooManyCands := make([]string, 65)
	for i := range tooManyCands {
		tooManyCands[i] = "cand"
	}
	tooManyCandsJSON, _ := json.Marshal(tooManyCands)
	for _, neg := range []struct {
		name string
		raw  string
	}{
		{"too_many_candidates", `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01M89W00000000000000000001","version":"1"},"revision":1,"withdrawn":false,"candidates":` + string(tooManyCandsJSON) + `,"title":"x"}]}`},
		{"withdrawn_observed_at", `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01M89W00000000000000000001","version":"1"},"revision":1,"withdrawn":true,"observed_at":"2026-12-03T04:00:00Z"}]}`},
		{"withdrawn_candidates", `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01M89W00000000000000000001","version":"1"},"revision":1,"withdrawn":true,"candidates":["a"]}]}`},
		{"entity_observed_at", `{"next_after":"","mutations":[{"ref":{"kind":"entity","domain":"INF-ORG","id":"` + testPublicOrg + `","version":"1"},"revision":1,"withdrawn":false,"identifiers":["` + testPublicOrg + `","91340100MA2ABCDEFG"],"observed_at":"2026-12-03T04:00:00Z","title":"测试企业"}]}`},
		{"chunk_candidates", `{"next_after":"","mutations":[{"ref":{"kind":"chunk","domain":"INF-PROC","id":"ntc_01M89W00000000000000000001~00","version":"1"},"revision":1,"withdrawn":false,"candidates":["a"],"text":"片段"}]}`},
	} {
		if _, err := decodePublicMutationPage(strings.NewReader(neg.raw), ""); err == nil {
			t.Fatalf("%s: expected decodePublicMutationPage error, got nil", neg.name)
		}
	}

	// Slice 4B parity: Go brand normalization, geo blacklist, trailing-'牌' strip (keeping 壳牌),
	// parent brand expansion, and search_keywords harvesting match Python notice_projection.py,
	// and candidates() emits ranked stage=="candidate" bidders regardless of top-level notice_type.
	brandParityRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"title": {"value": "设备与管材采购招标公告"},
		"search_keywords": [
			{"keyword": "H3C交换机"},
			{"keyword": "迈瑞医疗监护仪"},
			{"keyword": "page setup & charge control"}
		],
		"lots": [{
			"lot_key": "1",
			"items": [
				{"name": {"value": "管材"}, "brand_required": {"value": "联塑牌"}},
				{"name": {"value": "润滑油"}, "brand_required": {"value": "壳牌"}},
				{"name": {"value": "云平台"}, "brand_required": {"value": "华为云、北京、深圳、广东"}}
			],
			"bid_results": [
				{"stage": "candidate", "rank": 2, "bidder": {"name_raw": "候选乙公司"}},
				{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选甲公司"}}
			]
		}]
	}`
	var bpFields publicFactFields
	if err := json.Unmarshal([]byte(brandParityRaw), &bpFields); err != nil {
		t.Fatal(err)
	}
	wantBrands := []string{"联塑", "壳牌", "华为"}
	if gotBrands := bpFields.brands(); !slices.Equal(gotBrands, wantBrands) {
		t.Fatalf("Go brands() parity mismatch: got=%v want=%v", gotBrands, wantBrands)
	}
	wantCands := []string{"候选甲公司", "候选乙公司"}
	if gotCands := bpFields.candidates(); !slices.Equal(gotCands, wantCands) {
		t.Fatalf("Go candidates() parity mismatch: got=%v want=%v", gotCands, wantCands)
	}

	// Slice 4C parity & Wave 16C strict single-tier brands:
	// 1) search_keywords & decision_brief remain searchable via query.text/keywords_any without entering brands,
	// 2) ambiguous brand tokens ("麒麟", "东软") require context,
	// 3) strong unambiguous brands are harvested strictly from masked title and item/manufacturer fields,
	// 4) buildNoticeHit exposes summary.ObservedAt (when PublishedAt is nil) and Candidates regardless of notice_type.
	discAll := map[string]bool{"public:anhui": true}
	refNotice := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01M89W00000000000000000099", Version: "1"}
	hkRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:anhui"],
		"notice_type": "tender",
		"observed_at": "2026-12-04T08:00:00Z",
		"title": {"value": "园区视频监控改造采购公告"},
		"search_keywords": [{"keyword": "H3C核心交换机"}],
		"lots": [{
			"lot_key": "1",
			"items": [{"name": {"value": "半球摄像机"}, "brand_required": {"value": "海康"}}],
			"bid_results": [{"stage": "candidate", "rank": 1, "bidder": {"name_raw": "候选甲公司"}}]
		}],
		"decision_brief": {"summary": "拟采用超聚变与海康威视配套方案，项目预算200万元。"}
	}`
	var hkFields publicFactFields
	if err := json.Unmarshal([]byte(hkRaw), &hkFields); err != nil {
		t.Fatal(err)
	}
	if !hkFields.matches(searchapi.PublicQuery{KeywordsAny: []string{"海康威视"}}, refNotice, discAll) {
		t.Fatalf("expected canonicalized brand 海康威视 to pass keywords_any Authority parity")
	}
	if !hkFields.matches(searchapi.PublicQuery{KeywordsAny: []string{"H3C核心交换机"}}, refNotice, discAll) {
		t.Fatalf("expected search_keywords H3C核心交换机 to remain searchable via keywords_any")
	}
	if hkFields.matches(searchapi.PublicQuery{Brand: "超聚变"}, refNotice, discAll) {
		t.Fatalf("expected decision_brief brand 超聚变 NOT to leak into strict single-tier query.brand")
	}
	if !hkFields.matches(searchapi.PublicQuery{Brand: "海康威视"}, refNotice, discAll) {
		t.Fatalf("expected structured item brand 海康 -> 海康威视 to match query.brand")
	}
	if !hkFields.matches(searchapi.PublicQuery{Text: "超聚变"}, refNotice, discAll) {
		t.Fatalf("expected decision_brief brand 超聚变 to remain searchable via query.text")
	}
	hit := buildNoticeHit(refNotice, hkFields)
	if hit.Summary == nil || hit.Summary.PublishedAt == nil || hit.Summary.ObservedAt == nil ||
		!hit.Summary.PublishedAt.Equal(*hit.Summary.ObservedAt) ||
		hit.Summary.PublishedAtSource != search.PublishedAtSourceObservedFallback ||
		hit.Summary.PublishedAtEstimated == nil || !*hit.Summary.PublishedAtEstimated {
		t.Fatalf("expected Summary.PublishedAt fallback to ObservedAt with provenance, got %+v", hit.Summary)
	}
	if !slices.Equal(hit.Summary.Candidates, wantCands[:1]) {
		t.Fatalf("expected Summary.Candidates on tender hit, got %+v", hit.Summary.Candidates)
	}

	var kylinFalse, kylinTrue, neusoftIT, neusoftMed publicFactFields
	_ = json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],
		"notice_type":"tender","title":{"value":"麒麟水厂及麒麟复烤厂保洁服务招标公告"},
		"search_keywords":[{"keyword":"麒麟复烤厂"},{"keyword":"麒麟水厂"}]
	}`), &kylinFalse)
	if kylinFalse.matches(searchapi.PublicQuery{Brand: "麒麟"}, refNotice, discAll) {
		t.Fatalf("unexpected false-positive brand 麒麟 on 麒麟水厂/麒麟复烤厂")
	}
	_ = json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],
		"notice_type":"tender","title":{"value":"银河麒麟操作系统采购项目"}
	}`), &kylinTrue)
	if !kylinTrue.matches(searchapi.PublicQuery{Brand: "麒麟"}, refNotice, discAll) {
		t.Fatalf("expected 银河麒麟操作系统 to resolve canonical brand 麒麟")
	}
	_ = json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],
		"notice_type":"candidate","title":{"value":"中国移动行业网关升级项目"},
		"subject_categories":[{"category":{"code":"it_software"}}],
		"search_keywords":[{"keyword":"东软网关"}]
	}`), &neusoftIT)
	if neusoftIT.matches(searchapi.PublicQuery{Brand: "东软医疗"}, refNotice, discAll) {
		t.Fatalf("unexpected false-positive brand 东软医疗 on it_software 东软 notice")
	}
	_ = json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],
		"notice_type":"tender","title":{"value":"东软128排CT设备采购项目"},
		"subject_categories":[{"category":{"code":"medical_equipment"}}],
		"search_keywords":[{"keyword":"东软CT"}]
	}`), &neusoftMed)
	if !neusoftMed.matches(searchapi.PublicQuery{Brand: "东软医疗"}, refNotice, discAll) {
		t.Fatalf("expected medical_equipment 东软 to resolve canonical brand 东软医疗")
	}
}

func TestPublicSearchAuthorityAndMutationDecodeProjectLinksStage1(t *testing.T) {
	rawMutation := `{
		"next_after": "ntc_01JXYZ00000000000000000010",
		"mutations": [{
			"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01JXYZ00000000000000000010", "version": "1"},
			"revision": 2,
			"withdrawn": false,
			"source_ids": ["anhui"],
			"project_id": "pp_01JXYZ00000000000000000010",
			"project_group_key": "pp_01JXYZ00000000000000000010",
			"project_stage": "awarded",
			"project_notice_count": 3,
			"title": "项目化关联测试招标"
		}]
	}`
	page, err := decodePublicMutationPage(strings.NewReader(rawMutation), "")
	if err != nil || len(page.Mutations) != 1 || page.Mutations[0].ProjectID != "pp_01JXYZ00000000000000000010" ||
		page.Mutations[0].ProjectStage != "awarded" || page.Mutations[0].ProjectNoticeCount == nil || *page.Mutations[0].ProjectNoticeCount != 3 {
		t.Fatalf("decodePublicMutationPage failed: %+v err=%v", page, err)
	}

	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
		Tenant:    "t1",
		Cell:      "c1",
		Purpose:   "interactive",
	})
	refLinked := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000010", Version: "1"}
	refUnlinked := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000011", Version: "1"}

	var f1, f2 dataapi.Fact
	_ = json.Unmarshal([]byte(`{"id":"ntc_01JXYZ00000000000000000010","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],"notice_type":"tender","title":{"value":"Linked Notice"}}`), &f1)
	_ = json.Unmarshal([]byte(`{"id":"ntc_01JXYZ00000000000000000011","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],"notice_type":"tender","title":{"value":"Unlinked Notice"}}`), &f2)

	type stubAuthorityBatchReader struct {
		dataread.Reader
		stubBatchFactReader
	}
	auth := publicSearchAuthority{
		discovery:  map[string]bool{"public:anhui": true},
		authorizer: &waveADenyAuthorizer{allow: true},
		reader: stubAuthorityBatchReader{
			stubBatchFactReader: stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
				out := &dataapi.FactBatchRead{Basis: req.Basis, Items: []dataapi.Fact{f1, f2}}
				out.ProjectLinks.SetTo(dataapi.FactBatchReadProjectLinks{
					"ntc_01JXYZ00000000000000000010": {ProjectID: "pp_01JXYZ00000000000000000010", Stage: "awarded", NoticeCount: 2},
				})
				return out, nil
			}),
		},
	}
	hits, err := auth.AuthorizePublicSearch(ctx, searchapi.PublicQuery{ProjectID: "pp_01JXYZ00000000000000000010", ProjectStage: "awarded"}, []searchapi.PublicRef{refLinked, refUnlinked})
	if err != nil {
		t.Fatalf("AuthorizePublicSearch failed: %v", err)
	}
	if len(hits) != 1 || hits[0].Ref.ID != refLinked.ID || hits[0].Summary == nil ||
		hits[0].Summary.ProjectID != "pp_01JXYZ00000000000000000010" ||
		hits[0].Summary.ProjectStage != "awarded" ||
		hits[0].Summary.ProjectNoticeCount == nil || *hits[0].Summary.ProjectNoticeCount != 2 {
		t.Fatalf("unexpected project-filtered hits: %+v", hits)
	}

	// Wave 1 parity: unlinked notices derive fallback project_stage from notice_type without fabricating project_id,
	// while still failing closed on non-matching project_stage and obeying exclude_project_stages.
	onlyLinkedHits, err := auth.AuthorizePublicSearch(ctx, searchapi.PublicQuery{ProjectStage: "awarded"}, []searchapi.PublicRef{refLinked, refUnlinked})
	if err != nil || len(onlyLinkedHits) != 1 || onlyLinkedHits[0].Ref.ID != refLinked.ID {
		t.Fatalf("expected only refLinked under ProjectStage=awarded, got hits=%+v err=%v", onlyLinkedHits, err)
	}
	bothStageHits, err := auth.AuthorizePublicSearch(ctx, searchapi.PublicQuery{ProjectStages: []string{"awarded", "announced"}}, []searchapi.PublicRef{refLinked, refUnlinked})
	if err != nil || len(bothStageHits) != 2 || bothStageHits[1].Summary.ProjectStage != "announced" || bothStageHits[1].Summary.ProjectID != "" {
		t.Fatalf("expected both linked & unlinked fallback hits, got hits=%+v err=%v", bothStageHits, err)
	}
	excludedHits, err := auth.AuthorizePublicSearch(ctx, searchapi.PublicQuery{ExcludeProjectStages: []string{"awarded"}}, []searchapi.PublicRef{refLinked, refUnlinked})
	if err != nil || len(excludedHits) != 1 || excludedHits[0].Ref.ID != refUnlinked.ID {
		t.Fatalf("expected only refUnlinked when excluding awarded, got hits=%+v err=%v", excludedHits, err)
	}
	allowed, err := auth.AllowedPublicSources(ctx)
	if err != nil || !slices.Equal(allowed, []string{"anhui"}) {
		t.Fatalf("AllowedPublicSources mismatch: got=%v err=%v", allowed, err)
	}
	obsAt := time.Date(2026, 11, 20, 0, 0, 0, 0, time.UTC)
	if _, ok := sanitizePublishedAt(&contracts.Instant{Value: time.Date(2029, 10, 29, 0, 0, 0, 0, time.UTC)}, &obsAt); ok {
		t.Fatal("future published_at > observed_at+7d was accepted")
	}
	if _, ok := sanitizePublishedAt(&contracts.Instant{Value: time.Date(2009, 12, 31, 0, 0, 0, 0, time.UTC)}, &obsAt); ok {
		t.Fatal("pre-2010 published_at was accepted")
	}
	var badDateFact dataapi.Fact
	_ = json.Unmarshal([]byte(`{"id":"ntc_01JXYZ00000000000000000012","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],"notice_type":"tender","published_at":{"value":"2029-10-29T00:00:00Z"},"observed_at":"2026-11-20T00:00:00Z","lots":[{"deadlines":[{"type":"bid_submission","at":{"value":"2026-12-05T09:00:00Z"}}]}],"title":{"value":"Future Date Notice"}}`), &badDateFact)
	badFields, err := publicDiscoveryFields(badDateFact)
	if err != nil {
		t.Fatal(err)
	}
	badHit := buildNoticeHit(searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: badDateFact.ID, Version: "1"}, badFields)
	if badHit.Summary == nil || badHit.Summary.PublishedAt == nil || !badHit.Summary.PublishedAt.Equal(obsAt) ||
		badHit.Summary.PublishedAtSource != search.PublishedAtSourceObservedFallback ||
		badHit.Summary.PublishedAtEstimated == nil || !*badHit.Summary.PublishedAtEstimated ||
		badHit.Summary.DeadlineAt == nil {
		t.Fatalf("expected sanitized Summary.PublishedAt fallback to observed_at %v and preserved DeadlineAt for 2029-10-29, got %+v", obsAt, badHit.Summary)
	}
	if eff, ok := badFields.effectivePublishedAt(); !ok || !eff.Equal(obsAt) {
		t.Fatalf("expected effectivePublishedAt fallback to observed_at %v, got (%v, %v)", obsAt, eff, ok)
	}

	// Negative parity: PublicChunk, PublicEntity, and PublicFact (pp_*) are omitted under project filters.
	nonNoticeRefs := []searchapi.PublicRef{
		{Kind: searchapi.PublicChunk, Domain: "INF-PROC", ID: testPublicChunk, Version: "1"},
		{Kind: searchapi.PublicEntity, Domain: "INF-ORG", ID: testPublicOrg, Version: "1"},
		{Kind: searchapi.PublicFact, Domain: "INF-PROC", ID: "pp_01JXYZ00000000000000000010", Version: "1"},
	}
	smeTrueNonNotice, smeFalseNonNotice := true, false
	for _, pq := range []searchapi.PublicQuery{
		{ProjectID: "pp_01JXYZ00000000000000000010"},
		{ProjectStage: "awarded"},
		{ProjectStages: []string{"awarded"}},
		{ExcludeProjectStages: []string{"awarded"}},
		{SMEReserved: &smeTrueNonNotice},
		{SMEReserved: &smeFalseNonNotice},
	} {
		if nonHits, err := auth.AuthorizePublicSearch(ctx, pq, nonNoticeRefs); err != nil || len(nonHits) != 0 {
			t.Fatalf("expected non-notice refs omitted under %+v, got hits=%+v err=%v", pq, nonHits, err)
		}
	}

	// Wave 3.5 stage parity: framework -> announced, supplier_enrollment -> intent.
	var fwFact, seFact dataapi.Fact
	_ = json.Unmarshal([]byte(`{"id":"ntc_01JXYZ00000000000000000098","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],"notice_type":"framework","title":{"value":"框架协议招标公告"}}`), &fwFact)
	_ = json.Unmarshal([]byte(`{"id":"ntc_01JXYZ00000000000000000099","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui"],"notice_type":"supplier_enrollment","title":{"value":"供应商征集公告"}}`), &seFact)
	fwFields, err := publicDiscoveryFields(fwFact)
	if err != nil || fwFields.effectiveProjectStage() != "announced" {
		t.Fatalf("framework effectiveProjectStage = %q (err=%v), want announced", fwFields.effectiveProjectStage(), err)
	}
	seFields, err := publicDiscoveryFields(seFact)
	if err != nil || seFields.effectiveProjectStage() != "intent" {
		t.Fatalf("supplier_enrollment effectiveProjectStage = %q (err=%v), want intent", seFields.effectiveProjectStage(), err)
	}
}

func TestPublicAnalyticsAuthenticatedRoute(t *testing.T) {
	configureSearchTest(t)
	certs := newSearchTLS(t)
	certs.configure("MIAOQIA_INTERNAL_TLS", "platform-public-search-api")
	certs.configure(publicSearchPrefix+"OPENSEARCH_TLS", "public-index-reader")
	t.Setenv("MIAOQIA_INTERNAL_ALLOWED_PEERS", "spiffe://miaoqia/service/platform-public-search-api")
	t.Setenv(publicSearchPrefix+"CURSOR_KEY", base64.StdEncoding.EncodeToString(make([]byte, 32)))
	t.Setenv(publicSearchPrefix+"DISCOVERY_SOURCES", `["synthetic"]`)

	issuer := testissuer.New(t)
	t.Setenv("MIAOQIA_GATEWAY_ISSUER", issuer.Server.URL)
	t.Setenv("MIAOQIA_GATEWAY_AUDIENCE", "miaoqia-api")
	token := issuer.Token(t, testPublicSubject, testPublicTenant, "cell-01", false)

	var membershipRemoved atomic.Bool
	identity := certs.server("platform-api", "platform-public-search-api", binding.InternalServer("identity", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/v1/authz:check" {
			replySearchJSON(w, map[string]any{"allowed": !membershipRemoved.Load()})
			return
		}
		state := "active"
		if membershipRemoved.Load() {
			state = "removed"
		}
		replySearchJSON(w, map[string]any{
			"tenant": testPublicTenant, "cell": "cell-01", "subject": testPublicSubject, "roles": []string{},
			"state": state, "tenant_version": 1, "member_version": 1,
		})
	})))
	t.Setenv(publicSearchPrefix+"IDENTITY_URL", identity.URL+"/internal")

	var ownerMode atomic.Value
	ownerMode.Store("allowed")
	dataSrv := certs.server("data-api", "platform-public-search-api", binding.InternalServer("data-api", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/v1/data/capabilities" {
			replySearchJSON(w, map[string]any{
				"generated_at": "2026-12-01T00:00:00Z",
				"sources": map[string]any{
					"configured_active":      1,
					"staged":                 0,
					"deferred_access_review": 0,
					"decommissioned":         0,
					"fetch_succeeded_7d":     1,
					"notices_produced_7d":    1,
					"currently_healthy":      1,
					"degraded":               0,
					"unavailable":            0,
					"revoked":                0,
					"health_status":          "ok",
				},
				"coverage": map[string]any{
					"total_notices":  1,
					"total_projects": 1,
					"by_track":       []any{},
					"by_province":    []any{},
					"fill_rates":     map[string]float64{},
				},
			})
			return
		}
		if r.URL.Path != "/internal/v1/data/get-facts-batch" {
			t.Fatalf("unexpected data-api path: %s", r.URL.Path)
		}
		var req struct {
			Basis struct {
				View string `json:"view"`
			} `json:"basis"`
			Items []struct {
				FactID  string `json:"fact_id"`
				Version int64  `json:"version"`
			} `json:"items"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Fatal(err)
		}
		switch ownerMode.Load().(string) {
		case "revoked":
			w.WriteHeader(http.StatusForbidden)
			return
		case "unavailable":
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		tags := []string{"public:synthetic"}
		if ownerMode.Load().(string) == "outside-discovery" {
			tags = []string{"public:unapproved"}
		}
		items := make([]map[string]any, 0, len(req.Items))
		for _, it := range req.Items {
			items = append(items, map[string]any{
				"id": it.FactID, "version": it.Version, "classification": "public", "info_domain": "INF-PROC",
				"title": map[string]string{"value": "安徽医疗超声采购项目"}, "rights_tags": tags,
				"location": map[string]string{"code": "340100"}, "notice_type": "award",
				"subject_categories": []map[string]any{{"category": map[string]string{"code": "medical_equipment"}}},
				"published_at":       map[string]string{"value": "2026-11-19T00:00:00Z"},
			})
		}
		replySearchJSON(w, map[string]any{"basis": map[string]any{"view": "current", "recorded_cutoff": nil}, "items": items})
	})))
	t.Setenv(publicSearchPrefix+"DATA_API_URL", dataSrv.URL)

	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	osSrv := certs.server("opensearch-node", "public-index-reader", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/mq-public-test-current/_alias/mq-public-test-current":
			_, _ = io.WriteString(w, `{"mq-public-test-`+testGeneration+`":{"aliases":{"mq-public-test-current":{"filter":{"match_all":{"_name":"`+testGeneration+`:1795068000000"}}}}}}`)
		case "/mq-public-test-" + testGeneration + "/_search":
			replySearchJSON(w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]int{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 15, "relation": "eq"},
					"hits":  []map[string]any{{"_source": map[string]any{"ref": ref}}},
				},
				"aggregations": map[string]any{
					"total_projects":     map[string]any{"value": 12},
					"amount_stats":       map[string]any{"count": 10, "min": 100000.0, "max": 2000000.0, "avg": 850000.0, "sum": 8500000.0},
					"amount_percentiles": map[string]any{"values": map[string]any{"25.0": 300000.0, "50.0": 700000.0, "75.0": 1200000.0, "90.0": 1800000.0}},
					"top_provinces":      map[string]any{"buckets": []map[string]any{{"key": "340000", "doc_count": 15, "project_count": map[string]any{"value": 12}, "amount_sum": map[string]any{"value": 8500000.0}}}},
					"stage_breakdown":    map[string]any{"buckets": []map[string]any{{"key": "awarded", "doc_count": 15, "project_count": map[string]any{"value": 12}, "amount_sum": map[string]any{"value": 8500000.0}}}},
					"trend":              map[string]any{"buckets": []map[string]any{{"key_as_string": "2026-11-01T00:00:00.000+08:00", "key": 1793462400000, "doc_count": 15, "project_count": map[string]any{"value": 12}, "amount_sum": map[string]any{"value": 8500000.0}}}},
				},
			})
		default:
			t.Errorf("unexpected OpenSearch path: %s", r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Setenv(publicSearchPrefix+"OPENSEARCH_URL", osSrv.URL)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	loaded, envs, closeAll, err := assemblePublicSearch(ctx, testSearchLog, publicSearchAPI, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer closeAll()
	pub, _, err := apiHandlers(ctx, loaded, envs, false)
	if err != nil {
		t.Fatal(err)
	}
	apiSrv := httptest.NewServer(pub)
	defer apiSrv.Close()

	callAnalytics := func(authToken, body string) *http.Response {
		req, _ := http.NewRequest(http.MethodPost, apiSrv.URL+"/v1/search/analytics", strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		if authToken != "" {
			req.Header.Set("Authorization", "Bearer "+authToken)
		}
		res, err := apiSrv.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}

	// Active user -> 200 OK with full analytics and Chinese labels.
	res := callAnalytics(token, `{"query":{"region":"安徽省","category":"医疗器械"}}`)
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(res.Body)
		t.Fatalf("expected 200 OK, got %d: %s", res.StatusCode, raw)
	}
	var analytics searchapi.PublicAnalyticsResponse
	if err := json.NewDecoder(res.Body).Decode(&analytics); err != nil {
		t.Fatal(err)
	}
	if analytics.TotalNotices != 15 || analytics.TotalProjects != 12 ||
		analytics.TopProvinces[0].Label != "安徽省" || analytics.StageBreakdown[0].Label != "已中标/成交" ||
		len(analytics.Trend) != 1 || analytics.AmountStats.P50CNY == nil || *analytics.AmountStats.P50CNY != 700000.0 {
		t.Fatalf("unexpected analytics response: %+v", analytics)
	}

	// Unapproved source -> fail closed zeroed analytics (no leaked totals/buckets).
	ownerMode.Store("outside-discovery")
	resZero := callAnalytics(token, `{"query":{"region":"安徽省","category":"医疗器械"}}`)
	defer resZero.Body.Close()
	var zeroed searchapi.PublicAnalyticsResponse
	_ = json.NewDecoder(resZero.Body).Decode(&zeroed)
	if resZero.StatusCode != http.StatusOK || zeroed.TotalNotices != 0 || zeroed.TotalProjects != 0 || len(zeroed.TopProvinces) != 0 {
		t.Fatalf("expected fail-closed zeroed analytics, got %d %+v", resZero.StatusCode, zeroed)
	}

	// Downstream data-api 403/503 -> 503 search_unavailable.
	for _, m := range []string{"revoked", "unavailable"} {
		ownerMode.Store(m)
		resErr := callAnalytics(token, `{"query":{"region":"安徽省","category":"医疗器械"}}`)
		resErr.Body.Close()
		if resErr.StatusCode != http.StatusServiceUnavailable {
			t.Fatalf("mode=%s: expected 503, got %d", m, resErr.StatusCode)
		}
	}

	// Unauthenticated -> 401; removed membership -> 403.
	resUnauth := callAnalytics("", `{"query":{"region":"安徽省"}}`)
	resUnauth.Body.Close()
	if resUnauth.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 unauthenticated, got %d", resUnauth.StatusCode)
	}
	ownerMode.Store("allowed")
	membershipRemoved.Store(true)
	resRemoved := callAnalytics(token, `{"query":{"region":"安徽省"}}`)
	resRemoved.Body.Close()
	if resRemoved.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for removed member, got %d", resRemoved.StatusCode)
	}
}

func TestPublicSearchAuthorityWave4AParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	discAll := map[string]bool{"public:synthetic": true}

	// 1. Consortium candidate members + >10 candidates must match without truncation, while summary caps to 10.
	var lotJSON string
	{
		var brs []string
		for i := 1; i <= 11; i++ {
			if i < 11 {
				brs = append(brs, `{"stage":"candidate","rank":`+strconv.Itoa(i)+`,"bidder":{"name_raw":"候选公司`+strconv.Itoa(i)+`有限公司"}}`)
			} else {
				brs = append(brs, `{"stage":"candidate","rank":11,"bidder":{"name_raw":"中铁十一局联合体"},"consortium_members":[{"name_raw":"中铁十一局集团有限公司（联合体牵头人）、中铁勘察所（特殊普通合伙）"},{"name_raw":"上海设计分院"}]}`)
			}
		}
		lotJSON = `[{"bid_results":[` + strings.Join(brs, ",") + `]}]`
	}
	var candFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:synthetic"],
		"notice_type":"candidate",
		"title":{"value":"大型市政工程候选人公示"},
		"lots":`+lotJSON+`
	}`), &candFact)

	if candFact.matches(searchapi.PublicQuery{Winner: "中铁勘察所"}, ref, discAll) {
		t.Fatalf("expected candidate consortium member NOT to match strict Winner query")
	}
	if candFact.matches(searchapi.PublicQuery{Winner: "上海设计分院"}, ref, discAll) {
		t.Fatalf("expected candidate consortium member NOT to match strict Winner query")
	}
	if !candFact.matches(searchapi.PublicQuery{Candidate: "中铁勘察所"}, ref, discAll) {
		t.Fatalf("expected candidate consortium member >10 rank to match Candidate query")
	}
	if !candFact.matches(searchapi.PublicQuery{Candidate: "上海设计分院"}, ref, discAll) {
		t.Fatalf("expected candidate consortium member to match Candidate query")
	}
	hit := buildNoticeHit(ref, candFact)
	if len(hit.Summary.Candidates) != 10 {
		t.Fatalf("expected summary.Candidates capped to 10, got %d (%v)", len(hit.Summary.Candidates), hit.Summary.Candidates)
	}

	// 2. CJK + ASCII boundary requirement matching parity (ISO9001认证 / 建筑工程（二级） / 施工总承包、安全生产).
	var reqFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:synthetic"],
		"notice_type":"tender",
		"title":{"value":"智慧园区综合工程招标公告"},
		"lots":[{
			"requirements":[
				{"text":{"value":"具备建筑工程施工总承包二级及以上资质和有效的安全生产许可证"}},
				{"text":{"value":"通过ISO9001质量管理体系认证"}}
			]
		}]
	}`), &reqFact)
	for _, rq := range []string{"ISO9001认证", "建筑工程（二级）", "施工总承包、安全生产", "ISO-9001"} {
		if !reqFact.matches(searchapi.PublicQuery{Requirement: rq}, ref, discAll) {
			t.Fatalf("expected requirement query %q to match cjk-aligned authority", rq)
		}
	}
	if reqFact.matches(searchapi.PublicQuery{Requirement: "---"}, ref, discAll) {
		t.Fatalf("expected punctuation-only requirement query not to match")
	}

	// 3. Brand normalization matches wrapper aliases (H3C -> 新华三, 迈瑞医疗 -> 迈瑞) and rejects stone junk (山西黑).
	var brandFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:synthetic"],
		"notice_type":"tender",
		"title":{"value":"实验室升级及石材采购招标公告"},
		"lots":[{"items":[{"name":{"value":"核心交换机"},"brand_required":{"value":"H3C、山西黑"}}]}]
	}`), &brandFact)
	bHit := buildNoticeHit(ref, brandFact)
	if !slices.Equal(bHit.Summary.Brands, []string{"新华三"}) {
		t.Fatalf("expected collapsed canonical brand [新华三] without 山西黑, got %v", bHit.Summary.Brands)
	}
	if !brandFact.matches(searchapi.PublicQuery{Brand: "H3C"}, ref, discAll) {
		t.Fatalf("expected q.Brand=H3C to match canonical brand 新华三")
	}

	// 4. Non-terminal amendment inherits ProjectLink deadline while terminal award does NOT.
	ddlTime := time.Date(2026, 12, 25, 1, 30, 0, 0, time.UTC)
	var amdFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:synthetic"],
		"notice_type":"amendment",
		"title":{"value":"某工程更正公告"}
	}`), &amdFact)
	amdFact.ProjectLink = &dataapi.FactProjectLink{
		ProjectID:   "pp_01JXYZ00000000000000000010",
		Stage:       "amended",
		NoticeCount: 2,
	}
	amdFact.ProjectLink.BidSubmissionAt.SetTo(ddlTime)
	if !amdFact.matches(searchapi.PublicQuery{DeadlineFrom: func() *time.Time { t := ddlTime.Add(-time.Hour); return &t }()}, ref, discAll) {
		t.Fatalf("expected amendment to inherit ProjectLink.BidSubmissionAt for DeadlineFrom filter")
	}
	amdHit := buildNoticeHit(ref, amdFact)
	if amdHit.Summary.DeadlineAt == nil || !amdHit.Summary.DeadlineAt.Equal(ddlTime) {
		t.Fatalf("expected amendment summary.DeadlineAt=%v, got %v", ddlTime, amdHit.Summary.DeadlineAt)
	}

	// 5. Wave 4A single-province/city portal region fallback in matches + buildNoticeHit; national portal stays empty.
	var fbFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:hubei-ggzy-construction"],
		"notice_type":"tender",
		"title":{"value":"湖北某工程招标公告"}
	}`), &fbFact)
	if !fbFact.matches(searchapi.PublicQuery{Region: "420000"}, ref, map[string]bool{"public:hubei-ggzy-construction": true}) {
		t.Fatalf("expected hubei-ggzy-construction notice without explicit location to match region=420000")
	}
	fbHit := buildNoticeHit(ref, fbFact)
	if fbHit.Summary.Region != "420000" || fbHit.Summary.RegionName != "湖北省" {
		t.Fatalf("expected fallback Region=420000 RegionName=湖北省, got %q / %q", fbHit.Summary.Region, fbHit.Summary.RegionName)
	}
	fbFact.Region.Code = "420100"
	fbFact.cachedRegionOK = false
	fbExplicitHit := buildNoticeHit(ref, fbFact)
	if fbExplicitHit.Summary.Region != "420100" {
		t.Fatalf("expected explicit location 420100 to override fallback, got %q", fbExplicitHit.Summary.Region)
	}
	var natFact publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`",
		"version":1,
		"classification":"public",
		"info_domain":"INF-PROC",
		"rights_tags":["public:national-public-resources"],
		"notice_type":"tender",
		"title":{"value":"全国某工程招标公告"}
	}`), &natFact)
	natHit := buildNoticeHit(ref, natFact)
	if natHit.Summary.Region != "" || natFact.matches(searchapi.PublicQuery{Region: "420000"}, ref, map[string]bool{"public:national-public-resources": true}) {
		t.Fatalf("expected national portal without location never to get fallback region, got %q", natHit.Summary.Region)
	}
}

func TestPublicSearchPrimaryEvidenceID(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	evTitle := "ev_01AAAAAAAAAAAAAAAAAAAAAAA1"
	evBudget := "ev_01AAAAAAAAAAAAAAAAAAAAAAA2"
	evLot := "ev_01AAAAAAAAAAAAAAAAAAAAAAA3"
	evAward := "ev_01AAAAAAAAAAAAAAAAAAAAAAA4"

	// 1) Unlinked notice prioritizes substantive amount (budget) ahead of title
	var f1 publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"未聚合招标公告","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evTitle+`"}},
		"budget":{"value":"100000","currency":"CNY","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evBudget+`"}}
	}`), &f1); err != nil {
		t.Fatal(err)
	}
	h1 := buildNoticeHit(ref, f1)
	if h1.Summary == nil || h1.Summary.ProjectID != "" || h1.Summary.PrimaryEvidenceID != evBudget {
		t.Fatalf("expected substantive budget primary_evidence_id=%s, got %+v", evBudget, h1.Summary)
	}

	// 2) Award/bid result price beats budget/buyer/title
	var f2 publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"award",
		"title":{"value":"某工程中标公告","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evTitle+`"}},
		"budget":{"value":"200000","currency":"CNY","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evBudget+`"}},
		"award_amount":{"value":"185000","currency":"CNY","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evAward+`"}}
	}`), &f2); err != nil {
		t.Fatal(err)
	}
	h2 := buildNoticeHit(ref, f2)
	if h2.Summary == nil || h2.Summary.PrimaryEvidenceID != evAward {
		t.Fatalf("expected award_amount primary_evidence_id=%s, got %+v", evAward, h2.Summary)
	}

	// 3) Lot requirement provenance beats fallback title when top-level amounts are absent
	var f3 publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"标包溯源测试","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evTitle+`"}},
		"lots":[{"lot_key":"1","requirements":[{"kind":"qualification","text":{"value":"一级建造师","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evLot+`"}}}]}]
	}`), &f3); err != nil {
		t.Fatal(err)
	}
	h3 := buildNoticeHit(ref, f3)
	if h3.Summary == nil || h3.Summary.PrimaryEvidenceID != evLot {
		t.Fatalf("expected lot fallback %s ahead of title, got %+v", evLot, h3.Summary)
	}

	// 4) Title serves as final fallback when no other field has valid ev_
	var f4 publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"仅标题证据","prov":{"confidence":0.9,"method":"rule","evidence_ref":"`+evTitle+`"}}
	}`), &f4); err != nil {
		t.Fatal(err)
	}
	h4 := buildNoticeHit(ref, f4)
	if h4.Summary == nil || h4.Summary.PrimaryEvidenceID != evTitle {
		t.Fatalf("expected title fallback %s, got %+v", evTitle, h4.Summary)
	}

	// 5) Empty when no valid ev_ exists anywhere
	var f5 publicFactFields
	if err := json.Unmarshal([]byte(`{"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],"title":{"value":"无证据"}}`), &f5); err != nil {
		t.Fatal(err)
	}
	h5 := buildNoticeHit(ref, f5)
	if h5.Summary != nil {
		t.Fatalf("expected nil summary with no valid fields other than title, got %+v", h5.Summary)
	}
}

func TestWave5BProjectionParityNormalizationAndGuards(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	rights := map[string]bool{"public:test": true}

	// 1) Pure supervision labeled works -> services, 119.62B budget suppressed, glued buyer stripped,
	// junk brands dropped, and requirement(kind=authorization) overrides false lot flag.
	var supFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender","procurement_category":"works",
		"title":{"value":"S36高速环境保护技术服务及工程监理招标公告"},
		"buyer":{"name_raw":"中国安能集团第二工程局有限公司 二、招标项目名称：S36项目"},
		"budget":{"value":"11962000000","currency":"CNY","raw":"11962000000元"},
		"lots":[{
			"authorization_required":false,
			"requirements":[{"kind":"authorization","text":{"value":"须提供生产厂家授权书或原厂售后服务承诺"}}],
			"items":[
				{"name":{"value":"图书"},"brand_required":{"value":"图书"}},
				{"name":{"value":"种子"},"brand_required":{"value":"宝萝1号"}},
				{"name":{"value":"设备"},"brand_required":{"value":"迈瑞"}}
			]
		}]
	}`), &supFact); err != nil {
		t.Fatal(err)
	}
	supHit := buildNoticeHit(ref, supFact)
	if supHit.Summary.ProcurementCategory != "services" {
		t.Fatalf("expected services, got %q", supHit.Summary.ProcurementCategory)
	}
	if supHit.Summary.Buyer != "中国安能集团第二工程局有限公司" {
		t.Fatalf("expected stripped buyer, got %q", supHit.Summary.Buyer)
	}
	if supHit.Summary.BudgetCNY != nil || supHit.Summary.EffectiveAmountCNY != nil {
		t.Fatalf("expected 119.62B service budget suppressed, got %+v", supHit.Summary)
	}
	if len(supHit.Summary.Brands) != 1 || supHit.Summary.Brands[0] != "迈瑞" {
		t.Fatalf("expected only [迈瑞], got %+v", supHit.Summary.Brands)
	}
	if supHit.Summary.AuthorizationRequired == nil || !*supHit.Summary.AuthorizationRequired {
		t.Fatalf("expected authorization_required=true override, got %+v", supHit.Summary.AuthorizationRequired)
	}
	if !supFact.matches(searchapi.PublicQuery{ProcurementCategory: "services"}, ref, rights) {
		t.Fatalf("expected normalized services to match query")
	}

	// 2) School playground 75.784B suppressed; contact tail stripped; consortium member suffixes stripped.
	var schoolFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"contract",
		"title":{"value":"四川省南部县职业技术学校运动场建设项目合同公告"},
		"buyer":{"name_raw":"隆回县自来水公司、隆回县花门街道桃洪西路48号、周章卫、13707398908"},
		"contract":{
			"amount_kind":"fixed",
			"amount":{"value":"7578400000","currency":"CNY","raw":"7578400000.00"},
			"supplier":{"name_raw":"中铁十二局集团有限公司，中铁十二局第一工程有限公司（联合体成员1），中享设计集团有限公司（联合体成员二）"}
		}
	}`), &schoolFact); err != nil {
		t.Fatal(err)
	}
	sh := buildNoticeHit(ref, schoolFact)
	if sh.Summary.ProcurementCategory != "works" || sh.Summary.Buyer != "隆回县自来水公司" || sh.Summary.AwardAmountCNY != nil {
		t.Fatalf("unexpected school summary: %+v", sh.Summary)
	}
	if len(sh.Summary.Winners) != 3 || sh.Summary.Winners[1] != "中铁十二局第一工程有限公司" || sh.Summary.Winners[2] != "中享设计集团有限公司" {
		t.Fatalf("unexpected cleaned consortium winners: %+v", sh.Summary.Winners)
	}

	// 3) Genuine urban village EPC >= 20B is kept, while tiny 92.68803 / 1 / 单价：192.00元 are rejected.
	var epcFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"award",
		"title":{"value":"某学校周边城中村改造工程总承包中标结果公告"},
		"lots":[{
			"bid_results":[{"stage":"award","price_kind":"total","price":{"value":"2000000000","currency":"CNY","raw":"20亿元"},"bidder":{"name_raw":"安徽建工（联合体成员1：中铁四局，联合体成员2：中建三局）"}}]
		}]
	}`), &epcFact); err != nil {
		t.Fatal(err)
	}
	eh := buildNoticeHit(ref, epcFact)
	if eh.Summary.AwardAmountCNY == nil || *eh.Summary.AwardAmountCNY != 2000000000 || len(eh.Summary.Winners) != 3 {
		t.Fatalf("expected kept 20B EPC award & split consortium, got %+v", eh.Summary)
	}
	for _, bad := range []publicMoneyField{
		{Value: "92.68803", Currency: "CNY", Raw: "92.688030元"},
		{Value: "1", Currency: "CNY", Raw: "1元"},
		{Value: "192.00", Currency: "CNY", Raw: "单价：192.00元"},
	} {
		if _, ok := parseCNYAmount(&bad); ok {
			t.Fatalf("expected tiny/unit-rate money rejected: %+v", bad)
		}
	}

	// 4) Single-province cross-check overrides cross-province false positives while preserving intra-province & national portals.
	if got := effectiveRegionCodeFromRaw("320321", []string{"public:jiangxi-ggzy-construction"}); got != "320321" {
		// Sanity check unknown source does not coerce
		t.Fatalf("expected unknown source to preserve raw code, got %q", got)
	}
	if got := effectiveRegionCodeFromRaw("320321", []string{"public:jiangxi-ggzy-announcements"}); got != "360000" {
		t.Fatalf("expected jiangxi cross-province 320321 -> 360000, got %q", got)
	}
	if got := effectiveRegionCodeFromRaw("652800", []string{"public:sichuan-ggzy-construction"}); got != "510000" {
		t.Fatalf("expected sichuan cross-province 652800 -> 510000, got %q", got)
	}
	if got := effectiveRegionCodeFromRaw("420100", []string{"public:hubei-ggzy-construction"}); got != "420100" {
		t.Fatalf("expected intra-province 420100 preserved on hubei, got %q", got)
	}
	if got := effectiveRegionCodeFromRaw("320321", []string{"public:national-public-resources"}); got != "320321" {
		t.Fatalf("expected national portal code preserved, got %q", got)
	}

	// 5) Wave 6 Python-Go parity: multi-lot budget.raw sum, single-lot budget > 1.5*max_price effective amount,
	//    EPC-监理 -> services, brand aliases/company-suffix filtering, and result-amendment stage -> awarded.
	var wave6Fact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"procurement_category":"works",
		"title":{"value":"怀远经开区汽车零部件产业园建设一期项目EPC监理招标公告"},
		"budget":{"value":"2000000000","currency":"CNY","raw":"200000万元"},
		"max_price":{"value":"13250000","currency":"CNY","raw":"1325.00万元"},
		"lots":[{"items":[{"name":{"value":"设备"},"brand_required":{"value":"国产化、FibroScan、Center、XX制衣总厂、深圳开立、联想智慧科技、上海联影医疗科技有限公司"}}]}]
	}`), &wave6Fact); err != nil {
		t.Fatal(err)
	}
	w6h := buildNoticeHit(ref, wave6Fact)
	if w6h.Summary.ProcurementCategory != "services" {
		t.Fatalf("expected EPC-监理 -> services, got %q", w6h.Summary.ProcurementCategory)
	}
	if w6h.Summary.MaxPriceCNY == nil || *w6h.Summary.MaxPriceCNY != 13250000 {
		t.Fatalf("expected valid max_price 13250000 kept, got %v", w6h.Summary.MaxPriceCNY)
	}
	if w6h.Summary.EffectiveAmountCNY == nil || *w6h.Summary.EffectiveAmountCNY != 13250000 {
		t.Fatalf("expected effective_amount_cny=13250000 over parent total investment, got %v", w6h.Summary.EffectiveAmountCNY)
	}
	wantW6Brands := []string{"开立", "联想", "联影"}
	if !slices.Equal(w6h.Summary.Brands, wantW6Brands) {
		t.Fatalf("expected %v brands, got %v", wantW6Brands, w6h.Summary.Brands)
	}

	var multiLotFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"amendment",
		"title":{"value":"固镇县公安局机房搬迁及改造项目采购结果变更公告"},
		"budget":{"value":"178400","currency":"CNY","raw":"第1包17.84万元;第2包33.45万元"}
	}`), &multiLotFact); err != nil {
		t.Fatal(err)
	}
	mlh := buildNoticeHit(ref, multiLotFact)
	if mlh.Summary.BudgetCNY == nil || *mlh.Summary.BudgetCNY != 512900 {
		t.Fatalf("expected multi-lot sum 512900, got %v", mlh.Summary.BudgetCNY)
	}
	if mlh.Summary.ProjectStage != "awarded" {
		t.Fatalf("expected result-amendment stage awarded, got %q", mlh.Summary.ProjectStage)
	}

	// 6) Wave 7B Go authority parity:
	//    - zero / unitless ￥84.867 / <1000 budget / colon-less 单价0.45元 / 元/株 suppressed (while 100.004 preserved)
	//    - 总投资 budget > 1.05 * max_price prefers control price as effective_amount_cny
	//    - 医疗器械生产企业许可证 does not trigger authorization_required
	//    - pure guard/property service drops security_weak_current while 道闸 preserves it
	//    - Karl Storz canonicalizes to 卡尔史托斯
	//    - trailing （/） stripped & parenthetical consortium split without corrupting （集团）/（有限合伙）
	var w7Guard publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"某单位物业保安服务采购招标公告"},
		"budget":{"value":"0","currency":"CNY","raw":"0元"},
		"max_price":{"value":"84.867","currency":"CNY","raw":"￥84.867"},
		"subject_categories":[{"category":{"code":"security_weak_current"}},{"category":{"code":"property_service"}}],
		"lots":[{
			"requirements":[{"kind":"authorization","text":{"value":"须具有医疗器械生产企业许可证及辐射安全许可证"}}],
			"items":[{"name":{"value":"腹腔镜"},"brand_required":{"value":"Karl Storz"}}]
		}]
	}`), &w7Guard); err != nil {
		t.Fatal(err)
	}
	w7gh := buildNoticeHit(ref, w7Guard)
	if w7gh.Summary.BudgetCNY != nil || w7gh.Summary.MaxPriceCNY != nil || w7gh.Summary.EffectiveAmountCNY != nil {
		t.Fatalf("expected 0 / unitless ￥84.867 amounts suppressed, got %+v", w7gh.Summary)
	}
	if w7gh.Summary.AuthorizationRequired != nil && *w7gh.Summary.AuthorizationRequired {
		t.Fatalf("expected license-only requirement not to trigger authorization_required")
	}
	if !slices.Equal(w7gh.Summary.Categories, []string{"property_service"}) || w7Guard.hasCategory("security_weak_current") {
		t.Fatalf("expected pure guard notice to drop security_weak_current, got %v", w7gh.Summary.Categories)
	}
	if !slices.Equal(w7gh.Summary.Brands, []string{"卡尔史托斯"}) {
		t.Fatalf("expected Karl Storz -> [卡尔史托斯], got %v", w7gh.Summary.Brands)
	}

	var w7Gate publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"award",
		"title":{"value":"某小区物业安保及智慧道闸安防设施中标公告"},
		"budget":{"value":"500000","currency":"CNY","raw":"总投资50万元"},
		"max_price":{"value":"450000","currency":"CNY","raw":"45万元"},
		"subject_categories":[{"category":{"code":"security_weak_current"}}],
		"lots":[{
			"requirements":[{"kind":"authorization","text":{"value":"须提供原厂项目授权书"}}],
			"bid_results":[
				{"stage":"award","bidder":{"name_raw":"安徽建工路港建设集团有限公司（/）"}},
				{"stage":"award","bidder":{"name_raw":"合肥城建投资控股有限公司（中铁四局集团有限公司、中铁建工集团有限公司）"}},
				{"stage":"award","bidder":{"name_raw":"中煤科工重庆设计研究院（集团）有限公司"}},
				{"stage":"award","bidder":{"name_raw":"合肥高新创业投资中心（有限合伙）"}}
			]
		}]
	}`), &w7Gate); err != nil {
		t.Fatal(err)
	}
	w7ah := buildNoticeHit(ref, w7Gate)
	if !w7Gate.hasCategory("security_weak_current") {
		t.Fatalf("expected 道闸 cue to retain security_weak_current")
	}
	if w7ah.Summary.AuthorizationRequired == nil || !*w7ah.Summary.AuthorizationRequired {
		t.Fatalf("expected explicit OEM authorization letter to trigger authorization_required")
	}
	if w7ah.Summary.EffectiveAmountCNY == nil || *w7ah.Summary.EffectiveAmountCNY != 450000 {
		t.Fatalf("expected 总投资 1.11x budget to prefer control price 450000, got %v", w7ah.Summary.EffectiveAmountCNY)
	}
	wantWinners := []string{
		"安徽建工路港建设集团有限公司",
		"合肥城建投资控股有限公司",
		"中铁四局集团有限公司",
		"中铁建工集团有限公司",
		"中煤科工重庆设计研究院(集团)有限公司",
		"合肥高新创业投资中心(有限合伙)",
	}
	if !slices.Equal(w7ah.Summary.Winners, wantWinners) {
		t.Fatalf("unexpected Wave 7B winners: got %v, want %v", w7ah.Summary.Winners, wantWinners)
	}
	allW7Names, _ := w7Gate.winners()
	if !slices.Contains(allW7Names, "合肥高新创业投资中心(有限合伙)") {
		t.Fatalf("expected (有限合伙) org preserved intact, got %v", allW7Names)
	}
	for _, bad := range []publicMoneyField{
		{Value: "84.867", Currency: "CNY", Raw: "￥84.867"},
		{Value: "0.45", Currency: "CNY", Raw: "单价0.45元"},
		{Value: "35", Currency: "CNY", Raw: "35元/株"},
	} {
		if _, ok := parseCNYAmount(&bad); ok {
			t.Fatalf("expected Wave 7B noisy money rejected: %+v", bad)
		}
	}
	zeroAward := publicFactFields{
		NoticeType:  "award",
		AwardAmount: &publicMoneyField{Value: "0", Currency: "CNY", Raw: "0元"},
	}
	if _, ok := zeroAward.deriveAwardCNY(); ok {
		t.Fatalf("expected zero award_amount_cny suppressed on search projection")
	}
}

func TestWave8APrecisionParityControlPriceCategoryAndBrands(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}

	// 1. works 1.15x control-price preference
	var wkFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender","procurement_category":"works",
		"title":{"value":"某高速特大桥工程施工招标公告"},
		"budget":{"value":"1081227800","currency":"CNY","raw":"108122.78万元"},
		"max_price":{"value":"728087300","currency":"CNY","raw":"72808.73万元"},
		"lots":[{"lot_key":"1"}]
	}`), &wkFact); err != nil {
		t.Fatal(err)
	}
	wkh := buildNoticeHit(ref, wkFact)
	if wkh.Summary.EffectiveAmountCNY == nil || *wkh.Summary.EffectiveAmountCNY != 728087300 {
		t.Fatalf("expected works 1.485x budget to prefer control price 728087300, got %v", wkh.Summary.EffectiveAmountCNY)
	}

	// 2. Non-medical industrial/vet suppression + guard/logistics suppression of both sec_weak & it_software
	var nmFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"某材料研究院高能工业CT及超导X射线激光平台采购公告"},
		"subject_categories":[{"category":{"code":"medical_equipment"}},{"category":{"code":"industrial_equipment"}}],
		"lots":[{"lot_key":"1","items":[
			{"name":{"value":"激光检测平台"},"brand_required":{"value":"飞利浦医疗"}},
			{"name":{"value":"恒温空调"},"brand_required":{"value":"GREE格力"}}
		]}]
	}`), &nmFact); err != nil {
		t.Fatal(err)
	}
	nmh := buildNoticeHit(ref, nmFact)
	if nmFact.hasCategory("medical_equipment") || slices.Contains(nmh.Summary.Categories, "medical_equipment") {
		t.Fatalf("expected non-medical industrial CT/X-ray/laser to suppress medical_equipment, got %v", nmh.Summary.Categories)
	}
	if !slices.Equal(nmh.Summary.Brands, []string{"飞利浦", "格力"}) {
		t.Fatalf("expected brand canonical aliases [飞利浦 格力], got %v", nmh.Summary.Brands)
	}

	var gdFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"某高校校园秩序维护及后勤保障服务招标公告"},
		"subject_categories":[{"category":{"code":"security_weak_current"}},{"category":{"code":"it_software"}},{"category":{"code":"property_service"}}]
	}`), &gdFact); err != nil {
		t.Fatal(err)
	}
	gdh := buildNoticeHit(ref, gdFact)
	if !slices.Equal(gdh.Summary.Categories, []string{"property_service"}) || gdFact.hasCategory("it_software") || gdFact.hasCategory("security_weak_current") {
		t.Fatalf("expected pure guard/logistics to suppress both sec_weak and it_software, got %v", gdh.Summary.Categories)
	}
}

func TestWave8AExcludeCategoriesNormalizeAndAuthorityParity(t *testing.T) {
	normReq, conflict := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
		Query: searchapi.PublicQuery{
			Domain:            "INF-PROC",
			Categories:        []string{"信息化"},
			ExcludeCategories: []string{"医疗器械", "物业"},
		},
		PageSize: 10,
	})
	if conflict != "" {
		t.Fatalf("unexpected conflict: %s", conflict)
	}
	if !slices.Equal(normReq.Query.ExcludeCategories, []string{"medical_equipment", "property_service"}) {
		t.Fatalf("expected normalized exclude_categories, got %+v", normReq.Query.ExcludeCategories)
	}
	if msg := validatePublicQueryDetail(normReq.Query); msg != "" {
		t.Fatalf("unexpected validation error: %s", msg)
	}

	// Conflicts with single Category or all Categories
	if _, c1 := normalizePublicQuery(searchapi.PublicQuery{Category: "医疗器械", ExcludeCategories: []string{"medical_equipment"}}); c1 == "" {
		t.Fatalf("expected conflict between category and exclude_categories")
	}
	if _, c2 := normalizePublicQuery(searchapi.PublicQuery{Categories: []string{"it_software"}, ExcludeCategories: []string{"it_software", "property_service"}}); c2 == "" {
		t.Fatalf("expected conflict when exclude_categories excludes all categories")
	}
	// Invalid exclude_categories rejected by validatePublicQueryDetail
	if msg := validatePublicQueryDetail(searchapi.PublicQuery{ExcludeCategories: []string{"not_a_real_cat"}}); msg == "" {
		t.Fatalf("expected invalid exclude_categories code to be rejected")
	}
	if !hasProcurementMetaFilter(searchapi.PublicQuery{ExcludeCategories: []string{"property_service"}}) {
		t.Fatalf("expected hasProcurementMetaFilter to detect ExcludeCategories")
	}

	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	rights := map[string]bool{"public:test": true}
	var multiFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],
		"notice_type":"tender",
		"title":{"value":"智慧医院CT影像设备及信息化平台采购招标公告"},
		"subject_categories":[{"category":{"code":"it_software"}},{"category":{"code":"medical_equipment"}}]
	}`), &multiFact); err != nil {
		t.Fatal(err)
	}
	if multiFact.matches(normReq.Query, ref, rights) {
		t.Fatalf("expected exclude_categories=[medical_equipment property_service] to exclude notice carrying medical_equipment")
	}
	normReq.Query.ExcludeCategories = []string{"property_service"}
	if !multiFact.matches(normReq.Query, ref, rights) {
		t.Fatalf("expected exclude_categories=[property_service] to retain notice without property_service")
	}
}

func TestWave9ASMEReservedTriStateAndSummary(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	rights := map[string]bool{"public:test": true}

	parseFact := func(smePolicy string) publicFactFields {
		var condJSON string
		if smePolicy != "" {
			b, _ := json.Marshal(smePolicy)
			condJSON = `,"lots":[{"lot_key":"1","conditions":{"sme_policy":{"value":` + string(b) + `}}}]`
		}
		var f publicFactFields
		if err := json.Unmarshal([]byte(`{"classification":"public","info_domain":"INF-PROC","rights_tags":["public:test"],"notice_type":"tender","title":{"value":"智慧校园采购公告"}`+condJSON+`}`), &f); err != nil {
			t.Fatal(err)
		}
		return f
	}

	pos := parseFact("本项目专门面向中小企业采购。")
	neg := parseFact("非专门面向中小企业采购，给予小微企业10%价格扣除。")
	unstated := parseFact("")
	titleLeak := parseFact("某市中小企业发展中心大楼物业项目")

	smeTrue, smeFalse := true, false
	if !pos.matches(searchapi.PublicQuery{SMEReserved: &smeTrue}, ref, rights) {
		t.Fatal("expected sme_reserved=true to match reserved notice")
	}
	if neg.matches(searchapi.PublicQuery{SMEReserved: &smeTrue}, ref, rights) || unstated.matches(searchapi.PublicQuery{SMEReserved: &smeTrue}, ref, rights) {
		t.Fatal("expected sme_reserved=true to reject non-reserved and unstated notices")
	}
	if pos.matches(searchapi.PublicQuery{SMEReserved: &smeFalse}, ref, rights) {
		t.Fatal("expected sme_reserved=false to exclude reserved notice")
	}
	if !neg.matches(searchapi.PublicQuery{SMEReserved: &smeFalse}, ref, rights) {
		t.Fatal("expected strict sme_reserved=false to keep explicit non-reserved notice")
	}
	if unstated.matches(searchapi.PublicQuery{SMEReserved: &smeFalse}, ref, rights) ||
		titleLeak.matches(searchapi.PublicQuery{SMEReserved: &smeFalse}, ref, rights) {
		t.Fatal("expected strict sme_reserved=false to exclude unstated notices")
	}
	if pos.matches(searchapi.PublicQuery{ExcludeSMEReserved: &smeTrue}, ref, rights) {
		t.Fatal("expected exclude_sme_reserved=true to exclude reserved notice")
	}
	if !neg.matches(searchapi.PublicQuery{ExcludeSMEReserved: &smeTrue}, ref, rights) ||
		!unstated.matches(searchapi.PublicQuery{ExcludeSMEReserved: &smeTrue}, ref, rights) ||
		!titleLeak.matches(searchapi.PublicQuery{ExcludeSMEReserved: &smeTrue}, ref, rights) {
		t.Fatal("expected exclude_sme_reserved=true to keep explicit non-reserved and unstated open tenders")
	}

	posHit := buildNoticeHit(ref, pos)
	negHit := buildNoticeHit(ref, neg)
	unstatedHit := buildNoticeHit(ref, unstated)
	if posHit.Summary == nil || posHit.Summary.SMEReserved == nil || !*posHit.Summary.SMEReserved {
		t.Fatalf("expected summary.sme_reserved=true, got %+v", posHit.Summary)
	}
	if negHit.Summary == nil || negHit.Summary.SMEReserved == nil || *negHit.Summary.SMEReserved {
		t.Fatalf("expected summary.sme_reserved=false, got %+v", negHit.Summary)
	}
	if unstatedHit.Summary != nil && unstatedHit.Summary.SMEReserved != nil {
		t.Fatalf("expected summary.sme_reserved omitted on unstated notice, got %+v", unstatedHit.Summary)
	}
}

func TestWave9BJunkBrandAndWinnerHeaderFiltering(t *testing.T) {
	raw := `{
		"id": "ntc_01JXYZ0000000000000000009B",
		"version": 1,
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:national-public-resources"],
		"notice_type": "award",
		"published_at": {"value": "2026-12-06T00:00:00Z"},
		"observed_at": "2026-12-06T00:00:00Z",
		"title": {"value": "执法能力提升项目中标结果公告"},
		"lots": [{
			"lot_key": "1",
			"items": [
				{"name": {"value": "测温仪"}, "brand_required": {"value": "精密"}},
				{"name": {"value": "执法终端"}, "brand_required": {"value": "华为"}}
			],
			"bid_results": [
				{"stage": "award", "is_winner": true, "bidder": {"name_raw": "中标价格"}},
				{"stage": "award", "is_winner": true, "bidder": {"name_raw": "项目经理"}},
				{"stage": "award", "is_winner": true, "bidder": {"name_raw": "内蒙古钜犀实验室科技有限公司"}}
			]
		}]
	}`
	var f publicFactFields
	if err := json.Unmarshal([]byte(raw), &f); err != nil {
		t.Fatal(err)
	}
	brands := f.brands()
	if slices.Contains(brands, "精密") || !slices.Contains(brands, "华为") {
		t.Fatalf("expected junk brand 精密 filtered and 华为 kept, got %v", brands)
	}
	winners, _ := f.winners()
	if !slices.Equal(winners, []string{"内蒙古钜犀实验室科技有限公司"}) {
		t.Fatalf("expected header noise filtered from winners, got %v", winners)
	}
}

func TestWave10AProjectionHygieneBrandsAndLosingBidderGuard(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	raw := `{
		"id": "` + testPublicNotice + `",
		"version": 1,
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:beijing-ggzy"],
		"notice_type": "award",
		"procurement_category": "works",
		"published_at": {"value": "2026-12-07T00:00:00Z"},
		"observed_at": "2026-12-07T00:00:00Z",
		"title": {"value": "南京市市政道路运维服务及继续教育培训项目"},
		"subject_categories": [{"category": {"code": "it_software"}}],
		"buyer": {"name_raw": "&&&招标人盖章位置2&&&南京百子城市建设有限公司"},
		"lots": [{
			"lot_key": "1",
			"items": [{"name": {"value": "复合机"}, "brand_required": {"value": "Fuji Xerox / Epson"}}],
			"bid_results": [
				{
					"stage": "award", "is_winner": true, "rank": 1, "price_kind": "total",
					"price": {"value": "0", "currency": "CNY", "raw": "925047800 .00元"},
					"bidder": {"name_raw": "<【联合体】中建三局第二建设工程有限责任公司-中外建华诚工程技术集团有限公司对项目F0SG202600567投标>"}
				},
				{
					"stage": "award", "is_winner": false, "rank": 2, "price_kind": "total",
					"price": {"value": "930000000", "currency": "CNY", "raw": "930000000元"},
					"bidder": {"name_raw": "未中标陪跑公司"}
				},
				{"stage": "award", "is_winner": true, "rank": 3, "bidder": {"name_raw": "中标供应商地址"}}
			]
		}]
	}`
	var f publicFactFields
	if err := json.Unmarshal([]byte(raw), &f); err != nil {
		t.Fatal(err)
	}
	hit := buildNoticeHit(ref, f)
	if hit.Summary.Buyer != "南京百子城市建设有限公司" {
		t.Fatalf("expected cleaned buyer, got %q", hit.Summary.Buyer)
	}
	if !slices.Equal(hit.Summary.Winners, []string{"中建三局第二建设工程有限责任公司", "中外建华诚工程技术集团有限公司"}) {
		t.Fatalf("unexpected winners: %v", hit.Summary.Winners)
	}
	if hit.Summary.AwardAmountCNY == nil || *hit.Summary.AwardAmountCNY != 925047800.0 {
		t.Fatalf("expected spaced decimal repaired award amount 925047800.0, got %v", hit.Summary.AwardAmountCNY)
	}
	if hit.Summary.ProcurementCategory != "services" {
		t.Fatalf("expected services, got %q", hit.Summary.ProcurementCategory)
	}
	if !slices.Equal(hit.Summary.Brands, []string{"富士施乐", "爱普生"}) {
		t.Fatalf("expected unified brands [富士施乐 爱普生], got %v", hit.Summary.Brands)
	}

	var tonerFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],
		"notice_type":"award","title":{"value":"某委关于硒鼓的网上超市采购项目成交公告"},
		"search_keywords":[{"keyword":"超聚变"}],
		"lots":[{"lot_key":"1","items":[
			{"name":{"value":"硒鼓"},"brand_required":{"value":"富士施乐"}},
			{"name":{"value":"胶片"},"brand_required":{"value":"富士胶片"}},
			{"name":{"value":"打印机"},"brand_required":{"value":"惠普"}}
		]}]
	}`), &tonerFact); err != nil {
		t.Fatal(err)
	}
	if thit := buildNoticeHit(ref, tonerFact); thit.Summary == nil || !slices.Equal(thit.Summary.Brands, []string{"富士施乐", "惠普"}) {
		t.Fatalf("expected 富士 suppressed when co-occurring with 富士施乐 on non-medical notice (and search_keywords excluded), got %v", thit.Summary)
	}
	if hit.Summary.Categories == nil || !slices.Equal(hit.Summary.Categories, []string{"it_software"}) {
		t.Fatalf("expected it_software kept, got %v", hit.Summary.Categories)
	}

	// Non-medical ultrasonic water meter title drops medical_equipment
	var meterFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],
		"notice_type":"tender","title":{"value":"某水务公司智能超声波水表采购公告"},
		"subject_categories":[{"category":{"code":"medical_equipment"}},{"category":{"code":"municipal_infrastructure"}}]
	}`), &meterFact); err != nil {
		t.Fatal(err)
	}
	if meterHit := buildNoticeHit(ref, meterFact); meterHit.Summary == nil || !slices.Equal(meterHit.Summary.Categories, []string{"municipal_infrastructure"}) {
		t.Fatalf("expected medical_equipment excluded on ultrasonic water meter title, got %+v", meterHit.Summary)
	}

	// pp_* procurement_project lot winners & award_amount projection (including awarded_items)
	ppRaw := `{
		"id": "pp_01JXYZ00000000000000000010",
		"version": 1,
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:beijing-ggzy"],
		"title": {"value": "某医院彩超设备采购项目"},
		"lots": [{
			"lot_key": "1",
			"award_amount": {"value": "3351403.26", "currency": "CNY", "raw": "3351403.26元"},
			"winners": [{
				"stage": "award",
				"is_winner": true,
				"bidder": {"name_raw": "上海市建工设计研究总院有限公司"},
				"awarded_items": [{
					"name": {"value": "数字化多普勒超声诊断仪"},
					"brand": {"value": "迈瑞"},
					"categories": [{"code": "medical_equipment"}]
				}]
			}]
		}]
	}`
	var ppf publicFactFields
	if err := json.Unmarshal([]byte(ppRaw), &ppf); err != nil {
		t.Fatal(err)
	}
	ppRef := searchapi.PublicRef{Kind: searchapi.PublicFact, Domain: "INF-PROC", ID: "pp_01JXYZ00000000000000000010", Version: "1"}
	ppHit := buildNoticeHit(ppRef, ppf)
	if !slices.Equal(ppHit.Summary.Winners, []string{"上海市建工设计研究总院有限公司"}) {
		t.Fatalf("expected pp winners populated, got %v", ppHit.Summary.Winners)
	}
	if ppHit.Summary.EffectiveAmountCNY == nil || *ppHit.Summary.EffectiveAmountCNY != 3351403.26 {
		t.Fatalf("expected pp effective_amount_cny=3351403.26, got %v", ppHit.Summary.EffectiveAmountCNY)
	}
	if !slices.Equal(ppHit.Summary.Categories, []string{"medical_equipment"}) || !ppf.hasCategory("medical_equipment") {
		t.Fatalf("expected pp categories from lot.winners.awarded_items, got %v", ppHit.Summary.Categories)
	}
	if !slices.Equal(ppHit.Summary.Brands, []string{"迈瑞"}) {
		t.Fatalf("expected pp brands=[迈瑞] from lot.winners.awarded_items, got %v", ppHit.Summary.Brands)
	}
	if texts := strings.Join(ppf.searchableTexts(ppRef.ID, ppHit.Summary.Winners, nil), " "); !strings.Contains(texts, "数字化多普勒超声诊断仪") {
		t.Fatalf("expected searchableTexts to include lot.winners.awarded_items, got %s", texts)
	}

	// Spaced decimal variations: trailing space after dot, fullwidth parenthesized unit, currency symbol without 元
	for _, tc := range []struct {
		raw  string
		want float64
	}{
		{"925047800. 00元", 925047800.0},
		{"1234 .50（万元）", 12345000.0},
		{"￥925,047,800 .00", 925047800.0},
	} {
		mf := &publicMoneyField{Value: "0", Currency: "CNY", Raw: tc.raw}
		r, ok := parseCNYRat(mf)
		if !ok {
			t.Fatalf("expected parseCNYRat(%q) to succeed", tc.raw)
		}
		got, _ := r.Float64()
		if got != tc.want {
			t.Fatalf("parseCNYRat(%q) = %v, want %v", tc.raw, got, tc.want)
		}
	}

	// Wave 10A budget guard parity: single-lot >=10x and ancillary >=2x suppress budget_cny
	for _, rawJSON := range []string{
		`{"id":"` + testPublicNotice + `","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"tender","procurement_category":"works","title":{"value":"某园区一期工程招标公告"},"budget":{"value":"2000000000","currency":"CNY","raw":"200000万元"},"max_price":{"value":"13250000","currency":"CNY","raw":"1325万元"},"lots":[{"lot_key":"1"}]}`,
		`{"id":"` + testPublicNotice + `","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"tender","title":{"value":"某医院大楼工程监理招标公告"},"budget":{"value":"12000000","currency":"CNY","raw":"1200万元"},"max_price":{"value":"5000000","currency":"CNY","raw":"500万元"}}`,
	} {
		var gf publicFactFields
		if err := json.Unmarshal([]byte(rawJSON), &gf); err != nil {
			t.Fatal(err)
		}
		gh := buildNoticeHit(ref, gf)
		if gh.Summary.BudgetCNY != nil {
			t.Fatalf("expected inflated budget suppressed, got %v for %s", *gh.Summary.BudgetCNY, rawJSON)
		}
		if gh.Summary.MaxPriceCNY == nil {
			t.Fatalf("expected max_price_cny preserved for %s", rawJSON)
		}
	}

	// Single-lot ancillary notice with inflated notice budget vs lot.budget (300M vs 2.33M -> 2330000)
	var supGF publicFactFields
	supJSON := `{"id":"` + testPublicNotice + `","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"tender","title":{"value":"中信银行合肥智算中心项目施工监理服务招标公告"},"budget":{"value":"300000000","currency":"CNY","raw":"30000万元"},"lots":[{"lot_key":"1","budget":{"value":"2330000","currency":"CNY","raw":"233万元"}}]}`
	if err := json.Unmarshal([]byte(supJSON), &supGF); err != nil {
		t.Fatal(err)
	}
	supHit := buildNoticeHit(ref, supGF)
	if supHit.Summary.BudgetCNY == nil || *supHit.Summary.BudgetCNY != 2330000 {
		t.Fatalf("expected single-lot supervision budget downgraded to 2330000, got %v", supHit.Summary.BudgetCNY)
	}

	// Wave 11A-1: brand unification, 海康路 exclusion, 机房屏蔽 exclusion, candidate noise & CJK space hygiene
	var w11GF publicFactFields
	w11JSON := `{
		"id":"` + testPublicNotice + `",
		"version":1,
		"info_domain":"INF-PROC",
		"classification":"public",
		"rights_tags":["public:test"],
		"notice_type":"candidate",
		"title":{"value":"海康路综合整治及医院耳鼻喉科设备一批采购"},
		"buyer":{"name_raw":"深圳市 龙岗区中心医院（无联合体）"},
		"subject_categories":[{"category":{"code":"medical_equipment"}}],
		"lots":[{
			"lot_key":"1",
			"items":[
				{"name":{"value":"交换机"},"brand_required":{"value":"华为 HUAWEI"}},
				{"name":{"value":"打印设备"},"brand_required":{"value":"Pantum、LANXUM、DASCOM、TOEC、联想至像"}}
			],
			"bid_results":[
				{"stage":"candidate","rank":1,"bidder":{"name_raw":"广西交通设 计集团有限公司（无联合体）"}},
				{"stage":"candidate","rank":2,"bidder":{"name_raw":"专家1"}},
				{"stage":"candidate","rank":3,"bidder":{"name_raw":"综合评估得分或备注"}},
				{"stage":"candidate","rank":4,"bidder":{"name_raw":"经评审的投标价（元）或否决投标理由"}},
				{"stage":"candidate","rank":5,"bidder":{"name_raw":"职务"}},
				{"stage":"candidate","rank":6,"bidder":{"name_raw":"职务（如有）"}},
				{"stage":"candidate","rank":7,"bidder":{"name_raw":"职称"}},
				{"stage":"candidate","rank":8,"bidder":{"name_raw":"专业医疗科技有限公司"}}
			]
		}]
	}`
	if err := json.Unmarshal([]byte(w11JSON), &w11GF); err != nil {
		t.Fatal(err)
	}
	w11Hit := buildNoticeHit(ref, w11GF)
	if w11Hit.Summary.Buyer != "深圳市龙岗区中心医院" {
		t.Fatalf("expected cleaned buyer, got %q", w11Hit.Summary.Buyer)
	}
	if !slices.Equal(w11Hit.Summary.Candidates, []string{"广西交通设计集团有限公司", "专业医疗科技有限公司"}) {
		t.Fatalf("expected only clean candidate, got %v", w11Hit.Summary.Candidates)
	}
	if w11Hit.Summary.ProcurementCategory != "goods" {
		t.Fatalf("expected goods procurement_category, got %q", w11Hit.Summary.ProcurementCategory)
	}
	for _, wantB := range []string{"华为", "奔图", "立思辰", "得实", "光电通", "联想"} {
		if !slices.Contains(w11Hit.Summary.Brands, wantB) {
			t.Fatalf("expected brand %q in %v", wantB, w11Hit.Summary.Brands)
		}
	}
	if slices.Contains(w11Hit.Summary.Brands, "海康威视") {
		t.Fatalf("expected 海康路 NOT to match 海康威视, got %v", w11Hit.Summary.Brands)
	}

	var shieldGF publicFactFields
	if err := json.Unmarshal([]byte(`{"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"tender","title":{"value":"某人民医院CT室机房屏蔽及射线防护改造工程"},"subject_categories":[{"category":{"code":"medical_equipment"}}]}`), &shieldGF); err != nil {
		t.Fatal(err)
	}
	if slices.Contains(buildNoticeHit(ref, shieldGF).Summary.Categories, "medical_equipment") {
		t.Fatalf("expected 机房屏蔽/射线防护改造 excluded from medical_equipment")
	}

	// Wave 11A-3: symmetric | and uppercase OR query_text matching in authority confirmation
	if !textQueryMatches([]string{"某医院CT设备采购项目"}, nil, "CT OR 核磁") {
		t.Fatalf("expected OR query to match left branch")
	}
	if !textQueryMatches([]string{"某医院核磁共振采购项目"}, nil, "CT | 核磁") {
		t.Fatalf("expected pipe OR query to match right branch")
	}
	if textQueryMatches([]string{"某医院电梯维保采购项目"}, nil, "CT OR 核磁") {
		t.Fatalf("expected OR query not to match unrelated text")
	}
	if !textQueryMatches([]string{"华为 交换机采购项目"}, nil, "华为 交换机 OR 锐捷 交换机") {
		t.Fatalf("expected multi-token OR query to match matching branch")
	}
	if textQueryMatches([]string{"华为 服务器采购项目"}, nil, "华为 交换机 OR 锐捷 交换机") {
		t.Fatalf("expected multi-token OR query to require all tokens of matched branch")
	}

	// Wave 11B-Fix: procurement_category parity for instruments, servers, serverless & IT services
	for _, tc := range []struct {
		title string
		want  string
	}{
		{"复旦大学大内存计算服务器；CPU计算服务器科研急需采购成交结果公告", "goods"},
		{"某单位服务器运维服务采购公告", "services"},
		{"紫金山实验室面向无服务器数据中心的资源控制与系统中标公告采购包1", "services"},
		{"复旦大学无线表面肌电测试仪（第二次）快速交易采购公告", "goods"},
		{"南京市数据局信息系统2027年运维项目采购公告", "services"},
	} {
		if got := normalizeProcurementCategory("", tc.title, nil); got != tc.want {
			t.Fatalf("normalizeProcurementCategory(%q) = %q, want %q", tc.title, got, tc.want)
		}
	}
	if got := normalizeProcurementCategory("", "某单位服务器运维项目", []string{"industrial_equipment"}); got != "services" {
		t.Fatalf("expected 服务器运维项目 -> services, got %q", got)
	}
	if got := normalizeProcurementCategory("", "某单位服务器采购", []string{"industrial_equipment"}); got != "goods" {
		t.Fatalf("expected 服务器采购 -> goods, got %q", got)
	}
	if got := normalizeProcurementCategory("", "无服务器架构计算平台", nil); got != "" {
		t.Fatalf("expected 无服务器架构计算平台 -> empty, got %q", got)
	}
	// Agency prefix + packaged software + platform integration parity
	if got := normalizeProcurementCategory("services", "浙江致信招标代理有限公司关于浙江中医药大学软件正版化升级服务中标(成交)结果公告", nil); got != "goods" {
		t.Fatalf("expected packaged software upgrade -> goods, got %q", got)
	}
	if got := normalizeProcurementCategory("", "浙江致信招标代理有限公司关于浙江中医药大学软件正版化升级服务中标(成交)结果公告", nil); got != "goods" {
		t.Fatalf("expected missing-cat packaged software upgrade -> goods, got %q", got)
	}
	for _, swTitle := range []string{
		"浙江求是招标代理有限公司关于浙江工业大学2027年图书馆数据库资源采购项目-ACS等6个数据库采购任务中标(成交)结果公告",
		"浙江致信招标代理有限公司关于浙江中医药大学软件正版化升级服务中标(成交)结果公告",
		"浙江科佳工程咨询有限公司关于浙江海洋大学2026年校园软件正版化服务中标(成交)结果公告",
	} {
		got := normalizeProcurementCategory("", swTitle, []string{"consulting_design"})
		if got != "goods" {
			t.Fatalf("Wave 16E packaged sw + consulting_design (%q) = %q, want goods", swTitle, got)
		}
		if idem := normalizeProcurementCategory(got, swTitle, []string{"consulting_design"}); idem != got {
			t.Fatalf("Wave 16E idempotence (%q) = %q, want %q", swTitle, idem, got)
		}
	}
	if got := normalizeProcurementCategory("", "浙江求是招标代理有限公司关于浙江省公安厅（本级）浙江公安浙警智治操作系统--超级搜图整合项目中标结果公告", nil); got != "services" {
		t.Fatalf("expected integration project -> services, got %q", got)
	}
	if got := normalizeProcurementCategory("", "XX建设工程咨询有限公司关于某局WPS办公软件采购项目", nil); got != "goods" {
		t.Fatalf("expected agency+WPS -> goods, got %q", got)
	}
	if got := normalizeProcurementCategory("", "XX建设工程咨询有限公司关于某园区物业管理服务项目", nil); got != "services" {
		t.Fatalf("expected agency+property service -> services, got %q", got)
	}
	if got := normalizeProcurementCategory("", "XX建设工程咨询有限公司关于某医院彩超医疗设备采购项目", nil); got != "goods" {
		t.Fatalf("expected agency+medical device -> goods, got %q", got)
	}
	if got := normalizeProcurementCategory("", "浙江省交通规划设计研究院彩超医疗设备采购", nil); got != "goods" {
		t.Fatalf("expected design institute+medical device -> goods, got %q", got)
	}
	for _, tc := range []struct {
		title string
		want  string
	}{
		{"漳州市长泰区排水防涝能力提升工程", "works"},
		{"三明市东乾路片区雨污分流改造项目", "works"},
		{"三明市东乾路片区雨污分流改造工程监理", "services"},
		{"烟台市牟平区中医医院眼底广角相机采购公开招标公告", "goods"},
		{"栖霞市林业局森林灭火网络蓄水罐项目采购成交公告", "goods"},
		{"湖北省无人机运营维护服务项目", "services"},
		{"三明市农用地土壤重金属污染溯源项目", "services"},
		{"武汉市儿童福利院2027年儿童奶粉米粉和儿童零食采购项目", "goods"},
		{"2027-2028年度三明市长期护理保险经办服务公开招标公告", "services"},
		{"某某部门安保设备采购项目", "goods"},
		{"三明市检验检测中心食品设备更新项目（质谱类）", "goods"},
		{"武汉儿童医院武汉市托育综合服务中心玩教具采购项目", "goods"},
		{"平和县老旧小区配套基础设施改造项目施工图设计", "services"},
		{"平和县老旧小区配套基础设施改造项目（二期提升）", "works"},
		{"武汉市水务局水务项目竣工财务决算审核公开招标公告", "services"},
		{"托育综合服务中心物业服务项目", "services"},
		{"南沙分输站与黄阁门站互联互通工程项目工程设计中标候选人公示", "services"},
		{"烟台市蓬莱中医医院信创数据库采购项目招标公告", "goods"},
		{"烟台市标准计量检验检测中心市场监管重点领域食品检验检测设备更新项目", "goods"},
		{"尤溪县总医院（含中医医院）免陪照护服务公开招标招标公告", "services"},
		{"2027年工会会员福利采购项目（FCZ2026-5031）采购公告", "goods"},
		{"烟台市蓬莱人民医院血管造影X射线系统（DSA）及血管内超声诊断系统采购中标结果公告", "goods"},
		{"烟台卫生健康职业学院信息中心便携录播系统项目（政府采购货物+专门面向中小企业）招标公告", "goods"},
		{"烟台市蓬莱区大数据服务中心电子政务云平台服务单一来源采购公示", "services"},
		{"烟台市牟平区王格庄镇下费格庄村水利设施改造及村庄美化工程竞争性磋商公告", "works"},
		{"中国化学国际工程智能装备制造基地项目西泽塘地块（一期）地基处理专项设计及施工工程采购招标公告", "works"},
		{"天门山污水处理厂三期配套管网改造工程设计中标结果公告", "services"},
		{"某项目初步设计及施工图设计招标公告", "services"},
		{"某项目设计及施工图审查服务", "services"},
		{"某市政施工工程监理招标公告", "services"},
	} {
		if got := normalizeProcurementCategory("", tc.title, nil); got != tc.want {
			t.Fatalf("Phase 5C normalizeProcurementCategory(%q) = %q, want %q", tc.title, got, tc.want)
		}
	}
	if got := normalizeProcurementCategory("works", "中国化学国际工程智能装备制造基地项目西泽塘地块（一期）地基处理专项设计及施工工程采购招标公告", nil); got != "works" {
		t.Fatalf("expected design-build works -> works, got %q", got)
	}
	for _, negTitle := range []string{
		"天门山污水处理厂三期配套管网改造工程设计中标结果公告",
		"某项目初步设计及施工图设计招标公告",
		"某项目设计及施工图审查服务",
		"某市政施工工程监理招标公告",
	} {
		if got := normalizeProcurementCategory("works", negTitle, nil); got != "services" {
			t.Fatalf("expected %q works -> services, got %q", negTitle, got)
		}
	}
	if got := (&publicFactFields{
		RightsTags: []string{"public:crccep-bidding-mat"},
		Title:      contracts.Text{Value: "某集团2026年第63批招标招标公告"},
	}).effectiveRegionCode(); got != "100000" {
		t.Fatalf("expected central SOE portal default -> 100000, got %q", got)
	}
	if got := (&publicFactFields{
		RightsTags: []string{"public:national-public-resources"},
		Title:      contracts.Text{Value: "福清核电5、6号机组设备日常维护外委项目中标候选人公示"},
	}).effectiveRegionCode(); got != "350181" {
		t.Fatalf("expected 福清 hint -> 350181, got %q", got)
	}

	// Commit 2B: Tier A/B/C brand isolation & bidirectional Brand/Org alias matching in Authority.
	var tierFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],
		"notice_type":"award","title":{"value":"安徽医科大学第一附属医院实验室设备采购中标公告"},
		"subject_categories":[{"category":{"code":"medical_equipment"}}],
		"buyer":{"name_raw":"安徽医科大学第一附属医院"},
		"lots":[{"lot_key":"1","items":[{"name":{"value":"设备"},"brand_required":{"value":"Mindray、高密市、国产、新锐科技牌未知品牌X"}}],
			"bid_results":[{"stage":"award","is_winner":true,"bidder":{"name_raw":"中国建筑第三工程局有限公司"}}]}]
	}`), &tierFact); err != nil {
		t.Fatal(err)
	}
	tierHit := buildNoticeHit(ref, tierFact)
	if !slices.Equal(tierHit.Summary.Brands, []string{"迈瑞"}) {
		t.Fatalf("expected strictly Tier A brands [迈瑞], got %v", tierHit.Summary.Brands)
	}
	tierDisc := map[string]bool{"public:test": true}
	for _, qOK := range []searchapi.PublicQuery{
		{Kind: searchapi.PublicNotice, Brand: "Mindray"},
		{Kind: searchapi.PublicNotice, Brand: "新锐科技牌未知品牌X"},
		{Kind: searchapi.PublicNotice, Buyer: "安医一附院"},
		{Kind: searchapi.PublicNotice, Winner: "中建三局"},
		{Kind: searchapi.PublicNotice, Text: "迈瑞医疗"},
		{Kind: searchapi.PublicNotice, Text: "中建三局"},
	} {
		if !tierFact.matches(qOK, ref, tierDisc) {
			t.Fatalf("expected Commit 2B query %+v to match", qOK)
		}
	}
	if !tierFact.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "Mindray NOT 通用电气"}, ref, tierDisc) {
		t.Fatalf("expected NOT clause not to exclude unrelated notice")
	}
	if !tierFact.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: "Mindray", ExcludeKeywords: []string{"中国中铁"}}, ref, tierDisc) {
		t.Fatalf("expected ExcludeKeywords not to false-trigger")
	}
	// Tier B noise in raw brand_required must NEVER match Brand filter queries, and Tier A query must NOT match Tier C item strings.
	for _, qReject := range []searchapi.PublicQuery{
		{Kind: searchapi.PublicNotice, Brand: "高密市"},
		{Kind: searchapi.PublicNotice, Brand: "国产"},
	} {
		if tierFact.matches(qReject, ref, tierDisc) {
			t.Fatalf("expected Tier B noise Brand query %+v NOT to match", qReject)
		}
	}
	var kylinFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],
		"notice_type":"tender","title":{"value":"麒麟水厂及麒麟复烤厂保洁服务"},
		"lots":[{"lot_key":"1","items":[{"name":{"value":"保洁服务"},"brand_required":{"value":"麒麟水厂、高密市、国产"}}]}]
	}`), &kylinFact); err != nil {
		t.Fatal(err)
	}
	if kylinFact.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Brand: "麒麟"}, ref, tierDisc) {
		t.Fatalf("expected Tier A Brand query 麒麟 NOT to fall back to Tier C item brand string 麒麟水厂")
	}
	if !kylinFact.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Brand: "麒麟水厂"}, ref, tierDisc) {
		t.Fatalf("expected Tier C Brand query 麒麟水厂 to match Tier C item brand string")
	}
	if kylinFact.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Brand: "高密市"}, ref, tierDisc) {
		t.Fatalf("expected Tier B noise Brand query 高密市 NOT to match kylinFact")
	}
}

func TestCommit3BPublicSearchClusterDecodeAndAuthority(t *testing.T) {
	// Commit 3B: decodePublicMutationPage cluster/dedup fields + notice cluster stage/count authority.
	page, err := decodePublicMutationPage(strings.NewReader(`{
		"mutations":[{
			"ref":{"kind":"notice","domain":"INF-PROC","id":"`+testPublicNotice+`","version":"2"},
			"revision":2,
			"withdrawn":false,
			"source_ids":["anhui-open"],
			"region":"340000",
			"notice_type":"award",
			"title":"测试公告",
			"cluster_id":"pcl_01JAAAAAAAAAAAAAAAAAAAAA01",
			"is_content_dup":false,
			"is_cluster_rep":true,
			"dedup_roles":["stage_rep","cluster_rep"],
			"project_stage":"awarded"
		}]
	}`), "")
	if err != nil || len(page.Mutations) != 1 {
		t.Fatalf("decodePublicMutationPage failed: err=%v page=%+v", err, page)
	}
	m := page.Mutations[0]
	if m.ClusterID != "pcl_01JAAAAAAAAAAAAAAAAAAAAA01" || m.IsContentDup == nil || *m.IsContentDup || m.IsClusterRep == nil || !*m.IsClusterRep ||
		!slices.Equal(m.DedupRoles, []string{"stage_rep", "cluster_rep"}) {
		t.Fatalf("unexpected decoded Commit 3B mutation: %+v", m)
	}
	if _, err := decodePublicMutationPage(strings.NewReader(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"`+testPublicNotice+`","version":"2"},"revision":2,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"测试公告","dedup_roles":["bogus"]}]}`), ""); err == nil {
		t.Fatalf("expected invalid dedup_roles to be rejected")
	}
	if _, err := decodePublicMutationPage(strings.NewReader(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"`+testPublicNotice+`","version":"2"},"revision":2,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"测试公告","cluster_id":"bad_id"}]}`), ""); err == nil {
		t.Fatalf("expected invalid cluster_id to be rejected")
	}

	var clusterFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":2,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"tender","title":{"value":"安徽省医院超声设备招标公告"}
	}`), &clusterFact); err != nil {
		t.Fatal(err)
	}
	clusterFact.NoticeCluster = &dataapi.FactNoticeCluster{
		ClusterID:    "pcl_01JAAAAAAAAAAAAAAAAAAAAA01",
		ClusterStage: "awarded",
		MemberCount:  3,
		IsContentDup: false,
		IsClusterRep: true,
	}
	clusterHit := buildNoticeHit(searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "2"}, clusterFact)
	if clusterHit.Summary.ClusterID != "pcl_01JAAAAAAAAAAAAAAAAAAAAA01" ||
		clusterHit.Summary.ProjectStage != "awarded" ||
		clusterHit.Summary.ProjectNoticeCount != nil {
		t.Fatalf("expected cluster stage/id without cluster MemberCount overwrite on notice hit, got %+v", clusterHit.Summary)
	}
	clusterFact.ProjectLink = &dataapi.FactProjectLink{
		ProjectID:   "pp_01JAAAAAAAAAAAAAAAAAAAAA01",
		Stage:       "tendering",
		NoticeCount: 1,
	}
	clusterWithLinkHit := buildNoticeHit(searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "2"}, clusterFact)
	if clusterWithLinkHit.Summary.ProjectNoticeCount == nil || *clusterWithLinkHit.Summary.ProjectNoticeCount != 1 {
		t.Fatalf("expected ProjectLink.NoticeCount=1 preserved (not overwritten by cluster MemberCount=3), got %+v", clusterWithLinkHit.Summary)
	}
	// Verify stage monotonic upgrade never downgrades (cluster_stage=tendering vs own=awarded -> awarded).
	if got := (publicFactFields{
		NoticeType:    "award",
		NoticeCluster: &dataapi.FactNoticeCluster{ClusterStage: "tendering"},
	}).effectiveProjectStage(); got != "awarded" {
		t.Fatalf("expected effectiveProjectStage not to downgrade award -> %q", got)
	}
}

func TestWave13TinyUnitRateAndEmallParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	suppressed := []struct {
		title string
		val   string
	}{
		{"新沂市2026年秋粮作物一喷多促物资采购", "25.15"},
		{"新疆维吾尔自治区第二济困医院邻苯二甲醛消毒液采购中标结果公告", "122"},
		{"新疆维吾尔自治区第六人民医院临床检验试剂第七批采购中标结果公告", "520.3"},
		{"余姚市城区四街道餐厨垃圾收集运输处置服务项目中标结果公告", "772.21"},
	}
	for _, tc := range suppressed {
		var f publicFactFields
		raw := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"award","title":{"value":%q},"award_amount":{"value":%q,"currency":"CNY","raw":%q}}`,
			testPublicNotice, tc.title, tc.val, tc.val+"元")
		if err := json.Unmarshal([]byte(raw), &f); err != nil {
			t.Fatal(err)
		}
		h := buildNoticeHit(ref, f)
		if h.Summary.AwardAmountCNY != nil || h.Summary.EffectiveAmountCNY != nil {
			t.Fatalf("expected non-emall sub-1000 unit-rate suppressed for %q (%s), got award=%v eff=%v",
				tc.title, tc.val, h.Summary.AwardAmountCNY, h.Summary.EffectiveAmountCNY)
		}
	}

	preserved := []struct {
		title string
		val   string
		want  float64
	}{
		{"上海健康医学院附属崇明医院关于连接线的网上超市采购项目成交公告", "49.9", 49.9},
	}
	suppressedEmall := []struct {
		title string
		val   string
	}{
		{"关于轿车的框架协议合同公告", "541"},
	}
	for _, tc := range suppressedEmall {
		var f publicFactFields
		raw := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"award","title":{"value":%q},"award_amount":{"value":%q,"currency":"CNY","raw":%q}}`,
			testPublicNotice, tc.title, tc.val, tc.val+"元")
		if err := json.Unmarshal([]byte(raw), &f); err != nil {
			t.Fatal(err)
		}
		h := buildNoticeHit(ref, f)
		if h.Summary.AwardAmountCNY != nil {
			t.Fatalf("expected non-emall framework sub-1000 order %q=%q suppressed, got %v", tc.title, tc.val, *h.Summary.AwardAmountCNY)
		}
	}
	for _, tc := range preserved {
		var f publicFactFields
		raw := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"award","title":{"value":%q},"award_amount":{"value":%q,"currency":"CNY","raw":%q}}`,
			testPublicNotice, tc.title, tc.val, tc.val+"元")
		if err := json.Unmarshal([]byte(raw), &f); err != nil {
			t.Fatal(err)
		}
		h := buildNoticeHit(ref, f)
		if h.Summary.AwardAmountCNY == nil || *h.Summary.AwardAmountCNY != tc.want {
			t.Fatalf("expected emall sub-1000 order %q=%v preserved, got %v", tc.title, tc.want, h.Summary.AwardAmountCNY)
		}
	}

	// Wave 13C: candidate_rank1_amount_cny -> effective_amount_cny fallback parity + unknown-field 400 hints
	var cf publicFactFields
	cfRaw := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"candidate","title":{"value":"某大桥施工总承包中标候选人公示"},"lots":[{"lot_key":"1","bid_results":[{"stage":"candidate","rank":1,"price_kind":"total","price":{"value":"7980000000","currency":"CNY"}},{"stage":"candidate","rank":2,"price_kind":"total","price":{"value":"8010000000","currency":"CNY"}}]}]}`, testPublicNotice)
	if err := json.Unmarshal([]byte(cfRaw), &cf); err != nil {
		t.Fatal(err)
	}
	ch := buildNoticeHit(ref, cf)
	if ch.Summary.EffectiveAmountCNY == nil || *ch.Summary.EffectiveAmountCNY != 7980000000.0 {
		t.Fatalf("expected effective_amount_cny=7980000000 fallback from rank1 bid, got %v", ch.Summary.EffectiveAmountCNY)
	}
	if hint := formatDecodeJSONError(errors.New(`json: unknown field "keywords"`)); !strings.Contains(hint, "query.text") {
		t.Fatalf("expected query.text hint for keywords, got %q", hint)
	}
	if hint := formatDecodeJSONError(errors.New(`json: unknown field "province"`)); !strings.Contains(hint, "query.region") {
		t.Fatalf("expected query.region hint for province, got %q", hint)
	}
}

func TestWave14AApeosModelBrandDisambiguationAndWriteAliasParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	// 1. Awarded item brand="富士胶片" + model="Apeos C7071 TTM" must resolve to ["富士施乐"], suppress "富士",
	//    and normalize canonical_write_aliases winner "广东电网公司" -> "广东电网有限责任公司".
	var apeosFact publicFactFields
	apeosJSON := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"award","title":{"value":"某机关彩色数码复合机采购成交公告"},"lots":[{"lot_key":"1","bid_results":[{"stage":"award","is_winner":true,"bidder":{"name_raw":"广东电网公司"},"awarded_items":[{"name":{"value":"彩色数码复合机"},"brand":{"value":"富士胶片"},"model":{"value":"Apeos C7071 TTM"}}]}]}]}`, testPublicNotice)
	if err := json.Unmarshal([]byte(apeosJSON), &apeosFact); err != nil {
		t.Fatal(err)
	}
	if gotBrands := apeosFact.brands(); !slices.Equal(gotBrands, []string{"富士施乐"}) {
		t.Fatalf("apeosFact.brands() = %v, want [富士施乐]", gotBrands)
	}
	if !apeosFact.brandQueryMatches("富士施乐") {
		t.Fatalf("expected apeosFact.brandQueryMatches(富士施乐) to match %v", apeosFact.brands())
	}
	if !apeosFact.brandQueryMatches("Apeos") {
		t.Fatalf("expected apeosFact.brandQueryMatches(Apeos) to match %v", apeosFact.brands())
	}
	ah := buildNoticeHit(ref, apeosFact)
	if !slices.Equal(ah.Summary.Winners, []string{"广东电网有限责任公司"}) {
		t.Fatalf("expected canonical_write_aliases winner [广东电网有限责任公司], got %v", ah.Summary.Winners)
	}

	// 2. Tender item with empty brand_required + model_required="ApeosPort C3070" must match 富士施乐.
	var tenderModelFact publicFactFields
	tenderJSON := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"tender","title":{"value":"某单位文印设备采购公告"},"lots":[{"lot_key":"1","items":[{"name":{"value":"数码复合机"},"model_required":{"value":"ApeosPort C3070"}}]}]}`, testPublicNotice)
	if err := json.Unmarshal([]byte(tenderJSON), &tenderModelFact); err != nil {
		t.Fatal(err)
	}
	if gotBrands := tenderModelFact.brands(); !slices.Equal(gotBrands, []string{"富士施乐"}) {
		t.Fatalf("tenderModelFact.brands() = %v, want [富士施乐]", gotBrands)
	}
	if !tenderModelFact.brandQueryMatches("富士施乐") {
		t.Fatalf("expected tenderModelFact.brandQueryMatches(富士施乐) on model_required to match %v", tenderModelFact.brands())
	}

	// 3. Contract item with model="ApeosPrint C325" must match 富士施乐.
	var contractModelFact publicFactFields
	contractJSON := fmt.Sprintf(`{"id":%q,"version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:test"],"notice_type":"contract","title":{"value":"某单位文印设备采购合同公告"},"contract":{"items":[{"name":{"value":"彩色复印机"},"model":{"value":"ApeosPrint C325"}}]}}`, testPublicNotice)
	if err := json.Unmarshal([]byte(contractJSON), &contractModelFact); err != nil {
		t.Fatal(err)
	}
	if gotBrands := contractModelFact.brands(); !slices.Equal(gotBrands, []string{"富士施乐"}) {
		t.Fatalf("contractModelFact.brands() = %v, want [富士施乐]", gotBrands)
	}
	if !contractModelFact.brandQueryMatches("富士施乐") {
		t.Fatalf("expected contractModelFact.brandQueryMatches(富士施乐) on contract item model to match %v", contractModelFact.brands())
	}
}

func TestWave14BTaxonomyWorksServicesAndBlockedCategories(t *testing.T) {
	for _, tc := range []struct {
		rawCat string
		title  string
		want   string
	}{
		{"works", "2027年土默特右旗高标准农田建设项目设计服务中标（成交）结果公告", "services"},
		{"works", "澄迈县新兴中心渔港及基础设施建设项目（一期）设计中标候选人公示", "services"},
		{"works", "彭州市城北片区老旧绿地系统生态修复提升项目设计/标段中标候选人公示", "services"},
		{"works", "浙江东周工程咨询有限公司关于瑞安市2027-2029年度水利工程物业化管理项目的公开招标公告", "services"},
		{"works", "浙江省建设工程设备招标有限公司关于杭州市公安局拱墅区分局拱墅区公务无人机服务平台运维项目的公开招标公告", "services"},
		{"", "浙江省建设工程设备招标有限公司关于XX信息系统运维项目", "services"},
		{"", "浙江省建设工程设备招标有限公司关于XX医疗设备采购项目", "goods"},
		{"works", "某高速公路项目设计施工总承包（EPC）", "works"},
	} {
		if got := normalizeProcurementCategory(tc.rawCat, tc.title, nil); got != tc.want {
			t.Errorf("normalizeProcurementCategory(%q, %q) = %q, want %q", tc.rawCat, tc.title, got, tc.want)
		}
	}

	var uniformFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"contract",
		"title":{"value":"河南省司法厅2026年警服采购项目合同"},
		"subject_categories":[{"category":{"code":"office_supplies"}}]
	}`), &uniformFact); err != nil {
		t.Fatal(err)
	}
	if uniformFact.hasCategory("office_supplies") || len(uniformFact.categoryCodes()) != 0 {
		t.Fatalf("expected uniform contract NOT to carry office_supplies, got %v", uniformFact.categoryCodes())
	}

	var elderlyFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"award",
		"title":{"value":"山西省民政厅机关竞争性磋商养老护理员培训结果公告"},
		"subject_categories":[{"category":{"code":"medical_equipment"}},{"category":{"code":"it_software"}}]
	}`), &elderlyFact); err != nil {
		t.Fatal(err)
	}
	if elderlyFact.hasCategory("medical_equipment") || !slices.Equal(elderlyFact.categoryCodes(), []string{"it_software"}) {
		t.Fatalf("expected elderly care NOT to carry medical_equipment, got %v", elderlyFact.categoryCodes())
	}
}

func TestWave15CSpacedMoneyBrandMaskingAmendedDeadlineAndTaxonomy(t *testing.T) {
	// 1. Spaced decimal multi-lot money parity
	if got, ok := parseMultiLotRawCNYRat("包1 925047800 .00元；包2 100.50 万元"); !ok || got.RatString() != "926052800" {
		t.Fatalf("parseMultiLotRawCNYRat spaced decimal = (%v, %v), want 926052800", got, ok)
	}

	// 2. Brand buyer masking + compound exclusion (曙光医院 / 人大金仓 != 曙光 / 大金) vs real 中科曙光
	var maskedFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"tender",
		"title":{"value":"上海中医药大学附属曙光医院人大金仓数据库采购项目"},
		"buyer":{"name_raw":"上海中医药大学附属曙光医院"},
		"search_keywords":[{"keyword":"曙光医院"},{"keyword":"人大金仓"}],
		"decision_brief":{"summary":"上海中医药大学附属曙光医院采购人大金仓数据库"},
		"lots":[{"lot_key":"1"}]
	}`), &maskedFact); err != nil {
		t.Fatal(err)
	}
	if b := maskedFact.brands(); !slices.Equal(b, []string{"人大金仓"}) {
		t.Fatalf("expected masked org/compound brands to exclude 曙光 and 大金 cleanly -> [人大金仓], got %v", b)
	}
	if cat := normalizeProcurementCategory("", maskedFact.Title.Value, nil); cat != "goods" {
		t.Fatalf("expected packaged DB software to resolve to goods, got %q", cat)
	}

	var realSugon publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"award",
		"title":{"value":"某研究院中科曙光服务器采购结果公告"},
		"buyer":{"name_raw":"某研究院"},
		"lots":[{"lot_key":"1"}]
	}`), &realSugon); err != nil {
		t.Fatal(err)
	}
	if b := realSugon.brands(); !slices.Equal(b, []string{"曙光"}) {
		t.Fatalf("expected real 中科曙光 -> [曙光], got %v", b)
	}

	// 3. Amended ProjectLink.BidSubmissionAt overrides tender earliestDeadline
	var tenderAmended publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"tender",
		"title":{"value":"某单位设备采购招标公告"},
		"lots":[{"lot_key":"1","deadlines":[{"type":"bid_submission","at":{"value":"2026-12-10T09:00:00Z"}}]}]
	}`), &tenderAmended); err != nil {
		t.Fatal(err)
	}
	effAmended, _ := time.Parse(time.RFC3339, "2026-12-15T09:00:00Z")
	tenderAmended.ProjectLink = &dataapi.FactProjectLink{
		ProjectID:   "pp_01JXYZ00000000000000000015",
		Stage:       "amended",
		NoticeCount: 2,
	}
	tenderAmended.ProjectLink.BidSubmissionAt.SetTo(effAmended)
	if got, ok := tenderAmended.earliestDeadline("bid_submission"); !ok || !got.Equal(effAmended) {
		t.Fatalf("earliestDeadline(bid_submission) = (%v, %v), want %v", got, ok, effAmended)
	}

	// 4. Works pure-design / septic O&M -> services, packaged software -> goods
	for _, tc := range []struct {
		raw, title, want string
	}{
		{"works", "某高校建筑设计服务项目", "services"},
		{"works", "某城区化粪池清掏运维项目", "services"},
		{"services", "某医院AutoCAD正版软件许可采购", "goods"},
		{"services", "某厅局麒麟操作系统及达梦数据库采购项目", "goods"},
		// Wave 16A-4 Python<->Go parity & 维护 negative guard
		{"", "邵岙水库扩容工程（二标段）招标公告", "works"},
		{"", "东滨村污水完善工程（施工）的竞争性磋商公告", "works"},
		{"", "合肥路217号保障性租赁住房项目中标结果公示", "works"},
		{"", "机舱分段预舾装工场项目中标结果公示", "works"},
		{"", "2025年高标准设施菜田建设项目招标公告", "works"},
		{"", "基础力学试验装置(第二次)中标公告", "goods"},
		{"", "深海弱光潜标系统中标公告", "goods"},
		{"", "大连市消防救援支队救生类器材采购项目招标公告", "goods"},
		{"", "上海交通大学工会生日蛋糕采购项目中标公告", "goods"},
		{"", "2027年食堂米、面、油定点供应商项目", "goods"},
		{"", "2027Wiley电子期刊数据库中标公告", "services"},
		{"", "三林前滩区域交通辅警服务的竞争性磋商公告", "services"},
		{"", "瓦房店市城乡养老服务设施抗震安全鉴定采购项目更正公告", "services"},
		{"", "福建省分公司全省清分机设备维护服务公开询比公告", "services"},
		{"", "某单位医疗设备维护项目", "services"},
	} {
		if got := normalizeProcurementCategory(tc.raw, tc.title, nil); got != tc.want {
			t.Errorf("normalizeProcurementCategory(%q, %q) = %q, want %q", tc.raw, tc.title, got, tc.want)
		} else if tc.raw == "" && normalizeProcurementCategory(got, tc.title, nil) != got {
			t.Errorf("normalizeProcurementCategory idempotence failed for %q (%q)", tc.title, got)
		}
	}

	// 5. Single-lot tender containing both initial and amended bid_submission picks latest within lot (2026-12-15)
	var dualDeadlineTender publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":2,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"tender",
		"title":{"value":"秀山县公安局城镇监控智能化项目询价公告"},
		"published_at":{"value":"2026-12-08T16:00:00Z"},
		"lots":[{"lot_key":"1","deadlines":[
			{"type":"bid_submission","at":{"value":"2026-12-10T01:00:00Z"}},
			{"type":"bid_submission","at":{"value":"2026-12-15T06:00:00Z"}}
		]}]
	}`), &dualDeadlineTender); err != nil {
		t.Fatal(err)
	}
	wantDual, _ := time.Parse(time.RFC3339, "2026-12-15T06:00:00Z")
	if got, ok := dualDeadlineTender.earliestDeadline("bid_submission"); !ok || !got.Equal(wantDual) {
		t.Fatalf("dualDeadlineTender earliestDeadline(bid_submission) = (%v, %v), want %v", got, ok, wantDual)
	}
}

func TestWave16BPrimarySubjectAndOutlierParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}

	// 1. Candidate notice with tiny 70.23 "零星维修" rate is unconditionally suppressed (< 1000 CNY).
	var candTiny publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"candidate",
		"title":{"value":"某单位零星维修工程中标候选人公示"},
		"lots":[{"lot_key":"1","bid_results":[{"stage":"candidate","rank":1,"price_kind":"total","price":{"value":"70.23","currency":"CNY"}}]}]
	}`), &candTiny); err != nil {
		t.Fatal(err)
	}
	candHit := buildNoticeHit(ref, candTiny)
	if _, ok := candTiny.deriveCandidateRank1AmountCNY(); ok || candHit.Summary.EffectiveAmountCNY != nil {
		t.Fatalf("expected tiny candidate 70.23 suppressed, got eff=%v", candHit.Summary.EffectiveAmountCNY)
	}

	// 2. Budget-mismatch tiny award (< 10,000 when budget >= 1,000,000) suppressed; >= 10,000 retained.
	var budgetMismatch publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"award",
		"title":{"value":"某医院设备采购中标结果公告"},
		"budget":{"value":"5000000","currency":"CNY"},
		"award_amount":{"value":"2500","currency":"CNY"}
	}`), &budgetMismatch); err != nil {
		t.Fatal(err)
	}
	bmHit := buildNoticeHit(ref, budgetMismatch)
	if bmHit.Summary.AwardAmountCNY != nil {
		t.Fatalf("expected budget-mismatch tiny award 2500 suppressed vs 5M budget, got %v", *bmHit.Summary.AwardAmountCNY)
	}

	// 3. Body-published -24h inverted deadline guard suppresses historical deadline.
	var invDead publicFactFields
	if err := json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:test"],"notice_type":"tender",
		"published_at":{"value":"2026-12-10T00:00:00Z"},
		"title":{"value":"某医院设备采购招标公告"},
		"lots":[{"lot_key":"1","deadlines":[{"type":"bid_submission","at":{"value":"2026-12-01T00:00:00Z"}}]}]
	}`), &invDead); err != nil {
		t.Fatal(err)
	}
	if ddl, ok := invDead.earliestDeadline("bid_submission"); ok {
		t.Fatalf("expected -9d inverted deadline vs body published_at suppressed, got %v", ddl)
	}

	// 4. Primary-subject category filtering & procurement_category works-medical gate.
	for _, tc := range []struct {
		rawCat string
		title  string
		cats   []string
		want   []string
	}{
		{"works", "某市人民医院CT机房屏蔽改造及净化装修施工工程", []string{"medical_equipment", "construction_engineering"}, []string{"construction_engineering"}},
		{"goods", "某人民医院医用电缆及卫生纸生活用纸采购项目", []string{"medical_equipment", "building_materials"}, []string{"building_materials"}},
		{"works", "马鞍山市雨山区湖西片区城市更新EPCO项目招标公告", []string{"it_software", "security_weak_current", "municipal_infrastructure"}, []string{"municipal_infrastructure"}},
		{"works", "某学校办公桌椅和学生课桌椅家具类信息化采购项目", []string{"education_research", "it_software"}, []string{"education_research"}},
	} {
		f := publicFactFields{
			ProcurementCategory: tc.rawCat,
			Title:               contracts.Text{Value: tc.title},
		}
		for _, c := range tc.cats {
			f.SubjectCategories = append(f.SubjectCategories, struct {
				Category publicCategoryCode `json:"category"`
			}{Category: publicCategoryCode{Code: c}})
		}
		got := f.categoryCodes()
		if !slices.Equal(got, tc.want) {
			t.Fatalf("categoryCodes(%q, %v) = %v, want %v", tc.title, tc.cats, got, tc.want)
		}
	}
}

func TestWave16DDomainValidationAnalyticsLabelsAndStrictWinner(t *testing.T) {
	userCtx := reqctx.With(t.Context(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u_w16d", Kind: "user"},
		Tenant:    "tnt_w16d",
		Cell:      "cell-1",
		Purpose:   "interactive",
	})
	var lastReq searchapi.PublicSearchRequest
	searchSrv := publicSearchHandler(stubPublicSearcher(func(_ context.Context, req searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
		lastReq = req
		return searchapi.PublicSearchPage{
			Hits: []searchapi.PublicHit{},
			Facets: &searchapi.PublicSearchFacets{
				SemanticTags: []searchapi.PublicFacetBucket{{Value: "医疗器械采购", Count: 3}},
			},
		}, nil
	}), &waveADenyAuthorizer{allow: true})

	// 1. query.domain allowlist + alias normalization
	badDom := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"domain":"INVALID-DOM","text":"CT"}}`)).WithContext(userCtx)
	badDom.Header.Set("Content-Type", "application/json")
	badRec := httptest.NewRecorder()
	searchSrv.ServeHTTP(badRec, badDom)
	if badRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on INVALID-DOM, got %d body=%s", badRec.Code, badRec.Body.String())
	}

	procDom := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"domain":"procurement","text":"CT"}}`)).WithContext(userCtx)
	procDom.Header.Set("Content-Type", "application/json")
	procRec := httptest.NewRecorder()
	searchSrv.ServeHTTP(procRec, procDom)
	if procRec.Code != http.StatusOK || lastReq.Query.Domain != "INF-PROC" {
		t.Fatalf("expected procurement -> INF-PROC 200, got code=%d domain=%q body=%s", procRec.Code, lastReq.Query.Domain, procRec.Body.String())
	}
	var pageOut searchapi.PublicSearchPage
	if err := json.Unmarshal(procRec.Body.Bytes(), &pageOut); err != nil || pageOut.Facets == nil || pageOut.Facets.SemanticTags[0].Label != "医疗器械采购" {
		t.Fatalf("expected facets.semantic_tags[].label populated, got %+v err=%v", pageOut.Facets, err)
	}

	orgDom := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"domain":"org","text":"迈瑞"}}`)).WithContext(userCtx)
	orgDom.Header.Set("Content-Type", "application/json")
	orgRec := httptest.NewRecorder()
	searchSrv.ServeHTTP(orgRec, orgDom)
	if orgRec.Code != http.StatusOK || lastReq.Query.Domain != "INF-ORG" || lastReq.Query.Kind != "" || lastReq.GroupBy != "" {
		t.Fatalf("expected org -> INF-ORG without forcing kind/group_by, got code=%d req=%+v body=%s", orgRec.Code, lastReq, orgRec.Body.String())
	}

	// 2. Analytics domain rejection + bucket label population & UTF-8-safe 512B truncation
	longName := strings.Repeat("测", 200) // 600 UTF-8 bytes
	anSrv := publicAnalyticsHandler(stubPublicAnalyzer(func(_ context.Context, req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsResponse, error) {
		return searchapi.PublicAnalyticsResponse{
			TopBuyers:       []searchapi.PublicAnalyticsBucket{{Value: longName, NoticeCount: 5}},
			TopWinners:      []searchapi.PublicAnalyticsBucket{{Value: "甲中标公司", NoticeCount: 4}},
			TopCandidates:   []searchapi.PublicAnalyticsBucket{{Value: "乙候选公司", NoticeCount: 3}},
			TopAgencies:     []searchapi.PublicAnalyticsBucket{{Value: "丙招标代理公司", NoticeCount: 2}},
			TopBrands:       []searchapi.PublicAnalyticsBucket{{Value: "迈瑞", NoticeCount: 2}},
			TopSemanticTags: []searchapi.PublicAnalyticsBucket{{Value: "急诊急救设备", NoticeCount: 2}},
		}, nil
	}), &waveADenyAuthorizer{allow: true})
	badAn := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{"domain":"INF-ORG"}}`)).WithContext(userCtx)
	badAn.Header.Set("Content-Type", "application/json")
	badAnRec := httptest.NewRecorder()
	anSrv.ServeHTTP(badAnRec, badAn)
	if badAnRec.Code != http.StatusBadRequest {
		t.Fatalf("expected analytics INF-ORG -> 400, got %d body=%s", badAnRec.Code, badAnRec.Body.String())
	}

	okAn := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{"domain":"procurement"}}`)).WithContext(userCtx)
	okAn.Header.Set("Content-Type", "application/json")
	okAnRec := httptest.NewRecorder()
	anSrv.ServeHTTP(okAnRec, okAn)
	if okAnRec.Code != http.StatusOK {
		t.Fatalf("expected analytics procurement -> 200, got %d body=%s", okAnRec.Code, okAnRec.Body.String())
	}
	var anOut searchapi.PublicAnalyticsResponse
	if err := json.Unmarshal(okAnRec.Body.Bytes(), &anOut); err != nil {
		t.Fatal(err)
	}
	if len(anOut.TopBuyers[0].Label) > 512 || len(anOut.TopBuyers[0].Label) == 0 || !strings.HasPrefix(longName, anOut.TopBuyers[0].Label) {
		t.Fatalf("expected UTF-8 truncated <=512B buyer label, got len=%d label=%q", len(anOut.TopBuyers[0].Label), anOut.TopBuyers[0].Label)
	}
	for name, val := range map[string]string{
		"TopWinners":      anOut.TopWinners[0].Label,
		"TopCandidates":   anOut.TopCandidates[0].Label,
		"TopAgencies":     anOut.TopAgencies[0].Label,
		"TopBrands":       anOut.TopBrands[0].Label,
		"TopSemanticTags": anOut.TopSemanticTags[0].Label,
	} {
		if val == "" {
			t.Fatalf("expected %s label populated", name)
		}
	}
}

func TestWave17AAmountOutliersExcludeMethodsAndTaxonomyParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	discovery := map[string]bool{"public:national-public-resources": true}

	// 1. 4.5B typo budget vs 230k award suppresses budget and picks award_amount_cny=230000
	var dingxi publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:national-public-resources"],
		"notice_type":"award","title":{"value":"定西市人民医院诊疗服务能力提升项目中标公告"},
		"budget":{"raw":"小写：450000.00万元","value":"4500000000","currency":"CNY"},
		"award_amount":{"raw":"230000.00元","value":"230000","currency":"CNY"},
		"subject_categories":[{"category":{"code":"medical_equipment"}}]
	}`), &dingxi); err != nil {
		t.Fatal(err)
	}
	dh := buildNoticeHit(ref, dingxi)
	if dh.Summary.BudgetCNY != nil || dh.Summary.AwardAmountCNY == nil || *dh.Summary.AwardAmountCNY != 230000 ||
		dh.Summary.EffectiveAmountCNY == nil || *dh.Summary.EffectiveAmountCNY != 230000 {
		t.Fatalf("expected 4.5B budget suppressed and effective=230000, got %+v", dh.Summary)
	}

	// 2. Real high-value tender without award (25.788B China Telecom) preserved
	var telecom publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:national-public-resources"],
		"notice_type":"tender","title":{"value":"中国电信2026年智算超节点（N系列）集群设备集中采购项目招标公告"},
		"max_price":{"raw":"2,578,846.00万元","value":"25788460000","currency":"CNY"},
		"subject_categories":[{"category":{"code":"it_software"}}]
	}`), &telecom); err != nil {
		t.Fatal(err)
	}
	th := buildNoticeHit(ref, telecom)
	if th.Summary.MaxPriceCNY == nil || *th.Summary.MaxPriceCNY != 25788460000 ||
		th.Summary.EffectiveAmountCNY == nil || *th.Summary.EffectiveAmountCNY != 25788460000 {
		t.Fatalf("expected 25.788B China Telecom preserved, got %+v", th.Summary)
	}

	// 3. Works candidate < 10,000 CNY suppressed
	var wkCand publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:national-public-resources"],
		"notice_type":"candidate","procurement_category":"works","title":{"value":"某道路施工工程中标候选人公示"},
		"lots":[{"lot_key":"1","bid_results":[{"stage":"candidate","rank":1,"price_kind":"total","price":{"value":"1959","currency":"CNY"},"bidder":{"name_raw":"某建工集团"}}]}]
	}`), &wkCand); err != nil {
		t.Fatal(err)
	}
	if _, ok := wkCand.deriveCandidateRank1AmountCNY(); ok {
		t.Fatalf("expected works 1959 CNY candidate bid suppressed")
	}

	// 4. Deterministic e_mall inference + ExcludeMethods conflict/matching + agency prefix medical goods + region hints
	if _, conflict := normalizePublicQuery(searchapi.PublicQuery{Method: "网上超市", ExcludeMethods: []string{"e_mall"}}); conflict == "" {
		t.Fatal("expected method/exclude_methods conflict")
	}
	if msg := validatePublicQueryDetail(searchapi.PublicQuery{ExcludeMethods: []string{"bogus"}}); msg == "" {
		t.Fatal("expected invalid exclude_methods rejected")
	}
	var emallFact publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:national-public-resources"],
		"notice_type":"award","title":{"value":"浙江五石中正工程咨询有限公司关于温岭市第一人民医院超声诊断仪网上超市采购公告"},
		"subject_categories":[{"category":{"code":"consulting_design"}},{"category":{"code":"medical_equipment"}}],
		"project_owner":{"name_raw":"温岭市第一人民医院","uscc":"12331081472512345X"},
		"award_amount":{"value":"58000","currency":"CNY"}
	}`), &emallFact); err != nil {
		t.Fatal(err)
	}
	if emallFact.effectiveMethod() != "e_mall" {
		t.Fatalf("expected inferred e_mall, got %q", emallFact.effectiveMethod())
	}
	if emallFact.matches(searchapi.PublicQuery{ExcludeMethods: []string{"e_mall"}}, ref, discovery) {
		t.Fatalf("expected exclude_methods=[e_mall] to exclude title-inferred e_mall notice")
	}
	eh := buildNoticeHit(ref, emallFact)
	if eh.Summary.ProcurementCategory != "goods" || !slices.Equal(eh.Summary.Categories, []string{"medical_equipment"}) || eh.Summary.Region != "331081" {
		t.Fatalf("unexpected agency-prefix/region hit summary: %+v", eh.Summary)
	}
}

func TestWave17B2IntelligentWorksAndRebidDeadlineSupersession(t *testing.T) {
	if got := normalizeProcurementCategory("goods", "合肥体育运动学校新校区建设项目智能化工程招标公告（评定分离）", []string{"security_weak_current"}); got != "works" {
		t.Fatalf("expected works for 智能化工程, got %q", got)
	}
	if got := normalizeProcurementCategory("goods", "某医院新建工程CT设备采购招标公告", []string{"medical_equipment"}); got != "goods" {
		t.Fatalf("expected goods for explicit CT设备采购, got %q", got)
	}
	r2Deadline, err := time.Parse(time.RFC3339, "2026-12-20T01:30:00Z")
	if err != nil {
		t.Fatal(err)
	}
	var f publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:national-public-resources"],
		"notice_type":"tender","title":{"value":"某系统采购项目招标公告"},
		"published_at":{"value":"2026-11-01T00:00:00Z"},
		"lots":[{"lot_key":"1","deadlines":[{"type":"bid_submission","at":{"value":"2026-11-25T01:30:00Z"}}]}]
	}`), &f); err != nil {
		t.Fatal(err)
	}
	f.ProjectLink = &dataapi.FactProjectLink{
		ProjectID:       "pp_01JAAAAAAAAAAAAAAAAAAAAA01",
		Stage:           "announced",
		NoticeCount:     2,
		BidSubmissionAt: dataapi.NewOptDateTime(r2Deadline),
	}
	got, ok := f.earliestDeadline("bid_submission")
	if !ok || !got.Equal(r2Deadline) {
		t.Fatalf("expected later Round-2 project deadline %s to supersede Round-1, got %v ok=%v", r2Deadline, got, ok)
	}
}

func TestWave17C1WinnerHoistCap10AndSplitBuyerMatching(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	discovery := map[string]bool{"public:anhui-ggzy-construction": true}
	var f publicFactFields
	if err := json.Unmarshal([]byte(`{
		"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-ggzy-construction"],
		"notice_type":"award","title":{"value":"某综合信息化项目多标段中标结果公告"},
		"buyer":{"name_raw":"成都天投健康产业投资有限公司、成都天投地产开发有限公司"},
		"lots":[{
			"lot_key":"1",
			"winners":[
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第01供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第02供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第03供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第04供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第05供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第06供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第07供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第08供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第09供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第10供应商有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"中国建筑第三工程局有限公司"}},
				{"stage":"award","is_winner":true,"bidder":{"name_raw":"第12供应商有限公司"}}
			]
		}]
	}`), &f); err != nil {
		t.Fatal(err)
	}
	if !f.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Buyer: "成都天投地产开发有限公司"}, ref, discovery) {
		t.Fatal("expected orgNameMatches to match secondary joint buyer")
	}
	baseHit := buildNoticeHit(ref, f)
	if len(baseHit.Summary.Winners) != 10 {
		t.Fatalf("expected 10 capped winners, got %d (%v)", len(baseHit.Summary.Winners), baseHit.Summary.Winners)
	}
	aliasHoistHit := buildNoticeHitForQuery(ref, &f, searchapi.PublicQuery{Winner: "中建三局", Buyer: "成都天投地产开发有限公司"})
	if len(aliasHoistHit.Summary.Winners) != 10 || aliasHoistHit.Summary.Winners[0] != "中国建筑第三工程局有限公司" {
		t.Fatalf("expected 11th winner hoisted to index 0 via alias 中建三局, got %v", aliasHoistHit.Summary.Winners)
	}
	if !strings.HasPrefix(aliasHoistHit.Summary.Buyer, "成都天投地产开发有限公司") {
		t.Fatalf("expected queried secondary buyer hoisted in summary.Buyer, got %q", aliasHoistHit.Summary.Buyer)
	}
}

func TestWave17C2BrandEntriesMutationValidation(t *testing.T) {
	aw := 8000000.0
	neg := -1.0
	if !validMutationBrandEntries([]searchapi.PublicBrandEntry{
		{Brand: "迈瑞", AttributionBasis: "item", AwardAmountCNY: &aw, EffectiveAmountCNY: &aw},
	}) {
		t.Fatal("expected valid brand_entries to pass")
	}
	if validMutationBrandEntries([]searchapi.PublicBrandEntry{
		{Brand: " ", AttributionBasis: "item"},
	}) {
		t.Fatal("expected empty brand rejected")
	}
	if validMutationBrandEntries([]searchapi.PublicBrandEntry{
		{Brand: "迈瑞", AttributionBasis: "bogus"},
	}) {
		t.Fatal("expected invalid attribution_basis rejected")
	}
	if validMutationBrandEntries([]searchapi.PublicBrandEntry{
		{Brand: "迈瑞", AttributionBasis: "item", AwardAmountCNY: &neg},
	}) {
		t.Fatal("expected negative amount rejected")
	}
	tooMany := make([]searchapi.PublicBrandEntry, 17)
	for i := range tooMany {
		tooMany[i] = searchapi.PublicBrandEntry{Brand: "迈瑞", AttributionBasis: "equal_split"}
	}
	if validMutationBrandEntries(tooMany) {
		t.Fatal("expected >16 brand_entries rejected")
	}
}

func TestWave18A6cAuthorityDetailedBatchAndSearchableTextsAlignment(t *testing.T) {
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
		Tenant:    "t1",
		Cell:      "c1",
		Purpose:   "interactive",
	})
	refKeep := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000031", Version: "1"}
	refTierBNoise := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000032", Version: "1"}
	refRightsBlocked := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000033", Version: "1"}

	var fKeep, fNoise, fBlocked dataapi.Fact
	_ = json.Unmarshal([]byte(`{
		"id":"ntc_01JXYZ00000000000000000031","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:anhui"],"notice_type":"tender","title":{"value":"人民医院CT设备采购公告"},
		"lots":[{"lot_key":"1","budget":{"currency":"CNY","value":"1500000"}}]
	}`), &fKeep)
	if tier := canon.ClassifyBrand("详见报价明细表", false).Tier; tier != "B" {
		t.Fatalf("expected 详见报价明细表 to be Tier B noise, got %s", tier)
	}
	var overflowReqs strings.Builder
	for i := range 35 {
		if i > 0 {
			overflowReqs.WriteByte(',')
		}
		tok := fmt.Sprintf("满足第%02d项前置资质", i)
		if i == 34 {
			tok = "第35条溢出词不应入表"
		}
		overflowReqs.WriteString(fmt.Sprintf(`{"text":{"value":%q}}`, tok))
	}
	_ = json.Unmarshal([]byte(fmt.Sprintf(`{
		"id":"ntc_01JXYZ00000000000000000032","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:anhui"],"notice_type":"tender","title":{"value":"超声诊断仪采购公告"},
		"requirements":[%s],
		"lots":[{"lot_key":"1","budget":{"currency":"CNY","value":"1200000"},"items":[{"name":{"value":"超声诊断仪"},"brand_required":{"value":"详见报价明细表"}}]}]
	}`, overflowReqs.String())), &fNoise)
	_ = json.Unmarshal([]byte(`{
		"id":"ntc_01JXYZ00000000000000000033","version":1,"info_domain":"INF-PROC","classification":"public",
		"rights_tags":["public:forbidden"],"notice_type":"tender","title":{"value":"涉密来源公告"},
		"lots":[{"lot_key":"1","budget":{"currency":"CNY","value":"1200000"}}]
	}`), &fBlocked)

	type stubAuthorityBatchReader struct {
		dataread.Reader
		stubBatchFactReader
	}
	auth := publicSearchAuthority{
		discovery:  map[string]bool{"public:anhui": true},
		authorizer: &waveADenyAuthorizer{allow: true},
		reader: stubAuthorityBatchReader{
			stubBatchFactReader: stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
				items := make([]dataapi.Fact, 0, len(req.Items))
				for _, it := range req.Items {
					switch it.FactID {
					case fKeep.ID:
						items = append(items, fKeep)
					case fNoise.ID:
						items = append(items, fNoise)
					case fBlocked.ID:
						items = append(items, fBlocked)
					}
				}
				return &dataapi.FactBatchRead{Basis: req.Basis, Items: items}, nil
			}),
		},
	}

	// Raw Tier-B brand_required noise ("详见报价明细表") and overflow past 32 items ("第35条溢出词不应入表")
	// must NOT be emitted in searchableTexts, and query filter mismatch (min_amount_cny=1300000)
	// must leave RightsDeniedOrStale=false.
	minAmt := 1_300_000.0
	batchDrift, err := auth.AuthorizePublicSearchDetailed(ctx, searchapi.PublicQuery{
		Domain:          "INF-PROC",
		ExcludeKeywords: []string{"详见报价明细表", "第35条溢出词不应入表"},
		MinAmountCNY:    &minAmt,
	}, []searchapi.PublicRef{refKeep, refTierBNoise})
	if err != nil {
		t.Fatal(err)
	}
	if len(batchDrift.Hits) != 1 || batchDrift.Hits[0].Ref.ID != refKeep.ID || batchDrift.RightsDeniedOrStale {
		t.Fatalf("expected RightsDeniedOrStale=false on authorized query-filter exclusion, got %+v", batchDrift)
	}

	// Confirm raw Tier-B brand_required and overflow requirement >32 are excluded from searchableTexts
	batchNoNoise, err := auth.AuthorizePublicSearchDetailed(ctx, searchapi.PublicQuery{
		Domain:          "INF-PROC",
		ExcludeKeywords: []string{"详见报价明细表", "第35条溢出词不应入表"},
	}, []searchapi.PublicRef{refTierBNoise})
	if err != nil || len(batchNoNoise.Hits) != 1 || batchNoNoise.RightsDeniedOrStale {
		t.Fatalf("expected raw Tier-B brand_required & >32 item overflow excluded from searchableTexts, got %+v err=%v", batchNoNoise, err)
	}

	// Rights-denied candidate must ALWAYS set RightsDeniedOrStale=true
	batchDenied, err := auth.AuthorizePublicSearchDetailed(ctx, searchapi.PublicQuery{
		Domain: "INF-PROC",
	}, []searchapi.PublicRef{refKeep, refRightsBlocked})
	if err != nil {
		t.Fatal(err)
	}
	if len(batchDenied.Hits) != 1 || batchDenied.Hits[0].Ref.ID != refKeep.ID || !batchDenied.RightsDeniedOrStale {
		t.Fatalf("expected RightsDeniedOrStale=true on rights-blocked candidate, got %+v", batchDenied)
	}
}

func TestWave18BSingleSourceUnmaskAndOEMOwnerBrandHarvesting(t *testing.T) {
	var fSS publicFactFields
	if err := json.Unmarshal([]byte(`{
		"notice_type": "single_source",
		"title": {"value": "某市人民医院彩超维保单一来源采购公示"},
		"subject_categories": [{"category": {"code": "medical_equipment"}}],
		"single_source_supplier": {"name_raw": "深圳迈瑞生物医疗电子股份有限公司北京分公司"}
	}`), &fSS); err != nil {
		t.Fatal(err)
	}
	if b := fSS.brands(); !slices.Contains(b, "迈瑞") {
		t.Fatalf("expected OEM brand 迈瑞 on single_source_supplier branch, got %+v", b)
	}

	var fAw publicFactFields
	if err := json.Unmarshal([]byte(`{
		"notice_type": "award",
		"title": {"value": "核心网设备采购中标公告"},
		"lots": [{
			"lot_key": "1",
			"bid_results": [{
				"stage": "award",
				"is_winner": true,
				"bidder": {"name_raw": "华为技术有限公司"}
			}]
		}]
	}`), &fAw); err != nil {
		t.Fatal(err)
	}
	if b := fAw.brands(); !slices.Contains(b, "华为") {
		t.Fatalf("expected OEM brand 华为 on direct OEM award winner, got %+v", b)
	}
}

func TestWave18CTaxonomyAndRegionDisplayName(t *testing.T) {
	if got := normalizeProcurementCategory("works", "某某防洪块石框架采购项目", nil); got != "goods" {
		t.Fatalf("expected works -> goods for 块石框架采购, got %q", got)
	}
	if got := normalizeProcurementCategory("works", "某市零星维修工程框架采购", nil); got != "works" {
		t.Fatalf("expected works preserved for 零星维修工程框架采购, got %q", got)
	}
	for _, svcTitle := range []string{
		"某医院消防维保检测安全评估项目",
		"某某高速机电养护项目",
		"某某网络维护服务项目",
		"某某工程施工标段监理项目",
	} {
		if got := normalizeProcurementCategory("works", svcTitle, nil); got != "services" {
			t.Fatalf("expected works -> services for %q, got %q", svcTitle, got)
		}
	}
	// Wave 18C.1 & 18C.2: symmetric material-in-engineering inference & universal idempotence
	for _, tc := range []struct {
		title string
		raws  []string
		want  string
	}{
		{"G4212合安高速公路凉亭枢纽至安庆互通段改扩建工程钢筋采购招标候选人公示", []string{"", "goods", "works"}, "goods"},
		{"中国铁建24局南昌铁路工程有限公司赣龙线既有隧道病害整治工程项目（水泥）采购招标公告", []string{"", "goods", "works"}, "goods"},
		{"2026年11月包钢股份三回收脱硫系统提升改造项目电仪设备招标采购候选人公示", []string{"", "goods", "works"}, "goods"},
		{"四川省宜宾市屏山县2026年和美乡村建设项目——锦屏镇片区农村有机废弃物综合利用及产业配套设施（含专业技术设备）项目招标公告", []string{"", "goods", "works"}, "works"},
		{"某高速公路改扩建工程施工总承包及材料采购招标公告", []string{"", "works"}, "works"},
	} {
		for _, raw := range tc.raws {
			if got := normalizeProcurementCategory(raw, tc.title, nil); got != tc.want {
				t.Fatalf("normalizeProcurementCategory(%q, %q) = %q, want %q", raw, tc.title, got, tc.want)
			}
		}
		for _, raw := range []string{"", "goods", "works", "services"} {
			first := normalizeProcurementCategory(raw, tc.title, nil)
			if second := normalizeProcurementCategory(first, tc.title, nil); second != first {
				t.Fatalf("idempotence failed for (%q, %q): %q -> %q", raw, tc.title, first, second)
			}
		}
	}
	for _, subj := range [][]string{nil, {"consulting_design"}} {
		for _, raw := range []string{"", "goods", "works", "services"} {
			first := normalizeProcurementCategory(raw, "阳山东路北延改造工程", subj)
			if second := normalizeProcurementCategory(first, "阳山东路北延改造工程", subj); second != first {
				t.Fatalf("idempotence failed for (%q, %v): %q -> %q", raw, subj, first, second)
			}
		}
	}

	var fDCSuper publicFactFields
	if err := json.Unmarshal([]byte(`{
		"notice_type": "tender",
		"title": {"value": "国家超级计算长沙中心升级建设项目二期工程总承包"},
		"subject_categories": [
			{"category": {"code": "it_software"}},
			{"category": {"code": "construction_engineering"}}
		]
	}`), &fDCSuper); err != nil {
		t.Fatal(err)
	}
	if codes := fDCSuper.categoryCodes(); slices.Contains(codes, "it_software") {
		t.Fatalf("expected data-center civil EPC excluded from it_software, got %+v", codes)
	}

	var fNMR publicFactFields
	if err := json.Unmarshal([]byte(`{
		"notice_type": "tender",
		"title": {"value": "400MHz核磁共振波谱仪采购项目"},
		"subject_categories": [
			{"category": {"code": "medical_equipment"}},
			{"category": {"code": "education_research"}}
		]
	}`), &fNMR); err != nil {
		t.Fatal(err)
	}
	if codes := fNMR.categoryCodes(); slices.Contains(codes, "medical_equipment") || !slices.Contains(codes, "education_research") {
		t.Fatalf("expected NMR spectrometer blocked from medical_equipment & kept on education_research, got %+v", codes)
	}

	if got := regionDisplayName("430105"); got != "湖南省长沙市开福区" {
		t.Fatalf("expected regionDisplayName(\"430105\") = 湖南省长沙市开福区, got %q", got)
	}

	userCtx := reqctx.With(t.Context(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u_w18c", Kind: "user"},
		Tenant:    "tnt_w18c",
		Cell:      "cell-1",
		Purpose:   "interactive",
	})
	searchSrv := publicSearchHandler(stubPublicSearcher(func(_ context.Context, _ searchapi.PublicSearchRequest) (searchapi.PublicSearchPage, error) {
		return searchapi.PublicSearchPage{
			Hits: []searchapi.PublicHit{
				{
					Ref:     searchapi.PublicRef{ID: "n_w18c", Domain: "INF-PROC"},
					Summary: &searchapi.PublicHitSummary{Region: "430105", RegionName: regionDisplayName("430105")},
				},
			},
			Facets: &searchapi.PublicSearchFacets{
				Regions: []searchapi.PublicFacetBucket{{Value: "430105", Count: 2}},
			},
		}, nil
	}), &waveADenyAuthorizer{allow: true})
	req := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"domain":"INF-PROC","text":"超算"}}`)).WithContext(userCtx)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	searchSrv.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d body=%s", rec.Code, rec.Body.String())
	}
	var out searchapi.PublicSearchPage
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if len(out.Hits) != 1 || out.Hits[0].Summary == nil || out.Hits[0].Summary.RegionName != "湖南省长沙市开福区" {
		t.Fatalf("expected hierarchical hit region_name, got %+v", out.Hits)
	}
	if out.Facets == nil || len(out.Facets.Regions) != 1 || out.Facets.Regions[0].Label != "湖南省长沙市开福区" {
		t.Fatalf("expected hierarchical facet region label, got %+v", out.Facets)
	}
}

func TestMilestoneB2Slice2DecodeAndConsortiumAuthority(t *testing.T) {
	// 1. decodePublicMutationPage accepts Two-Grain entries, >512-byte <=512-rune Chinese names, and tight dedup_roles.
	longZhName := strings.Repeat("建", 200) // 600 UTF-8 bytes, 200 runes <= 512
	okPayload := fmt.Sprintf(`{
		"mutations": [{
			"ref": {"kind": "notice", "domain": "INF-PROC", "id": %q, "version": "1"},
			"revision": 1,
			"withdrawn": false,
			"source_ids": ["anhui-open"],
			"region": "340000",
			"notice_type": "award",
			"title": "联合体中标结果",
			"dedup_roles": ["budget_active", "cluster_rep", "stage_rep"],
			"active_budget_cny": 1200000.0,
			"active_max_price_cny": 1150000.0,
			"active_award_amount_cny": 600000.0,
			"active_effective_amount_cny": 600000.0,
			"buyers": ["甲单位", "乙单位"],
			"buyer_entities": [{
				"buyer_name": %q,
				"buyer_org_id": "org_01JAAAAAAAAAAAAAAAAAAAAA01",
				"is_project_active": true,
				"is_stage_active": true,
				"is_budget_active": false,
				"award_amount_cny": 500000.0
			}],
			"winner_entries": [{
				"winner_name": %q,
				"winner_role": "winner",
				"consortium_role": "lead",
				"is_lead": true,
				"consortium_size": 2,
				"lot_key_norm": "包1:云南电网有限责任公司人才发展中心2027-2028年办公及培训学员饮用水配送服务类框架采购(公开询比)(第二次采购)",
				"stage": "award",
				"is_project_active": true,
				"is_stage_active": true,
				"pro_rata_amount_cny": 600000.0
			}],
			"brand_entries": [{
				"brand": "华为",
				"attribution_basis": "item",
				"is_project_active": true,
				"is_stage_active": true,
				"is_budget_active": false,
				"award_amount_cny": 400000.0
			}]
		}]
	}`, testPublicNotice, longZhName, longZhName)
	page, err := decodePublicMutationPage(strings.NewReader(okPayload), "")
	if err != nil || len(page.Mutations) != 1 ||
		len(page.Mutations[0].WinnerEntries) != 1 ||
		len(page.Mutations[0].BuyerEntities) != 1 ||
		page.Mutations[0].ActiveAwardAmountCNY == nil || *page.Mutations[0].ActiveAwardAmountCNY != 600000.0 {
		t.Fatalf("expected valid Two-Grain mutation decode, got page=%+v err=%v", page, err)
	}

	// Legacy dedup_roles (budget_rep/award_rep) & bad consortium fields rejected cleanly.
	for _, badMut := range []string{
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","dedup_roles":["budget_rep"]}]}`, testPublicNotice),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","dedup_roles":["award_rep"]}]}`, testPublicNotice),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","winner_entries":[{"winner_name":"A","consortium_size":0,"consortium_role":"lead"}]}]}`, testPublicNotice),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","winner_entries":[{"winner_name":"A","consortium_size":2,"consortium_role":"boss"}]}]}`, testPublicNotice),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","winner_entries":[{"winner_name":"A","consortium_size":1,"consortium_role":"solo","lot_key_norm":%q}]}]}`, testPublicNotice, strings.Repeat("包", 257)),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":false,"source_ids":["anhui-open"],"region":"340000","notice_type":"award","title":"x","active_award_amount_cny":-1}]}`, testPublicNotice),
		fmt.Sprintf(`{"mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":%q,"version":"1"},"revision":1,"withdrawn":true,"winner_entries":[{"winner_name":"A","consortium_size":1,"consortium_role":"solo"}]}]}`, testPublicNotice),
	} {
		if _, err := decodePublicMutationPage(strings.NewReader(badMut), ""); err == nil {
			t.Fatalf("expected invalid Two-Grain mutation to be rejected: %s", badMut)
		}
	}

	// 2. Authority matchesQueryFilters consortium_role parity with award_lines._collect_br_members.
	tierDisc := &searchapi.PublicQuery{}
	_ = tierDisc
	refAw := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	var awCons, awWrapper, awSolo, awShortlist, candCons, contractCons publicFactFields
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"award","title":{"value":"智慧园区总承包中标结果"},
		"lots":[{"lot_key":"1","bid_results":[
			{"stage":"award","is_winner":true,"bidder":{"name_raw":"中建三局集团有限公司"},"consortium_members":[{"name_raw":"华为技术有限公司"},{"name_raw":"某设计院有限公司"}]}
		]}]
	}`), &awCons)
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"award","title":{"value":"智慧园区二期联合体中标结果"},
		"lots":[{"lot_key":"1","bid_results":[
			{"stage":"award","is_winner":true,"bidder":{"name_raw":"中建三局集团有限公司、神州数码系统集成服务有限公司联合体"},"consortium_members":[{"name_raw":"中建三局集团有限公司"},{"name_raw":"神州数码系统集成服务有限公司"}]}
		]}]
	}`), &awWrapper)
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"award","title":{"value":"单独中标公告"},
		"lots":[{"lot_key":"1","bid_results":[{"stage":"award","is_winner":true,"bidder":{"name_raw":"中建三局集团有限公司"}}]}]
	}`), &awSolo)
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"award","title":{"value":"入围名单"},
		"lots":[{"lot_key":"1","bid_results":[{"stage":"award","is_winner":true,"result_kind":"framework_shortlist","bidder":{"name_raw":"中建三局集团有限公司"},"consortium_members":[{"name_raw":"华为技术有限公司"}]}]}]
	}`), &awShortlist)
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"candidate","title":{"value":"候选人公示"},
		"lots":[{"lot_key":"1","bid_results":[{"stage":"candidate","rank":1,"bidder":{"name_raw":"中建三局集团有限公司"},"consortium_members":[{"name_raw":"华为技术有限公司"}]}]}]
	}`), &candCons)
	_ = json.Unmarshal([]byte(`{
		"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:anhui-open"],
		"notice_type":"contract","title":{"value":"联合体合同公告"},
		"contract":{"supplier":{"name_raw":"中国电建集团成都勘测设计研究院有限公司与四川电力建设有限公司"}}
	}`), &contractCons)

	if !awCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead", Winner: "中建三局"}, refAw) {
		t.Fatal("expected lead bidder with consortium_members to match consortium_role=lead & Winner=中建三局")
	}
	if awCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "member", Winner: "中建三局"}, refAw) {
		t.Fatal("expected lead bidder NOT to match consortium_role=member")
	}
	if !awCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "member", Winner: "华为技术"}, refAw) {
		t.Fatal("expected consortium member 华为技术 to match consortium_role=member")
	}
	if !awWrapper.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead", Winner: "中建三局"}, refAw) ||
		!awWrapper.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "member", Winner: "神州数码"}, refAw) {
		t.Fatal("expected wrapper bidder + consortium_members to map first member to lead and second to member")
	}
	if awSolo.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead"}, refAw) ||
		awSolo.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "member"}, refAw) {
		t.Fatal("expected solo winner not to match consortium_role")
	}
	if awShortlist.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead"}, refAw) ||
		candCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead"}, refAw) {
		t.Fatal("expected framework_shortlist and candidate notices not to match consortium_role")
	}
	if !contractCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "lead", Winner: "中国电建"}, refAw) ||
		!contractCons.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, ConsortiumRole: "member", Winner: "四川电力建设"}, refAw) {
		t.Fatal("expected contract consortium supplier to match lead and member roles")
	}
}

func TestE23NormalizeProcurementCategoryAndITSubcategoryTagsParity(t *testing.T) {
	catCases := []struct {
		rawCat string
		title  string
		subj   []string
		want   string
	}{
		{"", "广州工程职业技术学院校园监控系统采购项目", []string{"security_weak_current"}, "goods"},
		{"works", "广州工程职业技术学院校园监控系统采购项目", []string{"security_weak_current"}, "goods"},
		{"", "某信息系统采购项目", []string{"it_software"}, "goods"},
		{"works", "某信息系统采购项目", []string{"it_software"}, "goods"},
		{"", "中铁某局某高速EPC总承包项目部办公家具采购", []string{"office_supplies"}, "goods"},
		{"works", "中铁某局某高速EPC总承包项目部办公家具采购", []string{"office_supplies"}, "goods"},
		{"", "某高校软件开发服务项目", []string{"it_software"}, "services"},
	}
	for _, tc := range catCases {
		if got := normalizeProcurementCategory(tc.rawCat, tc.title, tc.subj); got != tc.want {
			t.Errorf("normalizeProcurementCategory(%q, %q) = %q, want %q", tc.rawCat, tc.title, got, tc.want)
		}
	}

	var fCOTS publicFactFields
	_ = json.Unmarshal([]byte(`{
		"notice_type":"tender",
		"procurement_category":"goods",
		"title":{"value":"2026年WPS正版化与CAD软件采购项目"},
		"subject_categories":[{"category":{"code":"it_software"}}],
		"semantic_tags":[{"tag":"信创"}]
	}`), &fCOTS)
	if got := fCOTS.semanticTags(); !slices.Equal(got, []string{"IT-商用成品软件", "信创"}) {
		t.Fatalf("unexpected COTS semanticTags: %v", got)
	}

	var fMulti publicFactFields
	_ = json.Unmarshal([]byte(`{
		"notice_type":"tender",
		"procurement_category":"services",
		"title":{"value":"智慧医院弱电系统集成与HIS/OA系统定制开发、等保运维服务"},
		"subject_categories":[{"category":{"code":"it_software"}},{"category":{"code":"security_weak_current"}}],
		"lots":[{"lot_key":"1","items":[{"name":{"value":"GPU服务器、LED显示屏"}}]}]
	}`), &fMulti)
	wantMulti := []string{"IT-软件开发", "IT-硬件算力网络", "IT-系统集成与机房", "IT-安全与运维"}
	if got := fMulti.semanticTags(); !slices.Equal(got, wantMulti) {
		t.Fatalf("unexpected multi IT semanticTags: %v, want %v", got, wantMulti)
	}

	var fNonIT publicFactFields
	_ = json.Unmarshal([]byte(`{
		"notice_type":"tender",
		"procurement_category":"goods",
		"title":{"value":"某医院MRI/CT医学影像设备及售后服务采购项目"},
		"subject_categories":[{"category":{"code":"medical_equipment"}}]
	}`), &fNonIT)
	if got := fNonIT.semanticTags(); len(got) != 0 {
		t.Fatalf("expected no IT subcategory tags on non-IT fact, got %v", got)
	}

	var fConsumables publicFactFields
	_ = json.Unmarshal([]byte(`{
		"notice_type":"tender",
		"procurement_category":"goods",
		"title":{"value":"某医院一次性医用耗材及体外诊断试剂采购项目"},
		"subject_categories":[{"category":{"code":"medical_consumables"}}],
		"lots":[{"lot_key":"1","items":[{"name":{"value":"检验试剂"},"brand_required":{"value":"迈瑞"}}]}]
	}`), &fConsumables)
	if !fConsumables.hasCategory("medical_consumables") {
		t.Fatalf("expected medical_consumables category on consumables notice")
	}
	if got := fConsumables.brands(); !slices.Equal(got, []string{"迈瑞"}) {
		t.Fatalf("expected medical brand extraction parity for medical_consumables, got %v", got)
	}
}

func TestW19WS2AndWS3AuthorityFixes(t *testing.T) {
	// 1. Multi-lot marker without space before decimal amount does not eat integer digits
	gotSum, okSum := parseMultiLotRawCNYRat("标段一1362.192789万元，标段二1077.723772万元")
	if !okSum {
		t.Fatal("parseMultiLotRawCNYRat failed on no-space lot markers")
	}
	if gotSum.RatString() != "2439916561/100" {
		t.Fatalf("parseMultiLotRawCNYRat got %s, want 2439916561/100", gotSum.RatString())
	}

	// 2. Duplicate same-lot winner entries deduplicated before summing award amount
	dupAward := publicFactFields{
		NoticeType: "award",
		Lots: []publicLotFields{{
			BidResults: []publicBidResultFields{
				{Stage: "award", PriceKind: "total", Bidder: &publicOrgField{NameRaw: "甲医疗科技有限公司"}, Price: &publicMoneyField{Value: "25100000", Currency: "CNY"}},
				{Stage: "award", PriceKind: "total", Bidder: &publicOrgField{NameRaw: "甲医疗科技有限公司"}, Price: &publicMoneyField{Value: "25100000", Currency: "CNY"}},
			},
		}},
	}
	if aw, ok := dupAward.deriveAwardCNY(); !ok || aw != 25100000 {
		t.Fatalf("dup winner award got (%v, %v), want (25100000, true)", aw, ok)
	}

	// 3. Combined 单价 + 总价 preserves CNY amount
	if amt, ok := parseCNYAmount(&publicMoneyField{Value: "25100000", Currency: "CNY", Raw: "单价：25100000（元），总价：25100000（元）"}); !ok || amt != 25100000 {
		t.Fatalf("combined unit+total price got (%v, %v), want (25100000, true)", amt, ok)
	}

	// 4. Sub-lot 概算总投资 suppressed when max_price absent or > 1.05x,
	// while non-sublot CG-2026-01 + （2026） retains its budget
	subInvest := publicFactFields{
		NoticeType:  "tender",
		ProjectCode: contracts.Text{Value: "P-2026-01"},
		Title:       contracts.Text{Value: "某园区分片建设工程（一标段）施工招标"},
		Lots: []publicLotFields{{
			Budget: &publicMoneyField{Value: "21860000000", Currency: "CNY", Raw: "概算总投资：218.6亿元"},
		}},
	}
	if b, ok := subInvest.deriveBudgetCNY(); ok {
		t.Fatalf("expected sub-lot total investment budget suppressed, got %v", b)
	}
	nonSubInvest := publicFactFields{
		NoticeType:  "tender",
		ProjectCode: contracts.Text{Value: "CG-2026-01"},
		Title:       contracts.Text{Value: "某医院信息化采购项目（2026）"},
		Budget:      &publicMoneyField{Value: "5000000", Currency: "CNY", Raw: "概算总投资：500万元"},
	}
	if b, ok := nonSubInvest.deriveBudgetCNY(); !ok || b != 5000000 {
		t.Fatalf("expected non-sublot CG-2026-01 (2026) budget retained at 5000000, got (%v, %v)", b, ok)
	}
	xmSubInvest := publicFactFields{
		NoticeType:  "tender",
		ProjectCode: contracts.Text{Value: "XM007"},
		Title:       contracts.Text{Value: "某工程总投资项目"},
		Budget:      &publicMoneyField{Value: "100000000", Currency: "CNY", Raw: "概算总投资：1亿元"},
	}
	if b, ok := xmSubInvest.deriveBudgetCNY(); ok {
		t.Fatalf("expected XM007 sub-project total investment suppressed, got %v", b)
	}

	// 5. authorization_required: true requirement wins over explicit false on lot
	authTend := publicFactFields{
		NoticeType: "tender",
		Lots: []publicLotFields{{
			AuthorizationRequired: ptrBool(false),
			Requirements:          []publicRequirementFields{{Kind: "authorization", Text: contracts.Text{Value: "须提供制造商授权书"}}},
		}},
	}
	if got, ok := authTend.effectiveAuthorizationRequired(); !ok || !got {
		t.Fatalf("expected authorization_required=true via requirement, got (%v, %v)", got, ok)
	}

	// 6. Unchecked box SME policy without checked box returns false, false
	if _, ok := classifySMEReserved("□专门面向中小企业"); ok {
		t.Fatal("unchecked checkbox □专门面向中小企业 must not classify as sme_reserved")
	}
	if res, ok := classifySMEReserved("不适用专门面向中小企业采购"); !ok || res {
		t.Fatalf("expected negated SME policy (false, true), got (%v, %v)", res, ok)
	}
}

func ptrBool(v bool) *bool { return &v }

func TestP2_8_CREC_CRCC_UmbrellaOrgIsolation(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	disc := map[string]bool{"public:test": true}
	makeAward := func(winners ...string) publicFactFields {
		brs := make([]publicBidResultFields, 0, len(winners))
		for _, w := range winners {
			isW := true
			brs = append(brs, publicBidResultFields{
				Stage:    "award",
				IsWinner: &isW,
				Bidder:   &publicOrgField{NameRaw: w},
			})
		}
		return publicFactFields{
			Classification: contracts.PublicFactMetaClassificationPublic,
			Domain:         "INF-PROC",
			NoticeType:     "award",
			RightsTags:     []string{"public:test"},
			Title:          contracts.Text{Value: "某铁路工程项目中标公告"},
			Lots:           []publicLotFields{{BidResults: brs}},
		}
	}

	docs := map[string]publicFactFields{
		"crec_hq":       makeAward("中国中铁股份有限公司"),
		"crec_4":        makeAward("中铁四局集团有限公司"),
		"crec_jiangong": makeAward("中铁建工集团有限公司"),
		"crcc_hq":       makeAward("中国铁建股份有限公司"),
		"crcc_11":       makeAward("中铁十一局集团有限公司"),
		"crcc_jianshe":  makeAward("中铁建设集团有限公司"),
		"jv_cross":      makeAward("中铁十一局集团有限公司", "中铁建工集团有限公司"),
	}

	checkWinnerAndText := func(qTerm string, wantMatch map[string]bool) {
		t.Helper()
		for name, doc := range docs {
			want := wantMatch[name]
			if got := doc.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Winner: qTerm}, ref, disc); got != want {
				t.Errorf("Winner=%q on %s: got %v, want %v", qTerm, name, got, want)
			}
			if got := doc.matches(searchapi.PublicQuery{Kind: searchapi.PublicNotice, Text: qTerm}, ref, disc); got != want {
				t.Errorf("Text=%q on %s: got %v, want %v", qTerm, name, got, want)
			}
		}
	}

	// 1. Broad "中铁" covers both CREC & CRCC + all bureaus
	checkWinnerAndText("中铁", map[string]bool{
		"crec_hq": true, "crec_4": true, "crec_jiangong": true,
		"crcc_hq": true, "crcc_11": true, "crcc_jianshe": true,
		"jv_cross": true,
	})
	// 2. "中国中铁" matches CREC & CREC bureaus only, never CRCC bureaus
	checkWinnerAndText("中国中铁", map[string]bool{
		"crec_hq": true, "crec_4": true, "crec_jiangong": true,
		"crcc_hq": false, "crcc_11": false, "crcc_jianshe": false,
		"jv_cross": true,
	})
	// 3. "中国铁建" & "中铁建" match CRCC & CRCC bureaus (and JV containing 中铁十一局), NEVER solo 中铁建工
	for _, crccQ := range []string{"中国铁建", "中铁建"} {
		checkWinnerAndText(crccQ, map[string]bool{
			"crec_hq": false, "crec_4": false, "crec_jiangong": false,
			"crcc_hq": true, "crcc_11": true, "crcc_jianshe": true,
			"jv_cross": true,
		})
	}
}

func TestPublicDiscoveryFieldsMatchesFullMarshalUnmarshal(t *testing.T) {
	payload := `{
		"id": "` + testPublicNotice + `",
		"version": 3,
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:ccgp", "public:ggzy"],
		"title": {"value": "某工程及设备采购项目"},
		"notice_code": {"value": "NC-2026-001"},
		"project_code": {"value": "PC-2026-001"},
		"approval_code": {"value": "2501-330100-04-01-999999"},
		"location": {"code": "330100", "name": "杭州市"},
		"notice_type": "award",
		"procurement_category": "goods",
		"method": "public_tender",
		"trading_system": "zhejiang_ggzy",
		"buyer": {"name_raw": "杭州市财政局", "uscc": "11330100000000000X"},
		"agency": {"name_raw": "杭州招标代理有限公司"},
		"project_owner": {"name_raw": "杭州市城投集团"},
		"single_source_supplier": {"name_raw": "单一来源供应商有限公司"},
		"funding_source": {"value": "财政资金"},
		"budget": {"value": "5000000", "currency": "CNY", "raw": "500万元"},
		"max_price": {"value": "4900000", "currency": "CNY", "raw": "490万元"},
		"award_amount": {"value": "4500000", "currency": "CNY", "raw": "450万元", "prov": {"confidence": 0.95, "method": "rule", "evidence_ref": "ev_01AAAAAAAAAAAAAAAAAAAAAAA1"}},
		"result_details_pending": false,
		"published_at": {"value": "2026-12-01T08:00:00Z", "precision": "second"},
		"published_at_source": "portal_page",
		"observed_at": "2026-12-01T09:00:00Z",
		"subject_categories": [{"category": {"code": "medical_equipment", "name": "医疗设备"}}],
		"flexible_attributes": [{"key": "质保期", "value": "3年"}],
		"semantic_tags": [{"tag": "医疗器械"}],
		"search_keywords": [{"keyword": "CT"}],
		"decision_brief": {"summary": "核磁共振采购中标公告"},
		"lots": [{
			"name": {"value": "第一标段"},
			"procurement_category": "goods",
			"budget": {"value": "5000000", "currency": "CNY"},
			"max_price": {"value": "4900000", "currency": "CNY"},
			"award_amount": {"value": "4500000", "currency": "CNY"},
			"evaluation_method": "综合评分法",
			"consortium_allowed": true,
			"authorization_required": true,
			"items": [{"name": {"value": "CT设备"}, "spec": {"value": "64排"}, "brand_required": {"value": "联影"}, "model_required": {"value": "uCT"}, "categories": [{"code": "medical_equipment"}]}],
			"requirements": [{"kind": "qualification", "text": {"value": "医疗器械经营许可证"}, "grade_required": {"value": "三级"}}],
			"conditions": {"scope": {"value": "供货及安装"}, "sme_policy": {"value": "专门面向中小企业"}, "delivery_location": {"value": "杭州"}, "submission_place": {"value": "网上"}, "opening_place": {"value": "开标室一"}},
			"deadlines": [{"type": "bid_submission", "at": {"value": "2026-11-20T01:30:00Z", "precision": "minute"}}],
			"bid_results": [{"stage": "award", "result_kind": "winner", "is_winner": true, "rank": 1, "price_kind": "total", "price": {"value": "4500000", "currency": "CNY"}, "bidder": {"name_raw": "中标医疗公司"}, "consortium_members": [{"name_raw": "联合体成员公司"}], "awarded_items": [{"name": {"value": "CT设备"}, "spec": {"value": "64排"}, "brand": {"value": "联影"}, "model": {"value": "uCT"}, "manufacturer": {"name_raw": "上海联影医疗科技股份有限公司"}, "categories": [{"code": "medical_equipment"}]}]}],
			"winners": [{"stage": "award", "result_kind": "winner", "is_winner": true, "price_kind": "total", "price": {"value": "4500000", "currency": "CNY"}, "bidder": {"name_raw": "中标医疗公司"}}],
			"candidates": [{"stage": "candidate", "rank": 2, "bidder": {"name_raw": "第二候选公司"}}]
		}],
		"contract": {
			"amount_kind": "total",
			"amount": {"value": "4500000", "currency": "CNY"},
			"supplier": {"name_raw": "中标医疗公司"},
			"conditions": {"scope": {"value": "合同范围"}},
			"items": [{"name": {"value": "CT设备"}, "brand": {"value": "联影"}}]
		},
		"acceptance": {"result": "passed", "scope": {"value": "全部验收合格"}},
		"unknown_extra_field": {"quality": 1, "notes": ["ignored"]},
		"raw_blob": "ignored-by-publicFactFields"
	}`
	var fact dataapi.Fact
	if err := fact.UnmarshalJSON([]byte(payload)); err != nil {
		t.Fatalf("fact.UnmarshalJSON: %v", err)
	}
	got, err := publicDiscoveryFields(fact)
	if err != nil {
		t.Fatalf("publicDiscoveryFields: %v", err)
	}
	var want publicFactFields
	body, err := json.Marshal(&fact)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(body, &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("publicDiscoveryFields mismatch vs full round-trip:\ngot:  %+v\nwant: %+v", got, want)
	}
	// Unknown field + missing required classification rejects with ErrPublicUnavailable.
	badFact := dataapi.Fact{
		ID:      testPublicNotice,
		Version: 1,
		AdditionalProps: dataapi.FactAdditional{
			"info_domain": jx.Raw(`"INF-PROC"`),
			"rights_tags": jx.Raw(`["public:ccgp"]`),
		},
	}
	if _, err := publicDiscoveryFields(badFact); !errors.Is(err, searchapi.ErrPublicUnavailable) {
		t.Fatalf("expected ErrPublicUnavailable when classification missing, got %v", err)
	}
}

func TestWave20PublicSearchRegionSourceKeyAndWorksMaterialParity(t *testing.T) {
	fields := publicFactFields{
		RightsTags:  []string{"public:national-public-resources"},
		Region:      contracts.Region{Code: "140000"},
		Title:       contracts.Text{Value: "某某道路建设工程"},
		ProjectCode: contracts.Text{Value: "E61070020260001001"},
		NoticeTemporal: &dataapi.FactNoticeTemporal{
			PublishedAtSource: dataapi.FactNoticeTemporalPublishedAtSourceNoticeBody,
			SourceKey:         dataapi.NewOptString("notice:00610123456789abcdef01"),
		},
	}
	if got := fields.effectiveRegionCode(); got != "610700" {
		t.Fatalf("effectiveRegionCode with NoticeTemporal.SourceKey + ProjectCode = %q, want 610700", got)
	}
	if got := normalizeProcurementCategory("", "某高速柴油材料框架采购招标公告", []string{"vehicles_fuel"}); got != "goods" {
		t.Fatalf("pure material goods diesel procurement got %q, want goods", got)
	}
}

func TestWave20EffectiveProjectStageChronologicalAndContractUpgrade(t *testing.T) {
	// Authoritative ProjectLink reopened stage ("announced") must NOT be clobbered back to "awarded" / "terminated".
	for _, stale := range []string{"awarded", "terminated", "failed"} {
		f := publicFactFields{
			NoticeType:    "tender",
			ProjectLink:   &dataapi.FactProjectLink{Stage: "announced"},
			NoticeCluster: &dataapi.FactNoticeCluster{ClusterStage: stale},
		}
		if got := f.effectiveProjectStage(); got != "announced" {
			t.Fatalf("reopened ProjectLink.Stage=announced was clobbered by ClusterStage=%q -> %q", stale, got)
		}
	}
	// Still upgrades reopened stage to terminal post-award stages ("contracted", "accepted").
	for _, up := range []string{"contracted", "accepted"} {
		f := publicFactFields{
			NoticeType:    "tender",
			ProjectLink:   &dataapi.FactProjectLink{Stage: "announced"},
			NoticeCluster: &dataapi.FactNoticeCluster{ClusterStage: up},
		}
		if got := f.effectiveProjectStage(); got != up {
			t.Fatalf("expected ClusterStage=%q to upgrade announced -> %q", up, got)
		}
	}
	// Unlinked notice preserves standard cluster stage upgrade.
	fUnlinked := publicFactFields{
		NoticeType:    "tender",
		NoticeCluster: &dataapi.FactNoticeCluster{ClusterStage: "awarded"},
	}
	if got := fUnlinked.effectiveProjectStage(); got != "awarded" {
		t.Fatalf("expected unlinked tender with ClusterStage=awarded -> awarded, got %q", got)
	}
}

func TestBatchEAuthorityEligibilityDocObtainEndAndAwardStageParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	var f publicFactFields
	raw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:ccgp"],
		"notice_type": "tender",
		"title": {"value": "某单位医疗设备采购招标公告"},
		"published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
		"lots": [{
			"deadlines": [{
				"type": "doc_obtain_end",
				"at": {"value": "2026-12-10T16:00:00Z", "precision": "day"}
			}],
			"requirements": [
				{"text": {"value": "3.2"}},
				{"text": {"value": "本项目不接受联合体投标。"}},
				{"text": {"value": "本项目专门面向中小企业采购。"}}
			]
		}]
	}`
	if err := json.Unmarshal([]byte(raw), &f); err != nil {
		t.Fatal(err)
	}
	hit := buildNoticeHit(ref, f)
	if hit.Summary == nil || hit.Summary.DocObtainEndAt == nil || hit.Summary.DocObtainEndAt.Format(time.RFC3339) != "2026-12-11T15:59:59Z" {
		t.Fatalf("expected day-precision doc_obtain_end 2026-12-11T15:59:59Z, got %+v", hit.Summary)
	}
	if hit.Summary.ConsortiumAllowed == nil || *hit.Summary.ConsortiumAllowed {
		t.Fatalf("expected consortium_allowed=false from requirement fallback, got %v", hit.Summary.ConsortiumAllowed)
	}
	if hit.Summary.SMEReserved == nil || !*hit.Summary.SMEReserved {
		t.Fatalf("expected sme_reserved=true from requirement fallback, got %v", hit.Summary.SMEReserved)
	}
	for _, r := range f.requirements() {
		if r == "3.2" {
			t.Fatalf("expected junk requirement '3.2' filtered, got %v", f.requirements())
		}
	}

	caFalse := false
	if !f.matches(searchapi.PublicQuery{ConsortiumAllowed: &caFalse}, ref, map[string]bool{"public:ccgp": true}) {
		t.Fatalf("expected ConsortiumAllowed=false filter to match derived requirement")
	}

	awardLink := publicFactFields{
		NoticeType:  "award",
		ProjectLink: &dataapi.FactProjectLink{Stage: "announced"},
	}
	if got := awardLink.effectiveProjectStage(); got != "awarded" {
		t.Fatalf("expected award notice never downgraded to announced, got %q", got)
	}

	var clampedFields publicFactFields
	clampedRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:ccgp"],
		"notice_type": "tender",
		"title": {"value": "某单位医疗设备采购招标公告"},
		"published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
		"lots": [{
			"deadlines": [
				{"type": "doc_obtain_end", "at": {"value": "2026-12-10T16:00:00Z", "precision": "day"}},
				{"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}}
			]
		}]
	}`
	if err := json.Unmarshal([]byte(clampedRaw), &clampedFields); err != nil {
		t.Fatal(err)
	}
	clampedHit := buildNoticeHit(ref, clampedFields)
	if clampedHit.Summary == nil || clampedHit.Summary.DocObtainEndAt == nil || clampedHit.Summary.DocObtainEndAt.Format(time.RFC3339) != "2026-12-11T01:00:00Z" {
		t.Fatalf("expected promoted day doc_obtain_end clamped to 2026-12-11T01:00:00Z, got %+v", clampedHit.Summary)
	}

	var alreadyPromoted publicFactFields
	alreadyPromotedRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:ccgp"],
		"notice_type": "tender",
		"title": {"value": "某单位医疗设备采购招标公告"},
		"published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
		"lots": [{
			"deadlines": [
				{"type": "doc_obtain_end", "at": {"value": "2026-12-11T15:59:59Z", "precision": "day"}},
				{"type": "bid_submission", "at": {"value": "2026-12-11T01:00:00Z", "precision": "minute"}}
			]
		}]
	}`
	if err := json.Unmarshal([]byte(alreadyPromotedRaw), &alreadyPromoted); err != nil {
		t.Fatal(err)
	}
	alreadyHit := buildNoticeHit(ref, alreadyPromoted)
	if alreadyHit.Summary == nil || alreadyHit.Summary.DocObtainEndAt == nil || alreadyHit.Summary.DocObtainEndAt.Format(time.RFC3339) != "2026-12-11T01:00:00Z" {
		t.Fatalf("expected already-promoted 23:59:59+08 day doc_obtain_end clamped to 2026-12-11T01:00:00Z, got %+v", alreadyHit.Summary)
	}

	var minMidnight publicFactFields
	minMidnightRaw := `{
		"info_domain": "INF-PROC",
		"classification": "public",
		"rights_tags": ["public:ccgp"],
		"notice_type": "tender",
		"title": {"value": "某单位医疗设备采购招标公告"},
		"published_at": {"value": "2026-12-01T00:00:00Z", "precision": "second"},
		"lots": [{
			"deadlines": [
				{"type": "doc_obtain_end", "at": {"value": "2026-12-10T16:00:00Z", "precision": "minute"}}
			]
		}]
	}`
	if err := json.Unmarshal([]byte(minMidnightRaw), &minMidnight); err != nil {
		t.Fatal(err)
	}
	minHit := buildNoticeHit(ref, minMidnight)
	if minHit.Summary == nil || minHit.Summary.DocObtainEndAt == nil || minHit.Summary.DocObtainEndAt.Format(time.RFC3339) != "2026-12-11T15:59:59Z" {
		t.Fatalf("expected minute-precision midnight CST doc_obtain_end promoted to 2026-12-11T15:59:59Z, got %+v", minHit.Summary)
	}
}

func TestBatchF5UnitRateSumAndEmallMethodParity(t *testing.T) {
	if _, ok := parseCNYRatForField(&publicMoneyField{Value: "20720", Currency: "CNY", Raw: "投标单价合计报价：20720（元）"}, false); ok {
		t.Fatal("expected 投标单价合计报价 to be rejected as unit rate sum")
	}
	if _, ok := parseCNYRatForField(&publicMoneyField{Value: "20720", Currency: "CNY", Raw: "单价合计：20720元"}, false); ok {
		t.Fatal("expected 单价合计 to be rejected as unit rate sum")
	}
	if r, ok := parseCNYRatForField(&publicMoneyField{Value: "50000", Currency: "CNY", Raw: "单价：100元/项 合计：50000元"}, false); !ok || r.Cmp(big.NewRat(50000, 1)) != 0 {
		t.Fatalf("expected explicit 合计 50000 to be kept, got %v %v", r, ok)
	}

	var f publicFactFields
	f.Method = "comparison"
	f.Title.Value = "某机关网上超市办公设备直购项目"
	if got := f.effectiveMethod(); got != "e_mall" {
		t.Fatalf("expected effectiveMethod=e_mall for 网上超市 comparison, got %q", got)
	}
	f.Method = "open_tender"
	if got := f.effectiveMethod(); got != "open_tender" {
		t.Fatalf("expected open_tender preserved, got %q", got)
	}
}

func TestFactCanonCacheParityAndRightsIsolation(t *testing.T) {
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u_cache_test", Kind: "user"},
		Tenant:    "t1",
		Cell:      "c1",
		Purpose:   "interactive",
	})
	makeFact := func(id string, ver int64, title, amt, winner string, revoked bool) dataapi.Fact {
		cls := "public"
		tags := []string{"public:anhui"}
		if revoked {
			cls = "internal"
			tags = []string{"restricted:internal"}
		}
		var f dataapi.Fact
		f.ID = id
		f.Version = ver
		rawProps := map[string]any{
			"info_domain":          "INF-PROC",
			"classification":       cls,
			"rights_tags":          tags,
			"notice_type":          "award",
			"procurement_category": "goods",
			"title":                map[string]any{"value": title},
			"buyer":                map[string]any{"name_raw": "合肥市第一人民医院"},
			"subject_categories":   []map[string]any{{"category": map[string]any{"code": "medical_equipment"}}},
			"award_amount":         map[string]any{"value": amt, "currency": "CNY", "raw": amt + "元"},
			"lots": []map[string]any{{
				"lot_key": "1",
				"bid_results": []map[string]any{{
					"stage":      "award",
					"is_winner":  true,
					"price_kind": "total",
					"price":      map[string]any{"value": amt, "currency": "CNY"},
					"bidder":     map[string]any{"name_raw": winner},
				}},
			}},
		}
		f.AdditionalProps = make(map[string]jx.Raw, len(rawProps))
		for k, v := range rawProps {
			b, err := json.Marshal(v)
			if err != nil {
				t.Fatal(err)
			}
			f.AdditionalProps[k] = jx.Raw(b)
		}
		return f
	}

	factID := "ntc_01M9C000000000000000000001"
	fV1 := makeFact(factID, 1, "合肥市第一人民医院迈瑞超声诊断仪采购中标公告", "1200000", "深圳迈瑞生物医疗电子股份有限公司", false)
	fV2 := makeFact(factID, 2, "合肥市第一人民医院GE彩超设备采购更正中标公告", "2400000", "通用电气医疗系统贸易发展(上海)有限公司", false)
	fRevoked := makeFact(factID, 1, "合肥市第一人民医院迈瑞超声诊断仪采购中标公告", "1200000", "深圳迈瑞生物医疗电子股份有限公司", true)

	type stubReader struct {
		dataread.Reader
		stubBatchFactReader
	}
	var returnRevoked atomic.Bool
	var serveV2 atomic.Bool
	reader := stubReader{
		stubBatchFactReader: stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
			items := make([]dataapi.Fact, 0, len(req.Items))
			for _, it := range req.Items {
				if returnRevoked.Load() {
					items = append(items, fRevoked)
				} else if serveV2.Load() && it.Version == 2 {
					items = append(items, fV2)
				} else {
					items = append(items, fV1)
				}
			}
			return &dataapi.FactBatchRead{Basis: req.Basis, Items: items}, nil
		}),
	}

	uncached := publicSearchAuthority{
		discovery:  map[string]bool{"public:anhui": true},
		authorizer: &waveADenyAuthorizer{allow: true},
		reader:     reader,
	}
	cached := publicSearchAuthority{
		discovery:  map[string]bool{"public:anhui": true},
		authorizer: &waveADenyAuthorizer{allow: true},
		reader:     reader,
		canonCache: newFactCanonCache(4),
	}

	refV1 := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: factID, Version: "1"}
	refV2 := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: factID, Version: "2"}
	q := searchapi.PublicQuery{Domain: "INF-PROC", Category: "medical_equipment"}

	missOut, err := uncached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{refV1})
	if err != nil || len(missOut.Hits) != 1 {
		t.Fatalf("uncached auth failed: %+v err=%v", missOut, err)
	}
	warmOut, err := cached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{refV1})
	if err != nil || len(warmOut.Hits) != 1 {
		t.Fatalf("cached first auth failed: %+v err=%v", warmOut, err)
	}
	hitOut, err := cached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{refV1})
	if err != nil || len(hitOut.Hits) != 1 {
		t.Fatalf("cached second auth failed: %+v err=%v", hitOut, err)
	}
	bMiss, _ := json.Marshal(missOut.Hits[0])
	bWarm, _ := json.Marshal(warmOut.Hits[0])
	bHit, _ := json.Marshal(hitOut.Hits[0])
	if !bytes.Equal(bMiss, bWarm) || !bytes.Equal(bMiss, bHit) {
		t.Fatalf("cache parity mismatch:\nmiss=%s\nwarm=%s\nhit=%s", bMiss, bWarm, bHit)
	}

	// Version separation: v2 must NOT reuse v1 amount or brands
	serveV2.Store(true)
	v2Out, err := cached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{refV2})
	if err != nil || len(v2Out.Hits) != 1 || v2Out.Hits[0].Summary == nil ||
		v2Out.Hits[0].Summary.AwardAmountCNY == nil || *v2Out.Hits[0].Summary.AwardAmountCNY != 2400000 ||
		!slices.Contains(v2Out.Hits[0].Summary.Brands, "GE") || slices.Contains(v2Out.Hits[0].Summary.Brands, "迈瑞") {
		t.Fatalf("v2 leaked v1 cached fields: %+v err=%v", v2Out, err)
	}

	// Rights-denied / revoked fact MUST fail closed even when v1 is warm in cache
	returnRevoked.Store(true)
	revOut, err := cached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{refV1})
	if err != nil || len(revOut.Hits) != 0 || !revOut.RightsDeniedOrStale {
		t.Fatalf("expected warm-cache revoked fact to fail closed with RightsDeniedOrStale=true, got %+v err=%v", revOut, err)
	}
	returnRevoked.Store(false)

	// Concurrent -race + LRU/half-eviction pressure test
	var wg sync.WaitGroup
	for g := range 8 {
		wg.Add(1)
		go func(gid int) {
			defer wg.Done()
			for i := range 20 {
				vRef := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: factID, Version: strconv.Itoa(1 + (gid+i)%2)}
				res, err := cached.AuthorizePublicSearchDetailed(ctx, q, []searchapi.PublicRef{vRef})
				if err != nil || len(res.Hits) != 1 {
					t.Errorf("concurrent cache lookup failed: %+v err=%v", res, err)
				}
			}
		}(g)
	}
	wg.Wait()

	// ProjectLink.ProjectRegion upgrades *0000 notice region without poisoning canonCache
	cqReg := publicFactFields{
		Region: contracts.Region{Code: "500000"},
	}
	if got := cqReg.effectiveRegionCode(); got != "500000" {
		t.Fatalf("expected baseline 500000, got %q", got)
	}
	cqReg.ProjectLink = &dataapi.FactProjectLink{ProjectRegion: dataapi.NewOptString("500105")}
	if got := cqReg.effectiveRegionCode(); got != "500105" {
		t.Fatalf("expected upgraded 500105 via ProjectLink.ProjectRegion even after cache warm, got %q", got)
	}
	cqReg.ProjectLink = &dataapi.FactProjectLink{ProjectRegion: dataapi.NewOptString("340100")}
	if got := cqReg.effectiveRegionCode(); got != "500000" {
		t.Fatalf("expected cross-province ProjectRegion 340100 rejected, got %q", got)
	}
}

func TestDeriveBudgetCNYMultiLotSumParity(t *testing.T) {
	multiLotFact := publicFactFields{
		Title:    contracts.Text{Value: "某智能变电站等6个标的公开招标公告"},
		Budget:   &publicMoneyField{Value: "3610840", Currency: "CNY"},
		MaxPrice: &publicMoneyField{Value: "3610840", Currency: "CNY"},
		Lots: []publicLotFields{
			{LotKey: "1", Budget: &publicMoneyField{Value: "3610840", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "3610840", Currency: "CNY"}},
			{LotKey: "2", Budget: &publicMoneyField{Value: "1247133.33", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "1247133.33", Currency: "CNY"}},
			{LotKey: "3", Budget: &publicMoneyField{Value: "5689330", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "5689330", Currency: "CNY"}},
			{LotKey: "4", Budget: &publicMoneyField{Value: "3480000", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "3480000", Currency: "CNY"}},
			{LotKey: "5", Budget: &publicMoneyField{Value: "2383600", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "2383600", Currency: "CNY"}},
			{LotKey: "6", Budget: &publicMoneyField{Value: "1860650", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "1860650", Currency: "CNY"}},
			{LotKey: "all", Budget: &publicMoneyField{Value: "99999999", Currency: "CNY"}, MaxPrice: &publicMoneyField{Value: "99999999", Currency: "CNY"}},
		},
	}
	bgt, ok := multiLotFact.deriveBudgetCNY()
	if !ok || bgt != 18271553.33 {
		t.Fatalf("expected multi-lot budget sum 18271553.33 (excluding lot_key=all), got (%v, %v)", bgt, ok)
	}
	// MaxPrice keeps explicit top-level value when present (preferHigherMultiLotSum = false)
	mp, mpOK := multiLotFact.deriveMaxPriceCNY()
	if !mpOK || mp != 3610840 {
		t.Fatalf("expected top-level max_price 3610840 preserved, got (%v, %v)", mp, mpOK)
	}
	// Explicit non-CNY top-level budget must not fall through to lot sums
	usdFact := publicFactFields{
		Title:  contracts.Text{Value: "外汇测试"},
		Budget: &publicMoneyField{Value: "500000", Currency: "USD"},
		Lots: []publicLotFields{
			{LotKey: "1", Budget: &publicMoneyField{Value: "1000000", Currency: "CNY"}},
			{LotKey: "2", Budget: &publicMoneyField{Value: "2000000", Currency: "CNY"}},
		},
	}
	if got, ok := usdFact.deriveBudgetCNY(); ok {
		t.Fatalf("expected USD top-level budget rejected, got (%v, %v)", got, ok)
	}
}

func TestR30EffectiveTradingSystemAuthorityParity(t *testing.T) {
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, ID: "ntc_01JAAAAAAAAAAAAAAAAAAAAA01"}

	zjFact := publicFactFields{
		NoticeType: "tender",
		RightsTags: []string{"public:zhejiang-government-procurement"},
		Title:      contracts.Text{Value: "某医院设备采购招标公告"},
	}
	if !zjFact.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TradingSystem: "government_procurement"}, ref) {
		t.Fatal("expected zhejiang-government-procurement with empty raw TradingSystem to match government_procurement")
	}

	gxFact := publicFactFields{
		NoticeType:  "tender",
		RightsTags:  []string{"public:guangxi-ggzy"},
		ProjectCode: contracts.Text{Value: "GXZC2026-G1-010001-JYZX"},
		Title:       contracts.Text{Value: "某项目招标公告"},
	}
	if !gxFact.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TradingSystem: "government_procurement"}, ref) {
		t.Fatal("expected guangxi-ggzy GXZC code with empty raw TradingSystem to match government_procurement")
	}

	nprGoods := publicFactFields{
		NoticeType:          "tender",
		RightsTags:          []string{"public:national-public-resources"},
		ProcurementCategory: "goods",
		Title:               contracts.Text{Value: "某货物采购公告"},
	}
	if nprGoods.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TradingSystem: "government_procurement"}, ref) {
		t.Fatal("expected bare goods on national-public-resources with empty raw TradingSystem NOT to match government_procurement")
	}

	soeSingle := publicFactFields{
		NoticeType: "single_source",
		Method:     "single_source",
		RightsTags: []string{"public:national-public-resources"},
		Title:      contracts.Text{Value: "中国移动某省分公司设备单一来源采购公告"},
		Buyer:      &publicOrgField{NameRaw: "中国移动通信集团有限公司"},
	}
	if !soeSingle.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TradingSystem: "soe_procurement"}, ref) {
		t.Fatal("expected SOE buyer with single_source on national-public-resources to match soe_procurement")
	}
	if soeSingle.matchesQueryFilters(searchapi.PublicQuery{Kind: searchapi.PublicNotice, TradingSystem: "government_procurement"}, ref) {
		t.Fatal("expected SOE buyer with single_source on national-public-resources NOT to match government_procurement")
	}
}

type waveADenyAuthorizer struct {
	allow bool
	err   error
	calls atomic.Int32
}

func (a *waveADenyAuthorizer) Check(_ context.Context, r authz.Request) (bool, error) {
	a.calls.Add(1)
	if r.Relation != "can_search_public" {
		return false, errors.New("unexpected relation: " + r.Relation)
	}
	return a.allow, a.err
}

func TestPublicSearchAndAnalyticsEnforceCanSearchPublic(t *testing.T) {
	deny := &waveADenyAuthorizer{allow: false}
	rc := reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_ext_collab", Kind: "user"},
	}
	reqSearch := httptest.NewRequest(http.MethodPost, "/v1/search", strings.NewReader(`{"query":{"text":"医疗"}}`))
	reqSearch.Header.Set("Content-Type", "application/json")
	reqSearch = reqSearch.WithContext(reqctx.With(reqSearch.Context(), rc))
	recS := httptest.NewRecorder()
	publicSearchHandler(nil, deny).ServeHTTP(recS, reqSearch)
	if recS.Code != http.StatusForbidden {
		t.Fatalf("expected 403 on /v1/search without can_search_public, got %d %s", recS.Code, recS.Body.String())
	}

	reqAna := httptest.NewRequest(http.MethodPost, "/v1/search/analytics", strings.NewReader(`{"query":{"text":"医疗"}}`))
	reqAna.Header.Set("Content-Type", "application/json")
	reqAna = reqAna.WithContext(reqctx.With(reqAna.Context(), rc))
	recA := httptest.NewRecorder()
	publicAnalyticsHandler(nil, deny).ServeHTTP(recA, reqAna)
	if recA.Code != http.StatusForbidden {
		t.Fatalf("expected 403 on /v1/search/analytics without can_search_public, got %d %s", recA.Code, recA.Body.String())
	}

	reqIdx := httptest.NewRequest(http.MethodGet, "/v1/search/index-status", nil)
	reqIdx = reqIdx.WithContext(reqctx.With(reqIdx.Context(), rc))
	recI := httptest.NewRecorder()
	publicIndexStatusHandler(nil, deny).ServeHTTP(recI, reqIdx)
	if recI.Code != http.StatusForbidden {
		t.Fatalf("expected 403 on /v1/search/index-status without can_search_public, got %d %s", recI.Code, recI.Body.String())
	}

	// Authz outage and nil authorizer both fail closed with 503.
	down := &waveADenyAuthorizer{err: errors.New("openfga down")}
	recDown := httptest.NewRecorder()
	publicSearchHandler(nil, down).ServeHTTP(recDown, reqSearch)
	if recDown.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when authorizer errors, got %d", recDown.Code)
	}
	recNil := httptest.NewRecorder()
	publicSearchHandler(nil, nil).ServeHTTP(recNil, reqSearch)
	if recNil.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when authorizer is nil, got %d", recNil.Code)
	}
	recNilAna := httptest.NewRecorder()
	publicAnalyticsHandler(nil, nil).ServeHTTP(recNilAna, reqAna)
	if recNilAna.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 on analytics when authorizer is nil, got %d", recNilAna.Code)
	}
	recNilIdx := httptest.NewRecorder()
	publicIndexStatusHandler(nil, nil).ServeHTTP(recNilIdx, reqIdx)
	if recNilIdx.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 on index-status when authorizer is nil, got %d", recNilIdx.Code)
	}
	var nilAuth publicSearchAuthority
	if _, err := nilAuth.AuthorizePublicSearchDetailed(reqSearch.Context(), searchapi.PublicQuery{}, nil); !errors.Is(err, searchapi.ErrPublicUnavailable) {
		t.Fatalf("expected ErrPublicUnavailable from nil-authorizer publicSearchAuthority, got %v", err)
	}
	if deny.calls.Load() != 3 {
		t.Fatalf("expected 3 authorizer checks, got %d", deny.calls.Load())
	}
}

func TestStageF45UnitRateParenCurrencyRejected(t *testing.T) {
	if _, ok := parseCNYRatForField(&publicMoneyField{Value: "115", Currency: "CNY", Raw: "投标单价（人民币）：115（元）"}, false); ok {
		t.Fatal("expected 投标单价（人民币）：115（元） rejected by parseCNYRatForField")
	}
	if got, ok := parseCNYRatForField(&publicMoneyField{Value: "1150000", Currency: "CNY", Raw: "115万元"}, false); !ok || got == nil {
		t.Fatal("expected normal total award 115万元 accepted by parseCNYRatForField")
	}
}


