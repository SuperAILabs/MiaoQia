// Package research 组装 research Agent 研究 子系统。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。
package research

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	aiapi "github.com/superailabs/miaoqia/services/subsystems/aiplatform/api"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	"github.com/superailabs/miaoqia/services/subsystems/research/api"
	"github.com/superailabs/miaoqia/services/subsystems/research/migrations"
)

// Module 返回 research 的模块定义。
func Module() runtime.Module {
	return runtime.Module{
		Name:       api.Name,
		Database:   "res",
		Migrations: migrations.FS,
		Start:      start,
		Routes:     routes,
	}
}

func start(_ context.Context, env *runtime.Env) error {
	if env == nil || env.Bindings == nil {
		return errors.New("research requires runtime environment and bindings")
	}
	decider, ok := runtime.Lookup[authz.Decider](env.Bindings, identityapi.AuthorizerBinding)
	if !ok || decider == nil {
		return errors.New("research requires identity.Authorizer")
	}
	var dataAPIURL string
	if env.Config != nil {
		dataAPIURL = strings.TrimSpace(env.Config("DATA_API_URL"))
	}
	if dataAPIURL == "" || env.DB == nil {
		return nil
	}
	reader, err := dataread.New(dataAPIURL)
	if err != nil {
		return err
	}
	var model A02Model
	if gw, ok := runtime.Lookup[aiapi.Gateway](env.Bindings, aiapi.GatewayBinding); ok && gw != nil {
		modelEnabled := env.Config != nil && strings.TrimSpace(env.Config("MODEL_USE_ENABLED")) == "true"
		model = A02Model{
			Gateway:   gw,
			Authorize: newA02ModelAuthorizer(modelEnabled, decider),
		}
	}
	svc, err := NewCaseService(env.DB, reader, decider, model, nil)
	if err != nil {
		return err
	}
	env.Bindings.Provide(api.CaseServiceBinding, api.LocalCaseService(svc))
	return nil
}

// newA02ModelAuthorizer 构造失败闭合的 A02 模型使用授权器：默认关闭，仅在显式开启 MODEL_USE_ENABLED=true
// 且校验通过当前租户交互用户、任务/模板/分级、固定公告、全部来源证据句柄及目标组织单元权限后放行。
func newA02ModelAuthorizer(enabled bool, decider authz.Decider) func(context.Context, A02ModelUse) error {
	return func(ctx context.Context, use A02ModelUse) error {
		if !enabled || decider == nil {
			return api.ErrA02AccessDenied
		}
		if _, err := requireInteractiveUser(ctx); err != nil {
			return api.ErrA02AccessDenied
		}
		if use.Task != a02ModelTask || use.Template != api.A02Template || use.Classification != aiapi.Internal {
			return api.ErrA02AccessDenied
		}
		if !noticeID.MatchString(use.Notice.ID) || use.Notice.Version < 1 || len(use.Sources) == 0 {
			return api.ErrA02AccessDenied
		}
		for _, src := range use.Sources {
			if strings.TrimSpace(src.Field) == "" ||
				!evidenceIDRe.MatchString(src.EvidenceRef) ||
				!snapshotIDRe.MatchString(src.SnapshotRef) {
				return api.ErrA02AccessDenied
			}
		}
		orgUnitID, ok := researchOrgUnit(ctx)
		if !ok {
			return api.ErrA02AccessDenied
		}
		if err := authz.Require(ctx, decider, "can_start_research", "org_unit:"+orgUnitID); err != nil {
			if errors.Is(err, authz.ErrForbidden) {
				return api.ErrA02AccessDenied
			}
			return api.ErrA02AdmissionUnavailable
		}
		return nil
	}
}

func routes(env *runtime.Env, public, _ *http.ServeMux) {
	mountRoutes(env, public)
}
