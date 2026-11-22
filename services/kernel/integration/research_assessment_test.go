package integration

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-faster/jx"
	"github.com/jackc/pgx/v5"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/internal/testenv"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform"
	aiapi "github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
	"github.com/superailabs/miaoqia/services/subsystems/assessment"
	asmapi "github.com/superailabs/miaoqia/services/subsystems/assessment/api"
	"github.com/superailabs/miaoqia/services/subsystems/research"
	resapi "github.com/superailabs/miaoqia/services/subsystems/research/api"
)

type stubDecider func(context.Context, authz.Request) (bool, error)

func (f stubDecider) Check(ctx context.Context, req authz.Request) (bool, error) {
	return f(ctx, req)
}

type stubOwnerReads struct {
	factCalls     atomic.Int32
	unitCalls     atomic.Int32
	evidenceCalls atomic.Int32
	noticeID      string
	version       int64
	snapshotID    string
	evidenceID    string
	partID        string
	winnerName    string
}

func (s *stubOwnerReads) ReadFact(_ context.Context, req dataapi.FactRequest) (*dataapi.FactRead, error) {
	s.factCalls.Add(1)
	lotsRaw, _ := json.Marshal([]any{map[string]any{
		"lot_key": "1",
		"bid_results": []any{map[string]any{
			"id":        s.partID,
			"stage":     "award",
			"is_winner": true,
			"bidder": map[string]any{
				"name_raw": s.winnerName,
				"prov": map[string]any{
					"evidence_ref": s.evidenceID,
					"method":       "rule",
					"confidence":   1,
				},
			},
		}},
	}})
	return &dataapi.FactRead{
		Basis: req.Basis,
		Fact: dataapi.Fact{
			ID:      s.noticeID,
			Version: s.version,
			AdditionalProps: dataapi.FactAdditional{
				"notice_type":  jx.Raw(`"award"`),
				"snapshot_ref": jx.Raw(`"` + s.snapshotID + `"`),
				"lots":         jx.Raw(lotsRaw),
			},
		},
	}, nil
}

func (s *stubOwnerReads) ReadBidResultUnits(_ context.Context, req dataapi.FactRequest) (*dataapi.BidResultPage, error) {
	s.unitCalls.Add(1)
	return &dataapi.BidResultPage{
		Basis: req.Basis,
		Items: []dataapi.BidResultPageItemsItem{{
			Key:      "tendering.bid_result:" + s.noticeID + ":" + s.partID,
			FactType: "tendering.bid_result",
			Domain:   "INF-PROC",
			Event:    "tendering.result.published.v1",
			Subject:  dataapi.BidResultPageItemsItemSubject{ID: s.noticeID, Version: s.version, PartID: s.partID},
			Fields: dataapi.BidResultPageItemsItemFields{
				ResultType: dataapi.BidResultPageItemsItemFieldsResultTypeAwarded,
				Winner:     dataapi.BidResultPageItemsItemFieldsWinner{NameRaw: s.winnerName},
				Candidates: []dataapi.BidResultPageItemsItemFieldsCandidatesItem{},
			},
			ItemRefs: []dataapi.BidResultPageItemsItemItemRefsItem{{Name: "fact", ID: s.noticeID, Version: s.version, Domain: "INF-PROC"}},
			Display:  dataapi.BidResultPageItemsItemDisplay{Title: "测试中标公告", WinnerName: s.winnerName, LotKey: "1"},
		}},
	}, nil
}

func (s *stubOwnerReads) ReadEvidence(_ context.Context, req dataapi.EvidenceRequest) (*dataapi.EvidenceRead, error) {
	s.evidenceCalls.Add(1)
	return &dataapi.EvidenceRead{
		Kind: dataapi.EvidenceReadKindDoc,
		Evidence: dataapi.EvidenceReadEvidence{
			ID:           req.EvidenceRef,
			SnapshotRef:  s.snapshotID,
			SourceID:     "official-qzygjy",
			SourceKey:    "NOTICE-1",
			ObservedAt:   time.Date(2026, 11, 20, 8, 0, 0, 0, time.UTC),
			DisplayLevel: dataapi.EvidenceReadEvidenceDisplayLevelExcerpt,
			Locator:      dataapi.NewNilEvidenceReadEvidenceLocator(dataapi.EvidenceReadEvidenceLocator{Block: 2}),
			Snippet:      dataapi.NewNilString(s.winnerName),
			Context:      dataapi.NilString{Null: true},
		},
	}, nil
}

type stubWinnerHistory struct {
	calls atomic.Int32
}

func (s *stubWinnerHistory) SummarizeWinner(_ context.Context, winnerName string) (*resapi.WinnerHistorySummary, error) {
	s.calls.Add(1)
	return &resapi.WinnerHistorySummary{
		WinnerName:          winnerName,
		USCC:                "91130000104365226A",
		AwardCount:          4,
		RecentAwardCount90d: 2,
		TotalAwardAmountCNY: "12500000",
		RecentNoticeIDs:     []string{"ntc_01HAAAAAAAAAAAAAAAAAAAAAAA"},
		SourceCoverage:      resapi.WinnerHistoryCoveragePublic,
	}, nil
}

type stubOverrideApprover struct {
	calls atomic.Int32
}

func (s *stubOverrideApprover) RequestHardGateOverride(_ context.Context, _ asmapi.OverrideApprovalRequest, _ string) (string, error) {
	s.calls.Add(1)
	return ids.New("apr"), nil
}

func openMigratedModuleDB(t *testing.T, mod runtime.Module) *db.DB {
	t.Helper()
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	appCfg, err := pgx.ParseConfig(d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	if err := db.Migrate(ctx, d.OwnerDSN, appCfg.User, mod.Migrations); err != nil {
		t.Fatal(err)
	}
	handle, err := db.Open(ctx, d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(handle.Close)
	return handle
}

func TestResearchA02VerticalLoopMeteringReuseAndRLS(t *testing.T) {
	ctx := context.Background()
	aipDB := openMigratedModuleDB(t, aiplatform.Module())
	resDB := openMigratedModuleDB(t, research.Module())

	// Spin up real aiplatform gateway backed by mock OpenAI vendor + real PG aip_invocations metering.
	var vendorFail atomic.Int32
	vendorSrv := openAIStubServer(t, &vendorFail, `{"recommendation":"verify_contract_role"}`, 140, 20)
	catalogPath := filepath.Join(t.TempDir(), "catalog.yaml")
	catalogYAML := `endpoints:
  - id: deepseek-primary
    provider: deepseek
    model: deepseek-chat
    version: "2026-11"
    capabilities: [generate]
    region: cn
    tier: 0
    billing: token
    input_price_per_1k: 1000
    output_price_per_1k: 2000
    max_input_tokens: 32000
    request_overhead_tokens: 2048
    timeout: 10s
    no_training_on_customer: true
`
	if err := os.WriteFile(catalogPath, []byte(catalogYAML), 0600); err != nil {
		t.Fatal(err)
	}
	aipCfg := map[string]string{
		"MODEL_CATALOG":     catalogPath,
		"DEEPSEEK_API_KEY":  "test-key",
		"DEEPSEEK_BASE_URL": vendorSrv.URL,
	}
	bindings := runtime.NewBindings()
	aipEnv := &runtime.Env{
		DataScope: "platform",
		Role:      "api",
		DB:        aipDB,
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		Bindings:  bindings,
		Config:    func(k string) string { return aipCfg[k] },
	}
	if err := aiplatform.Module().Start(ctx, aipEnv); err != nil {
		t.Fatalf("aiplatform Start failed: %v", err)
	}
	aiGW, ok := runtime.Lookup[aiapi.Gateway](bindings, aiapi.GatewayBinding)
	if !ok || aiGW == nil {
		t.Fatal("missing ai-platform.Gateway binding")
	}

	tenantA := "tnt_01HAAAAAAAAAAAAAAAAAAAAAA1"
	tenantB := "tnt_01HAAAAAAAAAAAAAAAAAAAAAA2"
	ctxA := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantA,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst_a", Kind: "user"},
	})
	ctxB := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantB,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst_b", Kind: "user"},
	})

	reads := &stubOwnerReads{
		noticeID:   "ntc_01HAAAAAAAAAAAAAAAAAAAAAA1",
		version:    2,
		snapshotID: "snp_01HAAAAAAAAAAAAAAAAAAAAAA1",
		evidenceID: "ev_01HAAAAAAAAAAAAAAAAAAAAAA1",
		partID:     "bdr_01HAAAAAAAAAAAAAAAAAAAAAA1",
		winnerName: "新兴铸管股份有限公司",
	}
	history := &stubWinnerHistory{}
	decider := stubDecider(func(_ context.Context, req authz.Request) (bool, error) {
		return req.Relation == "can_start_research" && req.Object == "org_unit:root", nil
	})
	model := research.A02Model{
		Gateway:   aiGW,
		Authorize: func(context.Context, research.A02ModelUse) error { return nil },
	}

	svc, err := research.NewCaseService(resDB, reads, decider, model, history)
	if err != nil {
		t.Fatalf("NewCaseService failed: %v", err)
	}

	// 1. Fresh A02 case with governed model + winner history + persistent PG metering.
	created, err := svc.CreateOrReuseA02Case(ctxA, resapi.CreateA02CaseRequest{
		OrgUnitID: "root",
		Notice:    resapi.NoticeVersion{ID: reads.noticeID, Version: reads.version},
		UseModel:  true,
	})
	if err != nil {
		t.Fatalf("CreateOrReuseA02Case failed: %v", err)
	}
	if !strings.HasPrefix(created.ID, "rsc_") || created.Reused || created.Status != "completed" {
		t.Fatalf("unexpected created case metadata: id=%q reused=%v status=%q", created.ID, created.Reused, created.Status)
	}
	if len(created.Report.Facts) != 1 || created.Report.Facts[0].WinnerName != reads.winnerName {
		t.Fatalf("unexpected facts: %+v", created.Report.Facts)
	}
	if created.Report.ModelCallsUsed != 1 || created.Report.InvocationID == "" ||
		!slices.Equal(created.Report.Recommendations, []resapi.A02Recommendation{resapi.VerifyPrimeRole}) {
		t.Fatalf("unexpected governed model output: calls=%d inv=%q recs=%v",
			created.Report.ModelCallsUsed, created.Report.InvocationID, created.Report.Recommendations)
	}
	if len(created.WinnerHistory) != 1 || created.WinnerHistory[0].AwardCount != 4 ||
		created.WinnerHistory[0].SourceCoverage != resapi.WinnerHistoryCoveragePublic {
		t.Fatalf("unexpected winner history: %+v", created.WinnerHistory)
	}
	// prime_contractor and supply_window MUST stay explicitly in Unknowns (never fabricated!).
	unknownTopics := make([]string, 0, len(created.Report.Unknowns))
	for _, u := range created.Report.Unknowns {
		unknownTopics = append(unknownTopics, u.Topic)
	}
	if !slices.Contains(unknownTopics, "prime_contractor") || !slices.Contains(unknownTopics, "supply_window") {
		t.Fatalf("expected prime_contractor and supply_window in Unknowns, got %v", unknownTopics)
	}

	// Verify real PG metering row exists in aip_invocations for this governed model call.
	var invStatus, invTenant string
	if err := aipDB.Pool.QueryRow(ctx, `SELECT status, tenant_id FROM aip_invocations WHERE id = $1`,
		created.Report.InvocationID).Scan(&invStatus, &invTenant); err != nil {
		t.Fatalf("expected aip_invocations row for %s: %v", created.Report.InvocationID, err)
	}
	if invStatus != "ok" || invTenant != tenantA {
		t.Fatalf("unexpected aip_invocations row: status=%q tenant=%q", invStatus, invTenant)
	}

	// 2. Same-tenant + same-org-unit + pinned-version reuse: ZERO additional reads, history, or model calls.
	prevFacts, prevUnits, prevEv, prevHist := reads.factCalls.Load(), reads.unitCalls.Load(), reads.evidenceCalls.Load(), history.calls.Load()
	reused, err := svc.CreateOrReuseA02Case(ctxA, resapi.CreateA02CaseRequest{
		OrgUnitID: "root",
		Notice:    resapi.NoticeVersion{ID: reads.noticeID, Version: reads.version},
		UseModel:  true,
	})
	if err != nil {
		t.Fatalf("reuse CreateOrReuseA02Case failed: %v", err)
	}
	if !reused.Reused || reused.ID != created.ID {
		t.Fatalf("expected reused=true with id=%q, got reused=%v id=%q", created.ID, reused.Reused, reused.ID)
	}
	if reads.factCalls.Load() != prevFacts || reads.unitCalls.Load() != prevUnits ||
		reads.evidenceCalls.Load() != prevEv || history.calls.Load() != prevHist {
		t.Fatal("reuse unexpectedly re-invoked owner reads or winner history")
	}
	var aipCount int
	if err := aipDB.Pool.QueryRow(ctx, `SELECT count(*) FROM aip_invocations`).Scan(&aipCount); err != nil {
		t.Fatal(err)
	}
	if aipCount != 1 {
		t.Fatalf("reuse unexpectedly triggered extra model call: aip_invocations count=%d, want 1", aipCount)
	}

	// 3. Cross-tenant RLS isolation: Tenant B cannot read or list Tenant A's case.
	if _, err := svc.GetCase(ctxB, created.ID); !errors.Is(err, resapi.ErrCaseNotFound) {
		t.Fatalf("Tenant B GetCase = %v, want ErrCaseNotFound", err)
	}
	listB, err := svc.ListCases(ctxB, 50)
	if err != nil || len(listB) != 0 {
		t.Fatalf("Tenant B ListCases = %d items, err=%v; want 0", len(listB), err)
	}
	if err := resDB.Tx(ctxB, func(tx pgx.Tx) error {
		var cCount, rCount int
		if err := tx.QueryRow(ctxB, `SELECT count(*) FROM res_cases`).Scan(&cCount); err != nil {
			return err
		}
		if err := tx.QueryRow(ctxB, `SELECT count(*) FROM res_reports`).Scan(&rCount); err != nil {
			return err
		}
		if cCount != 0 || rCount != 0 {
			t.Fatalf("RLS leaked rows to Tenant B: res_cases=%d res_reports=%d", cCount, rCount)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}

	// 4. Append-only protection: res_app cannot UPDATE/DELETE/TRUNCATE res_reports or DELETE/TRUNCATE res_cases.
	for _, stmt := range []string{
		`UPDATE res_reports SET model_name = 'tampered'`,
		`DELETE FROM res_reports`,
		`TRUNCATE res_reports`,
		`DELETE FROM res_cases`,
		`TRUNCATE res_cases`,
	} {
		err := resDB.Tx(ctxA, func(tx pgx.Tx) error {
			_, execErr := tx.Exec(ctxA, stmt)
			return execErr
		})
		if err == nil {
			t.Fatalf("res_app unexpectedly succeeded: %s", stmt)
		}
	}

	// 5. Same-tenant unauthorized org_unit denial on Create/Get/List.
	ctxDenied := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantA,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_no_perm", Kind: "user"},
	})
	restrictedDecider := stubDecider(func(_ context.Context, req authz.Request) (bool, error) {
		return req.Subject == "user:usr_analyst_a" && req.Relation == "can_start_research" && req.Object == "org_unit:root", nil
	})
	restrictedSvc, err := research.NewCaseService(resDB, reads, restrictedDecider, model, history)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := restrictedSvc.CreateOrReuseA02Case(ctxDenied, resapi.CreateA02CaseRequest{
		OrgUnitID: "root",
		Notice:    resapi.NoticeVersion{ID: reads.noticeID, Version: reads.version},
	}); !errors.Is(err, resapi.ErrA02AccessDenied) {
		t.Fatalf("unauthorized CreateOrReuseA02Case = %v, want ErrA02AccessDenied", err)
	}
	if _, err := restrictedSvc.GetCase(ctxDenied, created.ID); !errors.Is(err, resapi.ErrA02AccessDenied) {
		t.Fatalf("unauthorized GetCase = %v, want ErrA02AccessDenied", err)
	}
	deniedList, err := restrictedSvc.ListCases(ctxDenied, 50)
	if err != nil || len(deniedList) != 0 {
		t.Fatalf("unauthorized ListCases = %d items, err=%v; want 0", len(deniedList), err)
	}

	// 6. Failed model run (InvocationID == "") is NOT cached as reusable when UseModel=true is retried.
	noticeV3 := resapi.NoticeVersion{ID: "ntc_01HAAAAAAAAAAAAAAAAAAAAAA3", Version: 3}
	readsV3 := &stubOwnerReads{
		noticeID:   noticeV3.ID,
		version:    noticeV3.Version,
		snapshotID: "snp_01HAAAAAAAAAAAAAAAAAAAAAA3",
		evidenceID: "ev_01HAAAAAAAAAAAAAAAAAAAAAA3",
		partID:     "bdr_01HAAAAAAAAAAAAAAAAAAAAAA3",
		winnerName: "新兴铸管股份有限公司",
	}
	svcV3, err := research.NewCaseService(resDB, readsV3, decider, model, history)
	if err != nil {
		t.Fatal(err)
	}
	vendorFail.Store(http.StatusServiceUnavailable)
	failedRun, err := svcV3.CreateOrReuseA02Case(ctxA, resapi.CreateA02CaseRequest{
		OrgUnitID: "root",
		Notice:    noticeV3,
		UseModel:  true,
	})
	if err != nil {
		t.Fatalf("initial failed-model run failed unexpectedly: %v", err)
	}
	if failedRun.Report.InvocationID != "" || failedRun.Status != "partial" {
		t.Fatalf("expected partial run with empty InvocationID, got inv=%q status=%q", failedRun.Report.InvocationID, failedRun.Status)
	}
	// Vendor recovers -> next UseModel=true call MUST NOT reuse failedRun and MUST succeed with InvocationID != "".
	vendorFail.Store(0)
	retried, err := svcV3.CreateOrReuseA02Case(ctxA, resapi.CreateA02CaseRequest{
		OrgUnitID: "root",
		Notice:    noticeV3,
		UseModel:  true,
	})
	if err != nil {
		t.Fatalf("retry after vendor recovery failed: %v", err)
	}
	if retried.Reused || retried.ID != failedRun.ID || retried.Report.InvocationID == "" || retried.Status != "completed" {
		t.Fatalf("expected fresh version-2 success on same case_id, got reused=%v id=%q inv=%q status=%q",
			retried.Reused, retried.ID, retried.Report.InvocationID, retried.Status)
	}

	// 7. Additive HTTP routes smoke check.
	bindings.Provide(resapi.CaseServiceBinding, resapi.LocalCaseService(svc))
	mux := http.NewServeMux()
	research.Module().Routes(&runtime.Env{Bindings: bindings}, mux, http.NewServeMux())
	req := httptest.NewRequest(http.MethodGet, "/v1/research/cases/"+created.ID, nil).WithContext(ctxA)
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("GET /v1/research/cases/{id} = %d %s", rec.Code, rec.Body.String())
	}
}

func TestAssessmentTenderSupplyLoopOverrideAndRLS(t *testing.T) {
	ctx := context.Background()
	asmDB := openMigratedModuleDB(t, assessment.Module())

	tenantA := "tnt_01HBBBBBBBBBBBBBBBBBBBBBB1"
	tenantB := "tnt_01HBBBBBBBBBBBBBBBBBBBBBB2"
	ctxA := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantA,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_dm_a", Kind: "user"},
	})
	ctxB := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantB,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_dm_b", Kind: "user"},
	})

	decider := stubDecider(func(_ context.Context, req authz.Request) (bool, error) {
		return req.Subject != "user:usr_denied_a" && req.Relation == "can_start_research" && req.Object == "org_unit:root", nil
	})
	approver := &stubOverrideApprover{}

	svc, err := assessment.NewService(asmDB, decider, approver)
	if err != nil {
		t.Fatalf("NewService failed: %v", err)
	}
	svcNoApprover, err := assessment.NewService(asmDB, decider, nil)
	if err != nil {
		t.Fatalf("NewService(nil approver) failed: %v", err)
	}

	// 1. Passing hard gates linked to a research_case_id -> pursue recommendation + recorded decision.
	amt := int64(3186000)
	awards := int64(4)
	caseID := ids.New("rsc")
	passedAsm, err := svc.CreateAssessment(ctxA, asmapi.CreateAssessmentRequest{
		OrgUnitID:      "root",
		SubjectID:      "pp_01HAAAAAAAAAAAAAAAAAAAAAAA",
		ResearchCaseID: caseID,
		Inputs: asmapi.SupplyInputs{
			WinnerOrgID:      "org_01HWINNERAAAAAAAAAAAAAAAAA",
			WinnerName:       "新兴铸管股份有限公司",
			SelfOrgIDs:       []string{"org_01HSELFAAAAAAAAAAAAAAAAAAA"},
			BlockedOrgIDs:    []string{},
			FactCategories:   []string{"pipes"},
			TargetCategories: []string{"pipes"},
			FactRegion:       "330881",
			TargetRegions:    []string{"330000"},
			AmountCNY:        &amt,
			AmountCurrency:   "CNY",
			LargeAmountCNY:   1000000,
			WinnerAwardCount: &awards,
		},
	})
	if err != nil {
		t.Fatalf("CreateAssessment failed: %v", err)
	}
	if !strings.HasPrefix(passedAsm.ID, "asm_") || passedAsm.ResearchCaseID != caseID ||
		passedAsm.HardGateStatus != "pass" || passedAsm.Recommendation != "pursue" || passedAsm.Status != "open" {
		t.Fatalf("unexpected passed assessment: %+v", passedAsm)
	}
	for _, wantUnknown := range []string{"competitor_brand", "contact_window", "payment_risk"} {
		if !slices.Contains(passedAsm.UnknownDimensions, wantUnknown) {
			t.Fatalf("expected %q in UnknownDimensions, got %v", wantUnknown, passedAsm.UnknownDimensions)
		}
	}

	decOK, err := svc.RecordDecision(ctxA, asmapi.RecordDecisionRequest{
		AssessmentID: passedAsm.ID,
		Action:       "pursue",
		Rationale:    "硬门槛全通过，品类区域规模匹配，进入供货跟进",
	})
	if err != nil {
		t.Fatalf("RecordDecision(pursue) failed: %v", err)
	}
	if !strings.HasPrefix(decOK.ID, "dec_") || decOK.OverridesFailedGate || decOK.State != "recorded" {
		t.Fatalf("unexpected recorded decision: %+v", decOK)
	}
	gotPassed, err := svc.GetAssessment(ctxA, passedAsm.ID)
	if err != nil || gotPassed.Status != "decided" || len(gotPassed.Decisions) != 1 {
		t.Fatalf("GetAssessment after decision: err=%v status=%q decisions=%d", err, gotPassed.Status, len(gotPassed.Decisions))
	}

	// 2. Failed hard gate (winner_not_blocked: fail) -> drop recommendation; override pursue NEVER directly "recorded"!
	failedAsm, err := svc.CreateAssessment(ctxA, asmapi.CreateAssessmentRequest{
		OrgUnitID: "root",
		SubjectID: "pp_01HBLOCKEDAAAAAAAAAAAAAAAA",
		Inputs: asmapi.SupplyInputs{
			WinnerOrgID:   "org_01HBLOCKEDAAAAAAAAAAAAAAAA",
			WinnerName:    "禁合作施工单位",
			SelfOrgIDs:    []string{},
			BlockedOrgIDs: []string{"org_01HBLOCKEDAAAAAAAAAAAAAAAA"},
		},
	})
	if err != nil {
		t.Fatalf("CreateAssessment(failed gate) failed: %v", err)
	}
	if failedAsm.HardGateStatus != "fail" || failedAsm.Recommendation != "drop" {
		t.Fatalf("expected fail/drop, got %q/%q", failedAsm.HardGateStatus, failedAsm.Recommendation)
	}

	// Missing rationale must fail validation.
	if _, err := svc.RecordDecision(ctxA, asmapi.RecordDecisionRequest{
		AssessmentID: failedAsm.ID,
		Action:       "pursue",
		Rationale:    "   ",
	}); !errors.Is(err, asmapi.ErrInvalidRequest) {
		t.Fatalf("expected ErrInvalidRequest for blank rationale, got %v", err)
	}

	// Override without approval request -> draft (NEVER recorded!).
	decDraft, err := svc.RecordDecision(ctxA, asmapi.RecordDecisionRequest{
		AssessmentID:    failedAsm.ID,
		Action:          "pursue",
		Rationale:       "例外申请草案：历史纠纷已和解待复核",
		RequestApproval: false,
	})
	if err != nil {
		t.Fatalf("RecordDecision(override draft) failed: %v", err)
	}
	if !decDraft.OverridesFailedGate || decDraft.State != "draft" || decDraft.ApprovalID != "" {
		t.Fatalf("expected override draft, got %+v", decDraft)
	}

	// Override with RequestApproval=true when approver is nil MUST fail closed with ErrOverrideApprovalUnavailable!
	if _, err := svcNoApprover.RecordDecision(ctxA, asmapi.RecordDecisionRequest{
		AssessmentID:    failedAsm.ID,
		Action:          "pursue",
		Rationale:       "审批端口未接入时必须失败闭合",
		RequestApproval: true,
	}); !errors.Is(err, asmapi.ErrOverrideApprovalUnavailable) {
		t.Fatalf("expected ErrOverrideApprovalUnavailable when approver==nil, got %v", err)
	}

	// Override with approval request and wired OverrideApprover -> pending_approval with apr_... (NEVER recorded!).
	decPending, err := svc.RecordDecision(ctxA, asmapi.RecordDecisionRequest{
		AssessmentID:    failedAsm.ID,
		Action:          "pursue",
		Rationale:       "提交审批：例外推进禁合作名单主体",
		RequestApproval: true,
	})
	if err != nil {
		t.Fatalf("RecordDecision(override pending_approval) failed: %v", err)
	}
	if !decPending.OverridesFailedGate || decPending.State != "pending_approval" ||
		!strings.HasPrefix(decPending.ApprovalID, "apr_") || approver.calls.Load() != 1 {
		t.Fatalf("expected override pending_approval with apr_, got %+v (approver calls=%d)", decPending, approver.calls.Load())
	}
	gotFailed, err := svc.GetAssessment(ctxA, failedAsm.ID)
	if err != nil || gotFailed.Status != "open" || len(gotFailed.Decisions) != 2 {
		t.Fatalf("failed-gate assessment should remain open until approved: err=%v status=%q decisions=%d",
			err, gotFailed.Status, len(gotFailed.Decisions))
	}

	// Same-tenant user lacking can_start_research on org_unit:root is denied on Create/Get/List/RecordDecision.
	ctxDeniedA := reqctx.With(ctx, reqctx.Context{
		Tenant:    tenantA,
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_denied_a", Kind: "user"},
	})
	if _, err := svc.CreateAssessment(ctxDeniedA, asmapi.CreateAssessmentRequest{
		OrgUnitID: "root",
		SubjectID: "pp_01HDENIEDAAAAAAAAAAAAAAAAA",
	}); !errors.Is(err, asmapi.ErrAccessDenied) {
		t.Fatalf("unauthorized CreateAssessment = %v, want ErrAccessDenied", err)
	}
	if _, err := svc.GetAssessment(ctxDeniedA, passedAsm.ID); !errors.Is(err, asmapi.ErrAccessDenied) {
		t.Fatalf("unauthorized GetAssessment = %v, want ErrAccessDenied", err)
	}
	deniedAsmList, err := svc.ListAssessments(ctxDeniedA, 50)
	if err != nil || len(deniedAsmList) != 0 {
		t.Fatalf("unauthorized ListAssessments = %d items, err=%v; want 0", len(deniedAsmList), err)
	}
	if _, err := svc.RecordDecision(ctxDeniedA, asmapi.RecordDecisionRequest{
		AssessmentID: failedAsm.ID,
		Action:       "drop",
		Rationale:    "unauthorized attempt",
	}); !errors.Is(err, asmapi.ErrAccessDenied) {
		t.Fatalf("unauthorized RecordDecision = %v, want ErrAccessDenied", err)
	}

	// 3. Cross-tenant RLS isolation on asm_assessments and asm_decisions.
	if _, err := svc.GetAssessment(ctxB, passedAsm.ID); !errors.Is(err, asmapi.ErrNotFound) {
		t.Fatalf("Tenant B GetAssessment = %v, want ErrNotFound", err)
	}
	listB, err := svc.ListAssessments(ctxB, 50)
	if err != nil || len(listB) != 0 {
		t.Fatalf("Tenant B ListAssessments = %d items, err=%v; want 0", len(listB), err)
	}
	if _, err := svc.RecordDecision(ctxB, asmapi.RecordDecisionRequest{
		AssessmentID: passedAsm.ID,
		Action:       "drop",
		Rationale:    "cross tenant attempt",
	}); !errors.Is(err, asmapi.ErrNotFound) {
		t.Fatalf("Tenant B RecordDecision = %v, want ErrNotFound", err)
	}
	if err := asmDB.Tx(ctxB, func(tx pgx.Tx) error {
		var aCount, dCount int
		if err := tx.QueryRow(ctxB, `SELECT count(*) FROM asm_assessments`).Scan(&aCount); err != nil {
			return err
		}
		if err := tx.QueryRow(ctxB, `SELECT count(*) FROM asm_decisions`).Scan(&dCount); err != nil {
			return err
		}
		if aCount != 0 || dCount != 0 {
			t.Fatalf("RLS leaked rows to Tenant B: asm_assessments=%d asm_decisions=%d", aCount, dCount)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}

	// 4. Append-only protection: asm_app cannot UPDATE/DELETE/TRUNCATE asm_decisions or DELETE/TRUNCATE asm_assessments.
	for _, stmt := range []string{
		`UPDATE asm_decisions SET state = 'recorded'`,
		`DELETE FROM asm_decisions`,
		`TRUNCATE asm_decisions`,
		`DELETE FROM asm_assessments`,
		`TRUNCATE asm_assessments`,
	} {
		err := asmDB.Tx(ctxA, func(tx pgx.Tx) error {
			_, execErr := tx.Exec(ctxA, stmt)
			return execErr
		})
		if err == nil {
			t.Fatalf("asm_app unexpectedly succeeded: %s", stmt)
		}
	}
}
