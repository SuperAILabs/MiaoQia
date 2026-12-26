package bff

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	customercontextapi "github.com/superailabs/miaoqia/services/contracts/apis/customer-context"
	gw "github.com/superailabs/miaoqia/services/contracts/apis/gateway"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	customercontext "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type stubContextReader func(context.Context, string, int64) (*customercontext.Snapshot, error)

func (stubContextReader) ContextVersion(context.Context) (*customercontext.Version, error) {
	return nil, errors.New("unused")
}

func (f stubContextReader) ContextSnapshot(ctx context.Context, orgUnit string, version int64) (*customercontext.Snapshot, error) {
	return f(ctx, orgUnit, version)
}

func TestSearchPresetsLoadProfileResolutionAndStrictSearchParity(t *testing.T) {
	packsDir := filepath.Clean(filepath.Join("..", "..", "..", "..", "..", "packs"))
	loaded, err := LoadSearchPresets(packsDir)
	if err != nil {
		t.Fatalf("LoadSearchPresets(%s): %v", packsDir, err)
	}
	if len(loaded) != 12 {
		t.Fatalf("got %d presets, want 12", len(loaded))
	}
	for i, p := range loaded {
		if p.Order != i+1 {
			t.Fatalf("preset[%d].Order = %d, want %d", i, p.Order, i+1)
		}
	}

	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})
	allow := decider(func(r authz.Request) (bool, error) {
		if r.Relation != "can_search_public" || r.Object != "tenant:tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1" {
			t.Fatalf("unexpected authz request: %+v", r)
		}
		return true, nil
	})
	fixedNow := time.Date(2026, 11, 26, 6, 30, 0, 123456789, time.UTC)

	// 1. Fail-closed checks run BEFORE any ContextReader access.
	panickingCtx := stubContextReader(func(context.Context, string, int64) (*customercontext.Snapshot, error) {
		t.Fatal("ContextSnapshot must not be called when authz fails")
		return nil, nil
	})
	for name, ctxReq := range map[string]struct {
		ctx  context.Context
		auth identityAuthorizerForTest
		want int
	}{
		"missing context": {context.Background(), allow, 401},
		"service account": {reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_1", Cell: "cell-01", Principal: reqctx.Principal{ID: "svc:x", Kind: "service"}}), allow, 403},
		"denied":          {user, decider(func(authz.Request) (bool, error) { return false, nil }), 403},
		"auth down":       {user, decider(func(authz.Request) (bool, error) { return false, errors.New("down") }), 503},
	} {
		svc := &Service{Authz: ctxReq.auth, Context: panickingCtx, Presets: loaded, Now: func() time.Time { return fixedNow }}
		_, err := svc.ListSearchPresets(ctxReq.ctx, "", "", "", true)
		if ctxReq.want == 401 {
			if !errors.Is(err, reqctx.ErrMissing) {
				t.Fatalf("%s: got %v, want reqctx.ErrMissing", name, err)
			}
			if got := (&Server{Service: svc}).NewError(ctxReq.ctx, err).StatusCode; got != 401 {
				t.Fatalf("%s: NewError StatusCode = %d, want 401", name, got)
			}
			continue
		}
		var e *Error
		if !errors.As(err, &e) || e.Status != ctxReq.want {
			t.Fatalf("%s: got %v, want status %d", name, err, ctxReq.want)
		}
	}

	// 2. Profile injection + relative time offsets + strict POST /v1/search parity + gw.Server convert check.
	svc := &Service{
		Authz:   allow,
		Presets: loaded,
		Now:     func() time.Time { return fixedNow },
		Context: stubContextReader(func(_ context.Context, orgUnit string, ver int64) (*customercontext.Snapshot, error) {
			if orgUnit != customercontext.RootUnit || ver != 0 {
				t.Fatalf("unexpected ContextSnapshot args: %q %d", orgUnit, ver)
			}
			return &customercontext.Snapshot{
				TenantID:       "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
				OrgUnitID:      customercontext.RootUnit,
				ContextVersion: 7,
				PolicyView: customercontextapi.ContextPolicyView{
					ServiceRegions:     []string{" 340000 ", "430000", "340000"},
					OfferingCategories: []string{"it_software", "security_weak_current"},
					Brands:             []string{" 迈瑞 ", "飞利浦"},
				},
			}, nil
		}),
	}
	res, err := svc.ListSearchPresets(user, "", "", "", true)
	if err != nil {
		t.Fatalf("ListSearchPresets failed: %v", err)
	}
	if !res.ProfileApplied || res.ProfileContextVersion == nil || *res.ProfileContextVersion != 7 || len(res.Presets) != 12 {
		t.Fatalf("unexpected SearchPresetList metadata: %+v", res)
	}
	if got := res.GeneratedAt; !got.Equal(time.Date(2026, 11, 26, 6, 30, 0, 0, time.UTC)) {
		t.Fatalf("GeneratedAt = %v", got)
	}

	// Verify open bid deadline_from=now, doc deadline [now, now+5d], competitor no profile injection, auth-brand gets brand.
	byID := map[string]SearchPreset{}
	for _, p := range res.Presets {
		byID[p.ID] = p
		raw, err := json.Marshal(p.Request)
		if err != nil {
			t.Fatalf("marshal %s request: %v", p.ID, err)
		}
		var searchReq searchapi.PublicSearchRequest
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&searchReq); err != nil {
			t.Fatalf("%s request does not cleanly decode into searchapi.PublicSearchRequest: %v (raw=%s)", p.ID, err, raw)
		}
		if searchReq.PageSize < 1 || searchReq.PageSize > 50 || searchReq.Sort == "" {
			t.Fatalf("%s invalid page_size/sort: %+v", p.ID, searchReq)
		}
	}
	openBid := byID["SP-TENDER-OPEN-BID"]
	if openBid.Request.Query.DeadlineFrom == nil || !openBid.Request.Query.DeadlineFrom.Equal(res.GeneratedAt) ||
		len(openBid.Request.Query.Regions) != 2 || len(openBid.Request.Query.Categories) != 2 ||
		openBid.Request.GroupBy != "project" || len(openBid.Request.Query.ExcludeProjectStages) != 5 {
		t.Fatalf("unexpected SP-TENDER-OPEN-BID: %+v", openBid)
	}
	docEnd := byID["SP-TENDER-DOC-DEADLINE"]
	if docEnd.Request.Query.DocObtainBefore == nil || !docEnd.Request.Query.DocObtainBefore.Equal(res.GeneratedAt.AddDate(0, 0, 5)) {
		t.Fatalf("unexpected SP-TENDER-DOC-DEADLINE: %+v", docEnd)
	}
	comp := byID["SP-TENDER-COMPETITOR-INTEL"]
	if len(comp.AppliedProfileFields) != 0 || len(comp.Request.Query.Regions) != 0 || comp.Request.Query.From == nil ||
		!comp.Request.Query.From.Equal(res.GeneratedAt.AddDate(0, 0, -90)) {
		t.Fatalf("unexpected SP-TENDER-COMPETITOR-INTEL: %+v", comp)
	}
	authBrand := byID["SP-TENDER-AUTH-BRAND"]
	if authBrand.Request.Query.Brand != "迈瑞" || len(authBrand.AppliedProfileFields) != 3 ||
		len(authBrand.Request.Query.Categories) != 2 || authBrand.Request.GroupBy != "project" {
		t.Fatalf("unexpected SP-TENDER-AUTH-BRAND: %+v", authBrand)
	}
	if byID["SP-TENDER-INTENT-EARLY"].Request.GroupBy != "project" {
		t.Fatalf("expected SP-TENDER-INTENT-EARLY group_by=project, got %+v", byID["SP-TENDER-INTENT-EARLY"].Request)
	}

	// Verify ROLE-MFR does NOT receive SP-TENDER-WORKS-CANDIDATE.
	resMFR, err := svc.ListSearchPresets(user, "ROLE-MFR", "", "", false)
	if err != nil {
		t.Fatalf("ROLE-MFR ListSearchPresets failed: %v", err)
	}
	for _, p := range resMFR.Presets {
		if p.ID == "SP-TENDER-WORKS-CANDIDATE" {
			t.Fatalf("ROLE-MFR must not receive SP-TENDER-WORKS-CANDIDATE")
		}
	}

	// Verify Server adapter (convert to generated gw.SearchPresetList) + filtering.
	srv := &Server{Service: svc}
	var params gw.ListSearchPresetsParams
	params.Role.SetTo("ROLE-MFR")
	params.Tier.SetTo(gw.SearchPresetTierEnriched)
	params.ApplyProfile.SetTo(false)
	gwRes, err := srv.ListSearchPresets(user, params)
	if err != nil {
		t.Fatalf("Server.ListSearchPresets failed: %v", err)
	}
	if gwRes.ProfileApplied || len(gwRes.Presets) != 2 {
		t.Fatalf("filtered gwRes: profile_applied=%v len=%d", gwRes.ProfileApplied, len(gwRes.Presets))
	}

	// Verify ContextReader failure degrades profile injection cleanly instead of blocking presets.
	svc = &Service{
		Authz:   allow,
		Presets: loaded,
		Now:     func() time.Time { return fixedNow },
		Context: stubContextReader(func(context.Context, string, int64) (*customercontext.Snapshot, error) {
			return nil, errors.New("customer-context timeout")
		}),
	}
	degraded, err := svc.ListSearchPresets(user, "", "APP-TENDER.A02", "", true)
	if err != nil {
		t.Fatalf("degraded ContextSnapshot should not fail: %v", err)
	}
	if degraded.ProfileApplied || len(degraded.Presets) != 1 || degraded.Presets[0].ID != "SP-TENDER-RECENT-WINNERS" {
		t.Fatalf("unexpected degraded result: %+v", degraded)
	}

	// Verify oversized (>512 UTF-8 bytes) & invalid UTF-8 profile values are dropped cleanly so POST /v1/search and OpenAPI stay valid.
	oversized := strings.Repeat("中", 200) // 600 UTF-8 bytes > 512
	invalidUTF8 := string([]byte{0xff, 0xfe, 'a'})
	svc = &Service{
		Authz:   allow,
		Presets: loaded,
		Now:     func() time.Time { return fixedNow },
		Context: stubContextReader(func(context.Context, string, int64) (*customercontext.Snapshot, error) {
			return &customercontext.Snapshot{
				TenantID:       "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1",
				OrgUnitID:      customercontext.RootUnit,
				ContextVersion: 8,
				PolicyView: customercontextapi.ContextPolicyView{
					ServiceRegions:     []string{oversized, invalidUTF8, "340000"},
					OfferingCategories: []string{oversized, "it_software"},
					Brands:             []string{oversized, invalidUTF8, "联影"},
				},
			}, nil
		}),
	}
	bounded, err := svc.ListSearchPresets(user, "", "", "", true)
	if err != nil {
		t.Fatalf("bounded ListSearchPresets failed: %v", err)
	}
	for _, p := range bounded.Presets {
		raw, err := json.Marshal(p.Request)
		if err != nil {
			t.Fatalf("marshal %s: %v", p.ID, err)
		}
		var searchReq searchapi.PublicSearchRequest
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&searchReq); err != nil {
			t.Fatalf("%s invalid after oversized profile filter: %v", p.ID, err)
		}
		if p.ID == "SP-TENDER-AUTH-BRAND" && p.Request.Query.Brand != "联影" {
			t.Fatalf("expected valid brand '联影', got %q", p.Request.Query.Brand)
		}
		for _, r := range p.Request.Query.Regions {
			if len(r) > 512 {
				t.Fatalf("%s leaked oversized region (%d bytes)", p.ID, len(r))
			}
		}
	}

	// Reset cache on fresh Service instance and verify cache hit + role preset assignments.
	svc = &Service{
		Authz:   allow,
		Now:     func() time.Time { return fixedNow },
		Presets: loaded,
	}
	contextCalls := 0
	svc.Context = stubContextReader(func(context.Context, string, int64) (*customercontext.Snapshot, error) {
		contextCalls++
		return nil, errors.New("context_not_initialized")
	})
	if _, err := svc.ListSearchPresets(user, "ROLE-DEALER", "", "", true); err != nil {
		t.Fatalf("first uninitialized context presets call failed: %v", err)
	}
	if _, err := svc.ListSearchPresets(user, "ROLE-DEALER", "", "", true); err != nil {
		t.Fatalf("second uninitialized context presets call failed: %v", err)
	}
	if contextCalls != 1 {
		t.Fatalf("expected context_not_initialized to be cached for 30s, got %d calls", contextCalls)
	}

	// Verify ROLE-DEALER includes SP-TENDER-PRICE-BENCHMARK and SP-TENDER-LARGE-BID, and ROLE-INTEGRATOR includes SP-TENDER-AUTH-BRAND without required brand slot.
	resDealer, err := svc.ListSearchPresets(user, "ROLE-DEALER", "", "", false)
	if err != nil || len(resDealer.Presets) != 10 {
		t.Fatalf("expected 10 presets for ROLE-DEALER, got len=%d err=%v", len(resDealer.Presets), err)
	}
	foundBench := false
	foundLargeBid := false
	for _, p := range resDealer.Presets {
		if p.ID == "SP-TENDER-PRICE-BENCHMARK" {
			foundBench = true
			if !slices.Contains(p.Request.Query.NoticeTypes, "candidate") {
				t.Fatalf("expected SP-TENDER-PRICE-BENCHMARK to include candidate, got %+v", p.Request.Query.NoticeTypes)
			}
		}
		if p.ID == "SP-TENDER-RECENT-WINNERS" {
			if !slices.Contains(p.Request.Query.NoticeTypes, "candidate") {
				t.Fatalf("expected SP-TENDER-RECENT-WINNERS to include candidate, got %+v", p.Request.Query.NoticeTypes)
			}
		}
		if p.ID == "SP-TENDER-COMPETITOR-INTEL" {
			if slices.Contains(p.Request.Query.NoticeTypes, "candidate") ||
				!slices.Contains(p.Request.Query.NoticeTypes, "award") ||
				!slices.Contains(p.Request.Query.NoticeTypes, "contract") ||
				p.Request.Sort != string(searchapi.PublicSortResearch) {
				t.Fatalf("expected SP-TENDER-COMPETITOR-INTEL to include [award contract] without candidate and sort=research, got types=%+v sort=%q", p.Request.Query.NoticeTypes, p.Request.Sort)
			}
		}
		if p.ID == "SP-TENDER-LARGE-BID" {
			foundLargeBid = true
		}
	}
	if !foundBench || !foundLargeBid {
		t.Fatalf("expected ROLE-DEALER presets to include SP-TENDER-PRICE-BENCHMARK and SP-TENDER-LARGE-BID (bench=%v large_bid=%v)", foundBench, foundLargeBid)
	}

	resInt, err := svc.ListSearchPresets(user, "ROLE-INTEGRATOR", "", "", false)
	if err != nil || len(resInt.Presets) != 10 {
		t.Fatalf("expected ROLE-INTEGRATOR to resolve 10 bidder presets, got len=%d err=%v", len(resInt.Presets), err)
	}
	foundAuth := false
	foundDocDeadline := false
	for _, p := range resInt.Presets {
		if p.ID == "SP-TENDER-DOC-DEADLINE" {
			foundDocDeadline = true
			if p.Request.Query.DeadlineFrom == nil || p.Request.Query.DocObtainFrom == nil || p.Request.Query.DocObtainBefore == nil {
				t.Fatalf("expected SP-TENDER-DOC-DEADLINE to require both doc_obtain and deadline_from, got %+v", p.Request.Query)
			}
		}
		if p.ID == "SP-TENDER-AUTH-BRAND" {
			foundAuth = true
			if len(p.RequiredSlots) != 0 {
				t.Fatalf("expected SP-TENDER-AUTH-BRAND to omit required brand slot, got %+v", p.RequiredSlots)
			}
			hasCatsBinding := false
			for _, b := range p.ProfileBindings {
				if b == "categories" {
					hasCatsBinding = true
				}
			}
			if !hasCatsBinding {
				t.Fatalf("expected SP-TENDER-AUTH-BRAND to bind categories, got %+v", p.ProfileBindings)
			}
		}
	}
	if !foundAuth || !foundDocDeadline {
		t.Fatalf("expected ROLE-INTEGRATOR presets to include SP-TENDER-AUTH-BRAND & SP-TENDER-DOC-DEADLINE (auth=%v doc=%v)", foundAuth, foundDocDeadline)
	}
	resBid, err := svc.ListSearchPresets(user, "ROLE-BIDDER", "", "", false)
	if err != nil || len(resInt.Presets) != len(resBid.Presets) {
		t.Fatalf("ROLE-INTEGRATOR len=%d != ROLE-BIDDER len=%d (err=%v)", len(resInt.Presets), len(resBid.Presets), err)
	}

	// Verify ROLE-PRIME receives 9 tailored presets including SP-TENDER-DOC-DEADLINE, SP-TENDER-INTENT-EARLY, SP-TENDER-WORKS-EPC-LARGE, SP-TENDER-WORKS-CANDIDATE.
	resPrime, err := svc.ListSearchPresets(user, "ROLE-PRIME", "", "", false)
	if err != nil || len(resPrime.Presets) != 9 {
		t.Fatalf("expected ROLE-PRIME to resolve 9 presets, got len=%d err=%v", len(resPrime.Presets), err)
	}
	primeIDs := map[string]bool{}
	for _, p := range resPrime.Presets {
		primeIDs[p.ID] = true
	}
	for _, wantID := range []string{"SP-TENDER-DOC-DEADLINE", "SP-TENDER-INTENT-EARLY", "SP-TENDER-WORKS-EPC-LARGE", "SP-TENDER-WORKS-CANDIDATE"} {
		if !primeIDs[wantID] {
			t.Fatalf("ROLE-PRIME missing preset %s (got %+v)", wantID, primeIDs)
		}
	}

	// Verify positive profile caching + 2m TTL expiry refresh + tenant-wide principal sharing + singleflight coalescing + RBAC enforcement.
	clk := fixedNow
	allowFlag := true
	posCalls := 0
	posSvc := &Service{
		Authz:   decider(func(authz.Request) (bool, error) { return allowFlag, nil }),
		Now:     func() time.Time { return clk },
		Presets: loaded,
		Context: stubContextReader(func(ctx context.Context, _ string, _ int64) (*customercontext.Snapshot, error) {
			posCalls++
			rc, _ := reqctx.From(ctx)
			return &customercontext.Snapshot{
				TenantID:       rc.Tenant,
				OrgUnitID:      customercontext.RootUnit,
				ContextVersion: int64(posCalls),
				PolicyView: customercontextapi.ContextPolicyView{
					ServiceRegions: []string{rc.Tenant + "-region"},
				},
			}, nil
		}),
	}
	p1, err := posSvc.ListSearchPresets(user, "", "", "", true)
	if err != nil || !p1.ProfileApplied || *p1.ProfileContextVersion != 1 {
		t.Fatalf("initial positive cached call failed: %+v err=%v", p1, err)
	}
	p2, err := posSvc.ListSearchPresets(user, "", "", "", true)
	if err != nil || !p2.ProfileApplied || *p2.ProfileContextVersion != 1 || posCalls != 1 {
		t.Fatalf("expected cache hit with ContextSnapshot calls=1, got calls=%d res=%+v err=%v", posCalls, p2, err)
	}
	// Same-tenant different-principal shares the cached profile entry (calls remains 1).
	sameTenantOtherUser := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_second_same_tenant", Kind: "user"}})
	if pSame, err := posSvc.ListSearchPresets(sameTenantOtherUser, "", "", "", true); err != nil || !pSame.ProfileApplied || posCalls != 1 {
		t.Fatalf("expected same-tenant different principal to reuse profile cache (calls=1), got calls=%d res=%+v err=%v", posCalls, pSame, err)
	}
	// Cross-tenant isolation: different tenant does not reuse tenant-a's cached profile.
	otherUser := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_2", Kind: "user"}})
	pOther, err := posSvc.ListSearchPresets(otherUser, "", "", "", true)
	if err != nil || !pOther.ProfileApplied || *pOther.ProfileContextVersion != 2 || posCalls != 2 || pOther.Presets[0].Request.Query.Regions[0] != "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2-region" {
		t.Fatalf("cross-tenant cache leaked: calls=%d res=%+v err=%v", posCalls, pOther, err)
	}
	// RBAC denial is still enforced even when cache is primed.
	allowFlag = false
	if _, err := posSvc.ListSearchPresets(user, "", "", "", true); err == nil {
		t.Fatal("expected RBAC denial even when profile cache is primed")
	}
	allowFlag = true
	// TTL expiry triggers fresh ContextSnapshot read and clean FIFO queue replacement.
	clk = clk.Add(presetProfileCacheTTL + time.Second)
	p3, err := posSvc.ListSearchPresets(user, "", "", "", true)
	if err != nil || *p3.ProfileContextVersion != 3 || posCalls != 3 {
		t.Fatalf("expected TTL expiry refresh calls=3, got calls=%d res=%+v err=%v", posCalls, p3, err)
	}
	// Re-inserting expired key then filling cache to 256 other entries must not prematurely evict the refreshed key.
	for i := range maxProfileCacheEntries - 1 {
		uCtx := reqctx.With(context.Background(), reqctx.Context{
			Tenant: fmt.Sprintf("tnt_fill_%03d", i), Cell: "cell-01",
			Principal: reqctx.Principal{ID: fmt.Sprintf("usr_%03d", i), Kind: "user"},
		})
		if _, err := posSvc.ListSearchPresets(uCtx, "", "", "", true); err != nil {
			t.Fatalf("fill cache entry %d failed: %v", i, err)
		}
	}
	if gotCallsBefore := posCalls; true {
		if _, err := posSvc.ListSearchPresets(user, "", "", "", true); err != nil {
			t.Fatalf("refreshed user lookup failed: %v", err)
		}
		if posCalls != gotCallsBefore {
			t.Fatalf("refreshed live key was prematurely evicted after TTL re-insertion: calls jumped %d -> %d", gotCallsBefore, posCalls)
		}
	}
}

func TestLoadSearchPresetsRejectsInvalidDirsAndMalformedYAML(t *testing.T) {
	// Missing dir fails.
	if _, err := LoadSearchPresets(filepath.Join(t.TempDir(), "does-not-exist")); err == nil {
		t.Fatal("expected error for nonexistent packsDir")
	}
	// Regular file fails.
	filePath := filepath.Join(t.TempDir(), "not-a-dir")
	if err := os.WriteFile(filePath, []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadSearchPresets(filePath); err == nil {
		t.Fatal("expected error when packsDir is a file")
	}
	// Empty packs directory fails.
	emptyPacks := t.TempDir()
	if err := os.MkdirAll(filepath.Join(emptyPacks, "application_domains"), 0755); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadSearchPresets(emptyPacks); err == nil {
		t.Fatal("expected error when application_domains has no pack.yaml manifests")
	}

	makePack := func(manifest, presetYAML string) string {
		root := t.TempDir()
		packDir := filepath.Join(root, "application_domains", "tendering")
		if err := os.MkdirAll(packDir, 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(packDir, "pack.yaml"), []byte(manifest), 0600); err != nil {
			t.Fatal(err)
		}
		if presetYAML != "" {
			if err := os.WriteFile(filepath.Join(packDir, "search_presets.yaml"), []byte(presetYAML), 0600); err != nil {
				t.Fatal(err)
			}
		}
		return root
	}

	// Unknown field rejected by KnownFields(true).
	unknownKeyPacks := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      page_size: 20\n      typo_field: 1\n",
	)
	if _, err := LoadSearchPresets(unknownKeyPacks); err == nil {
		t.Fatal("expected error for unknown YAML field")
	}

	// Inverted time_windows rejected.
	invertedWindowPacks := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      page_size: 20\n      time_windows: { from_offset_days: 1, before_offset_days: 0 }\n",
	)
	if _, err := LoadSearchPresets(invertedWindowPacks); err == nil {
		t.Fatal("expected error for inverted time_windows")
	}

	// Path escaping pack directory rejected.
	escapePacks := makePack("pack:\n  provides:\n    search_presets: [../../escape.yaml]\n", "")
	if _, err := LoadSearchPresets(escapePacks); err == nil {
		t.Fatal("expected error for path traversal in provides.search_presets")
	}

	// query.kind must match contract enum (notice|chunk|fact|entity); "project" rejected, "entity" accepted.
	badKindPacks := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      page_size: 20\n      query: { kind: project }\n",
	)
	if _, err := LoadSearchPresets(badKindPacks); err == nil {
		t.Fatal("expected error for invalid query.kind 'project'")
	}
	entityKindPacks := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      page_size: 20\n      query: { kind: entity }\n      required_slots: [text]\n",
	)
	if loaded, err := LoadSearchPresets(entityKindPacks); err != nil || len(loaded) != 1 || loaded[0].Query.Kind != "entity" {
		t.Fatalf("expected valid query.kind 'entity', got len=%d err=%v", len(loaded), err)
	}

	// Valid group_by='none' accepted; invalid group_by and invalid exclude_project_stages rejected.
	noneGroupBy := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      group_by: none\n      page_size: 20\n",
	)
	if loaded, err := LoadSearchPresets(noneGroupBy); err != nil || len(loaded) != 1 || loaded[0].GroupBy != "none" {
		t.Fatalf("expected valid group_by 'none', got len=%d err=%v", len(loaded), err)
	}
	badGroupBy := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      group_by: invalid_group\n      page_size: 20\n",
	)
	if _, err := LoadSearchPresets(badGroupBy); err == nil {
		t.Fatal("expected error for invalid group_by 'invalid_group'")
	}
	badStage := makePack(
		"pack:\n  provides:\n    search_presets: [search_presets.yaml]\n",
		"search_presets:\n  id: SPR-X\n  version: 0.1.0\n  items:\n    - id: SP-X-1\n      order: 1\n      name: x\n      say: x\n      objective: O\n      roles: [R]\n      tier: primary\n      sort: relevance\n      page_size: 20\n      query: { exclude_project_stages: [unknown_stage] }\n",
	)
	if _, err := LoadSearchPresets(badStage); err == nil {
		t.Fatal("expected error for invalid query.exclude_project_stages value")
	}
}

type identityAuthorizerForTest interface {
	Check(context.Context, authz.Request) (bool, error)
}

func TestListSearchPresetsSingleflightCoalescesConcurrentMisses(t *testing.T) {
	loaded, err := LoadSearchPresets(filepath.Join("..", "..", "..", "..", "..", "packs"))
	if err != nil {
		t.Fatalf("LoadSearchPresets failed: %v", err)
	}
	allow := decider(func(authz.Request) (bool, error) { return true, nil })
	fixedNow := time.Date(2026, 11, 26, 6, 30, 0, 0, time.UTC)

	var calls atomic.Int32
	entered := make(chan struct{})
	release := make(chan struct{})
	var closeEntered sync.Once

	svc := &Service{
		Authz:   allow,
		Presets: loaded,
		Now:     func() time.Time { return fixedNow },
		Context: stubContextReader(func(ctx context.Context, _ string, _ int64) (*customercontext.Snapshot, error) {
			calls.Add(1)
			closeEntered.Do(func() { close(entered) })
			<-release
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			return &customercontext.Snapshot{
				TenantID:       "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9",
				OrgUnitID:      customercontext.RootUnit,
				ContextVersion: 11,
				PolicyView: customercontextapi.ContextPolicyView{
					ServiceRegions: []string{"340000"},
				},
			}, nil
		}),
	}

	const n = 8
	var wg sync.WaitGroup
	errs := make(chan error, n)
	versions := make(chan int64, n)

	// Cancel first caller's request context after flight starts to verify WithoutCancel shields shared fetch.
	ctx0, cancel0 := context.WithCancel(reqctx.With(context.Background(), reqctx.Context{
		Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9", Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_0", Kind: "user"},
	}))
	wg.Add(1)
	go func() {
		defer wg.Done()
		res, err := svc.ListSearchPresets(ctx0, "ROLE-PRIME", "", "", true)
		if err != nil {
			errs <- err
			return
		}
		if res.ProfileContextVersion != nil {
			versions <- *res.ProfileContextVersion
		}
	}()
	<-entered
	for i := 1; i < n; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			c := reqctx.With(context.Background(), reqctx.Context{
				Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9", Cell: "cell-01",
				Principal: reqctx.Principal{ID: fmt.Sprintf("usr_%d", idx), Kind: "user"},
			})
			res, err := svc.ListSearchPresets(c, "ROLE-PRIME", "", "", true)
			if err != nil {
				errs <- err
				return
			}
			if res.ProfileContextVersion != nil {
				versions <- *res.ProfileContextVersion
			}
		}(i)
	}
	cancel0()
	close(release)
	wg.Wait()
	close(errs)
	close(versions)

	for e := range errs {
		t.Fatalf("concurrent ListSearchPresets error: %v", e)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("expected singleflight ContextSnapshot calls=1, got %d", got)
	}
	count := 0
	for v := range versions {
		count++
		if v != 11 {
			t.Fatalf("expected version 11, got %d", v)
		}
	}
	if count != n {
		t.Fatalf("expected all %d callers to receive ProfileContextVersion=11, got %d", n, count)
	}
}

func TestWave8AHardenedPresets(t *testing.T) {
	packsDir := filepath.Clean(filepath.Join("..", "..", "..", "..", "..", "packs"))
	loaded, err := LoadSearchPresets(packsDir)
	if err != nil {
		t.Fatalf("LoadSearchPresets(%s) failed: %v", packsDir, err)
	}
	svc := &Service{
		Authz:   decider(func(authz.Request) (bool, error) { return true, nil }),
		Now:     func() time.Time { return time.Date(2026, 12, 7, 3, 0, 0, 0, time.UTC) },
		Presets: loaded,
	}
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1", Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_w8a", Kind: "user"},
	})
	res, err := svc.ListSearchPresets(user, "", "", "", false)
	if err != nil {
		t.Fatalf("ListSearchPresets failed: %v", err)
	}
	byID := make(map[string]SearchPreset, len(res.Presets))
	for _, p := range res.Presets {
		byID[p.ID] = p
	}
	rw := byID["SP-TENDER-RECENT-WINNERS"]
	if rw.Request.GroupBy != "project" || rw.Request.Query.MinAmountCNY == nil || *rw.Request.Query.MinAmountCNY != 1000000 || rw.Request.Query.MinAwardCNY != nil || !slices.Equal(rw.Request.Query.ExcludeMethods, []string{"e_mall"}) {
		t.Fatalf("expected SP-TENDER-RECENT-WINNERS group_by=project + min_amount_cny=1000000 + exclude_methods=[e_mall], got %+v", rw.Request)
	}
	wc := byID["SP-TENDER-WORKS-CANDIDATE"]
	if wc.Request.GroupBy != "project" {
		t.Fatalf("expected SP-TENDER-WORKS-CANDIDATE group_by=project, got %+v", wc.Request)
	}
	pb := byID["SP-TENDER-PRICE-BENCHMARK"]
	if pb.Request.GroupBy != "project" || pb.Request.Query.From == nil || !slices.Equal(pb.Request.Query.ExcludeMethods, []string{"e_mall"}) {
		t.Fatalf("expected SP-TENDER-PRICE-BENCHMARK group_by=project, 90d from window, exclude_methods=[e_mall], got %+v", pb.Request)
	}
	ab := byID["SP-TENDER-AUTH-BRAND"]
	if !slices.Equal(ab.Request.Query.ExcludeProjectStages, []string{"terminated", "failed"}) {
		t.Fatalf("expected SP-TENDER-AUTH-BRAND exclude_project_stages=[terminated failed], got %+v", ab.Request.Query.ExcludeProjectStages)
	}
	epc := byID["SP-TENDER-WORKS-EPC-LARGE"]
	if !slices.Equal(epc.Request.Query.ExcludeCategories, []string{"property_service"}) || !slices.Equal(epc.Request.Query.ExcludeMethods, []string{"e_mall"}) {
		t.Fatalf("expected SP-TENDER-WORKS-EPC-LARGE exclude_categories=[property_service] & exclude_methods=[e_mall], got %+v", epc.Request.Query)
	}
	comp := byID["SP-TENDER-COMPETITOR-INTEL"]
	if !slices.Equal(comp.Request.Query.ExcludeMethods, []string{"e_mall"}) {
		t.Fatalf("expected SP-TENDER-COMPETITOR-INTEL exclude_methods=[e_mall], got %+v", comp.Request.Query)
	}
}

func TestWave18A6dColdPresetsBoundedSyncTimeoutAndWarmCache(t *testing.T) {
	packsDir := filepath.Clean(filepath.Join("..", "..", "..", "..", "..", "packs"))
	loaded, err := LoadSearchPresets(packsDir)
	if err != nil {
		t.Fatalf("LoadSearchPresets(%s) failed: %v", packsDir, err)
	}
	doneSnap := make(chan struct{})
	var snapCalls atomic.Int64
	slowCtx := stubContextReader(func(ctx context.Context, _ string, _ int64) (*customercontext.Snapshot, error) {
		snapCalls.Add(1)
		time.Sleep(220 * time.Millisecond)
		close(doneSnap)
		return &customercontext.Snapshot{
			ContextVersion: 7,
			PolicyView: customercontextapi.ContextPolicyView{
				ServiceRegions:     []string{"440100"},
				OfferingCategories: []string{"15-01"},
				Brands:             []string{"迈瑞"},
			},
		}, nil
	})

	svc := &Service{
		Authz:              decider(func(authz.Request) (bool, error) { return true, nil }),
		Context:            slowCtx,
		Now:                func() time.Time { return time.Date(2026, 12, 12, 8, 0, 0, 0, time.UTC) },
		Presets:            loaded,
		profileSyncTimeout: 80 * time.Millisecond,
	}
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX9", Cell: "cell-01",
		Principal: reqctx.Principal{ID: "usr_w18d", Kind: "user"},
	})

	// 1. Cold slow ContextSnapshot must return unprofiled presets within bounded sync timeout (< 200ms)
	start := time.Now()
	coldRes, err := svc.ListSearchPresets(user, "", "", "", true)
	elapsed := time.Since(start)
	if err != nil {
		t.Fatalf("cold ListSearchPresets failed: %v", err)
	}
	if elapsed >= 200*time.Millisecond {
		t.Fatalf("cold ListSearchPresets took %v, expected < 200ms bounded wait", elapsed)
	}
	if coldRes.ProfileApplied {
		t.Fatalf("expected ProfileApplied=false when ContextSnapshot exceeds sync timeout, got true")
	}
	if len(coldRes.Presets) != 12 {
		t.Fatalf("expected all 12 unprofiled presets, got %d", len(coldRes.Presets))
	}

	// 2. Detached singleflight finishes in background & warms cache for next call
	<-doneSnap
	// Allow tiny window for s.storeProfile inside singleflight goroutine
	var warmRes *SearchPresetList
	deadline := time.Now().Add(200 * time.Millisecond)
	for time.Now().Before(deadline) {
		warmRes, err = svc.ListSearchPresets(user, "", "", "", true)
		if err == nil && warmRes.ProfileApplied {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if err != nil || warmRes == nil || !warmRes.ProfileApplied {
		t.Fatalf("expected warm follow-up to serve ProfileApplied=true from cache, got %+v err=%v", warmRes, err)
	}
	if snapCalls.Load() != 1 {
		t.Fatalf("expected ContextSnapshot called once, got %d", snapCalls.Load())
	}

	// 3. Stage F5 DX: distributor & supplier role aliases resolve to ROLE-DEALER presets
	for _, alias := range []string{"distributor", "ROLE-DISTRIBUTOR", "supplier", "ROLE-SUPPLIER"} {
		aliasRes, aErr := svc.ListSearchPresets(user, alias, "", "", false)
		if aErr != nil || len(aliasRes.Presets) == 0 {
			t.Fatalf("expected role=%q to resolve non-empty ROLE-DEALER presets, got len=%d err=%v", alias, len(aliasRes.Presets), aErr)
		}
	}
}
