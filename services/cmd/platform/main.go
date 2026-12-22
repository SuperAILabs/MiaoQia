// platform 是 platform 部署单元（Go）的入口：同一镜像按进程角色启动，加载部署清单中该角色的子系统
// （docs/03-architecture/07-deployment-topology.md 第 2.3 节）。
//
//	platform -role api|consumer|outbox-relay|scheduler|workflow-worker|public-search-api|public-search-consumer|public-search-workflow-worker
//	platform [-role <角色>] migrate            执行该角色的数据库迁移，缺省为 api
//	platform grant <subject> <relation> <object>   写入一条授权关系（初始化与运维）
//
// 配置（环境变量）：
//
//	MIAOQIA_DEPLOY_DIR            部署清单目录（含 subsystems.yaml、platform/roles.yaml），默认 deploy
//	MIAOQIA_KAFKA_BROKERS         Kafka broker 地址，逗号分隔
//	MIAOQIA_<子系统>_DB_DSN        子系统数据库（应用账号）；MIAOQIA_<子系统>_DB_OWNER_DSN 用于迁移
//	MIAOQIA_<子系统>_<KEY>         子系统配置，例如 MIAOQIA_IDENTITY_OPENFGA_URL
//	MIAOQIA_BINDING_<子系统>       local（默认）或 remote；remote 时经 MIAOQIA_<子系统>_URL 调用远程接口
//	MIAOQIA_HTTP_ADDR / MIAOQIA_INTERNAL_ADDR   对外与内部监听地址，默认 :8090 / :8091
//	MIAOQIA_GATEWAY_ISSUER / MIAOQIA_GATEWAY_AUDIENCE   HTTPS Keycloak realm与资源受众
//	MIAOQIA_GATEWAY_CURSOR_KEY    对象页分区游标的签名密钥（base64，至少32字节，全部api实例相同）；仅development可缺省
//	MIAOQIA_GATEWAY_DATA_API_URL data-api 内部读取地址；设置后装配 A02 对象与证据读取
//	MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL  public-search-api 地址（HTTPS）；设置后网关代理 POST /v1/search 与 /v1/search/analytics
//	MIAOQIA_WEB_DEV_TOKEN_URL    开发环境登录签发端点；仅development的 /auth/dev-login 使用
//	MIAOQIA_WEB_DEV_SUBJECT/TENANT/CELL 开发环境登录缺省身份；生产环境不启用 dev-login
//	MIAOQIA_CHANNELS_SIGNING_KEY  简报卡片动作令牌与简报历史游标的签名密钥（base64，至少32字节，全部实例相同）；仅development可缺省
//	MIAOQIA_PURSUIT_SIGNING_KEY   跟进列表与待我处理翻页游标的签名密钥（base64，至少32字节，全部实例相同）；仅development可缺省
//	MIAOQIA_GATEWAY_DATA_API_URL  data-api 内部读取接口地址（HTTPS，mTLS）；对象页的采购项目读取，未配置时对象页 503
//	MIAOQIA_COMMERCE_COVERAGE     数据覆盖包（产品目录接入前，全部租户相同），例如 INF-PROC=330000;INF-ORG=*；未配置时对象页 503
//	MIAOQIA_ENV                 默认生产策略；仅development允许实验环境明文
//	MIAOQIA_PUBLIC_TLS_CERT / KEY  对外HTTPS证书文件
//	MIAOQIA_INTERNAL_TLS_CERT / KEY / CA  内部mTLS证书、私钥及CA；development 下配置后内部端口与内部客户端同样使用 mTLS
//	MIAOQIA_INTERNAL_ALLOWED_PEERS  精确SPIFFE URI SAN白名单
//	MIAOQIA_RELAY_DSN_TEMPLATE    中继连接串模板，{db} 替换为数据库代码
//	OTEL_EXPORTER_OTLP_ENDPOINT   追踪导出地址（OTLP/gRPC）
package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/twmb/franz-go/pkg/kgo"
	"go.yaml.in/yaml/v3"

	"github.com/superailabs/miaoqia/services/contracts/events"
	"github.com/superailabs/miaoqia/services/contracts/publicspec"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/outbox"
	"github.com/superailabs/miaoqia/services/kernel/relay"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	"github.com/superailabs/miaoqia/services/kernel/scheduler"
	"github.com/superailabs/miaoqia/services/kernel/tracing"
	"github.com/superailabs/miaoqia/services/kernel/transportsecurity"
	"github.com/superailabs/miaoqia/services/subsystems/aiplatform"
	"github.com/superailabs/miaoqia/services/subsystems/assessment"
	"github.com/superailabs/miaoqia/services/subsystems/channels"
	"github.com/superailabs/miaoqia/services/subsystems/commerce"
	commerceapi "github.com/superailabs/miaoqia/services/subsystems/commerce/api"
	commerceremote "github.com/superailabs/miaoqia/services/subsystems/commerce/api/remote"
	"github.com/superailabs/miaoqia/services/subsystems/customercontext"
	ccapi "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
	ccremote "github.com/superailabs/miaoqia/services/subsystems/customercontext/api/remote"
	"github.com/superailabs/miaoqia/services/subsystems/detection"
	detectionapi "github.com/superailabs/miaoqia/services/subsystems/detection/api"
	detectionremote "github.com/superailabs/miaoqia/services/subsystems/detection/api/remote"
	"github.com/superailabs/miaoqia/services/subsystems/gateway"
	"github.com/superailabs/miaoqia/services/subsystems/governance"
	"github.com/superailabs/miaoqia/services/subsystems/identity"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	identityremote "github.com/superailabs/miaoqia/services/subsystems/identity/api/remote"
	"github.com/superailabs/miaoqia/services/subsystems/learning"
	"github.com/superailabs/miaoqia/services/subsystems/operations"
	"github.com/superailabs/miaoqia/services/subsystems/pursuit"
	pursuitapi "github.com/superailabs/miaoqia/services/subsystems/pursuit/api"
	pursuitremote "github.com/superailabs/miaoqia/services/subsystems/pursuit/api/remote"
	"github.com/superailabs/miaoqia/services/subsystems/research"
	researchapi "github.com/superailabs/miaoqia/services/subsystems/research/api"
	"github.com/superailabs/miaoqia/services/subsystems/search"
)

// modules 是本单元全部子系统；顺序即启动顺序（提供绑定的子系统在前：gateway 的对象页依赖 commerce、customer-context 与 detection）。
var modules = []func() runtime.Module{
	identity.Module, governance.Module, commerce.Module, aiplatform.Module,
	search.Module, customercontext.Module, detection.Module, gateway.Module, research.Module, assessment.Module, pursuit.Module,
	learning.Module, channels.Module, operations.Module,
}

// remote 是可切换为远程绑定的子系统：provide 以远程客户端登记它提供的全部绑定；autoload 为真时，
// 未配置为远程的该子系统随任何角色在本进程加载（identity 是全部子系统的授权依赖）。
type remote struct {
	autoload bool
	provide  func(url string, b *runtime.Bindings) error
}

// remotes 是可切换为远程绑定的接口：子系统 → 远程客户端与登记。远程客户端经内部 mTLS 接口以服务主体调用。
var remotes = map[string]remote{
	identityapi.Name: {autoload: true, provide: func(u string, b *runtime.Bindings) error {
		c, err := identityremote.NewAuthorizer(u)
		if err != nil {
			return err
		}
		b.Provide(identityapi.AuthorizerBinding, c)
		resolver, ok := c.(identityapi.SessionResolver)
		if !ok {
			return fmt.Errorf("identity remote missing session resolver")
		}
		b.Provide(identityapi.SessionBinding, resolver)
		directory, ok := c.(identityapi.Directory)
		if !ok {
			return fmt.Errorf("identity remote missing directory")
		}
		b.Provide(identityapi.DirectoryBinding, directory)
		sessions, ok := c.(identityapi.ChannelSessions)
		if !ok {
			return fmt.Errorf("identity remote missing channel sessions")
		}
		b.Provide(identityapi.ChannelSessionsBinding, sessions)
		approvals, ok := c.(identityapi.Approvals)
		if !ok {
			return fmt.Errorf("identity remote missing approvals")
		}
		b.Provide(identityapi.ApprovalsBinding, approvals)
		reader, ok := c.(identityapi.ApprovalReader)
		if !ok {
			return fmt.Errorf("identity remote missing approval reader")
		}
		b.Provide(identityapi.ApprovalReaderBinding, reader)
		return nil
	}},
	ccapi.Name: {provide: func(u string, b *runtime.Bindings) error {
		reader, err := ccremote.NewContextReader(u)
		if err != nil {
			return err
		}
		b.Provide(ccapi.ContextBinding, reader)
		policies, err := ccremote.NewPolicyReader(u)
		if err != nil {
			return err
		}
		b.Provide(ccapi.PolicyBinding, policies)
		access, err := ccremote.NewObjectiveAccess(u)
		if err != nil {
			return err
		}
		b.Provide(ccapi.AccessBinding, access)
		scope, err := ccremote.NewObjectiveScope(u)
		if err != nil {
			return err
		}
		b.Provide(ccapi.ScopeBinding, scope)
		active, err := ccremote.NewActivePolicies(u)
		if err != nil {
			return err
		}
		b.Provide(ccapi.ActivePoliciesBinding, active)
		return nil
	}},
	// 对象页（PRD 第4段）：gateway 经 commerce 计量查看与判断数据覆盖、经 detection 读取信号固定的求值输入（均以用户主体转交）；
	// 仿真报告（PRD 第7段）：learning 经 commerce 按查看者判断代表样本的数据覆盖；
	// 简报（PRD 第5段）：channels 经 detection 读取简报条目与信号卡片、在渠道内处理（以收件人或点击者的用户主体转交）
	commerceapi.Name: {provide: func(u string, b *runtime.Bindings) error {
		meter, err := commerceremote.NewMetering(u)
		if err != nil {
			return err
		}
		b.Provide(commerceapi.MeteringBinding, meter)
		coverage, err := commerceremote.NewCoverage(u)
		if err != nil {
			return err
		}
		b.Provide(commerceapi.CoverageBinding, coverage)
		return nil
	}},
	detectionapi.Name: {provide: func(u string, b *runtime.Bindings) error {
		explainer, err := detectionremote.NewExplainer(u)
		if err != nil {
			return err
		}
		b.Provide(detectionapi.ExplainerBinding, explainer)
		briefing, err := detectionremote.NewBriefing(u)
		if err != nil {
			return err
		}
		b.Provide(detectionapi.BriefingBinding, briefing)
		// C-14：pursuit 的创建面板读取信号的候选负责人（以调用者的用户主体转交）
		candidates, err := detectionremote.NewCandidates(u)
		if err != nil {
			return err
		}
		b.Provide(detectionapi.CandidatesBinding, candidates)
		return nil
	}},
	// 跟进（PRD 第6段）：channels 的卡片“跟进”与提醒卡片“完成”经 pursuit 的渠道内动作接口、授权被拒通知经持续跟踪读取（以点击者或收件人的用户主体转交）
	pursuitapi.Name: {provide: func(u string, b *runtime.Bindings) error {
		actions, err := pursuitremote.NewActions(u)
		if err != nil {
			return err
		}
		b.Provide(pursuitapi.ActionsBinding, actions)
		// C-11/C-12：持续跟踪的授权被拒通知以操作者本人再检查
		trackings, err := pursuitremote.NewTrackings(u)
		if err != nil {
			return err
		}
		b.Provide(pursuitapi.TrackingsBinding, trackings)
		return nil
	}},
}

func envKey(sub, key string) string {
	return "MIAOQIA_" + strings.ToUpper(strings.ReplaceAll(sub, "-", "_")) + "_" + key
}

type manifest struct {
	Roles map[string]runtime.RoleSpec `yaml:"roles"`
}

type registry struct {
	Subsystems map[string]struct {
		Language   string   `yaml:"language"`
		Unit       string   `yaml:"unit"`
		Database   string   `yaml:"database"`
		DataScopes []string `yaml:"data_scopes"`
	} `yaml:"subsystems"`
}

func readYAML(path string, out any) error {
	b, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return yaml.Unmarshal(b, out)
}

func main() {
	role := flag.String("role", "", "进程角色")
	flag.Parse()
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	var err error
	switch {
	case flag.Arg(0) == "migrate":
		if flag.NArg() != 1 {
			err = fmt.Errorf("迁移不接受额外位置参数；请使用 -role <角色> migrate")
		} else {
			err = migrate(ctx, log, *role)
		}
	case flag.Arg(0) == "grant" && flag.NArg() == 4:
		err = identity.Grant(ctx, os.Getenv(envKey("identity", "OPENFGA_URL")), flag.Arg(1), flag.Arg(2), flag.Arg(3))
	case flag.Arg(0) == "search-build":
		err = publicSearchBuild(ctx, *role, flag.Args()[1:], os.Stdin, os.Stdout)
	case *role != "":
		err = run(ctx, log, *role)
	default:
		flag.Usage()
		os.Exit(2)
	}
	if err != nil && !errors.Is(err, context.Canceled) {
		log.Error("退出", "error", err)
		os.Exit(1)
	}
}

func deployDir() string {
	if d := os.Getenv("MIAOQIA_DEPLOY_DIR"); d != "" {
		return d
	}
	return "deploy"
}

func migrate(ctx context.Context, log *slog.Logger, role string) error {
	if role == "" {
		role = "api"
	}
	spec, scopes, inventory, err := loadRole(role)
	if err != nil {
		return err
	}
	if scopes["search"] == "public" {
		return migratePublicSearch(ctx, log)
	}
	for _, mk := range modules {
		m := mk()
		entry, registered := inventory.Subsystems[m.Name]
		if _, selected := scopes[m.Name]; !selected || m.Database == "" || !registered || entry.Database == "" {
			continue
		}
		dsn := os.Getenv(envKey(m.Name, "DB_OWNER_DSN"))
		if dsn == "" {
			return fmt.Errorf("未配置 %s", envKey(m.Name, "DB_OWNER_DSN"))
		}
		if err := db.Migrate(ctx, dsn, m.Database+"_app", m.Migrations); err != nil {
			return fmt.Errorf("%s 迁移失败：%w", m.Name, err)
		}
		log.Info("迁移完成", "subsystem", m.Name, "database", m.Database, "scope", scopes[m.Name], "cell", spec.Cell)
	}
	return nil
}

func run(ctx context.Context, log *slog.Logger, role string) error {
	shutdown, err := tracing.Setup(ctx, "platform", role)
	if err != nil {
		return err
	}
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdown(sctx)
	}()
	brokers := strings.Split(os.Getenv("MIAOQIA_KAFKA_BROKERS"), ",")
	if role == "outbox-relay" {
		return runRelay(ctx, log, brokers)
	}
	loaded, envs, closeAll, err := assemble(ctx, log, role, brokers)
	defer closeAll()
	if err != nil {
		return err
	}
	names := make([]string, 0, len(loaded))
	for _, m := range loaded {
		names = append(names, m.Name)
	}
	sort.Strings(names)
	log.Info("进程角色启动", "role", role, "subsystems", names)

	switch role {
	case "api", publicSearchAPI:
		return serveAPI(ctx, log, loaded, envs, role == "api")
	case "consumer", publicSearchConsumer:
		consumerContext, cancel := context.WithCancel(ctx)
		defer cancel()
		errc := make(chan error, 16)
		n := 0
		for i, m := range loaded {
			if m.Consumers == nil {
				continue
			}
			for _, c := range m.Consumers(envs[i]) {
				n++
				go func() { errc <- c.Run(consumerContext) }()
			}
		}
		log.Info("事件消费者", "count", n)
		for range n {
			if err := <-errc; err != nil && !errors.Is(err, context.Canceled) {
				return err
			}
		}
		<-ctx.Done()
		return nil
	case "scheduler":
		return runScheduler(ctx, log, loaded, envs)
	case publicSearchWorker:
		return runPublicSearchWorker(ctx, envs[0])
	default:
		<-ctx.Done() // workflow-worker 的任务随所属里程碑加入
		return nil
	}
}

// openDB 打开子系统数据库（测试替换为不连接的实现）。
var openDB = db.OpenWithOptions

// assemble 按角色与绑定配置加载并启动子系统（登记绑定），不开始服务或消费；返回的 closeAll 关闭已打开的数据库。
// 被加载子系统所依赖的绑定在这里必须全部可解析，否则子系统的 Start 返回错误，进程不启动。
func assemble(ctx context.Context, log *slog.Logger, role string, brokers []string) ([]runtime.Module, []*runtime.Env, func(), error) {
	var closers []func()
	closeAll := func() {
		for _, c := range closers {
			c()
		}
	}
	spec, scopes, inventory, err := loadRole(role)
	if err != nil {
		return nil, nil, closeAll, err
	}
	if scopes["search"] == "public" {
		return assemblePublicSearch(ctx, log, role, brokers)
	}
	want := map[string]bool{}
	for _, s := range spec.Subsystems {
		want[s] = true
	}
	// 被加载子系统依赖的接口：本地绑定由提供方子系统随本进程启动时登记；配置为远程绑定的子系统视为已拆出，
	// 不在本进程加载，调用经其远程客户端
	bindings := runtime.NewBindings()
	for sub, r := range remotes {
		if os.Getenv("MIAOQIA_BINDING_"+strings.ToUpper(strings.ReplaceAll(sub, "-", "_"))) == "remote" {
			if err := r.provide(os.Getenv(envKey(sub, "URL")), bindings); err != nil {
				return nil, nil, closeAll, err
			}
			delete(want, sub)
			log.Info("远程绑定", "subsystem", sub, "url", os.Getenv(envKey(sub, "URL")))
		} else if r.autoload {
			want[sub] = true
		}
	}
	for name := range want {
		if _, exists := scopes[name]; exists {
			continue
		}
		entry := inventory.Subsystems[name]
		if entry.Unit != "platform" {
			return nil, nil, closeAll, fmt.Errorf("本地绑定 %s 不属于 platform", name)
		}
		scope, err := runtime.InstanceScope(name, nil, spec.Cell, entry.DataScopes)
		if err != nil {
			return nil, nil, closeAll, err
		}
		scopes[name] = scope
	}
	var loaded []runtime.Module
	var envs []*runtime.Env
	for _, mk := range modules {
		m := mk()
		if !want[m.Name] {
			continue
		}
		env := &runtime.Env{DataScope: scopes[m.Name], Cell: spec.Cell, Role: role, Brokers: brokers, Log: log.With("subsystem", m.Name), Bindings: bindings,
			Config: func(k string) string { return os.Getenv(envKey(m.Name, k)) }}
		if m.Database != "" && (m.Consumers != nil || m.Routes != nil || m.Start != nil) {
			opts, err := db.PoolOptionsFor(m.Name, env.Config("DB_MAX_CONNS"))
			if err != nil {
				return nil, nil, closeAll, fmt.Errorf("%s 数据库连接池配置：%w", m.Name, err)
			}
			d, err := openDB(ctx, os.Getenv(envKey(m.Name, "DB_DSN")), opts)
			if err != nil {
				return nil, nil, closeAll, fmt.Errorf("%s 数据库：%w", m.Name, err)
			}
			closers = append(closers, d.Close)
			env.DB = d
		}
		if m.Start != nil {
			if err := m.Start(ctx, env); err != nil {
				return nil, nil, closeAll, fmt.Errorf("%s 启动失败：%w", m.Name, err)
			}
		}
		loaded, envs = append(loaded, m), append(envs, env)
	}
	return loaded, envs, closeAll, nil
}

func apiHandlers(ctx context.Context, loaded []runtime.Module, envs []*runtime.Env, webSession bool) (http.Handler, http.Handler, error) {
	public, internal := http.NewServeMux(), http.NewServeMux()
	for i, m := range loaded {
		if m.Routes != nil {
			m.Routes(envs[i], public, internal)
		}
		if m.Name == researchapi.Name {
			if err := registerA02Research(public, envs[i]); err != nil {
				return nil, nil, err
			}
		}
	}
	var resolver identityapi.SessionResolver
	for _, env := range envs {
		if value, ok := runtime.Lookup[identityapi.SessionResolver](env.Bindings, identityapi.SessionBinding); ok {
			resolver = value
			break
		}
	}
	public.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		detail := "route not found"
		if strings.HasPrefix(r.URL.Path, "/v1/watches") {
			detail = "route not found; use /v1/search/watches (GET/POST), /v1/search/watches/{watchID}, or /v1/search/watches/{watchID}/hits"
		}
		writePlatformProblemDetail(w, http.StatusNotFound, "not_found", detail)
	})
	issuer := os.Getenv("MIAOQIA_GATEWAY_ISSUER")
	pub, err := gateway.Public(ctx, issuer, os.Getenv("MIAOQIA_GATEWAY_AUDIENCE"), public, resolver)
	if err != nil {
		return nil, nil, err
	}
	if webSession {
		pub = gateway.WebSession(pub, gateway.WebSessionConfig{
			Issuer:      issuer,
			Development: transportsecurity.Development(),
			DevTokenURL: os.Getenv("MIAOQIA_WEB_DEV_TOKEN_URL"),
			DevSubject:  os.Getenv("MIAOQIA_WEB_DEV_SUBJECT"),
			DevTenant:   os.Getenv("MIAOQIA_WEB_DEV_TENANT"),
			DevCell:     os.Getenv("MIAOQIA_WEB_DEV_CELL"),
		})
	}
	basePub := pub
	pub = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if (r.URL.Path == "/openapi.json" || r.URL.Path == "/v1/openapi.json") && (r.Method == http.MethodGet || r.Method == http.MethodHead) {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.Header().Set("Cache-Control", "public, max-age=300")
			w.WriteHeader(http.StatusOK)
			if r.Method == http.MethodGet {
				_, _ = w.Write(publicspec.SpecJSON)
			}
			return
		}
		basePub.ServeHTTP(w, r)
	})
	return pub, internal, nil
}

func serveAPI(ctx context.Context, log *slog.Logger, loaded []runtime.Module, envs []*runtime.Env, cellAPI bool) error {
	pub, internal, err := apiHandlers(ctx, loaded, envs, cellAPI)
	if err != nil {
		return err
	}
	addr := func(k, def string) string {
		if v := os.Getenv(k); v != "" {
			return v
		}
		return def
	}
	servers := []*http.Server{
		{Addr: addr("MIAOQIA_HTTP_ADDR", ":8090"), Handler: pub, ReadHeaderTimeout: 10 * time.Second},
	}
	if cellAPI {
		server := &http.Server{Addr: addr("MIAOQIA_INTERNAL_ADDR", ":8091"), Handler: internal, ReadHeaderTimeout: 10 * time.Second}
		// Internal mTLS is mandatory outside development and used in development whenever configured.
		if !transportsecurity.Plaintext() {
			tlsConfig, err := transportsecurity.Config("MIAOQIA_INTERNAL_TLS", true)
			if err != nil {
				return err
			}
			if os.Getenv("MIAOQIA_INTERNAL_ALLOWED_PEERS") == "" {
				return fmt.Errorf("missing internal peer allowlist")
			}
			server.TLSConfig = tlsConfig
		}
		servers = append(servers, server)
	}
	if !transportsecurity.Development() {
		servers[0].TLSConfig = &tls.Config{MinVersion: tls.VersionTLS13}
		for _, key := range []string{"MIAOQIA_PUBLIC_TLS_CERT", "MIAOQIA_PUBLIC_TLS_KEY"} {
			if os.Getenv(key) == "" {
				return fmt.Errorf("missing %s", key)
			}
		}
	}
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		for _, s := range servers {
			_ = s.Shutdown(sctx)
		}
	}()
	errc := make(chan error, len(servers))
	for _, s := range servers {
		go func() {
			if s.TLSConfig == nil {
				errc <- s.ListenAndServe()
			} else if s == servers[0] {
				errc <- s.ListenAndServeTLS(os.Getenv("MIAOQIA_PUBLIC_TLS_CERT"), os.Getenv("MIAOQIA_PUBLIC_TLS_KEY"))
			} else {
				errc <- s.ListenAndServeTLS("", "")
			}
		}()
		log.Info("监听", "addr", s.Addr)
	}
	var searchWarmed, capsWarmed bool
	for i, m := range loaded {
		env := envs[i]
		if !searchWarmed {
			if warmup, ok := runtime.Lookup[func(context.Context) error](env.Bindings, publicSearchWarmupBinding); ok {
				searchWarmed = true
				go func(w func(context.Context) error) {
					wctx, cancel := context.WithTimeout(ctx, 10*time.Second)
					defer cancel()
					if err := w(wctx); err != nil {
						log.Warn("OpenSearch 预热未就绪", "error", err)
					} else {
						log.Info("OpenSearch 预热完成")
					}
				}(warmup)
			}
		}
		if !capsWarmed {
			if warmup, ok := runtime.Lookup[func(context.Context) error](env.Bindings, "gateway.CapabilitiesWarmup"); ok {
				capsWarmed = true
				go func(w func(context.Context) error) {
					wctx, cancel := context.WithTimeout(ctx, 15*time.Second)
					defer cancel()
					if err := w(wctx); err != nil {
						log.Warn("Capabilities 预热未就绪", "error", err)
					} else {
						log.Info("Capabilities 预热完成")
					}
				}(warmup)
			}
		}
		if (m.Name == "identity" || m.Name == "customer-context") && env.DB != nil && env.DB.Pool != nil {
			go func(sub string, database *db.DB) {
				wctx, cancel := context.WithTimeout(ctx, 3*time.Second)
				defer cancel()
				if err := database.Pool.Ping(wctx); err != nil {
					log.Warn("数据库连接池预热未就绪", "subsystem", sub, "error", err)
				} else {
					log.Info("数据库连接池预热完成", "subsystem", sub)
				}
			}(m.Name, env.DB)
		}
	}
	select {
	case <-ctx.Done():
	case err := <-errc:
		return err
	}
	return nil
}

func runRelay(ctx context.Context, log *slog.Logger, brokers []string) error {
	var reg registry
	if err := readYAML(filepath.Join(deployDir(), "subsystems.yaml"), &reg); err != nil {
		return err
	}
	selection, scoped := os.LookupEnv("MIAOQIA_RELAY_SOURCES")
	sources, err := relaySources(reg, os.Getenv("MIAOQIA_RELAY_DSN_TEMPLATE"), selection, scoped)
	if err != nil {
		return err
	}
	if scoped && (len(brokers) == 0 || slices.ContainsFunc(brokers, func(broker string) bool { return strings.TrimSpace(broker) == "" })) {
		return fmt.Errorf("公共发件箱中继需要有效的 MIAOQIA_KAFKA_BROKERS")
	}
	transport, err := transportsecurity.KafkaOptions()
	if err != nil {
		return err
	}
	prod, err := kgo.NewClient(append(transport, kgo.SeedBrokers(brokers...),
		kgo.RecordPartitioner(kgo.StickyKeyPartitioner(nil)))...)
	if err != nil {
		return err
	}
	defer prod.Close()
	log.Info("发件箱中继启动", "databases", len(sources), "public_scope", scoped)
	return (&relay.Relay{Sources: sources, Producer: prod, Log: log}).Run(ctx)
}

type publicRelaySpec struct {
	topicNamespace    string
	allowedNamespaces []string
}

var publicRelaySources = map[string]publicRelaySpec{
	"acquisition":         {topicNamespace: "acquisition", allowedNamespaces: []string{"acquisition"}},
	"evidence":            {topicNamespace: "evidence", allowedNamespaces: []string{"evidence"}},
	"domain-intelligence": {topicNamespace: "domain", allowedNamespaces: []string{"domain", "tendering", "investment", "org", "credit"}},
	"entity-graph":        {topicNamespace: "entity", allowedNamespaces: []string{"entity"}},
}

func relaySources(reg registry, template, selection string, scoped bool) ([]relay.Source, error) {
	if !strings.Contains(template, "{db}") {
		return nil, fmt.Errorf("MIAOQIA_RELAY_DSN_TEMPLATE 必须包含 {db}")
	}
	var sources []relay.Source
	if scoped {
		seen := map[string]bool{}
		for index, name := range strings.Split(selection, ",") {
			name = strings.TrimSpace(name)
			entry, registered := reg.Subsystems[name]
			spec, allowed := publicRelaySources[name]
			if !registered || !allowed || entry.Database == "" || !slices.Contains(entry.DataScopes, "public") {
				return nil, fmt.Errorf("MIAOQIA_RELAY_SOURCES 第 %d 项不是已注册的公共事件来源", index+1)
			}
			if seen[name] {
				return nil, fmt.Errorf("MIAOQIA_RELAY_SOURCES 重复选择 %s", name)
			}
			for other, otherEntry := range reg.Subsystems {
				if other != name && otherEntry.Database == entry.Database {
					return nil, fmt.Errorf("%s 的数据库在子系统索引中重复", name)
				}
			}
			seen[name] = true
			dsn := strings.ReplaceAll(template, "{db}", entry.Database)
			config, err := pgx.ParseConfig(dsn)
			if err != nil || config.Database != entry.Database || config.RuntimeParams["role"] != "" || config.RuntimeParams["options"] != "" {
				return nil, fmt.Errorf("MIAOQIA_RELAY_DSN_TEMPLATE 未为 %s 解析出有效的专用数据库连接", name)
			}
			sources = append(sources, relay.Source{Name: name, DSN: dsn, Validate: publicRelayValidator(name, spec)})
		}
	} else {
		for name, entry := range reg.Subsystems {
			if entry.Database != "" {
				sources = append(sources, relay.Source{Name: name, DSN: strings.ReplaceAll(template, "{db}", entry.Database)})
			}
		}
	}
	if len(sources) == 0 {
		return nil, fmt.Errorf("发件箱中继未选到任何数据库")
	}
	sort.Slice(sources, func(left, right int) bool { return sources[left].Name < sources[right].Name })
	return sources, nil
}

func publicRelayValidator(name string, spec publicRelaySpec) func(string, []byte) error {
	expectedTopic := outbox.Topic(reqctx.ZonePublic, "", spec.topicNamespace)
	expectedSource := "miaoqia/" + name
	return func(topic string, raw []byte) error {
		if topic != expectedTopic {
			return fmt.Errorf("事件主题超出公共来源范围")
		}
		var envelope outbox.Envelope
		if json.Unmarshal(raw, &envelope) != nil || envelope.CheckTopic(topic) != nil {
			return fmt.Errorf("事件信封不符合公共主题契约")
		}
		if envelope.Source != expectedSource || !slices.Contains(spec.allowedNamespaces, envelope.Namespace()) {
			return fmt.Errorf("事件归属与公共来源不符")
		}
		schema, err := events.Schema(envelope.Type)
		if err != nil || events.Validate(schema, envelope.Data) != nil {
			return fmt.Errorf("事件载荷不符合公共来源契约")
		}
		return nil
	}
}

// runScheduler 运行已加载子系统声明的周期任务（runtime.Module.Jobs，kernel/scheduler）。任务在所属子系统的数据库上取咨询锁，
// 主备两个实例同时运行时同一任务同一时刻只在一个实例上执行。没有任务时只等待退出。
func runScheduler(ctx context.Context, log *slog.Logger, loaded []runtime.Module, envs []*runtime.Env) error {
	jobs, err := collectJobs(loaded, envs)
	if err != nil {
		return err
	}
	names := make([]string, 0, len(jobs))
	for _, j := range jobs {
		names = append(names, j.Name)
	}
	log.Info("定时任务", "count", len(jobs), "jobs", names)
	if len(jobs) == 0 {
		<-ctx.Done()
		return nil
	}
	return (&scheduler.Runner{Jobs: jobs, Log: log}).Run(ctx)
}

// collectJobs 收集并校验已加载子系统的周期任务。按租户的任务依赖 identity.Tenants（只有本地绑定），
// identity 配置为远程时这些子系统声明任务失败，scheduler 角色不启动。
func collectJobs(loaded []runtime.Module, envs []*runtime.Env) ([]scheduler.Bound, error) {
	var jobs []scheduler.Bound
	for i, m := range loaded {
		if m.Jobs != nil {
			declared, err := m.Jobs(envs[i])
			if err != nil {
				return nil, fmt.Errorf("%s 定时任务：%w", m.Name, err)
			}
			for _, j := range declared {
				jobs = append(jobs, scheduler.Bound{Job: j, DB: envs[i].DB})
			}
		}
		if envs[i].DB != nil {
			subDB := envs[i].DB
			opts := db.DefaultPruneOptions(envs[i].DataScope)
			jobs = append(jobs, scheduler.Bound{
				Job: scheduler.Job{
					Name:    m.Name + ".prune-kernel-tables",
					Every:   time.Hour,
					Timeout: 5 * time.Minute,
					Run: func(ctx context.Context) (int, error) {
						res, err := subDB.PruneKernelTables(ctx, opts)
						return int(res.OutboxDeleted + res.InboxDeleted), err
					},
				},
				DB: subDB,
			})
		}
	}
	return jobs, scheduler.Validate(jobs)
}
