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
	"strings"
	"sync/atomic"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/internal/testenv"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
)

func openAIStubServer(t *testing.T, failStatus *atomic.Int32, content string, promptTokens, completionTokens int) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/responses" && r.URL.Path != "/chat/completions" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if status := failStatus.Load(); status != 0 {
			w.WriteHeader(int(status))
			_, _ = w.Write([]byte(`{"error":{"message":"upstream unavailable","type":"server_error"}}`))
			return
		}
		var resp map[string]any
		if r.URL.Path == "/responses" {
			resp = map[string]any{
				"status": "completed",
				"output": []map[string]any{
					{
						"type": "message",
						"role": "assistant",
						"content": []map[string]any{
							{"type": "output_text", "text": content},
						},
					},
				},
				"usage": map[string]any{
					"input_tokens":  promptTokens,
					"output_tokens": completionTokens,
					"total_tokens":  promptTokens + completionTokens,
				},
			}
		} else {
			resp = map[string]any{
				"choices": []map[string]any{
					{
						"index":         0,
						"message":       map[string]any{"role": "assistant", "content": content},
						"finish_reason": "stop",
					},
				},
				"usage": map[string]any{
					"prompt_tokens":     promptTokens,
					"completion_tokens": completionTokens,
					"total_tokens":      promptTokens + completionTokens,
				},
			}
		}
		_ = json.NewEncoder(w).Encode(resp)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func setupAIPlatformDB(t *testing.T) (*db.DB, string) {
	t.Helper()
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	appCfg, err := pgx.ParseConfig(d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	mod := aiplatform.Module()
	if err := db.Migrate(ctx, d.OwnerDSN, appCfg.User, mod.Migrations); err != nil {
		t.Fatal(err)
	}
	handle, err := db.Open(ctx, d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(handle.Close)
	return handle, appCfg.User
}

func TestAIPlatformMigrationAppendOnly(t *testing.T) {
	handle, _ := setupAIPlatformDB(t)
	ctx := context.Background()

	// Seed one valid invocation row using app role INSERT (which must succeed).
	_, err := handle.Pool.Exec(ctx, `
		INSERT INTO aip_invocations (
			id, call_id, occurred_at, tenant_id, principal_id, purpose,
			task, prompt_ref, capability, classification,
			endpoint, provider, model, model_version, attempt, input_hash,
			billing_unit, input_tokens, output_tokens, requests,
			cost_micro_yuan, cost_unknown, latency_ms,
			status, outcome, error_code
		) VALUES (
			'inv_append_test', 'call_append_test', now(), 'tnt_1', 'usr_1', 'interactive',
			'evidence.enrich', 'evidence@1', 'generate', 'public',
			'deepseek-primary', 'deepseek', 'deepseek-chat', 'v1', 1, 'deadbeef',
			'token', 10, 5, 1,
			15, false, 12,
			'ok', '', ''
		)`)
	if err != nil {
		t.Fatalf("app role INSERT failed: %v", err)
	}

	// Negative test: app role must NOT be able to UPDATE, DELETE, or TRUNCATE aip_invocations.
	for _, stmt := range []string{
		`UPDATE aip_invocations SET status = 'failed' WHERE id = 'inv_append_test'`,
		`DELETE FROM aip_invocations WHERE id = 'inv_append_test'`,
		`TRUNCATE aip_invocations`,
	} {
		if _, err := handle.Pool.Exec(ctx, stmt); err == nil {
			t.Fatalf("app role unexpectedly succeeded: %s", stmt)
		}
	}
}

func TestAIPlatformModuleMeteringAndFallback(t *testing.T) {
	handle, _ := setupAIPlatformDB(t)
	ctx := context.Background()

	const (
		sentinelInstruction = "SENTINEL_SECRET_INSTRUCTION_DO_NOT_PERSIST_9911"
		sentinelInput       = "SENTINEL_RAW_NOTICE_BODY_DO_NOT_PERSIST_8822"
		sentinelOutput      = "SENTINEL_MODEL_OUTPUT_DO_NOT_PERSIST_7733"
	)

	var primaryFail, backupFail atomic.Int32
	primarySrv := openAIStubServer(t, &primaryFail, `{"summary":"`+sentinelOutput+`"}`, 150, 50)
	backupSrv := openAIStubServer(t, &backupFail, `{"summary":"backup-ok"}`, 200, 100)

	catalogPath := filepath.Join(t.TempDir(), "model-catalog.yaml")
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
  - id: doubao-backup
    provider: doubao
    model: doubao-seed-1-6
    version: "2026-11"
    capabilities: [generate]
    region: cn
    tier: 1
    billing: token
    input_price_per_1k: 2000
    output_price_per_1k: 4000
    max_input_tokens: 32000
    request_overhead_tokens: 2048
    timeout: 10s
    no_training_on_customer: true
`
	if err := os.WriteFile(catalogPath, []byte(catalogYAML), 0600); err != nil {
		t.Fatal(err)
	}

	cfg := map[string]string{
		"MODEL_CATALOG":     catalogPath,
		"DEEPSEEK_API_KEY":  "test-deepseek-key",
		"DEEPSEEK_BASE_URL": primarySrv.URL,
		"DOUBAO_API_KEY":    "test-doubao-key",
		"DOUBAO_BASE_URL":   backupSrv.URL,
	}
	env := &runtime.Env{
		DataScope: "platform",
		Role:      "api",
		DB:        handle,
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		Bindings:  runtime.NewBindings(),
		Config:    func(k string) string { return cfg[k] },
	}
	if err := aiplatform.Module().Start(ctx, env); err != nil {
		t.Fatalf("aiplatform Start failed: %v", err)
	}
	gw, ok := runtime.Lookup[api.Gateway](env.Bindings, api.GatewayBinding)
	if !ok || gw == nil {
		t.Fatal("missing ai-platform.Gateway binding")
	}

	reqCtx := reqctx.With(ctx, reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst", Kind: "user"},
	})
	schema := json.RawMessage(`{"type":"object","required":["summary"],"properties":{"summary":{"type":"string"}},"additionalProperties":false}`)

	// 1. Successful Generate call persists exact metering row and ZERO raw prompt/input/output text.
	res, err := gw.Generate(reqCtx, api.GenerateRequest{
		Call: api.Call{
			Task:           "research.summary",
			Classification: api.Public,
			Budget: api.Budget{
				MaxInputTokens:   8000,
				MaxOutputTokens:  500,
				MaxCostMicroYuan: 50000,
			},
		},
		PromptRef:    "research.summary@1",
		Instructions: sentinelInstruction,
		Inputs:       []api.Input{{Name: "notice", Content: sentinelInput}},
		OutputSchema: schema,
	})
	if err != nil {
		t.Fatalf("Generate failed: %v", err)
	}

	type invRow struct {
		ID             string
		CallID         string
		TenantID       string
		PrincipalID    string
		Purpose        string
		Task           string
		PromptRef      string
		Capability     string
		Classification string
		Endpoint       string
		Provider       string
		Model          string
		ModelVersion   string
		Attempt        int
		InputHash      string
		BillingUnit    string
		InputTokens    int
		OutputTokens   int
		Requests       int
		CostMicroYuan  int64
		CostUnknown    bool
		LatencyMs      int64
		Status         string
		Outcome        string
		ErrorCode      string
		RowJSON        string
	}
	var got invRow
	err = handle.Pool.QueryRow(ctx, `
		SELECT id, call_id, tenant_id, principal_id, purpose,
		       task, prompt_ref, capability, classification,
		       endpoint, provider, model, model_version, attempt, input_hash,
		       billing_unit, input_tokens, output_tokens, requests,
		       cost_micro_yuan, cost_unknown, latency_ms,
		       status, outcome, error_code, row_to_json(aip_invocations)::text
		FROM aip_invocations
		WHERE id = $1`, res.InvocationID).Scan(
		&got.ID, &got.CallID, &got.TenantID, &got.PrincipalID, &got.Purpose,
		&got.Task, &got.PromptRef, &got.Capability, &got.Classification,
		&got.Endpoint, &got.Provider, &got.Model, &got.ModelVersion, &got.Attempt, &got.InputHash,
		&got.BillingUnit, &got.InputTokens, &got.OutputTokens, &got.Requests,
		&got.CostMicroYuan, &got.CostUnknown, &got.LatencyMs,
		&got.Status, &got.Outcome, &got.ErrorCode, &got.RowJSON,
	)
	if err != nil {
		t.Fatalf("query persisted invocation failed: %v", err)
	}
	if got.CallID != res.Call.CallID || got.TenantID != "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA" ||
		got.PrincipalID != "usr_analyst" || got.Purpose != "interactive" ||
		got.Task != "research.summary" || got.PromptRef != "research.summary@1" ||
		got.Capability != "generate" || got.Classification != "public" ||
		got.Endpoint != "deepseek-primary" || got.Provider != "deepseek" ||
		got.Model != "deepseek-chat" || got.ModelVersion != "2026-11" || got.Attempt != 1 ||
		len(got.InputHash) != 64 || got.BillingUnit != "token" ||
		got.InputTokens != 150 || got.OutputTokens != 50 || got.Requests != 1 ||
		got.CostMicroYuan != 250 || got.CostUnknown || got.LatencyMs < 0 ||
		got.Status != "ok" || got.Outcome != "" || got.ErrorCode != "" {
		t.Fatalf("unexpected persisted invocation row: %+v", got)
	}
	for _, secret := range []string{sentinelInstruction, sentinelInput, sentinelOutput} {
		if strings.Contains(got.RowJSON, secret) {
			t.Fatalf("persisted metering row leaked raw text %q: %s", secret, got.RowJSON)
		}
	}

	// 2. Rejected call (Sensitive classification) persists a rejected metering row.
	_, err = gw.Generate(reqCtx, api.GenerateRequest{
		Call: api.Call{
			Task:           "research.sensitive",
			Classification: api.Sensitive,
			Budget:         api.Budget{MaxOutputTokens: 200, MaxCostMicroYuan: 50000},
		},
		PromptRef:    "research.sensitive@1",
		Instructions: "analyze",
		Inputs:       []api.Input{{Name: "doc", Content: "sensitive text"}},
		OutputSchema: schema,
	})
	var ae *api.Error
	if !errors.As(err, &ae) || ae.Code != api.CodeSensitiveNotAllowed {
		t.Fatalf("expected sensitive_not_allowed, got %v", err)
	}
	var rejStatus, rejCode, rejEndpoint string
	var rejAttempt int
	if err := handle.Pool.QueryRow(ctx, `
		SELECT status, error_code, endpoint, attempt
		FROM aip_invocations
		WHERE task = 'research.sensitive'`).Scan(&rejStatus, &rejCode, &rejEndpoint, &rejAttempt); err != nil {
		t.Fatalf("query sensitive rejected row failed: %v", err)
	}
	if rejStatus != "rejected" || rejCode != api.CodeSensitiveNotAllowed || rejEndpoint != "" || rejAttempt != 0 {
		t.Fatalf("unexpected sensitive rejected row: status=%q code=%q endpoint=%q attempt=%d", rejStatus, rejCode, rejEndpoint, rejAttempt)
	}

	// 3. Rejected call (BudgetExceeded) persists a rejected metering row.
	_, err = gw.Generate(reqCtx, api.GenerateRequest{
		Call: api.Call{
			Task:           "research.overbudget",
			Classification: api.Public,
			Budget:         api.Budget{MaxOutputTokens: 200, MaxCostMicroYuan: 1},
		},
		PromptRef:    "research.overbudget@1",
		Instructions: "analyze",
		Inputs:       []api.Input{{Name: "doc", Content: "budget test"}},
		OutputSchema: schema,
	})
	if !errors.As(err, &ae) || ae.Code != api.CodeBudgetExceeded {
		t.Fatalf("expected budget_exceeded, got %v", err)
	}
	if err := handle.Pool.QueryRow(ctx, `
		SELECT status, error_code, endpoint, attempt
		FROM aip_invocations
		WHERE task = 'research.overbudget'`).Scan(&rejStatus, &rejCode, &rejEndpoint, &rejAttempt); err != nil {
		t.Fatalf("query budget rejected row failed: %v", err)
	}
	if rejStatus != "rejected" || rejCode != api.CodeBudgetExceeded || rejEndpoint != "" || rejAttempt != 0 {
		t.Fatalf("unexpected budget rejected row: status=%q code=%q endpoint=%q attempt=%d", rejStatus, rejCode, rejEndpoint, rejAttempt)
	}

	// 4. Failed primary vendor call + fallback to backup persists BOTH attempts under the same call_id.
	primaryFail.Store(http.StatusServiceUnavailable)
	fbRes, err := gw.Generate(reqCtx, api.GenerateRequest{
		Call: api.Call{
			Task:           "research.fallback",
			Classification: api.Public,
			Budget:         api.Budget{MaxInputTokens: 8000, MaxOutputTokens: 500, MaxCostMicroYuan: 100000},
		},
		PromptRef:    "research.fallback@1",
		Instructions: "summarize",
		Inputs:       []api.Input{{Name: "doc", Content: "fallback test"}},
		OutputSchema: schema,
	})
	if err != nil {
		t.Fatalf("fallback Generate failed: %v", err)
	}
	if fbRes.Model.Endpoint != "doubao-backup" || fbRes.Call.Attempts != 2 || !fbRes.Call.CostUnknown {
		t.Fatalf("unexpected fallback result: model=%+v call=%+v", fbRes.Model, fbRes.Call)
	}

	rows, err := handle.Pool.Query(ctx, `
		SELECT attempt, endpoint, provider, status, error_code, cost_micro_yuan, cost_unknown
		FROM aip_invocations
		WHERE call_id = $1
		ORDER BY attempt ASC`, fbRes.Call.CallID)
	if err != nil {
		t.Fatalf("query fallback rows failed: %v", err)
	}
	defer rows.Close()

	type attemptRow struct {
		Attempt       int
		Endpoint      string
		Provider      string
		Status        string
		ErrorCode     string
		CostMicroYuan int64
		CostUnknown   bool
	}
	var attempts []attemptRow
	for rows.Next() {
		var r attemptRow
		if err := rows.Scan(&r.Attempt, &r.Endpoint, &r.Provider, &r.Status, &r.ErrorCode, &r.CostMicroYuan, &r.CostUnknown); err != nil {
			t.Fatal(err)
		}
		attempts = append(attempts, r)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	if len(attempts) != 2 {
		t.Fatalf("expected 2 attempts under call_id %s, got %d: %+v", fbRes.Call.CallID, len(attempts), attempts)
	}
	if attempts[0].Attempt != 1 || attempts[0].Endpoint != "deepseek-primary" || attempts[0].Provider != "deepseek" ||
		attempts[0].Status != "failed" || attempts[0].ErrorCode != api.CodeProviderUnavailable || !attempts[0].CostUnknown {
		t.Fatalf("unexpected attempt 1 row: %+v", attempts[0])
	}
	// backup: 200*2000/1000 + 100*4000/1000 = 400 + 400 = 800 micro-yuan.
	if attempts[1].Attempt != 2 || attempts[1].Endpoint != "doubao-backup" || attempts[1].Provider != "doubao" ||
		attempts[1].Status != "ok" || attempts[1].ErrorCode != "" || attempts[1].CostMicroYuan != 800 || attempts[1].CostUnknown {
		t.Fatalf("unexpected attempt 2 row: %+v", attempts[1])
	}
}

func TestAIPlatformModuleStartupFailFastAndNotWired(t *testing.T) {
	handle, _ := setupAIPlatformDB(t)
	ctx := context.Background()
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))

	// Startup with MODEL_CATALOG set but missing vendor API key FAILS FAST.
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
	failEnv := &runtime.Env{
		DataScope: "platform",
		Role:      "api",
		DB:        handle,
		Log:       discard,
		Bindings:  runtime.NewBindings(),
		Config: func(k string) string {
			if k == "MODEL_CATALOG" {
				return catalogPath
			}
			return ""
		},
	}
	if err := aiplatform.Module().Start(ctx, failEnv); err == nil {
		t.Fatal("expected Start to fail fast when vendor API key is missing")
	}

	// Startup with MODEL_CATALOG empty succeeds and provides fail-closed NotWiredGateway.
	emptyEnv := &runtime.Env{
		DataScope: "platform",
		Role:      "api",
		DB:        handle,
		Log:       discard,
		Bindings:  runtime.NewBindings(),
		Config:    func(string) string { return "" },
	}
	if err := aiplatform.Module().Start(ctx, emptyEnv); err != nil {
		t.Fatalf("expected Start with empty MODEL_CATALOG to succeed, got %v", err)
	}
	gw, ok := runtime.Lookup[api.Gateway](emptyEnv.Bindings, api.GatewayBinding)
	if !ok || gw == nil {
		t.Fatal("expected ai-platform.Gateway binding to be registered")
	}
	reqCtx := reqctx.With(ctx, reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_analyst", Kind: "user"},
	})
	var ae *api.Error
	if _, err := gw.Generate(reqCtx, api.GenerateRequest{}); !errors.As(err, &ae) || ae.Code != api.CodeProviderUnavailable {
		t.Fatalf("Generate on NotWiredGateway = %v, want provider_unavailable", err)
	}
	if _, err := gw.Classify(reqCtx, api.ClassifyRequest{}); !errors.As(err, &ae) || ae.Code != api.CodeProviderUnavailable {
		t.Fatalf("Classify on NotWiredGateway = %v, want provider_unavailable", err)
	}
	if _, err := gw.Score(reqCtx, api.ScoreRequest{}); !errors.As(err, &ae) || ae.Code != api.CodeProviderUnavailable {
		t.Fatalf("Score on NotWiredGateway = %v, want provider_unavailable", err)
	}
}
