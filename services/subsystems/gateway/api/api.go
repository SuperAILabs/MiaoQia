// Package api 是 gateway 的公开接口。规格见 docs/03-architecture/subsystems/gateway.md。
package api

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"
)

// Name 是子系统名。
const Name = "gateway"

// 对象页 BFF 的出站端口（PRD 第4段第8节；gateway.md 第10节）。BFF 不实现业务规则，只按调用方现场裁剪并组装分区：
//
//   - PublicData 是数据平面的对象读取：对象解析（entity-graph GetEntity：旧标识经合并历史解析，按口径与记录截止时点）与分区内容
//     （domain-intelligence GetFact / GetFactHistory / QueryFacts / GetProjectChain / GetDomainStatistics，entity-graph
//     GetEntityProfile / GetRelationships）。分区请求带口径（Basis），响应须回带同一口径，BFF 据此核对，不一致时不展示；
//   - EvidenceResolver 是 evidence 的 ResolveEvidence：按调用方（请求上下文中的租户与用途）当前的来源权利返回展示级别与该级别允许的内容；
//   - Entitlements 是 commerce 权益中的数据覆盖判断（区域、信息领域）。
//
// A02 的 procurement_project 事实、分区与 evidence 已可经 data-api 生产读取；未配置 data-api 时仍使用
// “未接入”实现（NotWired），调用返回 ErrNotWired，对象页与证据面板 503，分区为 unavailable，不以空数据冒充“没有记录”。
// entity-graph 对象、完整历史/统计分区与测试夹具仍由对应适配器提供。

// ErrNotWired 表示数据平面或权益适配器没有接入。
var ErrNotWired = errors.New("gateway：对象页适配器未接入")

// ErrNotFound 表示对象或证据不存在（按所用口径）。
var ErrNotFound = errors.New("gateway：对象或证据不存在")

// ErrSourceRightsDenied 表示目标公告或对象的来源权利已被撤销或拒绝访问。
var ErrSourceRightsDenied = errors.New("gateway：来源权利被拒绝")

// 视角（契约 View）。
const (
	ViewCurrent    = "current"
	ViewSignalTime = "signal_time"
)

// Pinned 是信号视图快照中固定的一项（对象与版本）。
type Pinned struct {
	Name    string
	ID      string
	Version int64
}

// Basis 是所用口径：current 为业务有效口径；signal_time 为当时已知口径，RecordedCutoff 为记录截止时点（信号的 evaluated_at），
// Pinned 为视图快照中固定的版本（按固定版本直接读取，不经截止时点重新解析）。
type Basis struct {
	View           string
	RecordedCutoff time.Time
	Pinned         []Pinned
}

// CanonicalPinned 返回按 (Name, ID, Version) 确定性排序的固定项副本。
func CanonicalPinned(items []Pinned) []Pinned {
	if len(items) == 0 {
		return nil
	}
	out := slices.Clone(items)
	slices.SortFunc(out, func(a, b Pinned) int {
		if c := strings.Compare(a.Name, b.Name); c != 0 {
			return c
		}
		if c := strings.Compare(a.ID, b.ID); c != 0 {
			return c
		}
		switch {
		case a.Version < b.Version:
			return -1
		case a.Version > b.Version:
			return 1
		default:
			return 0
		}
	})
	return out
}

// Same 判断两个口径是否相同（视角、记录截止时点与排序归一后的固定项）。
func (b Basis) Same(o Basis) bool {
	if b.View != o.View || !b.RecordedCutoff.Equal(o.RecordedCutoff) {
		return false
	}
	return slices.Equal(CanonicalPinned(b.Pinned), CanonicalPinned(o.Pinned))
}

// Merge 是一次合并或撤销（state 为 merged 或 reverted）。
type Merge struct {
	State string
	OrgID string
	At    time.Time
	Basis string
}

// Object 是解析后的对象。Type 为 procurement_project、project 或 organization；Region（行政区划代码）与 InfoDomain 用于覆盖判断。
type Object struct {
	ID           string
	RequestedID  string
	Type         string
	Name         string
	Region       string
	InfoDomain   string
	MergedFrom   []Merge
	CurrentMerge *Merge
}

// SectionRequest 是一个分区的读取。Categories 为“含我方品类”筛选（本租户档案品类，只用于本次查询，不写入公共数据）。
type SectionRequest struct {
	Object       Object
	Section      string
	Basis        Basis
	Cursor       string
	AnchorCursor string
	Limit        int
	Categories   []string
}

// SectionData 是分区内容。Status 为 ok、empty、unavailable、history_unavailable 或 not_connected；Basis 为实际所用口径。
type SectionData struct {
	Status        string
	ReasonCode    string
	Basis         Basis
	AsOf          time.Time
	TimeAxis      string
	CoverageStart time.Time
	StatsVersion  string
	Items         []map[string]any
	NextCursor    string
	AnchorNext    string
	LaterCount    *int
}

// PublicData 是数据平面的对象读取。
type PublicData interface {
	Resolve(ctx context.Context, id string, basis Basis) (*Object, error)
	Section(ctx context.Context, req SectionRequest) (*SectionData, error)
}

// NoticeData 是单条公共公告经权利准入与字段白名单裁剪后的只读详情。
type NoticeData struct {
	ID         string
	Version    int
	ProjectID  string
	Region     string
	InfoDomain string
	AsOf       time.Time
	SourceURL  string
	Notice     map[string]any
}

// NoticeReader 为可选扩展接口：支持按 ntc_* 公告标识读取单条公开公告详情。
type NoticeReader interface {
	ReadNotice(ctx context.Context, id string, basis Basis) (*NoticeData, error)
}

// OrganizationLookupItem 是按名称、别名或统一社会信用代码检索到的公开组织摘要。
type OrganizationLookupItem struct {
	OrgID             string     `json:"org_id"`
	Name              string     `json:"name"`
	USCC              string     `json:"uscc,omitempty"`
	IdentityBasis     string     `json:"identity_basis"`
	RegistryConfirmed bool       `json:"registry_confirmed"`
	MentionCount      int64      `json:"mention_count"`
	AwardCount        int64      `json:"award_count"`
	BuyerCount        int64      `json:"buyer_count"`
	LastSeenAt        *time.Time `json:"last_seen_at,omitempty"`
	Roles             []string   `json:"roles,omitempty"`
	MatchType         string     `json:"match_type,omitempty"`
}

// BrandLookupMatch 是组织检索词同时命中招采品牌时返回的聚合摘要。
type BrandLookupMatch struct {
	Brand            string     `json:"brand"`
	MatchedAlias     string     `json:"matched_alias,omitempty"`
	NoticeCount      int64      `json:"notice_count"`
	AwardNoticeCount int64      `json:"award_notice_count"`
	LatestAt         *time.Time `json:"latest_at,omitempty"`
	SampleNoticeID   string     `json:"sample_notice_id,omitempty"`
	Categories       []string   `json:"categories,omitempty"`
}

// OrganizationLookup 为可选扩展接口：按名称、别名或 USCC 检索经来源权利过滤的 org_* 主体。
type OrganizationLookup interface {
	LookupOrganizations(ctx context.Context, query, name, uscc string, limit int) ([]OrganizationLookupItem, error)
}

// OrganizationLookupWithBrands 为可选扩展接口：按名称、别名或 USCC 检索组织并返回匹配到的招采品牌摘要。
type OrganizationLookupWithBrands interface {
	LookupOrganizationsDetailed(ctx context.Context, query, name, uscc string, limit int) ([]OrganizationLookupItem, []BrandLookupMatch, error)
}

// 展示级别（契约 DisplayLevel），从宽到严。
const (
	FullText     = "full_text"
	Excerpt      = "excerpt"
	CitationOnly = "citation_only"
	NoDisplay    = "none"
)

// EvidenceSource 是证据的来源信息。
type EvidenceSource struct {
	Name, Title, URL string
	Reachable        bool
	UnreachableSince time.Time
}

// EvidenceInput 是派生证据的一项输入。
type EvidenceInput struct {
	ID           string
	DisplayLevel string
}

// Evidence 是解析后的证据（evidence 已按展示级别裁剪）。ObjectID 是证据所属的对象（覆盖判断）。
type Evidence struct {
	ID              string
	Kind            string // document / record / derivation
	DisplayLevel    string
	ReasonCode      string
	ObjectID        string
	Region          string
	InfoDomain      string
	Source          EvidenceSource
	SnapshotSavedAt time.Time
	MetadataOnly    bool
	Retracted       bool
	Snippet         string
	Context         string
	Locator         string
	RecordKey       string
	RecordValue     string
	Transform       string
	Inputs          []EvidenceInput
}

// EvidenceResolver 解析证据（purpose 为调用用途，例如 object_page）。
type EvidenceResolver interface {
	Resolve(ctx context.Context, id, purpose string) (*Evidence, error)
}

// Entitlements 判断对象是否在请求上下文中租户的数据覆盖范围内。
type Entitlements interface {
	Covered(ctx context.Context, object Object) (bool, error)
}

// NotWired 是缺省的适配器：所有调用返回 ErrNotWired。
type NotWired struct{}

func (NotWired) Resolve(context.Context, string, Basis) (*Object, error) { return nil, ErrNotWired }
func (NotWired) Section(context.Context, SectionRequest) (*SectionData, error) {
	return nil, ErrNotWired
}
func (NotWired) Covered(context.Context, Object) (bool, error) { return false, ErrNotWired }

// NotWiredEvidence 是缺省的证据适配器（返回 ErrNotWired）。
type NotWiredEvidence struct{}

func (NotWiredEvidence) Resolve(context.Context, string, string) (*Evidence, error) {
	return nil, ErrNotWired
}

type forwardedAuthContextKey struct{}

// WithForwardedAuth 把当前请求的原始 Bearer Authorization 头注入 ctx，仅用于网关内部状态只读代理。
func WithForwardedAuth(ctx context.Context, authz string) context.Context {
	if authz == "" {
		return ctx
	}
	return context.WithValue(ctx, forwardedAuthContextKey{}, authz)
}

// ForwardedAuth 从 ctx 取出上游透传的 Authorization 头（若存在）。
func ForwardedAuth(ctx context.Context) string {
	v, _ := ctx.Value(forwardedAuthContextKey{}).(string)
	return v
}

// CapabilitiesSources 描述四口径数据源漏斗指标。
type CapabilitiesSources struct {
	ConfiguredActive       int            `json:"configured_active"`
	Staged                 int            `json:"staged"`
	DeferredAccessReview   int            `json:"deferred_access_review"`
	Decommissioned         int            `json:"decommissioned"`
	FetchSucceeded7d       int            `json:"fetch_succeeded_7d"`
	NoticesProduced7d      int            `json:"notices_produced_7d"`
	CurrentlyHealthy       int            `json:"currently_healthy"`
	Degraded               int            `json:"degraded"`
	Unavailable            int            `json:"unavailable"`
	Revoked                int            `json:"revoked"`
	HealthStatus           string         `json:"health_status,omitempty"`
	DeferredBlockerReasons map[string]int `json:"deferred_blocker_reasons,omitempty"`
	DegradedReasons        map[string]int `json:"degraded_reasons,omitempty"`
}

// TrackCoverage 描述单条采购赛道的公告覆盖范围。
type TrackCoverage struct {
	Track               string     `json:"track"`
	NoticeCount         int64      `json:"notice_count"`
	EarliestPublishedAt *time.Time `json:"earliest_published_at,omitempty"`
	LatestPublishedAt   *time.Time `json:"latest_published_at,omitempty"`
	DenseWindowStart    *time.Time `json:"dense_window_start,omitempty"`
}

// ProvinceCoverage 描述省级行政区的公告覆盖范围。
type ProvinceCoverage struct {
	ProvinceCode        string     `json:"province_code"`
	NoticeCount         int64      `json:"notice_count"`
	EarliestPublishedAt *time.Time `json:"earliest_published_at,omitempty"`
	LatestPublishedAt   *time.Time `json:"latest_published_at,omitempty"`
}

// CategoryCoverage 描述单类采购品目的全库覆盖及中标/合同结果密度窗口。
type CategoryCoverage struct {
	Category            string     `json:"category"`
	NoticeCount         int64      `json:"notice_count"`
	ResultNoticeCount   int64      `json:"result_notice_count"`
	EarliestPublishedAt *time.Time `json:"earliest_published_at,omitempty"`
	LatestPublishedAt   *time.Time `json:"latest_published_at,omitempty"`
	DenseWindowStart    *time.Time `json:"dense_window_start,omitempty"`
}

// CapabilitiesCoverage 描述全库覆盖量、时间跨度、字段填充率与口径分配结构。
type CapabilitiesCoverage struct {
	TotalNotices        int64              `json:"total_notices"`
	TotalProjects       int64              `json:"total_projects"`
	EarliestPublishedAt *time.Time         `json:"earliest_published_at,omitempty"`
	LatestPublishedAt   *time.Time         `json:"latest_published_at,omitempty"`
	DenseWindowStart    *time.Time         `json:"dense_window_start,omitempty"`
	ByTrack             []TrackCoverage    `json:"by_track"`
	ByProvince          []ProvinceCoverage `json:"by_province"`
	ByCategory          []CategoryCoverage `json:"by_category,omitempty"`
	FillRates           map[string]float64 `json:"fill_rates"`
	AllocationMethodMix map[string]int64   `json:"allocation_method_mix,omitempty"`
}

// CapabilitiesSnapshot 是从 data-api 读取的运行态覆盖快照。
type CapabilitiesSnapshot struct {
	GeneratedAt time.Time            `json:"generated_at"`
	Sources     CapabilitiesSources  `json:"sources"`
	Coverage    CapabilitiesCoverage `json:"coverage"`
}

// ErrSearchIndexUnauthorized 表示下游 /v1/search/index-status 因调用方凭证被拒（HTTP 401/403），不得污染共享缓存。
var ErrSearchIndexUnauthorized = errors.New("gateway: search index status unauthorized")

// SearchIndexStatus 描述公共检索当前索引发布代数与截至时间。
type SearchIndexStatus struct {
	Available      bool       `json:"available"`
	Generation     string     `json:"generation,omitempty"`
	AsOf           *time.Time `json:"as_of,omitempty"`
	LastReplayedAt *time.Time `json:"last_replayed_at,omitempty"`
}

// CapabilitiesReader 读取 data-api 运行态覆盖与信源健康汇总。
type CapabilitiesReader interface {
	ReadCapabilities(ctx context.Context) (*CapabilitiesSnapshot, error)
}

// SearchIndexReader 读取 public-search-api 当前发布索引代数与截至时间。
type SearchIndexReader interface {
	SearchIndexStatus(ctx context.Context) (*SearchIndexStatus, error)
}

// AwardItemSearchQuery 是网关向下游 data-api 发起可比 SKU 单价检索的查询条件。
type AwardItemSearchQuery struct {
	Query          string
	Brand          string
	Model          string
	Category       string
	Region         string
	Buyer          string
	Winner         string
	Unit           string
	TaxRegime      string
	QuoteSources   []string
	DateFrom        *time.Time
	DateTo          *time.Time
	ComparableOnly  bool
	IncludeUnpriced bool
	Sort            string
	Limit          int
	Offset         int
}

// AwardItemDateBounds 描述命中 SKU 报价的时间跨度。
type AwardItemDateBounds struct {
	EarliestPublishedAt *time.Time `json:"earliest_published_at,omitempty"`
	LatestPublishedAt   *time.Time `json:"latest_published_at,omitempty"`
}

// AwardItemEvidenceRefs 仅暴露严格校验后的 ev_* 原文证据 ID，不携带内联原文。
type AwardItemEvidenceRefs struct {
	Item       string `json:"item,omitempty"`
	Brand      string `json:"brand,omitempty"`
	Model      string `json:"model,omitempty"`
	UnitPrice  string `json:"unit_price,omitempty"`
	TotalPrice string `json:"total_price,omitempty"`
	Winner     string `json:"winner,omitempty"`
}

// AwardItemPriceGroup 描述 (brand_canonical, model_norm, unit) 维度的可比单价分位区间。
type AwardItemPriceGroup struct {
	BrandCanonical       string           `json:"brand_canonical,omitempty"`
	ModelNorm            string           `json:"model_norm,omitempty"`
	Unit                 string           `json:"unit"`
	ComparableCount      int64            `json:"comparable_count"`
	DistinctProjectCount int64            `json:"distinct_project_count"`
	MinUnitPriceCNY      float64          `json:"min_unit_price_cny"`
	P25UnitPriceCNY      float64          `json:"p25_unit_price_cny"`
	P50UnitPriceCNY      float64          `json:"p50_unit_price_cny"`
	P75UnitPriceCNY      float64          `json:"p75_unit_price_cny"`
	MaxUnitPriceCNY      float64          `json:"max_unit_price_cny"`
	TaxRegimeMix         map[string]int64 `json:"tax_regime_mix,omitempty"`
}

// AwardItemQuoteItem 描述单条 SKU 报价明细记录（不含内联原文与来源标签）。
type AwardItemQuoteItem struct {
	QuoteID               string                 `json:"quote_id"`
	NoticeID              string                 `json:"notice_id"`
	NoticeType            string                 `json:"notice_type"`
	ProjectID             string                 `json:"project_id,omitempty"`
	LotKeyNorm            string                 `json:"lot_key_norm"`
	QuoteSource           string                 `json:"quote_source"`
	AttachmentName        string                 `json:"attachment_name,omitempty"`
	ItemName              string                 `json:"item_name"`
	BrandRaw              string                 `json:"brand_raw,omitempty"`
	BrandCanonical        string                 `json:"brand_canonical,omitempty"`
	ModelRaw              string                 `json:"model_raw,omitempty"`
	ModelNorm             string                 `json:"model_norm,omitempty"`
	SpecRaw               string                 `json:"spec_raw,omitempty"`
	ManufacturerName      string                 `json:"manufacturer_name,omitempty"`
	ManufacturerOrgID     string                 `json:"manufacturer_org_id,omitempty"`
	WinnerName            string                 `json:"winner_name,omitempty"`
	WinnerOrgID           string                 `json:"winner_org_id,omitempty"`
	BuyerName             string                 `json:"buyer_name,omitempty"`
	BuyerOrgID            string                 `json:"buyer_org_id,omitempty"`
	RegionCode            string                 `json:"region_code,omitempty"`
	ProvinceCode          string                 `json:"province_code,omitempty"`
	Categories            []string               `json:"categories"`
	PublishedAt           *time.Time             `json:"published_at,omitempty"`
	ObservedAt            time.Time              `json:"observed_at"`
	QuantityValue         *float64               `json:"quantity_value,omitempty"`
	QuantityUnitRaw       string                 `json:"quantity_unit_raw,omitempty"`
	QuantityUnitNorm      string                 `json:"quantity_unit_norm"`
	UnitPriceCNY          *float64               `json:"unit_price_cny,omitempty"`
	UnitPriceUnitRaw      string                 `json:"unit_price_unit_raw,omitempty"`
	UnitPriceUnitNorm     string                 `json:"unit_price_unit_norm"`
	TotalPriceCNY         *float64               `json:"total_price_cny,omitempty"`
	TaxRegime             string                 `json:"tax_regime"`
	DeliveryScope         string                 `json:"delivery_scope,omitempty"`
	PriceBasis            string                 `json:"price_basis"`
	IsComparableUnitPrice bool                   `json:"is_comparable_unit_price"`
	ComparabilityReason   string                 `json:"comparability_reason"`
	ArithmeticChecked     bool                   `json:"arithmetic_checked"`
	ArithmeticConsistent  *bool                  `json:"arithmetic_consistent,omitempty"`
	EvidenceRefs          *AwardItemEvidenceRefs `json:"evidence_refs,omitempty"`
}

// AwardItemSearchPage 是 data-api 返回的单页 SKU 单价检索结果。
type AwardItemSearchPage struct {
	TotalQuotes          int64
	ComparableQuotes     int64
	ComparableQuoteRows  int64
	ComparableProjects   int64
	DistinctProjectCount int64
	MatchedSourceCount   int64
	QuoteSourceBreakdown map[string]int64
	UnitDistribution     map[string]int64
	DateBounds           AwardItemDateBounds
	RegionBounds         []string
	PriceGroups          []AwardItemPriceGroup
	Items                []AwardItemQuoteItem
	HasMore              bool
}

// AwardItemSearcher 从受权数据平面检索可比 SKU 中标/合同单价。
type AwardItemSearcher interface {
	SearchAwardItems(ctx context.Context, req AwardItemSearchQuery) (*AwardItemSearchPage, error)
}


