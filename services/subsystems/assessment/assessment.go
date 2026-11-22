// Package assessment 组装 assessment 判断与决策 子系统。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。
package assessment

import (
	"context"
	"errors"
	"net/http"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/api"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/migrations"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
)

// Module 返回 assessment 的模块定义（默认不自动接入硬门槛覆盖审批端口）。
func Module() runtime.Module {
	return ModuleWith(nil)
}

// ModuleWith 返回带显式硬门槛覆盖审批端口的 assessment 模块定义。
func ModuleWith(approver api.OverrideApprover) runtime.Module {
	return runtime.Module{
		Name:       api.Name,
		Database:   "asm",
		Migrations: migrations.FS,
		Start: func(ctx context.Context, env *runtime.Env) error {
			return start(ctx, env, approver)
		},
		Routes: routes,
	}
}

func start(_ context.Context, env *runtime.Env, approver api.OverrideApprover) error {
	if env == nil || env.Bindings == nil {
		return errors.New("assessment requires runtime environment and bindings")
	}
	decider, ok := runtime.Lookup[authz.Decider](env.Bindings, identityapi.AuthorizerBinding)
	if !ok || decider == nil {
		return errors.New("assessment requires identity.Authorizer")
	}
	if env.DB == nil {
		return errors.New("assessment requires database")
	}
	svc, err := NewService(env.DB, decider, approver)
	if err != nil {
		return err
	}
	env.Bindings.Provide(api.ServiceBinding, api.LocalService(svc))
	return nil
}

func routes(env *runtime.Env, public, _ *http.ServeMux) {
	mountRoutes(env, public)
}
