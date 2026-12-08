package gateway

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	customercontextapi "github.com/superailabs/miaoqia/services/contracts/apis/customer-context"
	gw "github.com/superailabs/miaoqia/services/contracts/apis/gateway"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	customercontext "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/internal/bff"
)

type stubPresetAuthorizer func(authz.Request) (bool, error)

func (f stubPresetAuthorizer) Check(_ context.Context, r authz.Request) (bool, error) {
	return f(r)
}

type stubPresetContextReader struct{}

func (stubPresetContextReader) ContextVersion(context.Context) (*customercontext.Version, error) {
	return nil, nil
}

func (stubPresetContextReader) ContextSnapshot(context.Context, string, int64) (*customercontext.Snapshot, error) {
	return &customercontext.Snapshot{
		TenantID:       "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		OrgUnitID:      customercontext.RootUnit,
		ContextVersion: 3,
		PolicyView: customercontextapi.ContextPolicyView{
			ServiceRegions:     []string{"340000"},
			OfferingCategories: []string{"it_software"},
		},
	}, nil
}

func TestLoadPresetsFailClosedWhenExplicitlySetAndHTTPNoStore(t *testing.T) {
	repoPacks, err := filepath.Abs(filepath.Join("..", "..", "..", "packs"))
	if err != nil {
		t.Fatal(err)
	}

	// 1. Explicit invalid PACKS_DIR fails startup.
	badEnv := &runtime.Env{Config: func(k string) string {
		if k == "PACKS_DIR" {
			return filepath.Join(t.TempDir(), "missing-packs")
		}
		return ""
	}}
	if _, err := loadPresets(badEnv); err == nil {
		t.Fatal("expected loadPresets error when explicit PACKS_DIR does not exist")
	}

	// 2. Unset PACKS_DIR when CWD lacks packs/ degrades cleanly to nil.
	t.Chdir(t.TempDir())
	unsetEnv := &runtime.Env{Config: func(string) string { return "" }}
	if got, err := loadPresets(unsetEnv); err != nil || len(got) != 0 {
		t.Fatalf("expected nil,nil when PACKS_DIR unset and default missing; got len=%d err=%v", len(got), err)
	}

	// 3. Valid explicit PACKS_DIR loads all 12 presets.
	goodEnv := &runtime.Env{Config: func(k string) string {
		if k == "PACKS_DIR" {
			return repoPacks
		}
		return ""
	}}
	presets, err := loadPresets(goodEnv)
	if err != nil || len(presets) != 12 {
		t.Fatalf("loadPresets(valid) len=%d err=%v", len(presets), err)
	}

	// 4. Mounted public HTTP route enforces Cache-Control: no-store across 200, 400, and 401.
	svc := &bff.Service{
		Authz:   stubPresetAuthorizer(func(authz.Request) (bool, error) { return true, nil }),
		Context: stubPresetContextReader{},
		Presets: presets,
		Now:     func() time.Time { return time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC) },
	}
	pub, err := gw.NewServer(&bff.Server{Service: svc}, gw.WithErrorHandler(bff.WriteProtocolError))
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	mountPublicRoutes(mux, pub)

	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})

	// 200 OK
	req200 := httptest.NewRequest(http.MethodGet, "/v1/search/presets?role=ROLE-MFR", nil).WithContext(userCtx)
	rec200 := httptest.NewRecorder()
	mux.ServeHTTP(rec200, req200)
	if rec200.Code != http.StatusOK || rec200.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("200 check failed: status=%d cache-control=%q body=%s", rec200.Code, rec200.Header().Get("Cache-Control"), rec200.Body.String())
	}
	var payload gw.SearchPresetList
	if err := json.Unmarshal(rec200.Body.Bytes(), &payload); err != nil || !payload.ProfileApplied || len(payload.Presets) == 0 {
		t.Fatalf("invalid 200 JSON payload: err=%v payload=%+v", err, payload)
	}

	// 400 invalid enum query parameter
	req400 := httptest.NewRequest(http.MethodGet, "/v1/search/presets?tier=bogus", nil).WithContext(userCtx)
	rec400 := httptest.NewRecorder()
	mux.ServeHTTP(rec400, req400)
	if rec400.Code != http.StatusBadRequest || rec400.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("400 check failed: status=%d cache-control=%q", rec400.Code, rec400.Header().Get("Cache-Control"))
	}

	// 401 missing request context
	req401 := httptest.NewRequest(http.MethodGet, "/v1/search/presets", nil)
	rec401 := httptest.NewRecorder()
	mux.ServeHTTP(rec401, req401)
	if rec401.Code != http.StatusUnauthorized || rec401.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("401 check failed: status=%d cache-control=%q", rec401.Code, rec401.Header().Get("Cache-Control"))
	}
}

type stubHTTPRoutesPublic struct {
	api.NotWired
	lookupFn func(ctx context.Context, query, name, uscc string, limit int) ([]api.OrganizationLookupItem, error)
}

func (s stubHTTPRoutesPublic) LookupOrganizations(ctx context.Context, query, name, uscc string, limit int) ([]api.OrganizationLookupItem, error) {
	return s.lookupFn(ctx, query, name, uscc, limit)
}

type stubHTTPRoutesEntitlements struct {
	covered bool
}

func (s stubHTTPRoutesEntitlements) Covered(context.Context, api.Object) (bool, error) {
	return s.covered, nil
}

func TestPublicRoutesMountsLookupOrganizations(t *testing.T) {
	asOf := time.Date(2026, 12, 1, 8, 0, 0, 0, time.UTC)
	svc := &bff.Service{
		Authz:        stubPresetAuthorizer(func(authz.Request) (bool, error) { return true, nil }),
		Entitlements: stubHTTPRoutesEntitlements{covered: true},
		Public: stubHTTPRoutesPublic{
			lookupFn: func(_ context.Context, query, _, _ string, _ int) ([]api.OrganizationLookupItem, error) {
				return []api.OrganizationLookupItem{{
					OrgID:             "org_01JAAAAAAAAAAAAAAAAAAAAAAA",
					Name:              "华为技术有限公司",
					USCC:              "914403001922038216",
					IdentityBasis:     "uscc",
					RegistryConfirmed: true,
					MentionCount:      4,
					AwardCount:        2,
					BuyerCount:        0,
					LastSeenAt:        &asOf,
				}}, nil
			},
		},
	}
	pub, err := gw.NewServer(&bff.Server{Service: svc}, gw.WithErrorHandler(bff.WriteProtocolError))
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	mountPublicRoutes(mux, pub)

	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})

	req := httptest.NewRequest(http.MethodGet, "/v1/organizations/lookup?q=%E5%8D%8E%E4%B8%BA&limit=5", nil).WithContext(userCtx)
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /v1/organizations/lookup expected 200, got %d body=%s", rec.Code, rec.Body.String())
	}
	var out gw.OrganizationLookupResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil || len(out.Items) != 1 || out.Items[0].Name != "华为技术有限公司" {
		t.Fatalf("unexpected lookup response: err=%v out=%+v", err, out)
	}

	req400 := httptest.NewRequest(http.MethodGet, "/v1/organizations/lookup", nil).WithContext(userCtx)
	rec400 := httptest.NewRecorder()
	mux.ServeHTTP(rec400, req400)
	if rec400.Code != http.StatusBadRequest {
		t.Fatalf("GET /v1/organizations/lookup without criteria expected 400, got %d", rec400.Code)
	}
}
