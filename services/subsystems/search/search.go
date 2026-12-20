// Package search 组装 search 检索与索引 子系统。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。
package search

import (
	"context"
	"net/http"

	searchcontract "github.com/superailabs/miaoqia/services/contracts/apis/search"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
	"github.com/superailabs/miaoqia/services/subsystems/search/migrations"
)

var savedWatchRoutes = []string{
	"GET /v1/search/watches",
	"POST /v1/search/watches",
	"GET /v1/search/watches/{watchID}",
	"PATCH /v1/search/watches/{watchID}",
	"DELETE /v1/search/watches/{watchID}",
	"GET /v1/search/watches/{watchID}/hits",
}

// Module 返回 search 的模块定义。
func Module() runtime.Module {
	return runtime.Module{
		Name: api.Name, Database: "sea", Migrations: migrations.FS,
		Start: func(_ context.Context, env *runtime.Env) error {
			env.Bindings.Provide(api.PercolatorBinding, newPercolator(env.DB))
			return nil
		},
		Routes: func(env *runtime.Env, public, _ *http.ServeMux) {
			if env.DataScope != "tenant" || env.DB == nil {
				return
			}
			watchAuthz, ok := runtime.Lookup[identityapi.Authorizer](env.Bindings, identityapi.AuthorizerBinding)
			if !ok || watchAuthz == nil {
				panic("search：缺少 " + identityapi.AuthorizerBinding + " 绑定")
			}
			srv, err := searchcontract.NewServer(
				&watchServer{svc: newSavedWatchService(
					env.DB,
					withWatchBackfiller(newHTTPWatchBackfillerFromEnv(env.Log)),
					withWatchLogger(env.Log),
					withWatchAuthorizer(watchAuthz),
				)},
				watchSecurity{},
				searchcontract.WithErrorHandler(writeWatchProtocolError),
			)
			if err != nil {
				panic(err)
			}
			handler := wrapSavedWatchHandler(srv)
			for _, pattern := range savedWatchRoutes {
				public.Handle(pattern, handler)
			}
		},
	}
}

func wrapSavedWatchHandler(srv http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if r.Method == http.MethodPatch {
			var prepErr error
			r, prepErr = prepareWatchPatchRequest(r)
			if prepErr != nil {
				writeWatchProtocolError(r.Context(), w, r, prepErr)
				return
			}
		}
		srv.ServeHTTP(w, r)
	})
}
