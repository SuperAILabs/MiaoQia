package gateway

import (
	"context"
	"fmt"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/migrations"
)

func TestPGMeterNilPoolFailsClosed(t *testing.T) {
	m := NewPGMeter(nil)
	if err := m.Record(context.Background(), Invocation{ID: "inv-1"}); err == nil {
		t.Fatal("expected error for nil DB in Record")
	}
	if _, err := m.SummarizeTenantUsage(context.Background(), "tnt_1", time.Now().Add(-time.Hour)); err == nil {
		t.Fatal("expected error for nil DB in SummarizeTenantUsage")
	}
}

func TestPGMeterRecordCanceledContextAndSummarize(t *testing.T) {
	admin := os.Getenv("MIAOQIA_TEST_PG")
	if admin == "" {
		t.Skip("未设置 MIAOQIA_TEST_PG")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, admin)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)

	name := fmt.Sprintf("aip_pgm_%d", time.Now().UnixNano())
	for _, stmt := range []string{
		fmt.Sprintf(`CREATE ROLE %s_owner LOGIN PASSWORD 'pw'`, name),
		fmt.Sprintf(`CREATE ROLE %s_app LOGIN PASSWORD 'pw' NOBYPASSRLS`, name),
		fmt.Sprintf(`CREATE DATABASE %s OWNER %s_owner`, name, name),
	} {
		if _, err := conn.Exec(ctx, stmt); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		c, err := pgx.Connect(context.Background(), admin)
		if err != nil {
			return
		}
		defer c.Close(context.Background())
		_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP DATABASE IF EXISTS %s WITH (FORCE)`, name))
		_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_owner`, name))
		_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_app`, name))
	})

	makeDSN := func(user string) string {
		u, err := url.Parse(admin)
		if err != nil {
			t.Fatal(err)
		}
		u.User = url.UserPassword(user, "pw")
		u.Path = "/" + name
		return u.String()
	}

	ownerDSN := makeDSN(name + "_owner")
	appDSN := makeDSN(name + "_app")
	oc, err := pgx.Connect(ctx, ownerDSN)
	if err != nil {
		t.Fatal(err)
	}
	for _, stmt := range []string{
		fmt.Sprintf(`GRANT USAGE ON SCHEMA public TO %s_app`, name),
		fmt.Sprintf(`ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %s_app`, name),
	} {
		if _, err := oc.Exec(ctx, stmt); err != nil {
			oc.Close(ctx)
			t.Fatal(err)
		}
	}
	oc.Close(ctx)

	if err := db.Migrate(ctx, ownerDSN, name+"_app", migrations.FS); err != nil {
		t.Fatal(err)
	}
	handle, err := db.Open(ctx, appDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer handle.Close()

	meter := NewPGMeter(handle)
	base := time.Now().UTC().Truncate(time.Second)

	// Canceled caller context must still persist metering of an attempted/failed vendor call.
	canceledCtx, cancel := context.WithCancel(ctx)
	cancel()

	records := []Invocation{
		{
			ID: "inv_old", CallID: "call_old", At: base.Add(-2 * time.Hour),
			Tenant: "tnt_a", Principal: "usr_1", Purpose: "interactive",
			Task: "briefing.draft", Capability: api.CapGenerate, Classification: api.Public,
			Endpoint: "ep1", Model: api.ModelRef{Endpoint: "ep1", Provider: "deepseek", Model: "m1", Version: "v1"},
			Attempt: 1, InputHash: "hash0",
			Usage:  api.Usage{Unit: api.BillToken, InputTokens: 500, OutputTokens: 100, Requests: 1, CostMicroYuan: 999},
			Status: StatusOK,
		},
		{
			ID: "inv_ok", CallID: "call_1", At: base.Add(-10 * time.Minute),
			Tenant: "tnt_a", Principal: "usr_1", Purpose: "interactive",
			Task: "briefing.draft", PromptRef: "briefing@1", Capability: api.CapGenerate, Classification: api.Public,
			Endpoint: "ep1", Model: api.ModelRef{Endpoint: "ep1", Provider: "deepseek", Model: "m1", Version: "v1"},
			Attempt: 1, InputHash: "hash1",
			Usage:   api.Usage{Unit: api.BillToken, InputTokens: 120, OutputTokens: 40, Requests: 1, CostMicroYuan: 320},
			Latency: 45 * time.Millisecond, Status: StatusOK,
		},
		{
			ID: "inv_failed_unknown", CallID: "call_2", At: base.Add(-5 * time.Minute),
			Tenant: "tnt_a", Principal: "usr_1", Purpose: "interactive",
			Task: "briefing.draft", PromptRef: "briefing@1", Capability: api.CapGenerate, Classification: api.Public,
			Endpoint: "ep1", Model: api.ModelRef{Endpoint: "ep1", Provider: "deepseek", Model: "m1", Version: "v1"},
			Attempt: 1, InputHash: "hash2",
			Usage:       api.Usage{Unit: api.BillToken, InputTokens: 0, OutputTokens: 0, Requests: 0, CostMicroYuan: 9999},
			CostUnknown: true, Latency: 20 * time.Millisecond, Status: StatusFailed, ErrorCode: api.CodeProviderUnavailable,
		},
		{
			ID: "inv_rejected", CallID: "call_3", At: base.Add(-2 * time.Minute),
			Tenant: "tnt_a", Principal: "usr_1", Purpose: "interactive",
			Task: "briefing.draft", PromptRef: "briefing@1", Capability: api.CapGenerate, Classification: api.Sensitive,
			Attempt: 0, InputHash: "hash3",
			Status: StatusRejected, ErrorCode: api.CodeSensitiveNotAllowed,
		},
		{
			ID: "inv_other_tenant", CallID: "call_4", At: base.Add(-1 * time.Minute),
			Tenant: "tnt_b", Principal: "usr_2", Purpose: "interactive",
			Task: "briefing.draft", Capability: api.CapGenerate, Classification: api.Public,
			Endpoint: "ep1", Model: api.ModelRef{Endpoint: "ep1", Provider: "deepseek", Model: "m1", Version: "v1"},
			Attempt: 1, InputHash: "hash4",
			Usage:  api.Usage{Unit: api.BillToken, InputTokens: 800, OutputTokens: 200, Requests: 1, CostMicroYuan: 5000},
			Status: StatusOK,
		},
	}

	// Write inv_failed_unknown using the canceled context.
	for _, rec := range records {
		useCtx := ctx
		if rec.ID == "inv_failed_unknown" {
			useCtx = canceledCtx
		}
		if err := meter.Record(useCtx, rec); err != nil {
			t.Fatalf("Record(%s) failed: %v", rec.ID, err)
		}
	}

	got, err := meter.SummarizeTenantUsage(ctx, "tnt_a", base.Add(-30*time.Minute))
	if err != nil {
		t.Fatalf("SummarizeTenantUsage failed: %v", err)
	}
	want := UsageSummary{
		TotalCalls:       3,
		OKCalls:          1,
		FailedCalls:      1,
		RejectedCalls:    1,
		InputTokens:      120,
		OutputTokens:     40,
		CostMicroYuan:    320, // excludes inv_failed_unknown (cost_unknown=true), inv_old, and inv_other_tenant
		CostUnknownCount: 1,
	}
	if got != want {
		t.Fatalf("SummarizeTenantUsage = %+v, want %+v", got, want)
	}
}
