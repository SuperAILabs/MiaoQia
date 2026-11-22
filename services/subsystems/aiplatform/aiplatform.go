// Package aiplatform 组装 ai-platform AI 平台 子系统。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。
package aiplatform

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/internal/gateway"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform/migrations"
)

// Module 返回 ai-platform 的模块定义。
func Module() runtime.Module {
	return runtime.Module{
		Name:       api.Name,
		Database:   "aip",
		Migrations: migrations.FS,
		Start:      start,
	}
}

func start(_ context.Context, env *runtime.Env) error {
	if env == nil || env.Bindings == nil {
		return errors.New("ai-platform requires runtime environment and bindings")
	}
	log := env.Log
	if log == nil {
		log = slog.Default()
	}
	var catalogPath string
	if env.Config != nil {
		catalogPath = strings.TrimSpace(env.Config("MODEL_CATALOG"))
	}
	if catalogPath == "" {
		log.Warn("ai-platform MODEL_CATALOG 未配置，注册失败闭合占位网关")
		env.Bindings.Provide(api.GatewayBinding, api.LocalGateway(api.NotWiredGateway{}))
		return nil
	}
	if env.DB == nil {
		return errors.New("ai-platform requires database for persistent metering when MODEL_CATALOG is set")
	}
	raw, err := os.ReadFile(catalogPath)
	if err != nil {
		return fmt.Errorf("读取模型目录 %s：%w", catalogPath, err)
	}
	catalog, err := gateway.ParseCatalog(raw)
	if err != nil {
		return fmt.Errorf("解析模型目录 %s：%w", catalogPath, err)
	}
	providers, err := gateway.VendorProviders(env.Config, nil)
	if err != nil {
		return fmt.Errorf("初始化模型供应商：%w", err)
	}
	meter := gateway.NewPGMeter(env.DB)
	svc, err := gateway.New(catalog, providers, meter, log)
	if err != nil {
		return fmt.Errorf("组装模型网关：%w", err)
	}
	env.Bindings.Provide(api.GatewayBinding, api.LocalGateway(svc))
	log.Info("ai-platform 模型网关已启动", "endpoints", len(catalog.Endpoints), "providers", len(providers))
	return nil
}
