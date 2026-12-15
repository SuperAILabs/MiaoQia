package api

import (
	"context"
	"errors"
	"time"
)

// ErrPercolatorNotReady 表示订阅反查索引尚未就绪（本 cell/租户没有任何已登记订阅）。
var ErrPercolatorNotReady = errors.New("search：订阅反查索引尚未就绪")

// PercolatorBinding 是 detection 使用的订阅反查接口。
const PercolatorBinding = "search.Percolator"

// FactUnit 是 search 反查所需的中性事实投影；search 不依赖 detection 的领域类型。
type FactUnit struct {
	FactType              string         `json:"fact_type"`
	Domain                string         `json:"domain"`
	Fields                map[string]any `json:"fields"`
	Region                string         `json:"region"`
	Categories            []string       `json:"categories"`
	SubjectCategories     []string       `json:"subject_categories,omitempty"`
	Title                 string         `json:"title,omitempty"`
	NoticeType            string         `json:"notice_type,omitempty"`
	Method                string         `json:"method,omitempty"`
	BuyerName             string         `json:"buyer_name,omitempty"`
	WinnerName            string         `json:"winner_name,omitempty"`
	Candidates            []string       `json:"candidates,omitempty"`
	Brands                []string       `json:"brands,omitempty"`
	SearchKeywords        []string       `json:"search_keywords,omitempty"`
	SemanticTags          []string       `json:"semantic_tags,omitempty"`
	DecisionBrief         string         `json:"decision_brief,omitempty"`
	AmountCNY             *int64         `json:"amount_cny,omitempty"`
	AuthorizationRequired *bool          `json:"authorization_required,omitempty"`
	SMEReserved           *bool          `json:"sme_reserved,omitempty"`
	ProcurementCategory   string         `json:"procurement_category,omitempty"`
	ProjectStage          string         `json:"project_stage,omitempty"`
	ConsortiumAllowed     *bool          `json:"consortium_allowed,omitempty"`
	ProcurementProjectID  string         `json:"procurement_project_id,omitempty"`
	DeadlineAt            string         `json:"deadline_at,omitempty"`
}

// Fact 是反查输入。Units 为 nil 时是不读事实内容的粗筛（只按 cell）；非 nil 时按单位过滤。
type Fact struct {
	Cell       string
	FactID     string
	Version    int64
	ObjectType string
	InfoDomain string
	Units      []FactUnit
}

// WatchQuery 是策略编译后的最小反查条件。注册与删除由 detection 专用命令调用。
type WatchQuery struct {
	ID                    string   `json:"id"`
	Tenant                string   `json:"tenant"`
	Cell                  string   `json:"cell"`
	FactTypes             []string `json:"fact_types"`
	Regions               []string `json:"regions"`
	Categories            []string `json:"categories"`
	ExcludeCategories     []string `json:"exclude_categories,omitempty"`
	NoticeTypes           []string `json:"notice_types,omitempty"`
	KeywordsAny           []string `json:"keywords_any,omitempty"`
	KeywordsAll           []string `json:"keywords_all,omitempty"`
	ExcludeKeywords       []string `json:"exclude_keywords,omitempty"`
	Brands                []string `json:"brands,omitempty"`
	Buyers                []string `json:"buyers,omitempty"`
	Winners               []string `json:"winners,omitempty"`
	MinAmountCNY          *int64   `json:"min_amount_cny,omitempty"`
	MaxAmountCNY          *int64   `json:"max_amount_cny,omitempty"`
	AuthorizationRequired *bool    `json:"authorization_required,omitempty"`
	ProcurementCategories []string `json:"procurement_categories,omitempty"`
	ExcludeProjectStages  []string `json:"exclude_project_stages,omitempty"`
	Stages                []string `json:"stages,omitempty"`
	QueryText             string   `json:"query_text,omitempty"`
	ConsortiumAllowed     *bool    `json:"consortium_allowed,omitempty"`
	SMEReserved           *bool    `json:"sme_reserved,omitempty"`
	ExcludeSMEReserved    *bool    `json:"exclude_sme_reserved,omitempty"`
	TitleKeywords         []string `json:"title_keywords,omitempty"`
	Methods               []string   `json:"methods,omitempty"`
	ExcludeMethods        []string   `json:"exclude_methods,omitempty"`
	TradingSystems        []string   `json:"trading_systems,omitempty"`
	EvaluationMethods     []string   `json:"evaluation_methods,omitempty"`
	Candidates            []string   `json:"candidates,omitempty"`
	Agencies              []string   `json:"agencies,omitempty"`
	ProjectOwners         []string   `json:"project_owners,omitempty"`
	SingleSourceSuppliers []string   `json:"single_source_suppliers,omitempty"`
	FundingSource         string     `json:"funding_source,omitempty"`
	Requirement           string     `json:"requirement,omitempty"`
	SMEPolicy             string     `json:"sme_policy,omitempty"`
	Identifier            string     `json:"identifier,omitempty"`
	ProjectID             string     `json:"project_id,omitempty"`
	MinBudgetCNY          *int64     `json:"min_budget_cny,omitempty"`
	MaxBudgetCNY          *int64     `json:"max_budget_cny,omitempty"`
	MinMaxPriceCNY        *int64     `json:"min_max_price_cny,omitempty"`
	MaxMaxPriceCNY        *int64     `json:"max_max_price_cny,omitempty"`
	MinAwardCNY           *int64     `json:"min_award_cny,omitempty"`
	MaxAwardCNY           *int64     `json:"max_award_cny,omitempty"`
	From                  *time.Time `json:"from,omitempty"`
	Before                *time.Time `json:"before,omitempty"`
	DeadlineFrom          *time.Time `json:"deadline_from,omitempty"`
	DeadlineBefore        *time.Time `json:"deadline_before,omitempty"`
	DocObtainFrom         *time.Time `json:"doc_obtain_from,omitempty"`
	DocObtainBefore       *time.Time `json:"doc_obtain_before,omitempty"`
	Tags                  []string   `json:"tags,omitempty"`
}

type WatchKind string

const (
	WatchKindObjective   WatchKind = "objective"
	WatchKindSavedSearch WatchKind = "saved_search"
)

type WatchMatch struct {
	TenantID  string
	WatchID   string
	Kind      WatchKind
	UnitIndex int // coarse match 为 -1，unit 精确匹配时为首个命中的 unit 下标
}

type Percolator interface {
	Register(context.Context, WatchQuery) error
	Remove(context.Context, string) error
	Percolate(context.Context, Fact) ([]string, error)
}

// WatchPercolator 扩展 Percolator：按租户隔离返回命中明细（目标订阅 obj_* 与检索订阅 swt_*），
// 并幂等记录 SavedSearchWatch 命中流（sea_watch_hits / swh_*）。
type WatchPercolator interface {
	Percolator
	MatchWatches(context.Context, Fact) ([]WatchMatch, error)
	RecordSavedWatchHits(context.Context, Fact, []WatchMatch) error
}

// WatchHitRetractor 当领域事实被显式撤回（domain.fact.retracted.v1）时，按租户边界将对应 sea_watch_hits 标为 retracted。
type WatchHitRetractor interface {
	RetractSavedWatchHits(ctx context.Context, factID string, factVersion int64) error
}
