package integration

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/audit"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/internal/testenv"
	"github.com/superailabs/miaoqia/services/kernel/outbox"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/governance"
)

func TestGovernanceAuditEntriesPartitionedAppendOnly(t *testing.T) {
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	appCfg, err := pgx.ParseConfig(d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	mod := governance.Module()
	if err := db.Migrate(ctx, d.OwnerDSN, appCfg.User, mod.Migrations); err != nil {
		t.Fatal(err)
	}
	handle, err := db.Open(ctx, d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer handle.Close()

	env := &runtime.Env{DataScope: "platform", Role: "consumer", DB: handle}
	consumers := mod.Consumers(env)
	if len(consumers) != 1 {
		t.Fatalf("expected 1 governance consumer, got %d", len(consumers))
	}
	ingest := consumers[0].Handlers[audit.EventType]
	if ingest == nil {
		t.Fatal("missing audit ingest handler")
	}

	inMonth := time.Date(2026, 11, 22, 10, 0, 0, 0, time.UTC)
	farFuture := time.Date(2032, 3, 15, 0, 0, 0, 0, time.UTC)

	makeEnv := func(at time.Time) *outbox.Envelope {
		raw, err := json.Marshal(audit.Data{
			Subsystem:  "identity",
			Tenant:     "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
			Actor:      "usr_1",
			ActorKind:  "user",
			Action:     "member.add",
			Resource:   "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
			Result:     "allowed",
			OccurredAt: at,
		})
		if err != nil {
			t.Fatal(err)
		}
		return &outbox.Envelope{
			ID:     ids.New("evt"),
			Source: "miaoqia/identity",
			Tenant: "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
			Data:   raw,
		}
	}

	req := reqctx.With(ctx, reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "svc_gov", Kind: "service"},
	})
	envNov := makeEnv(inMonth)
	envDefault := makeEnv(farFuture)

	// Replay envNov twice to confirm idempotent upsert with partitioned unique key (event_id, occurred_at).
	for _, ev := range []*outbox.Envelope{envNov, envNov, envDefault} {
		if err := handle.Tx(req, func(tx pgx.Tx) error {
			return ingest(req, tx, ev)
		}); err != nil {
			t.Fatal(err)
		}
	}

	var novCount, defCount int
	if err := handle.Pool.QueryRow(ctx, `SELECT count(*) FROM audit_entries_2026_11`).Scan(&novCount); err != nil {
		t.Fatal(err)
	}
	if err := handle.Pool.QueryRow(ctx, `SELECT count(*) FROM audit_entries_default`).Scan(&defCount); err != nil {
		t.Fatal(err)
	}
	if novCount != 1 || defCount != 1 {
		t.Fatalf("partition counts nov=%d default=%d, want 1/1", novCount, defCount)
	}

	// Verify app role cannot mutate parent or child partitions.
	for _, stmt := range []string{
		`UPDATE audit_entries SET result = 'tampered'`,
		`DELETE FROM audit_entries`,
		`DELETE FROM audit_entries_2026_11`,
		`DELETE FROM audit_entries_default`,
		`TRUNCATE audit_entries`,
	} {
		if _, err := handle.Pool.Exec(ctx, stmt); err == nil {
			t.Fatalf("app role unexpectedly succeeded: %s", stmt)
		}
	}
}
