package db_test

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/internal/testenv"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

// Go 内核表定义与契约一致。
func TestKernelSQLMatchesContract(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "storage", "kernel.sql"))
	if err != nil {
		t.Fatal(err)
	}
	if string(b) != db.KernelSQL() {
		t.Fatal("services/kernel/db/kernel.sql 与 contracts/storage/kernel.sql 不一致")
	}
}

func tenant(id string) context.Context {
	return reqctx.With(context.Background(), reqctx.Context{Tenant: id, Cell: "01", Principal: reqctx.Principal{ID: "usr_test", Kind: "user"}})
}

// 行级安全：租户只能看到自己的行；无请求上下文时拒绝访问。
func TestRowLevelSecurity(t *testing.T) {
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	if err := db.Migrate(ctx, d.OwnerDSN, "", nil); err != nil {
		t.Fatal(err)
	}
	oc, err := pgx.Connect(ctx, d.OwnerDSN)
	if err != nil {
		t.Fatal(err)
	}
	_, err = oc.Exec(ctx, `
		CREATE TABLE notes (id text PRIMARY KEY, tenant_id text NOT NULL DEFAULT current_setting('app.tenant_id'), body text);
		ALTER TABLE notes ENABLE ROW LEVEL SECURITY;
		CREATE POLICY tenant_isolation ON notes USING (tenant_id = current_setting('app.tenant_id', true))
			WITH CHECK (tenant_id = current_setting('app.tenant_id', true));`)
	oc.Close(ctx)
	if err != nil {
		t.Fatal(err)
	}
	app, err := db.Open(ctx, d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer app.Close()

	write := func(c context.Context, id string) error {
		return app.Tx(c, func(tx pgx.Tx) error {
			_, err := tx.Exec(c, `INSERT INTO notes (id, body) VALUES ($1, 'x')`, id)
			return err
		})
	}
	count := func(c context.Context) (n int) {
		_ = app.Tx(c, func(tx pgx.Tx) error { return tx.QueryRow(c, `SELECT count(*) FROM notes`).Scan(&n) })
		return
	}
	if err := write(tenant("tnt_a"), "n1"); err != nil {
		t.Fatal(err)
	}
	if err := write(tenant("tnt_b"), "n2"); err != nil {
		t.Fatal(err)
	}
	if a, b := count(tenant("tnt_a")), count(tenant("tnt_b")); a != 1 || b != 1 {
		t.Fatalf("每个租户应只看到自己的 1 行，得到 a=%d b=%d", a, b)
	}
	// 写入其他租户的行被 WITH CHECK 拒绝
	err = app.Tx(tenant("tnt_a"), func(tx pgx.Tx) error {
		_, err := tx.Exec(context.Background(), `INSERT INTO notes (id, tenant_id, body) VALUES ('n3', 'tnt_b', 'x')`)
		return err
	})
	if err == nil {
		t.Fatal("跨租户写入应被拒绝")
	}
	if err := app.Tx(context.Background(), func(pgx.Tx) error { return nil }); err != reqctx.ErrMissing {
		t.Fatalf("无请求上下文应拒绝，得到 %v", err)
	}
}

func TestKernelConstraintsAndRelayPrivileges(t *testing.T) {
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	if err := db.Migrate(ctx, d.OwnerDSN, "", nil); err != nil {
		t.Fatal(err)
	}
	d.GrantRelay(t)
	c, err := pgx.Connect(ctx, d.OwnerDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close(ctx)
	insert := `INSERT INTO kernel_outbox(event_id,topic,partition_key,envelope) VALUES('evt_contract','public.domain','object','{}')`
	if _, err := c.Exec(ctx, insert); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Exec(ctx, insert); err == nil {
		t.Fatal("重复event_id须拒绝")
	}
	if _, err := c.Exec(ctx, `INSERT INTO kernel_inbox(consumer,event_id) VALUES('a','evt_contract'),('b','evt_contract')`); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Exec(ctx, `INSERT INTO kernel_inbox(consumer,event_id) VALUES('a','evt_contract')`); err == nil {
		t.Fatal("同一消费者须去重")
	}
	tx, err := c.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(ctx, `INSERT INTO kernel_inbox(consumer,event_id) VALUES('rollback','evt_contract')`); err != nil {
		t.Fatal(err)
	}
	if err := tx.Rollback(ctx); err != nil {
		t.Fatal(err)
	}
	var n int
	if err := c.QueryRow(ctx, `SELECT count(*) FROM kernel_inbox WHERE consumer='rollback'`).Scan(&n); err != nil || n != 0 {
		t.Fatalf("回滚=%d %v", n, err)
	}
	relay, err := pgx.Connect(ctx, d.RelayDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer relay.Close(ctx)
	if _, err := relay.Exec(ctx, `UPDATE kernel_outbox SET published_at=now()`); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{`UPDATE kernel_outbox SET envelope='{}'`, `DELETE FROM kernel_outbox`, `INSERT INTO kernel_inbox(consumer,event_id) VALUES('relay','event')`} {
		if _, err := relay.Exec(ctx, sql); err == nil {
			t.Fatalf("中继越权: %s", sql)
		}
	}
}

func TestPoolOptionsTieringAndOverrides(t *testing.T) {
	cases := map[string]int32{
		"detection":        8,
		"channels":         8,
		"identity":         8,
		"customer-context": 4,
		"pursuit":          4,
		"search":           4,
		"governance":       2,
		"operations":       2,
		"gateway":          2,
	}
	for sub, want := range cases {
		opts, err := db.PoolOptionsFor(sub, "")
		if err != nil {
			t.Fatalf("%s: %v", sub, err)
		}
		if opts.MaxConns != want {
			t.Fatalf("%s: got MaxConns=%d, want %d", sub, opts.MaxConns, want)
		}
	}
	t.Setenv("MIAOQIA_DB_MAX_CONNS", "6")
	opts, err := db.PoolOptionsFor("governance", "")
	if err != nil || opts.MaxConns != 6 {
		t.Fatalf("global override failed: opts=%+v err=%v", opts, err)
	}
	opts, err = db.PoolOptionsFor("governance", "3")
	if err != nil || opts.MaxConns != 3 {
		t.Fatalf("subsystem override failed: opts=%+v err=%v", opts, err)
	}
	if _, err := db.PoolOptionsFor("governance", "0"); err == nil {
		t.Fatal("expected error for DB_MAX_CONNS=0")
	}
	if _, err := db.PoolOptionsFor("governance", "999"); err == nil {
		t.Fatal("expected error for DB_MAX_CONNS=999")
	}

	d := testenv.NewDatabase(t)
	ctx := context.Background()
	app, err := db.OpenWithOptions(ctx, d.AppDSN, db.PoolOptions{MaxConns: 3})
	if err != nil {
		t.Fatal(err)
	}
	defer app.Close()
	if got := app.Pool.Config().MaxConns; got != 3 {
		t.Fatalf("pgxpool MaxConns=%d, want 3", got)
	}
}

func TestPruneKernelTables(t *testing.T) {
	d := testenv.NewDatabase(t)
	ctx := context.Background()
	if err := db.Migrate(ctx, d.OwnerDSN, "", nil); err != nil {
		t.Fatal(err)
	}
	oc, err := pgx.Connect(ctx, d.OwnerDSN)
	if err != nil {
		t.Fatal(err)
	}
	// Seed: 5 expired published outbox, 2 fresh published outbox, 2 old unpublished outbox
	for i := range 5 {
		if _, err := oc.Exec(ctx,
			`INSERT INTO kernel_outbox(event_id,topic,partition_key,envelope,created_at,published_at)
			 VALUES($1,'public.domain','k','{}',now() - interval '20 days', now() - interval '10 days')`,
			fmt.Sprintf("evt_old_pub_%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	for i := range 2 {
		if _, err := oc.Exec(ctx,
			`INSERT INTO kernel_outbox(event_id,topic,partition_key,envelope,created_at,published_at)
			 VALUES($1,'public.domain','k','{}',now() - interval '2 days', now() - interval '1 day')`,
			fmt.Sprintf("evt_fresh_pub_%d", i)); err != nil {
			t.Fatal(err)
		}
		if _, err := oc.Exec(ctx,
			`INSERT INTO kernel_outbox(event_id,topic,partition_key,envelope,created_at,published_at)
			 VALUES($1,'public.domain','k','{}',now() - interval '30 days', NULL)`,
			fmt.Sprintf("evt_old_unpub_%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	// Seed: 4 expired inbox, 2 fresh inbox
	for i := range 4 {
		if _, err := oc.Exec(ctx,
			`INSERT INTO kernel_inbox(consumer,event_id,processed_at)
			 VALUES('c1',$1,now() - interval '20 days')`,
			fmt.Sprintf("evt_old_in_%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	for i := range 2 {
		if _, err := oc.Exec(ctx,
			`INSERT INTO kernel_inbox(consumer,event_id,processed_at)
			 VALUES('c1',$1,now() - interval '1 day')`,
			fmt.Sprintf("evt_fresh_in_%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	oc.Close(ctx)

	app, err := db.Open(ctx, d.AppDSN)
	if err != nil {
		t.Fatal(err)
	}
	defer app.Close()

	// Bounded pass: BatchSize=2, MaxBatches=1 deletes at most 2 of each
	res, err := app.PruneKernelTables(ctx, db.PruneOptions{
		OutboxRetention: 7 * 24 * time.Hour,
		InboxRetention:  14 * 24 * time.Hour,
		BatchSize:       2,
		MaxBatches:      1,
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.OutboxDeleted != 2 || res.InboxDeleted != 2 {
		t.Fatalf("first bounded pass got %+v, want 2/2", res)
	}

	// Second pass clears remaining expired rows only
	res2, err := app.PruneKernelTables(ctx, db.PruneOptions{
		OutboxRetention: 7 * 24 * time.Hour,
		InboxRetention:  14 * 24 * time.Hour,
		BatchSize:       2,
		MaxBatches:      10,
	})
	if err != nil {
		t.Fatal(err)
	}
	if res2.OutboxDeleted != 3 || res2.InboxDeleted != 2 {
		t.Fatalf("second pass got %+v, want 3/2", res2)
	}

	// Verify unpublished & fresh rows remain intact
	var outboxLeft, unpubLeft, inboxLeft int
	if err := app.Pool.QueryRow(ctx, `SELECT count(*) FROM kernel_outbox`).Scan(&outboxLeft); err != nil {
		t.Fatal(err)
	}
	if err := app.Pool.QueryRow(ctx, `SELECT count(*) FROM kernel_outbox WHERE published_at IS NULL`).Scan(&unpubLeft); err != nil {
		t.Fatal(err)
	}
	if err := app.Pool.QueryRow(ctx, `SELECT count(*) FROM kernel_inbox`).Scan(&inboxLeft); err != nil {
		t.Fatal(err)
	}
	if outboxLeft != 4 || unpubLeft != 2 || inboxLeft != 2 {
		t.Fatalf("remaining counts outbox=%d unpub=%d inbox=%d, want 4/2/2", outboxLeft, unpubLeft, inboxLeft)
	}
}
