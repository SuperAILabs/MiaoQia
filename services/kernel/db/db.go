// Package db 是子系统的数据访问：每个子系统独立的连接池与数据库账号，事务内按请求上下文设置
// 行级安全会话变量（app.tenant_id、app.principal）。子系统之间不共享连接与事务。
package db

import (
	"context"
	"embed"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/jackc/pgx/v5/stdlib"
	"github.com/pressly/goose/v3"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

const (
	// DefaultMaxConns caps each subsystem pool so multi-subsystem roles do not
	// multiply connections by NumCPU and exhaust PostgreSQL max_connections.
	DefaultMaxConns        int32 = 8
	DefaultMaxConnIdleTime       = 5 * time.Minute
	DefaultMaxConnLifetime       = 30 * time.Minute
)

// PoolOptions configures bounded per-subsystem pgxpool limits. Zero values use
// defaults unless the DSN itself explicitly sets pool_max_conns / idle / lifetime.
type PoolOptions struct {
	MaxConns        int32
	MinConns        int32
	MaxConnIdleTime time.Duration
	MaxConnLifetime time.Duration
}

// DefaultPoolOptions returns tiered connection pool bounds for a subsystem.
func DefaultPoolOptions(subsystem string) PoolOptions {
	var maxConns, minConns int32
	switch subsystem {
	case "identity":
		maxConns = 8
		minConns = 1
	case "acquisition", "evidence", "domain-intelligence", "detection", "channels":
		maxConns = 8
	case "customer-context":
		maxConns = 4
		minConns = 1
	case "pursuit", "learning", "search", "entity-graph", "research", "assessment":
		maxConns = 4
	case "commerce", "governance", "operations", "gateway", "ai-platform":
		maxConns = 2
	default:
		maxConns = DefaultMaxConns
	}
	return PoolOptions{
		MaxConns:        maxConns,
		MinConns:        minConns,
		MaxConnIdleTime: DefaultMaxConnIdleTime,
		MaxConnLifetime: DefaultMaxConnLifetime,
	}
}

// PoolOptionsFor resolves tiered pool options with optional per-subsystem or
// global MIAOQIA_DB_MAX_CONNS overrides.
func PoolOptionsFor(subsystem, override string) (PoolOptions, error) {
	opts := DefaultPoolOptions(subsystem)
	raw := strings.TrimSpace(override)
	if raw == "" {
		raw = strings.TrimSpace(os.Getenv("MIAOQIA_DB_MAX_CONNS"))
	}
	if raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 1 || n > 256 {
			return PoolOptions{}, fmt.Errorf("invalid DB_MAX_CONNS %q (want 1..256)", raw)
		}
		opts.MaxConns = int32(n)
	}
	return opts, nil
}

//go:embed kernel.sql
var kernelFS embed.FS

// KernelSQL 是内核表的定义（与 contracts/storage/kernel.sql 一致，测试校验）。
func KernelSQL() string {
	b, _ := kernelFS.ReadFile("kernel.sql")
	return string(b)
}

// DB 是一个子系统的数据库句柄。
type DB struct {
	Pool *pgxpool.Pool
}

// Open 以应用账号连接子系统数据库，采用受控的默认连接池上限。
func Open(ctx context.Context, dsn string) (*DB, error) {
	opts, err := PoolOptionsFor("", "")
	if err != nil {
		return nil, err
	}
	return OpenWithOptions(ctx, dsn, opts)
}

// OpenWithOptions 以显式连接池上限打开子系统数据库。若 DSN 已显式声明 pool_max_conns 且 opts.MaxConns<=0，
// 则保留 DSN 设置；否则采用 opts.MaxConns（缺省 DefaultMaxConns），避免多子系统进程放大连接数。
func OpenWithOptions(ctx context.Context, dsn string, opts PoolOptions) (*DB, error) {
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil, err
	}
	if opts.MaxConns < 0 || opts.MinConns < 0 || (opts.MaxConns > 0 && opts.MinConns > opts.MaxConns) {
		return nil, fmt.Errorf("invalid pool options: min=%d max=%d", opts.MinConns, opts.MaxConns)
	}
	if opts.MaxConns > 0 {
		cfg.MaxConns = opts.MaxConns
	} else if !strings.Contains(dsn, "pool_max_conns") && cfg.MaxConns > DefaultMaxConns {
		cfg.MaxConns = DefaultMaxConns
	}
	if opts.MinConns > 0 {
		cfg.MinConns = opts.MinConns
	}
	if opts.MaxConnIdleTime > 0 {
		cfg.MaxConnIdleTime = opts.MaxConnIdleTime
	} else if !strings.Contains(dsn, "pool_max_conn_idle_time") {
		cfg.MaxConnIdleTime = DefaultMaxConnIdleTime
	}
	if opts.MaxConnLifetime > 0 {
		cfg.MaxConnLifetime = opts.MaxConnLifetime
	} else if !strings.Contains(dsn, "pool_max_conn_lifetime") {
		cfg.MaxConnLifetime = DefaultMaxConnLifetime
	}
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, err
	}
	return &DB{Pool: pool}, nil
}

// Close 关闭连接池。
func (d *DB) Close() { d.Pool.Close() }

// Tx 在事务中执行 fn。事务开始时把请求上下文写入会话变量（事务级），租户域表的 RLS 策略据此过滤：
//
//	USING (tenant_id = current_setting('app.tenant_id', true))
//
// 没有请求上下文时拒绝执行，避免以“无租户”身份误读租户数据。
func (d *DB) Tx(ctx context.Context, fn func(pgx.Tx) error) error {
	rc, ok := reqctx.From(ctx)
	if !ok {
		return reqctx.ErrMissing
	}
	if err := rc.Validate(); err != nil {
		return err
	}
	return pgx.BeginFunc(ctx, d.Pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx,
			`SELECT set_config('app.tenant_id', $1, true), set_config('app.cell', $2, true), set_config('app.principal', $3, true)`,
			rc.Tenant, rc.Cell, rc.Principal.ID); err != nil {
			return err
		}
		return fn(tx)
	})
}

// Migrate 以 owner 账号执行内核表与子系统迁移（goose，迁移文件在 migrations 中）。
// appRole 为应用账号名，迁移中可用 ${MIAOQIA_DB_APP_ROLE} 引用（需 -- +goose ENVSUB ON），例如收回追加式表的修改权限。
func Migrate(ctx context.Context, ownerDSN, appRole string, migrations fs.FS) error {
	cfg, err := pgx.ParseConfig(ownerDSN)
	if err != nil {
		return err
	}
	sqlDB := stdlib.OpenDB(*cfg)
	defer sqlDB.Close()
	if _, err := sqlDB.ExecContext(ctx, KernelSQL()); err != nil {
		return fmt.Errorf("内核表：%w", err)
	}
	if migrations == nil {
		return nil
	}
	if appRole != "" {
		if err := os.Setenv("MIAOQIA_DB_APP_ROLE", appRole); err != nil {
			return err
		}
	}
	p, err := goose.NewProvider(goose.DialectPostgres, sqlDB, migrations)
	if err != nil {
		if errors.Is(err, goose.ErrNoMigrations) {
			return nil
		}
		return err
	}
	_, err = p.Up(ctx)
	return err
}
