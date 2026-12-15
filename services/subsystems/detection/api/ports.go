package api

import (
	"context"
	"errors"
	"time"
)

// 以下是匹配的出站端口（detection.md 第3节 candidate_generator 与 matcher 的视图组装）：
//
//   - Candidates 是订阅反查（search 的反查索引）：给定一条公共事实版本，返回本 cell 中可能命中的租户。只返回租户，进入租户处理前
//     detection 仍按该租户的生效策略与启用领域集合判断（detection.md 第9节）；
//   - Facts 是视图组装的读取（domain-intelligence 的事实视图投影与 entity-graph 的关联视图项）：给定一条公共事实版本，
//     返回其中的求值单位（如结果公告中的每条中标结果）及其视图字段、关联视图项、证据与展示字段。
//
// search percolator 的生产接口与最小持久化索引已装配；未装配时使用 NotWired 或失败关闭，
// 不以空数据冒充“没有信号”。测试与演示使用标明为夹具的内存实现（api/facttest）。

// ErrNotWired 表示匹配适配器没有接入。
var ErrNotWired = errors.New("detection：匹配适配器未接入")

// ErrReadDenied 表示该租户的 monitoring 读取被数据平面拒绝（来源权利或委托不覆盖该租户）：匹配跳过该租户，不重试。
var ErrReadDenied = errors.New("detection：事实读取被拒绝")

// FactRef 是一条公共事实版本（domain.fact.upserted.v1 的载荷与信封）。
type FactRef struct {
	ID            string
	Version       int64
	ObjectType    string
	InfoDomain    string
	ChangedFields []string
	EventID       string
	EventTime     time.Time
}

// Evidence 是视图字段的证据元数据（键为视图路径，如 fact.winner.org_id 或 fact.categories）。
type Evidence struct {
	Confidence float64
	Method     string // rule / model / manual
	Suspect    bool
}

// Subject 是求值单位的对象引用（契约 SubjectRef，type 为 domain_fact）：事实标识与版本，以及事实内的部分（如中标结果 bdr_）。
type Subject struct {
	ID      string
	Version int64
	PartID  string
}

// ItemRef 是视图快照中一项的对象与版本（ExplainSignal 的 inputs.view_items）。
type ItemRef struct {
	Name    string
	ID      string
	Version int64
	Domain  string
}

// Display 是收件箱行的展示字段（来自事实视图，不参与求值）。AmountValue 为空表示金额未公布，不以预算或其他金额代替。
type Display struct {
	Title                 string
	WinnerOrgID           string
	WinnerName            string
	AmountValue           string // 十进制金额文本，如 18000000 或 1234.50
	AmountCurrency        string
	AmountCNY             *int64 // 人民币元（整数），用于金额筛选与排序；非人民币或未公布为空
	Location              string
	Categories            []string
	SubjectCategories     []string
	LotKey                string // 同一标包的键（同标包多家中标时相同）
	NoticeType            string
	DeadlineAt            string
	Stage                 string
	Method                string
	Brands                []string
	SearchKeywords        []string
	SemanticTags          []string
	DecisionBrief         string
	Candidates            []string
	AuthorizationRequired *bool
	ProcurementCategory   string
	ProjectStage          string
	ConsortiumAllowed     *bool

	// 对象页的本租户信号分区（PRD 第4段 F3–F5）按这些字段查找信号：求值单位所在的采购项目与采购人（来自信号视图，不参与求值）。
	ProcurementProjectID string
	BuyerOrgID           string
	BuyerName            string
}

// Unit 是一个求值单位的视图（策略 DSL 第5.1节）。Key 在事实类型内唯一，是信号的去重键（同一目标对同一求值单位只有一条信号）。
// Fields 是事实视图字段（不含关联视图项）；Items 是关联视图项（如 winner.credit_flags），组装到 fact.<路径>；ItemDomains 是关联
// 视图项 → 提供它的信息领域（领域不在目标的启用领域集合中时该项不出现，读取为未知）。Domain 是提供事实类型的信息领域。
type Unit struct {
	Key         string
	FactType    string
	Domain      string
	Subject     Subject
	Event       string // 触发求值的领域事件类型（表达式中的 event.type）
	Fields      map[string]any
	Items       map[string]any
	ItemDomains map[string]string
	ItemRefs    []ItemRef
	Evidence    map[string]Evidence
	Display     Display
}

// Facts 读取一条公共事实版本中的求值单位。
type Facts interface {
	Units(ctx context.Context, ref FactRef) ([]Unit, error)
}

// Candidates 返回 cell 中可能命中该事实版本的租户（只用事件元数据粗筛，不读事实内容）。
type Candidates interface {
	Tenants(ctx context.Context, cell string, ref FactRef) ([]string, error)
}

// CandidateResolver 是带事实视图的反查适配器：detection 以某租户读到的求值单位调用，结果含该租户时才求值。
// search 用事实字段执行区域/品类过滤；未实现该接口的适配器只做粗筛。
type CandidateResolver interface {
	Candidates
	TenantsFor(ctx context.Context, cell string, ref FactRef, units []Unit) ([]string, error)
}

// TenantWatchMatcher 在单租户边界内同时核对目标策略订阅与 SavedSearchWatch 检索订阅，
// 幂等写入或撤回 SavedSearchWatch 命中流（swh_*），并返回仍需执行求值的目标标识列表：
// 非 nil 时仅对列表内目标求值（空切片表示无需目标求值）；nil 表示回退全量核对活跃目标。
type TenantWatchMatcher interface {
	Candidates
	MatchAndRecordWatches(ctx context.Context, cell string, ref FactRef, units []Unit) (objectiveIDs []string, err error)
}

// TenantWatchRetractor 在事实撤回（domain.fact.retracted.v1）时按租户清理并撤回活跃的 SavedSearchWatch 命中。
type TenantWatchRetractor interface {
	RetractWatchHits(ctx context.Context, cell string, ref FactRef) error
}

// ProjectLinks 是项目（prj_）到采购项目（pp_）的归属边读取（entity-graph 的 part_of，当前有效且已确认或置信度不低于 0.9 的边，
// PRD 第4段第13节第8项）：对象页按项目列出本租户信号时展开到采购项目。生产适配器尚未接入（NotWired 返回 ErrNotWired，调用方 503）。
type ProjectLinks interface {
	ProcurementProjects(ctx context.Context, project string) ([]string, error)
}

// NotWired 是缺省的匹配适配器：所有调用返回 ErrNotWired。
type NotWired struct{}

func (NotWired) ProcurementProjects(context.Context, string) ([]string, error) {
	return nil, ErrNotWired
}

func (NotWired) Units(context.Context, FactRef) ([]Unit, error)             { return nil, ErrNotWired }
func (NotWired) Tenants(context.Context, string, FactRef) ([]string, error) { return nil, ErrNotWired }
