package app

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	identityapi "github.com/superailabs/miaoqia/services/contracts/apis/identity"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/identity/api"
)

type countingStore struct {
	calls atomic.Int64
	err   error
	allow bool
}

func (s *countingStore) Evaluate(context.Context, string, string, string, [][3]string) (bool, error) {
	s.calls.Add(1)
	if s.err != nil {
		return false, s.err
	}
	return s.allow, nil
}

func (*countingStore) ReadObject(context.Context, string) ([][3]string, error) { return nil, nil }
func (*countingStore) ReadUser(context.Context, string, string) ([][3]string, error) {
	return nil, nil
}
func (*countingStore) Write(context.Context, [][3]string, [][3]string) error { return nil }

func TestAuthzCacheBehaviorAndSafety(t *testing.T) {
	now := time.Date(2026, 12, 10, 8, 0, 0, 0, time.UTC)
	var mu sync.Mutex
	curNow := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		mu.Lock()
		defer mu.Unlock()
		now = now.Add(d)
	}

	st := &countingStore{allow: true}
	d := &Directory{FGA: st, Now: curNow}

	sess := &api.Session{
		Tenant:        "tnt_1",
		TenantVersion: 1,
		Subject:       "usr_1",
		MemberVersion: 1,
		Roles:         []identityapi.SessionRolesItem{"member"},
		UnitRoles:     identityapi.UnitRoles{{OrgUnitID: "ou_1", Roles: []identityapi.UnitRolesItemRolesItem{"business_developer"}}},
	}

	// 1. Repeated evaluate on tenant & org_unit hits cache (Evaluate called once per key).
	for i := 0; i < 5; i++ {
		ok, err := d.evaluate(context.Background(), sess, "can_search", &target{})
		if err != nil || !ok {
			t.Fatalf("tenant eval failed: ok=%v err=%v", ok, err)
		}
	}
	if st.calls.Load() != 1 {
		t.Fatalf("expected 1 Evaluate call for tenant target, got %d", st.calls.Load())
	}

	unitTarget := &target{chain: []string{"ou_1", RootUnit}}
	for i := 0; i < 4; i++ {
		ok, err := d.evaluate(context.Background(), sess, "can_search", unitTarget)
		if err != nil || !ok {
			t.Fatalf("org_unit eval failed: ok=%v err=%v", ok, err)
		}
	}
	if st.calls.Load() != 2 {
		t.Fatalf("expected 2 total Evaluate calls after org_unit target, got %d", st.calls.Load())
	}

	// 2. MemberVersion, TenantVersion, Roles, or UnitRoles mutation immediately misses cache (0ms invalidation).
	sessMut := *sess
	sessMut.MemberVersion = 2
	if _, err := d.evaluate(context.Background(), &sessMut, "can_search", &target{}); err != nil {
		t.Fatal(err)
	}
	if st.calls.Load() != 3 {
		t.Fatalf("MemberVersion bump must miss cache immediately, calls=%d", st.calls.Load())
	}

	sessTenantBump := *sess
	sessTenantBump.TenantVersion = 2
	if _, err := d.evaluate(context.Background(), &sessTenantBump, "can_search", &target{}); err != nil {
		t.Fatal(err)
	}
	if st.calls.Load() != 4 {
		t.Fatalf("TenantVersion bump must miss cache immediately, calls=%d", st.calls.Load())
	}

	// 3. Non-empty t.resource ALWAYS bypasses cache.
	resTarget := &target{chain: []string{"ou_1", RootUnit}, resource: "objective:obj_1"}
	for i := 0; i < 3; i++ {
		if _, err := d.evaluate(context.Background(), sess, "view", resTarget); err != nil {
			t.Fatal(err)
		}
	}
	if st.calls.Load() != 7 {
		t.Fatalf("resource target must bypass cache on all 3 calls, got %d", st.calls.Load())
	}

	// 4. TTL expiration re-evaluates OpenFGA.
	advance(defaultAuthzCacheTTL + time.Second)
	if _, err := d.evaluate(context.Background(), sess, "can_search", &target{}); err != nil {
		t.Fatal(err)
	}
	if st.calls.Load() != 8 {
		t.Fatalf("expired TTL must re-evaluate OpenFGA, got %d", st.calls.Load())
	}

	// 5. Errors are NEVER cached.
	stErr := &countingStore{err: errors.New("fga temporary down")}
	dErr := &Directory{FGA: stErr, Now: curNow}
	for i := 0; i < 3; i++ {
		if _, err := dErr.evaluate(context.Background(), sess, "can_search", &target{}); err == nil {
			t.Fatal("expected error from Evaluate")
		}
	}
	if stErr.calls.Load() != 3 {
		t.Fatalf("errors must never be cached, got %d calls", stErr.calls.Load())
	}

	// 6. Nil FGA always returns 503 identity_unavailable.
	dNil := &Directory{Now: curNow}
	_, _ = dNil.cache().get("anything")
	if _, err := dNil.evaluate(context.Background(), sess, "can_search", &target{}); err == nil {
		t.Fatal("expected 503 when FGA is nil")
	}

	// 7. Concurrent access under -race.
	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			rel := "can_search"
			if idx%2 == 0 {
				rel = "can_view"
			}
			for j := 0; j < 25; j++ {
				if _, err := d.evaluate(context.Background(), sess, rel, &target{}); err != nil {
					t.Errorf("concurrent eval error: %v", err)
				}
			}
		}(g)
	}
	wg.Wait()
}

func TestWave18A6dCheckMemberVerifiedSessionReuseAndFailClosed(t *testing.T) {
	st := &countingStore{allow: true}
	// DB is nil intentionally: VerifiedSessionFromContext fast path for tenant object must skip d.tx.
	d := &Directory{FGA: st}

	tenant := "tnt_01JA8ZXXXXXXXXXXXXXXXXXX10"
	cell := "cell-01"
	subj := "usr_w18_sess"
	activeSess := &api.Session{
		Tenant:        tenant,
		TenantVersion: 1,
		Cell:          identityapi.SessionCell(cell),
		Subject:       subj,
		MemberVersion: 1,
		State:         identityapi.SessionStateActive,
		Roles:         []identityapi.SessionRolesItem{"member"},
	}

	// 1. Valid verified session in ctx skips DB lookup for tenant:<tenant>
	ctxOK := identitySessionTestCtx(tenant, cell, subj, activeSess)
	allowed, err := d.CheckMember(ctxOK, "can_search_public", "tenant:"+tenant)
	if err != nil || !allowed {
		t.Fatalf("expected CheckMember with verified session to allow without DB, allowed=%v err=%v", allowed, err)
	}
	if st.calls.Load() != 1 {
		t.Fatalf("expected 1 Evaluate call, got %d", st.calls.Load())
	}

	// 2. Non-active session or mismatched tenant/subject/cell must NOT hit fast path (fails closed 503 due to d.DB==nil)
	for name, sess := range map[string]*api.Session{
		"inactive_state": {Tenant: tenant, Cell: identityapi.SessionCell(cell), Subject: subj, State: identityapi.SessionState("suspended")},
		"wrong_tenant":   {Tenant: "tnt_other", Cell: identityapi.SessionCell(cell), Subject: subj, State: identityapi.SessionStateActive},
		"wrong_cell":     {Tenant: tenant, Cell: "cell-99", Subject: subj, State: identityapi.SessionStateActive},
		"wrong_subject":  {Tenant: tenant, Cell: identityapi.SessionCell(cell), Subject: "usr_other", State: identityapi.SessionStateActive},
	} {
		ctxBad := identitySessionTestCtx(tenant, cell, subj, sess)
		if ok, err := d.CheckMember(ctxBad, "can_search_public", "tenant:"+tenant); err == nil || ok {
			t.Fatalf("%s: expected fail-closed when session invalid/mismatched (skipping fast path to nil DB), ok=%v err=%v", name, ok, err)
		}
	}
}

func identitySessionTestCtx(tenant, cell, subject string, sess *api.Session) context.Context {
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    tenant,
		Cell:      cell,
		Principal: reqctx.Principal{ID: subject, Kind: "user"},
	})
	return api.WithVerifiedSession(ctx, sess)
}
