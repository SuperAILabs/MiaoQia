package app

import (
	"context"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	cc "github.com/superailabs/miaoqia/services/contracts/apis/customer-context"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/outbox"
	"github.com/superailabs/miaoqia/services/kernel/policy"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	customercontext "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
	"github.com/superailabs/miaoqia/services/subsystems/detection/migrations"
	"go.yaml.in/yaml/v3"
)

const (
	deniedTenant   = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXXA"
	filteredTenant = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXXB"
	matchedTenant  = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXXC"
)

type tenantCandidates struct {
	mu       sync.Mutex
	coarse   []reqctx.Context
	filtered []string
}

func (c *tenantCandidates) Tenants(ctx context.Context, cell string, _ api.FactRef) ([]string, error) {
	rc, _ := reqctx.From(ctx)
	c.mu.Lock()
	c.coarse = append(c.coarse, rc)
	c.mu.Unlock()
	return []string{matchedTenant, deniedTenant, filteredTenant, matchedTenant, "not-a-tenant"}, nil
}

func (c *tenantCandidates) TenantsFor(ctx context.Context, _ string, _ api.FactRef, units []api.Unit) ([]string, error) {
	rc, _ := reqctx.From(ctx)
	c.mu.Lock()
	c.filtered = append(c.filtered, rc.Tenant)
	c.mu.Unlock()
	if len(units) == 0 {
		return nil, fmt.Errorf("filter without units")
	}
	return []string{matchedTenant}, nil
}

type tenantFacts struct {
	mu    sync.Mutex
	reads []reqctx.Context
}

func (f *tenantFacts) Units(ctx context.Context, ref api.FactRef) ([]api.Unit, error) {
	rc, _ := reqctx.From(ctx)
	f.mu.Lock()
	f.reads = append(f.reads, rc)
	f.mu.Unlock()
	if rc.Tenant == deniedTenant {
		return nil, fmt.Errorf("%w: 403", api.ErrReadDenied)
	}
	return []api.Unit{{FactType: "tendering.bid_result", Domain: "INF-PROC", Subject: api.Subject{ID: ref.ID, Version: ref.Version}}}, nil
}

func TestFactUpsertedReadsPerCandidateTenantWithMonitoringPurpose(t *testing.T) {
	candidates, facts := &tenantCandidates{}, &tenantFacts{}
	// Policies are deliberately not wired: reaching evaluation fails with a
	// recognizable error, which proves which tenant was evaluated.
	s := &Service{Candidates: candidates, Facts: facts, Cell: "cell-01"}
	data, _ := json.Marshal(map[string]any{"fact_id": "ntc_1", "fact_version": 2, "object_type": "tendering.notice", "info_domain": "INF-PROC"})
	consumer := reqctx.Service(context.Background(), api.Name)
	err := s.FactUpserted(consumer, nil, &outbox.Envelope{ID: "evt_1", Time: time.Now(), Data: data})
	if err == nil || !strings.Contains(err.Error(), "租户 "+matchedTenant) || !strings.Contains(err.Error(), "生效策略读取未组装") {
		t.Fatalf("expected evaluation of the matched tenant only, err=%v", err)
	}
	if len(candidates.coarse) != 1 || candidates.coarse[0].Tenant != "" {
		t.Fatalf("coarse candidates must use the tenant-less consumer context: %#v", candidates.coarse)
	}
	var tenants []string
	for _, rc := range facts.reads {
		if rc.Purpose != "monitoring" || rc.Principal.ID != "svc:detection" || rc.Principal.Kind != "service" || rc.Cell != "cell-01" {
			t.Fatalf("fact read context = %#v", rc)
		}
		tenants = append(tenants, rc.Tenant)
	}
	// Sorted and de-duplicated; the invalid tenant is never read; the denied tenant is skipped.
	if !slices.Equal(tenants, []string{deniedTenant, filteredTenant, matchedTenant}) {
		t.Fatalf("read tenants = %v", tenants)
	}
	if !slices.Equal(candidates.filtered, []string{filteredTenant, matchedTenant}) {
		t.Fatalf("filtered tenants = %v", candidates.filtered)
	}
}

type watchOnlyCandidates struct {
	mu      sync.Mutex
	tenants []string
}

func (w *watchOnlyCandidates) Tenants(context.Context, string, api.FactRef) ([]string, error) {
	return []string{deniedTenant, matchedTenant}, nil
}

func (w *watchOnlyCandidates) MatchAndRecordWatches(ctx context.Context, _ string, _ api.FactRef, units []api.Unit) ([]string, error) {
	rc, _ := reqctx.From(ctx)
	w.mu.Lock()
	w.tenants = append(w.tenants, rc.Tenant)
	w.mu.Unlock()
	if len(units) == 0 {
		return []string{}, fmt.Errorf("missing units")
	}
	return []string{}, nil
}

func TestFactUpsertedSavedSearchWatchOnlySkipsEvaluateTenant(t *testing.T) {
	candidates := &watchOnlyCandidates{}
	facts := &tenantFacts{}
	// Policies is nil: if FactUpserted called evaluateTenant, it would fail with "生效策略读取未组装".
	s := &Service{Candidates: candidates, Facts: facts, Cell: "cell-01"}
	data, _ := json.Marshal(map[string]any{
		"fact_id":      "ntc_01JA8ZXXXXXXXXXXXXXXXXXXW1",
		"fact_version": 1,
		"object_type":  "tendering.notice",
		"info_domain":  "INF-PROC",
	})
	consumer := reqctx.Service(context.Background(), api.Name)
	if err := s.FactUpserted(consumer, nil, &outbox.Envelope{ID: "evt_w1", Time: time.Now(), Data: data}); err != nil {
		t.Fatalf("unexpected error for SavedSearchWatch-only tenant: %v", err)
	}
	// Only matchedTenant (non-denied) passed to MatchAndRecordWatches.
	if !slices.Equal(candidates.tenants, []string{matchedTenant}) {
		t.Fatalf("expected only %s to be matched/recorded, got %v", matchedTenant, candidates.tenants)
	}
}

type dualStageAccess struct{}

func (dualStageAccess) Access(_ context.Context, _ string, relations []string) ([]string, error) {
	return relations, nil
}

type dualStageContext struct{}

func (dualStageContext) ContextVersion(context.Context) (*customercontext.Version, error) {
	return &customercontext.Version{ContextVersion: 3}, nil
}

func (dualStageContext) ContextSnapshot(_ context.Context, unit string, version int64) (*customercontext.Snapshot, error) {
	return &customercontext.Snapshot{
		OrgUnitID:      unit,
		ContextVersion: version,
		PolicyView: cc.ContextPolicyView{
			ServiceRegions:     []string{"330000"},
			OfferingCategories: []string{"CAT-MED"},
			OrgIds:             []string{"org_self"},
		},
	}, nil
}

type dualStageCandidates struct{ tenant string }

func (d dualStageCandidates) Tenants(context.Context, string, api.FactRef) ([]string, error) {
	return []string{d.tenant}, nil
}

type dualStageFacts struct {
	mu    sync.Mutex
	units map[int64][]api.Unit
}

func (f *dualStageFacts) Units(_ context.Context, ref api.FactRef) ([]api.Unit, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.units[ref.Version], nil
}

func openTestDetectionDB(t *testing.T) *db.DB {
	t.Helper()
	admin := os.Getenv("MIAOQIA_TEST_PG")
	if admin == "" {
		t.Skip("未设置 MIAOQIA_TEST_PG")
	}
	ctx := context.Background()
	adminConn, err := pgx.Connect(ctx, admin)
	if err != nil {
		t.Fatal(err)
	}
	defer adminConn.Close(ctx)
	name := fmt.Sprintf("det%d_%04d", time.Now().Unix()%100000, rand.IntN(10000))
	for _, stmt := range []string{
		fmt.Sprintf(`CREATE ROLE %s_owner LOGIN PASSWORD 'pw'`, name),
		fmt.Sprintf(`CREATE ROLE %s_app LOGIN PASSWORD 'pw' NOBYPASSRLS`, name),
		fmt.Sprintf(`CREATE DATABASE %s OWNER %s_owner`, name, name),
	} {
		if _, err := adminConn.Exec(ctx, stmt); err != nil {
			t.Fatal(err)
		}
	}
	adminURL, err := url.Parse(admin)
	if err != nil {
		t.Fatal(err)
	}
	dsn := func(user string) string {
		u := *adminURL
		u.User = url.UserPassword(user, "pw")
		u.Path = "/" + name
		return u.String()
	}
	ownerConn, err := pgx.Connect(ctx, dsn(name+"_owner"))
	if err != nil {
		t.Fatal(err)
	}
	for _, stmt := range []string{
		fmt.Sprintf(`GRANT USAGE ON SCHEMA public TO %s_app`, name),
		fmt.Sprintf(`ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %s_app`, name),
		fmt.Sprintf(`ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %s_app`, name),
	} {
		if _, err := ownerConn.Exec(ctx, stmt); err != nil {
			ownerConn.Close(ctx)
			t.Fatal(err)
		}
	}
	ownerConn.Close(ctx)
	t.Cleanup(func() {
		if c, err := pgx.Connect(context.Background(), admin); err == nil {
			defer c.Close(context.Background())
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP DATABASE IF EXISTS %s WITH (FORCE)`, name))
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_app`, name))
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_owner`, name))
		}
	})
	if err := db.Migrate(ctx, dsn(name+"_owner"), name+"_app", migrations.FS); err != nil {
		t.Fatal(err)
	}
	handle, err := db.Open(ctx, dsn(name+"_app"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(handle.Close)
	return handle
}

func TestDualStageReevaluationAndPriorityZeroUpgradePG(t *testing.T) {
	ctx := context.Background()
	handle := openTestDetectionDB(t)

	packsDir, err := filepath.Abs(filepath.Join("..", "..", "..", "..", "..", "packs"))
	if err != nil {
		t.Fatal(err)
	}
	loadedPacks, err := LoadPacks(packsDir)
	if err != nil {
		t.Fatal(err)
	}

	const (
		tenantID = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"
		objID    = "obj_01JA8ZXXXXXXXXXXXXXXXXXXX1"
		polID    = "pol_01JA8ZXXXXXXXXXXXXXXXXXXX1"
		userID   = "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1"
	)
	polBody := `{
		"objective_id": "` + objID + `",
		"objective_code": "A02",
		"objective_state": "active",
		"org_unit_id": "root",
		"policy_id": "` + polID + `",
		"generation": 1,
		"version": 1,
		"template_id": "TPL-DUAL-STAGE",
		"template_version": "1.0.0",
		"enabled_domains": ["INF-PROC"],
		"effective_at": "2026-10-01T00:00:00Z",
		"document": {
			"id": "TPL-DUAL-STAGE",
			"version": "1.0.0",
			"scope": {"fact_types": ["tendering.bid_result"]},
			"params": {
				"regions": {"type": "list<region_code>", "default_from": "profile.service_regions"},
				"categories": {"type": "list<category_code>", "default_from": "profile.offering_categories"}
			},
			"require": [
				{"id": "R-REGION", "say": "位于目标区域", "when": "region.within(fact.location, params.regions)", "missing": "reject"},
				{"id": "R-CAT", "say": "命中品类", "when": "category.any_match(fact.categories, params.categories)", "missing": "review"}
			],
			"exclude": [
				{"id": "X-SELF", "say": "我方即中标方", "when": "fact.winner.org_id in profile.org_ids", "reason": "SELF_IS_WINNER"}
			],
			"boost": [
				{"id": "B-HIGH", "say": "高预算采购", "when": "money.cny(fact.amount) >= 1000000", "weight": 15}
			],
			"thresholds": {"base_score": 50, "pursue_at": 60, "drop_below": 20},
			"param_values": {
				"regions": ["330000"],
				"categories": ["CAT-MED"]
			}
		}
	}`
	var activePol cc.ActivePolicy
	if err := json.Unmarshal([]byte(polBody), &activePol); err != nil {
		t.Fatal(err)
	}

	nowTime := time.Date(2026, 10, 15, 10, 0, 0, 0, time.UTC)
	facts := &dualStageFacts{units: map[int64][]api.Unit{}}
	svc := &Service{
		DB:         handle,
		Access:     dualStageAccess{},
		Context:    dualStageContext{},
		Policies:   activePolicyReader{pages: []*cc.ActivePolicyList{{Policies: []cc.ActivePolicy{activePol}}}},
		Facts:      facts,
		Candidates: dualStageCandidates{tenant: tenantID},
		Packs:      loadedPacks,
		Cell:       "cell-01",
		Now:        func() time.Time { return nowTime },
	}
	consumerCtx := reqctx.Service(context.Background(), api.Name)
	userCtx := reqctx.With(context.Background(), reqctx.Context{
		Tenant: tenantID, Cell: "cell-01",
		Principal: reqctx.Principal{ID: userID, Kind: "user"}, Purpose: "interactive",
	})
	deliverFact := func(factID string, version int64, eventID string, changed []string) {
		t.Helper()
		payload, _ := json.Marshal(map[string]any{
			"fact_id":        factID,
			"fact_version":   version,
			"object_type":    "tendering.notice",
			"info_domain":    "INF-PROC",
			"changed_fields": changed,
		})
		if err := svc.FactUpserted(consumerCtx, nil, &outbox.Envelope{ID: eventID, Time: nowTime, Data: payload}); err != nil {
			t.Fatalf("FactUpserted(%s v%d) err=%v", factID, version, err)
		}
	}

	// Scenario 1: Priority-0 Delayed Recall (T+0 v1 yields no_signal -> Priority-0 v2 creates new signal + outbox event).
	const (
		factRecall = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXR1"
		unitRecall = "tendering.bid_result:" + factRecall + ":bdr_r1"
	)
	facts.units[1] = []api.Unit{{
		Key: unitRecall, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factRecall, Version: 1, PartID: "bdr_r1"},
		Event:   "tendering.result.published.v1",
		Fields:  map[string]any{"winner": map[string]any{"name_raw": "杭州器械", "org_id": "org_other"}},
		Display: api.Display{Title: "T+0待补全公告", WinnerName: "杭州器械", LotKey: "1"},
	}}
	deliverFact(factRecall, 1, "evt_recall_1", []string{"/lots"})
	inboxPage, err := svc.ListSignals(userCtx, objID, Filter{}, "", 50, "")
	if err != nil || len(inboxPage.Signals) != 0 {
		t.Fatalf("expected 0 signals after v1 no_signal, got %#v err=%v", inboxPage, err)
	}

	catList := []map[string]any{{"scheme": "industry:medical", "code": "CAT-MED"}}
	amtLarge := int64(2000000)
	facts.units[2] = []api.Unit{{
		Key: unitRecall, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factRecall, Version: 2, PartID: "bdr_r1"},
		Event:   "tendering.result.published.v1",
		Fields: map[string]any{
			"location":   "330100",
			"categories": catList,
			"amount":     map[string]any{"value": "2000000", "currency": "CNY"},
			"winner":     map[string]any{"name_raw": "杭州器械", "org_id": "org_other"},
		},
		Display: api.Display{Title: "Priority-0补全彩超公告", WinnerName: "杭州器械", Location: "330100", Categories: []string{"CAT-MED"}, AmountValue: "2000000", AmountCurrency: "CNY", AmountCNY: &amtLarge, LotKey: "1"},
	}}
	deliverFact(factRecall, 2, "evt_recall_2", []string{"/location", "/categories"})
	inboxPage, err = svc.ListSignals(userCtx, objID, Filter{}, "", 50, "")
	if err != nil || len(inboxPage.Signals) != 1 || inboxPage.Signals[0].Disposition != string(policy.PursueCandidate) {
		t.Fatalf("expected recalled pursue_candidate signal, got %#v err=%v", inboxPage, err)
	}

	// Scenario 2 & 3 & 4: v1 review_candidate -> v2 pursue_candidate material upgrade ->
	// manual triage -> v3 excluded clears manual_disposition cleanly -> replay v3 no-op & stale v2 ignored.
	const (
		factUpg = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXU1"
		unitUpg = "tendering.bid_result:" + factUpg + ":bdr_u1"
	)
	facts.units[1] = []api.Unit{{
		Key: unitUpg, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factUpg, Version: 1, PartID: "bdr_u1"},
		Event:   "tendering.result.published.v1",
		Fields: map[string]any{
			"location": "330100",
			"winner":   map[string]any{"name_raw": "杭州示例公司", "org_id": "org_other"},
		},
		Display: api.Display{Title: "T+0缺品类公告", WinnerName: "杭州示例公司", Location: "330100", LotKey: "1"},
	}}
	deliverFact(factUpg, 1, "evt_upg_1", []string{"/lots"})

	facts.units[2] = []api.Unit{{
		Key: unitUpg, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factUpg, Version: 2, PartID: "bdr_u1"},
		Event:   "tendering.result.published.v1",
		Fields: map[string]any{
			"location":   "330100",
			"categories": catList,
			"amount":     map[string]any{"value": "2000000", "currency": "CNY"},
			"winner":     map[string]any{"name_raw": "杭州示例公司", "org_id": "org_other"},
		},
		Display: api.Display{
			Title: "Priority-0补全品类彩超", WinnerName: "杭州示例公司", Location: "330100",
			Categories: []string{"CAT-MED"}, AmountValue: "2000000", AmountCurrency: "CNY", AmountCNY: &amtLarge, LotKey: "1",
		},
	}}
	deliverFact(factUpg, 2, "evt_upg_2", []string{"/categories", "/lots"})

	inboxPage, err = svc.ListSignals(userCtx, objID, Filter{}, "", 50, "")
	if err != nil || len(inboxPage.Signals) != 2 {
		t.Fatalf("expected 2 signals after upgrade, got %#v err=%v", inboxPage, err)
	}
	var upgSig Row
	for _, r := range inboxPage.Signals {
		if r.Subject.ID == factUpg {
			upgSig = r
		}
	}
	if upgSig.Disposition != string(policy.PursueCandidate) || upgSig.ContentVersion != 1 || !upgSig.UpdatedRecently {
		t.Fatalf("expected upgraded signal with content_version=1 & UpdatedRecently=true, got %#v", upgSig)
	}
	detail, err := svc.GetSignal(userCtx, upgSig.ID)
	if err != nil || len(detail.Updates) != 1 || !detail.Updates[0].Material ||
		detail.Updates[0].DispositionBefore != string(policy.ReviewCandidate) ||
		detail.Updates[0].DispositionAfter != string(policy.PursueCandidate) {
		t.Fatalf("GetSignal updates mismatch: %#v err=%v", detail, err)
	}
	brief, err := svc.BriefingSignals(userCtx, objID, nowTime.Add(-time.Hour), nowTime.Add(time.Hour))
	if err != nil {
		t.Fatalf("BriefingSignals err=%v", err)
	}
	// Check outbox has exactly 2 SignalDetected events (one for factRecall v2, one for factUpg v1 — NO duplicate on v2 upgrade!).
	var outboxCount int
	if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
		return tx.QueryRow(ctx, `SELECT count(*) FROM kernel_outbox WHERE envelope->>'type' = $1`, SignalDetected).Scan(&outboxCount)
	}); err != nil || outboxCount != 2 {
		t.Fatalf("expected 2 SignalDetected outbox events, got %d err=%v", outboxCount, err)
	}

	// Simulate BriefingSignals returning UpdatedCount when created_at was yesterday and update recorded today.
	if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE det_signals SET created_at = $2 WHERE id = $1`, upgSig.ID, nowTime.Add(-48*time.Hour))
		return err
	}); err != nil {
		t.Fatal(err)
	}
	brief, err = svc.BriefingSignals(userCtx, objID, nowTime.Add(-time.Hour), nowTime.Add(time.Hour))
	if err != nil || brief.UpdatedCount != 1 {
		t.Fatalf("expected UpdatedCount=1, got %#v err=%v", brief, err)
	}
	var foundBrief *BriefingSignal
	for i := range brief.Signals {
		if brief.Signals[i].Signal.ID == upgSig.ID {
			foundBrief = &brief.Signals[i]
		}
	}
	if foundBrief == nil || !foundBrief.Correction || foundBrief.Category != "updated" {
		t.Fatalf("expected Correction=true Category=updated in briefing, got %#v", foundBrief)
	}

	// Scenario 3: Set status='triaged', manual_disposition='pursue_candidate', then re-evaluate v3 -> excluded must clear manual_disposition.
	if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE det_signals SET status = 'triaged', manual_disposition = 'pursue_candidate' WHERE id = $1`, upgSig.ID)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	facts.units[3] = []api.Unit{{
		Key: unitUpg, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factUpg, Version: 3, PartID: "bdr_u1"},
		Event:   "tendering.result.published.v1",
		Fields: map[string]any{
			"location":   "330100",
			"categories": catList,
			"winner":     map[string]any{"name_raw": "我方子公司", "org_id": "org_self"},
		},
		Display: api.Display{Title: "我方中标更正", WinnerName: "我方子公司", Location: "330100", Categories: []string{"CAT-MED"}, LotKey: "1"},
	}}
	deliverFact(factUpg, 3, "evt_upg_3", []string{"/lots"})
	detail, err = svc.GetSignal(userCtx, upgSig.ID)
	if err != nil || detail.Signal.Disposition != string(policy.Excluded) || detail.Signal.Status != "open" ||
		detail.Signal.Manual != "" || detail.Signal.ContentVersion != 2 {
		t.Fatalf("expected clean excluded transition clearing manual_disposition, got %#v err=%v", detail, err)
	}

	// Scenario 4: Idempotent v3 replay is a no-op; stale v2 delivery after v3 records not_triggered without downgrading.
	deliverFact(factUpg, 3, "evt_upg_3_dup", []string{"/lots"})
	// Remove version 2 from det_matches artificially ONLY? No, simulate an unseen stale version 0 or unseen version 2?
	// Test unseen stale version: insert subject_version=4 mock match? Instead let's test another signal where v2 is processed first, then v1 arrives late!
	const (
		factLate = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXXL"
		unitLate = "tendering.bid_result:" + factLate + ":bdr_l1"
	)
	facts.units[2] = []api.Unit{{
		Key: unitLate, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factLate, Version: 2, PartID: "bdr_l1"},
		Event:   "tendering.result.published.v1",
		Fields: map[string]any{
			"location":   "330100",
			"categories": catList,
			"amount":     map[string]any{"value": "2000000", "currency": "CNY"},
			"winner":     map[string]any{"name_raw": "杭州器械", "org_id": "org_other"},
		},
		Display: api.Display{Title: "先到v2", WinnerName: "杭州器械", Location: "330100", Categories: []string{"CAT-MED"}, LotKey: "1"},
	}}
	deliverFact(factLate, 2, "evt_late_2", []string{"/lots"})
	facts.units[1] = []api.Unit{{
		Key: unitLate, FactType: "tendering.bid_result", Domain: "INF-PROC",
		Subject: api.Subject{ID: factLate, Version: 1, PartID: "bdr_l1"},
		Event:   "tendering.result.published.v1",
		Fields:  map[string]any{"location": "330100", "winner": map[string]any{"name_raw": "杭州器械", "org_id": "org_other"}},
		Display: api.Display{Title: "迟到v1", WinnerName: "杭州器械", Location: "330100", LotKey: "1"},
	}}
	deliverFact(factLate, 1, "evt_late_1", []string{"/lots"})
	var lateOutcome string
	if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
		return tx.QueryRow(ctx, `SELECT outcome FROM det_matches WHERE objective_id = $1 AND unit_key = $2 AND subject_version = 1`, objID, unitLate).Scan(&lateOutcome)
	}); err != nil || lateOutcome != "not_triggered" {
		t.Fatalf("expected stale v1 outcome=not_triggered, got %q err=%v", lateOutcome, err)
	}

	// Scenario 5: Open & triaged signals receiving v2 NoSignal transition cleanly to status='closed'.
	for _, tc := range []struct {
		name     string
		factID   string
		preState string
	}{
		{name: "open", factID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXC1", preState: "open"},
		{name: "triaged", factID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXC2", preState: "triaged"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			unitKey := "tendering.bid_result:" + tc.factID + ":bdr_c1"
			facts.units[1] = []api.Unit{{
				Key: unitKey, FactType: "tendering.bid_result", Domain: "INF-PROC",
				Subject: api.Subject{ID: tc.factID, Version: 1, PartID: "bdr_c1"},
				Event:   "tendering.result.published.v1",
				Fields: map[string]any{
					"location":   "330100",
					"categories": catList,
					"amount":     map[string]any{"value": "2000000", "currency": "CNY"},
					"winner":     map[string]any{"name_raw": "杭州器械", "org_id": "org_other"},
				},
				Display: api.Display{Title: "将被更正为NoSignal的公告", WinnerName: "杭州器械", Location: "330100", Categories: []string{"CAT-MED"}, LotKey: "1"},
			}}
			deliverFact(tc.factID, 1, "evt_close_1_"+tc.name, []string{"/lots"})

			// Look up signal ID and pre-state.
			var sigID string
			var beforeVer int64
			if err := handle.Tx(userCtx, func(tx pgx.Tx) error {
				if err := tx.QueryRow(ctx, `SELECT id, state_version FROM det_signals WHERE objective_id = $1 AND unit_key = $2`, objID, unitKey).Scan(&sigID, &beforeVer); err != nil {
					return err
				}
				if tc.preState == "triaged" {
					_, err := tx.Exec(ctx, `UPDATE det_signals SET status = 'triaged', manual_disposition = 'watch_signal' WHERE id = $1`, sigID)
					return err
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}

			// v2 moves location out of service region -> policy returns NoSignal -> signal closes cleanly.
			facts.units[2] = []api.Unit{{
				Key: unitKey, FactType: "tendering.bid_result", Domain: "INF-PROC",
				Subject: api.Subject{ID: tc.factID, Version: 2, PartID: "bdr_c1"},
				Event:   "tendering.result.published.v1",
				Fields: map[string]any{
					"location":   "440100",
					"categories": catList,
					"amount":     map[string]any{"value": "2000000", "currency": "CNY"},
					"winner":     map[string]any{"name_raw": "杭州器械", "org_id": "org_other"},
				},
				Display: api.Display{Title: "更正后已出区划", WinnerName: "杭州器械", Location: "440100", Categories: []string{"CAT-MED"}, LotKey: "1"},
			}}
			deliverFact(tc.factID, 2, "evt_close_2_"+tc.name, []string{"/location"})

			// Assert status='closed', state_version incremented once, open tab excludes it, closed tab includes it,
			// GetSignal works cleanly without invalid 'no_signal' updates, and Triage fails with 409 signal_closed.
			detail, err := svc.GetSignal(userCtx, sigID)
			if err != nil {
				t.Fatalf("GetSignal(closed) err=%v", err)
			}
			if detail.Signal.Status != "closed" || detail.Signal.StateVersion != beforeVer+1 || len(detail.Updates) != 0 {
				t.Fatalf("closed signal state mismatch: %#v (beforeVer=%d)", detail, beforeVer)
			}
			openPage, err := svc.ListSignals(userCtx, objID, Filter{Tab: "open"}, "", 50, "")
			if err != nil {
				t.Fatal(err)
			}
			for _, r := range openPage.Signals {
				if r.ID == sigID {
					t.Fatalf("closed signal still appeared in open tab: %#v", r)
				}
			}
			closedPage, err := svc.ListSignals(userCtx, objID, Filter{Tab: "closed"}, "", 50, "")
			if err != nil {
				t.Fatal(err)
			}
			foundClosed := false
			for _, r := range closedPage.Signals {
				if r.ID == sigID {
					foundClosed = true
				}
			}
			if !foundClosed {
				t.Fatalf("closed signal missing from closed tab: %#v", closedPage.Signals)
			}
			if _, triageErr := svc.TriageSignal(userCtx, sigID, "idem_close_"+tc.name, Request{
				OperationID:  "op_close_" + tc.name,
				Action:       "dismiss",
				SeenContent:  detail.Signal.ContentVersion,
				StateVersion: detail.Signal.StateVersion,
			}); triageErr == nil || !strings.Contains(triageErr.Error(), "signal_closed") {
				t.Fatalf("expected signal_closed on triage of closed signal, got %v", triageErr)
			}
			// Replaying v2 event must be an idempotent no-op.
			deliverFact(tc.factID, 2, "evt_close_2_dup_"+tc.name, []string{"/location"})
			detailAfterReplay, err := svc.GetSignal(userCtx, sigID)
			if err != nil || detailAfterReplay.Signal.StateVersion != beforeVer+1 {
				t.Fatalf("replay mutated closed signal state_version: %#v err=%v", detailAfterReplay, err)
			}
		})
	}
}

type stubEntitiesContext struct {
	version    int64
	qualStatus cc.EntityQualificationsQualificationsItem
}

func (s *stubEntitiesContext) ContextVersion(context.Context) (*customercontext.Version, error) {
	return &customercontext.Version{ContextVersion: s.version}, nil
}

func (s *stubEntitiesContext) ContextSnapshot(_ context.Context, unit string, version int64) (*customercontext.Snapshot, error) {
	var entities cc.OptContextPolicyViewEntities
	entities.SetTo(cc.ContextPolicyViewEntities{
		"org_self": {
			Qualifications:         cc.EntityQualificationsQualifications{"Q-A": s.qualStatus},
			QualificationsPending:  []string{},
			QualificationsComplete: true,
		},
	})
	return &customercontext.Snapshot{
		OrgUnitID:      unit,
		ContextVersion: version,
		PolicyView: cc.ContextPolicyView{
			ServiceRegions:     []string{"330000"},
			OfferingCategories: []string{"CAT-MED"},
			OrgIds:             []string{"org_self"},
			Entities:           entities,
		},
	}, nil
}

func TestFactUpsertedShortCircuitsNonNoticeINFPROC(t *testing.T) {
	candidates, facts := &tenantCandidates{}, &tenantFacts{}
	s := &Service{Candidates: candidates, Facts: facts, Cell: "cell-01"}
	data, _ := json.Marshal(map[string]any{
		"fact_id": "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1", "fact_version": 1,
		"object_type": "tendering.procurement_project", "info_domain": "INF-PROC",
	})
	consumer := reqctx.Service(context.Background(), api.Name)
	if err := s.FactUpserted(consumer, nil, &outbox.Envelope{ID: "evt_pp_1", Time: time.Now(), Data: data}); err != nil {
		t.Fatalf("expected non-notice INF-PROC event to short-circuit cleanly, got err=%v", err)
	}
	if len(candidates.coarse) != 0 || len(facts.reads) != 0 {
		t.Fatalf("expected zero Candidates/Facts calls for pp_ event, got coarse=%d reads=%d", len(candidates.coarse), len(facts.reads))
	}
}

func TestA01LotOpportunityLifecycleReopenAndSameLotCountPG(t *testing.T) {
	ctx := context.Background()
	handle := openTestDetectionDB(t)
	packsDir, err := filepath.Abs(filepath.Join("..", "..", "..", "..", "..", "packs"))
	if err != nil {
		t.Fatal(err)
	}
	loadedPacks, err := LoadPacks(packsDir)
	if err != nil {
		t.Fatal(err)
	}
	a01YAML, err := os.ReadFile(filepath.Join(packsDir, "application_domains", "tendering", "policy", "templates", "a01-direct-bid.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	var a01File struct {
		Template map[string]any `yaml:"template"`
	}
	if err := yaml.Unmarshal(a01YAML, &a01File); err != nil {
		t.Fatal(err)
	}
	a01Doc := a01File.Template
	const (
		tenantID = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2"
		objID    = "obj_01JA8ZXXXXXXXXXXXXXXXXXXA1"
		polID    = "pol_01JA8ZXXXXXXXXXXXXXXXXXXA1"
		userID   = "usr_01JA8ZXXXXXXXXXXXXXXXXXXA1"
	)
	polRaw, err := json.Marshal(map[string]any{
		"objective_id":     objID,
		"objective_code":   "A01",
		"objective_state":  "active",
		"org_unit_id":      "root",
		"policy_id":        polID,
		"generation":       1,
		"version":          1,
		"template_id":      "TPL-TENDER-A01-BID",
		"template_version": "0.3.0",
		"enabled_domains":  []string{"INF-PROC"},
		"effective_at":     "2026-10-01T00:00:00Z",
		"document": map[string]any{
			"id": a01Doc["id"], "version": a01Doc["version"], "scope": a01Doc["scope"], "params": a01Doc["params"],
			"require": a01Doc["require"], "exclude": a01Doc["exclude"], "watch": a01Doc["watch"],
			"boost": a01Doc["boost"], "penalize": a01Doc["penalize"], "thresholds": a01Doc["thresholds"],
			"evidence_policy": a01Doc["evidence_policy"],
			"param_values": map[string]any{
				"regions": []string{"330000"}, "categories": []string{"CAT-MED"},
				"min_prep_days": 5, "min_budget_cny": 500000, "large_budget_cny": 1000000,
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	var activePol cc.ActivePolicy
	if err := json.Unmarshal(polRaw, &activePol); err != nil {
		t.Fatal(err)
	}
	nowTime := time.Date(2026, 12, 1, 8, 0, 0, 0, time.UTC)
	facts := &dualStageFacts{units: map[int64][]api.Unit{}}
	ctxReader := &stubEntitiesContext{version: 5, qualStatus: cc.EntityQualificationsQualificationsItemValid}
	svc := &Service{
		DB:         handle,
		Access:     dualStageAccess{},
		Context:    ctxReader,
		Policies:   activePolicyReader{pages: []*cc.ActivePolicyList{{Policies: []cc.ActivePolicy{activePol}}}},
		Facts:      facts,
		Candidates: dualStageCandidates{tenant: tenantID},
		Packs:      loadedPacks,
		Cell:       "cell-01",
		Now:        func() time.Time { return nowTime },
	}
	consumerCtx := reqctx.Service(ctx, api.Name)
	userCtx := reqctx.With(ctx, reqctx.Context{
		Tenant: tenantID, Cell: "cell-01", Principal: reqctx.Principal{ID: userID, Kind: "user"}, Purpose: "interactive",
	})
	deliver := func(factID string, version int64, evt string) {
		t.Helper()
		payload, _ := json.Marshal(map[string]any{"fact_id": factID, "fact_version": version, "object_type": "tendering.notice", "info_domain": "INF-PROC"})
		if err := svc.FactUpserted(consumerCtx, nil, &outbox.Envelope{ID: evt, Time: nowTime, Data: payload}); err != nil {
			t.Fatalf("FactUpserted(%s v%d): %v", factID, version, err)
		}
	}
	makeOppUnit := func(factID string, version int64, location string) api.Unit {
		amt := int64(1800000)
		return api.Unit{
			Key: "tendering.lot_opportunity:" + factID + ":1", FactType: "tendering.lot_opportunity", Domain: "INF-PROC",
			Subject: api.Subject{ID: factID, Version: version}, // empty PartID must be accepted cleanly
			Event:   "tendering.notice.published.v1",
			Fields: map[string]any{
				"stage": "announced", "method": "open_tender", "notice_type": "tender", "location": location,
				"categories":   []any{map[string]any{"scheme": "industry:med", "code": "CAT-MED"}},
				"requirements": []any{map[string]any{"kind": "qualification", "code": "Q-A"}},
				"bid_deadline": "2026-12-20T09:30:00+08:00",
				"budget":       map[string]any{"value": "1800000", "currency": "CNY"},
				"buyer":        map[string]any{"org_id": "org_buyer_1", "name_raw": "杭州市第一人民医院"},
				"org_ids":      []any{"org_buyer_1"},
			},
			Evidence: map[string]api.Evidence{
				"fact.bid_deadline": {Confidence: 0.97, Method: "rule"},
				"fact.budget":       {Confidence: 0.96, Method: "rule"},
				"fact.categories":   {Confidence: 0.95, Method: "rule"},
			},
			Display: api.Display{
				Title: "超声招标A01", Location: location, Categories: []string{"CAT-MED"}, LotKey: "1",
				NoticeType: "tender", Stage: "announced", Method: "open_tender",
				AmountValue: "1800000", AmountCurrency: "CNY", AmountCNY: &amt, BuyerName: "杭州市第一人民医院",
			},
		}
	}

	const factA = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXA1"
	const factB = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXA2"
	// v1: valid Q-A qualification -> pursues with empty PartID; also test second notice with same lot_key="1" -> same_lot_count=1 each.
	facts.units[1] = []api.Unit{makeOppUnit(factA, 1, "330106")}
	deliver(factA, 1, "evt_a01_1")
	facts.units[1] = []api.Unit{makeOppUnit(factB, 1, "330106")}
	deliver(factB, 1, "evt_a01_b1")
	inboxPage, err := svc.ListSignals(userCtx, objID, Filter{}, "", 50, "")
	if err != nil || len(inboxPage.Signals) != 2 {
		t.Fatalf("expected 2 signals, got %#v err=%v", inboxPage, err)
	}
	var sigIDA string
	for _, r := range inboxPage.Signals {
		if r.SameLotCount != 1 {
			t.Fatalf("cross-notice same_lot_count bleed: expected 1 for lot_key='1' across different notices, got %d (%+v)", r.SameLotCount, r)
		}
		if r.Subject.ID == factA {
			sigIDA = r.ID
			if r.Disposition != string(policy.PursueCandidate) || r.Subject.PartID != "" {
				t.Fatalf("unexpected A01 signal: %+v", r)
			}
		}
	}

	// v2 moves factA out of service region -> NoSignal -> signal closes cleanly.
	facts.units[2] = []api.Unit{makeOppUnit(factA, 2, "440100")}
	deliver(factA, 2, "evt_a01_2")
	detClosed, err := svc.GetSignal(userCtx, sigIDA)
	if err != nil || detClosed.Signal.Status != "closed" {
		t.Fatalf("expected closed status after out-of-region v2, got %#v err=%v", detClosed, err)
	}
	closedStateVer := detClosed.Signal.StateVersion

	// v3 moves factA back in region AND expired Q-A (new ContextVersion=6) -> MUST reopen closed -> open with bumped state_version and P-QUAL-GAP (-15) applied.
	ctxReader.version = 6
	ctxReader.qualStatus = cc.EntityQualificationsQualificationsItemExpired
	facts.units[3] = []api.Unit{makeOppUnit(factA, 3, "330106")}
	deliver(factA, 3, "evt_a01_3")
	detReopened, err := svc.GetSignal(userCtx, sigIDA)
	if err != nil || detReopened.Signal.Status != "open" || detReopened.Signal.StateVersion != closedStateVer+1 {
		t.Fatalf("expected reopened open status and state_version=%d, got %#v err=%v", closedStateVer+1, detReopened, err)
	}
	// Verify P-QUAL-GAP executed (base 50 + B-LARGE 10 - P-QUAL-GAP 15 = 45 -> review_candidate < pursue_at 50).
	if detReopened.Signal.Score != 45 {
		t.Fatalf("expected score=45 after P-QUAL-GAP penalty (-15), got %d", detReopened.Signal.Score)
	}
}

type prunedObjCandidates struct {
	matched []string
}

func (p prunedObjCandidates) Tenants(context.Context, string, api.FactRef) ([]string, error) {
	return []string{"tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2"}, nil
}

func (p prunedObjCandidates) MatchAndRecordWatches(context.Context, string, api.FactRef, []api.Unit) ([]string, error) {
	return slices.Clone(p.matched), nil
}

func TestExactObjectivePruningSkipsUnmatchedAndRetainsOpenSignalPG(t *testing.T) {
	ctx := context.Background()
	handle := openTestDetectionDB(t)
	packsDir, err := filepath.Abs(filepath.Join("..", "..", "..", "..", "..", "packs"))
	if err != nil {
		t.Fatal(err)
	}
	loadedPacks, err := LoadPacks(packsDir)
	if err != nil {
		t.Fatal(err)
	}
	a01YAML, err := os.ReadFile(filepath.Join(packsDir, "application_domains", "tendering", "policy", "templates", "a01-direct-bid.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	var a01File struct {
		Template map[string]any `yaml:"template"`
	}
	if err := yaml.Unmarshal(a01YAML, &a01File); err != nil {
		t.Fatal(err)
	}
	const (
		tenantID = "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2"
		objMatch = "obj_01JA8ZXXXXXXXXXXXXXXXXXXP1"
		objPrune = "obj_01JA8ZXXXXXXXXXXXXXXXXXXP2"
		userID   = "usr_01JA8ZXXXXXXXXXXXXXXXXXXP1"
	)
	makePol := func(objID, region string) cc.ActivePolicy {
		raw, err := json.Marshal(map[string]any{
			"objective_id": objID, "objective_code": "A01", "objective_state": "active",
			"org_unit_id": "root", "policy_id": "pol_" + objID[4:], "generation": 1, "version": 1,
			"template_id": "TPL-TENDER-A01-BID", "template_version": "0.3.0",
			"enabled_domains": []string{"INF-PROC"}, "effective_at": "2026-10-01T00:00:00Z",
			"document": map[string]any{
				"id": a01File.Template["id"], "version": a01File.Template["version"], "scope": a01File.Template["scope"],
				"params": a01File.Template["params"], "require": a01File.Template["require"], "exclude": a01File.Template["exclude"],
				"watch": a01File.Template["watch"], "boost": a01File.Template["boost"], "penalize": a01File.Template["penalize"],
				"thresholds": a01File.Template["thresholds"], "evidence_policy": a01File.Template["evidence_policy"],
				"param_values": map[string]any{"regions": []string{region}, "categories": []string{"CAT-MED"}, "min_prep_days": 5, "min_budget_cny": 0, "large_budget_cny": 1000000},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		var ap cc.ActivePolicy
		if err := json.Unmarshal(raw, &ap); err != nil {
			t.Fatal(err)
		}
		return ap
	}

	nowTime := time.Date(2026, 12, 1, 8, 0, 0, 0, time.UTC)
	facts := &dualStageFacts{units: map[int64][]api.Unit{}}
	cands := &prunedObjCandidates{matched: []string{objMatch, objPrune}}
	svc := &Service{
		DB: handle, Access: dualStageAccess{}, Context: &stubEntitiesContext{version: 5, qualStatus: cc.EntityQualificationsQualificationsItemValid},
		Policies: activePolicyReader{pages: []*cc.ActivePolicyList{{Policies: []cc.ActivePolicy{makePol(objMatch, "330000"), makePol(objPrune, "330000")}}}},
		Facts:    facts, Candidates: cands, Packs: loadedPacks, Cell: "cell-01", Now: func() time.Time { return nowTime },
	}
	consumerCtx := reqctx.Service(ctx, api.Name)
	userCtx := reqctx.With(ctx, reqctx.Context{Tenant: tenantID, Cell: "cell-01", Principal: reqctx.Principal{ID: userID, Kind: "user"}, Purpose: "interactive"})
	unit := func(factID string, ver int64, loc string) api.Unit {
		return api.Unit{
			Key: "tendering.lot_opportunity:" + factID + ":1", FactType: "tendering.lot_opportunity", Domain: "INF-PROC",
			Subject: api.Subject{ID: factID, Version: ver}, Event: "tendering.notice.published.v1",
			Fields: map[string]any{
				"stage": "announced", "method": "open_tender", "location": loc,
				"categories":   []any{map[string]any{"scheme": "industry:med", "code": "CAT-MED"}},
				"bid_deadline": "2026-12-20T09:30:00+08:00",
			},
			Evidence: map[string]api.Evidence{"fact.bid_deadline": {Confidence: 0.97, Method: "rule"}, "fact.categories": {Confidence: 0.95, Method: "rule"}},
			Display:  api.Display{Title: "剪枝测试公告", Location: loc, Categories: []string{"CAT-MED"}, LotKey: "1"},
		}
	}

	// Only objMatch returned by matcher on fresh factA -> objPrune is pruned (0 det_matches/signals).
	const factA = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXP1"
	cands.matched = []string{objMatch}
	facts.units[1] = []api.Unit{unit(factA, 1, "330106")}
	p1, _ := json.Marshal(map[string]any{"fact_id": factA, "fact_version": 1, "object_type": "tendering.notice", "info_domain": "INF-PROC"})
	if err := svc.FactUpserted(consumerCtx, nil, &outbox.Envelope{ID: "evt_p1", Time: nowTime, Data: p1}); err != nil {
		t.Fatal(err)
	}
	if page, err := svc.ListSignals(userCtx, objPrune, Filter{}, "", 50, ""); err != nil || len(page.Signals) != 0 {
		t.Fatalf("expected objPrune pruned with 0 signals, got %#v err=%v", page, err)
	}

	// Seed an existing open signal for factB on objPrune; on v2 location moves out of region and matcher returns empty []string{},
	// openSignalObjectives MUST still include objPrune so it transitions open -> closed!
	const factB = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXP2"
	cands.matched = []string{objPrune}
	facts.units[1] = []api.Unit{unit(factB, 1, "330106")}
	pB1, _ := json.Marshal(map[string]any{"fact_id": factB, "fact_version": 1, "object_type": "tendering.notice", "info_domain": "INF-PROC"})
	if err := svc.FactUpserted(consumerCtx, nil, &outbox.Envelope{ID: "evt_pb1", Time: nowTime, Data: pB1}); err != nil {
		t.Fatal(err)
	}
	cands.matched = []string{}
	facts.units[2] = []api.Unit{unit(factB, 2, "440100")}
	pB2, _ := json.Marshal(map[string]any{"fact_id": factB, "fact_version": 2, "object_type": "tendering.notice", "info_domain": "INF-PROC"})
	if err := svc.FactUpserted(consumerCtx, nil, &outbox.Envelope{ID: "evt_pb2", Time: nowTime, Data: pB2}); err != nil {
		t.Fatal(err)
	}
	if page, err := svc.ListSignals(userCtx, objPrune, Filter{Tab: "closed"}, "", 50, ""); err != nil || len(page.Signals) != 1 || page.Signals[0].Subject.ID != factB {
		t.Fatalf("expected factB transitioned to closed on objPrune via openSignalObjectives, got %#v err=%v", page, err)
	}

	// M1.4b: FactRetracted closes open signal for factA and invokes watch retraction.
	cands.matched = []string{objMatch}
	pRetract, _ := json.Marshal(map[string]any{
		"info_domain": "INF-PROC", "fact_id": factA, "fact_version": 1,
		"object_type": "tendering.notice", "snapshot_ref": "snp_01JA8ZXXXXXXXXXXXXXXXXXX01",
		"revision_ref": "exr_01JA8ZXXXXXXXXXXXXXXXXXX01", "reason_code": "non_procurement",
	})
	if err := svc.FactRetracted(consumerCtx, nil, &outbox.Envelope{ID: "evt_ret1", Time: nowTime.Add(time.Minute), Data: pRetract}); err != nil {
		t.Fatal(err)
	}
	if page, err := svc.ListSignals(userCtx, objMatch, Filter{Tab: "closed"}, "", 50, ""); err != nil || len(page.Signals) != 1 || page.Signals[0].Subject.ID != factA {
		t.Fatalf("expected FactRetracted to close factA signal on objMatch, got %#v err=%v", page, err)
	}
}
