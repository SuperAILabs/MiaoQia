package aiplatform_test

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
)

func testCtx() context.Context {
	return reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01HAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_test", Kind: "user"},
	})
}

func assertNotWiredErr(t *testing.T, err error) {
	t.Helper()
	var ae *api.Error
	if !errors.As(err, &ae) {
		t.Fatalf("expected *api.Error, got %T: %v", err, err)
	}
	if ae.Code != api.CodeProviderUnavailable {
		t.Fatalf("error code = %q, want %q", ae.Code, api.CodeProviderUnavailable)
	}
	if ae.Detail != "ai-platform model catalog not configured" {
		t.Fatalf("error detail = %q, want %q", ae.Detail, "ai-platform model catalog not configured")
	}
}

func TestNotWiredGatewayFailsClosed(t *testing.T) {
	ctx := testCtx()
	for _, gw := range []api.Gateway{api.NotWiredGateway{}, api.LocalGateway(api.NotWiredGateway{})} {
		_, err := gw.Generate(ctx, api.GenerateRequest{})
		assertNotWiredErr(t, err)
		_, err = gw.Classify(ctx, api.ClassifyRequest{})
		assertNotWiredErr(t, err)
		_, err = gw.Score(ctx, api.ScoreRequest{})
		assertNotWiredErr(t, err)
	}
}

func TestModuleStartWithoutCatalogProvidesNotWiredGateway(t *testing.T) {
	mod := aiplatform.Module()
	if mod.Migrations == nil {
		t.Fatal("expected aiplatform module to embed migrations")
	}
	if mod.Start == nil {
		t.Fatal("expected aiplatform module to define Start")
	}

	env := &runtime.Env{
		DataScope: "platform",
		Role:      "api",
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		Bindings:  runtime.NewBindings(),
		Config:    func(string) string { return "" },
	}
	if err := mod.Start(context.Background(), env); err != nil {
		t.Fatalf("Start with empty MODEL_CATALOG failed: %v", err)
	}
	gw, ok := runtime.Lookup[api.Gateway](env.Bindings, api.GatewayBinding)
	if !ok || gw == nil {
		t.Fatal("expected ai-platform.Gateway binding to be registered")
	}
	_, err := gw.Generate(testCtx(), api.GenerateRequest{})
	assertNotWiredErr(t, err)
}

func TestModuleStartWithCatalogFailFastCases(t *testing.T) {
	dir := t.TempDir()
	catalogFile := filepath.Join(dir, "catalog.yaml")
	catalogYAML := `endpoints:
  - id: deepseek-chat
    provider: deepseek
    model: deepseek-chat
    version: v1
    capabilities: [generate]
    region: cn
    tier: 0
    billing: token
    input_price_per_1k: 100
    output_price_per_1k: 200
    max_input_tokens: 32000
    request_overhead_tokens: 2048
    timeout: 10s
    no_training_on_customer: true
`
	if err := os.WriteFile(catalogFile, []byte(catalogYAML), 0600); err != nil {
		t.Fatal(err)
	}

	mod := aiplatform.Module()
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))

	t.Run("missing database", func(t *testing.T) {
		env := &runtime.Env{
			Log:      discard,
			Bindings: runtime.NewBindings(),
			Config: func(k string) string {
				if k == "MODEL_CATALOG" {
					return catalogFile
				}
				return ""
			},
		}
		err := mod.Start(context.Background(), env)
		if err == nil || !strings.Contains(err.Error(), "database") {
			t.Fatalf("expected missing database error, got %v", err)
		}
	})

	t.Run("missing catalog file", func(t *testing.T) {
		env := &runtime.Env{
			DB:       &db.DB{},
			Log:      discard,
			Bindings: runtime.NewBindings(),
			Config: func(k string) string {
				if k == "MODEL_CATALOG" {
					return filepath.Join(dir, "does-not-exist.yaml")
				}
				return ""
			},
		}
		if err := mod.Start(context.Background(), env); err == nil {
			t.Fatal("expected error for missing catalog file")
		}
	})

	t.Run("missing vendor api key", func(t *testing.T) {
		env := &runtime.Env{
			DB:       &db.DB{},
			Log:      discard,
			Bindings: runtime.NewBindings(),
			Config: func(k string) string {
				if k == "MODEL_CATALOG" {
					return catalogFile
				}
				return ""
			},
		}
		if err := mod.Start(context.Background(), env); err == nil {
			t.Fatal("expected error when vendor API key is missing")
		}
	})
}
