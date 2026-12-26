package api

import (
	"context"
	"errors"
	"time"
)

var (
	ErrPublicRequest     = errors.New("search: invalid public search request")
	ErrPublicCursor      = errors.New("search: invalid or expired public search cursor")
	ErrPublicDenied      = errors.New("search: public search denied")
	ErrPublicUnavailable = errors.New("search: public search unavailable")
)

type PublicKind string

const (
	PublicNotice PublicKind = "notice"
	PublicChunk  PublicKind = "chunk"
	PublicFact   PublicKind = "fact"
	PublicEntity PublicKind = "entity"
)

// PublicRef identifies a fixed owner version, including a fixed chunk when Kind is PublicChunk.
type PublicRef struct {
	Kind    PublicKind `json:"kind"`
	Domain  string     `json:"domain"`
	ID      string     `json:"id"`
	Version string     `json:"version"`
}

type PublicSort string

const (
	PublicSortRelevance     PublicSort = "relevance"
	PublicSortOpportunity   PublicSort = "opportunity"
	PublicSortResearch      PublicSort = "research"
	PublicSortUrgent        PublicSort = "urgent"
	PublicSortHighValue     PublicSort = "high_value"
	PublicSortPublishedDesc PublicSort = "published_desc"
	PublicSortBudgetDesc    PublicSort = "budget_desc"
	PublicSortDeadlineAsc   PublicSort = "deadline_asc"
)

type PublicGroupBy string

const (
	PublicGroupByProject PublicGroupBy = "project"
	PublicGroupByNone    PublicGroupBy = "none"
)

type PublicQuery struct {
	Text                  string     `json:"text,omitempty"`
	Identifier            string     `json:"identifier,omitempty"`
	Kind                  PublicKind `json:"kind,omitempty"`
	Domain                string     `json:"domain,omitempty"`
	KeywordsAny           []string   `json:"keywords_any,omitempty"`
	KeywordsAll           []string   `json:"keywords_all,omitempty"`
	ExcludeKeywords       []string   `json:"exclude_keywords,omitempty"`
	TitleKeywords         []string   `json:"title_keywords,omitempty"`
	Region                string     `json:"region,omitempty"`
	Regions               []string   `json:"regions,omitempty"`
	NoticeType            string     `json:"notice_type,omitempty"`
	NoticeTypes           []string   `json:"notice_types,omitempty"`
	ProcurementCategory   string     `json:"procurement_category,omitempty"`
	ProcurementCategories []string   `json:"procurement_categories,omitempty"`
	Category              string     `json:"category,omitempty"`
	Categories            []string   `json:"categories,omitempty"`
	ExcludeCategories     []string   `json:"exclude_categories,omitempty"`
	Method                string     `json:"method,omitempty"`
	Methods               []string   `json:"methods,omitempty"`
	ExcludeMethods        []string   `json:"exclude_methods,omitempty"`
	TradingSystem         string     `json:"trading_system,omitempty"`
	TradingSystems        []string   `json:"trading_systems,omitempty"`
	ProjectID             string     `json:"project_id,omitempty"`
	ProjectStage          string     `json:"project_stage,omitempty"`
	ProjectStages         []string   `json:"project_stages,omitempty"`
	ExcludeProjectStages  []string   `json:"exclude_project_stages,omitempty"`
	Buyer                 string     `json:"buyer,omitempty"`
	Buyers                []string   `json:"buyers,omitempty"`
	Agency                string     `json:"agency,omitempty"`
	ProjectOwner          string     `json:"project_owner,omitempty"`
	Winner                string     `json:"winner,omitempty"`
	Winners               []string   `json:"winners,omitempty"`
	ConsortiumRole        string     `json:"consortium_role,omitempty"`
	Candidate             string     `json:"candidate,omitempty"`
	SingleSourceSupplier  string     `json:"single_source_supplier,omitempty"`
	FundingSource         string     `json:"funding_source,omitempty"`
	Brand                 string     `json:"brand,omitempty"`
	Brands                []string   `json:"brands,omitempty"`
	Requirement           string     `json:"requirement,omitempty"`
	SMEPolicy             string     `json:"sme_policy,omitempty"`
	Tag                   string     `json:"tag,omitempty"`
	Tags                  []string   `json:"tags,omitempty"`
	EvaluationMethod      string     `json:"evaluation_method,omitempty"`
	EvaluationMethods     []string   `json:"evaluation_methods,omitempty"`
	ConsortiumAllowed     *bool      `json:"consortium_allowed,omitempty"`
	AuthorizationRequired *bool      `json:"authorization_required,omitempty"`
	SMEReserved           *bool      `json:"sme_reserved,omitempty"`
	ExcludeSMEReserved    *bool      `json:"exclude_sme_reserved,omitempty"`
	MinBudgetCNY          *float64   `json:"min_budget_cny,omitempty"`
	MaxBudgetCNY          *float64   `json:"max_budget_cny,omitempty"`
	MinMaxPriceCNY        *float64   `json:"min_max_price_cny,omitempty"`
	MaxMaxPriceCNY        *float64   `json:"max_max_price_cny,omitempty"`
	MinAwardCNY           *float64   `json:"min_award_cny,omitempty"`
	MaxAwardCNY           *float64   `json:"max_award_cny,omitempty"`
	MinAmountCNY          *float64   `json:"min_amount_cny,omitempty"`
	MaxAmountCNY          *float64   `json:"max_amount_cny,omitempty"`
	From                  *time.Time `json:"from,omitempty"`
	Before                *time.Time `json:"before,omitempty"`
	DeadlineFrom          *time.Time `json:"deadline_from,omitempty"`
	DeadlineBefore        *time.Time `json:"deadline_before,omitempty"`
	DocObtainFrom         *time.Time `json:"doc_obtain_from,omitempty"`
	DocObtainBefore       *time.Time `json:"doc_obtain_before,omitempty"`
}

type PublicSearchRequest struct {
	Query    PublicQuery   `json:"query"`
	Sort     PublicSort    `json:"sort,omitempty"`
	GroupBy  PublicGroupBy `json:"group_by,omitempty"`
	PageSize int           `json:"page_size"`
	Cursor   string        `json:"cursor,omitempty"`
}

// PublicFlexibleAttribute represents a key/value normalized metadata highlight on a search hit.
type PublicFlexibleAttribute struct {
	Key   string `json:"key"`
	Value string `json:"value"`
}

// PublicHitSummary contains owner-confirmed metadata for list rendering.
type PublicHitSummary struct {
	NoticeType               string                    `json:"notice_type,omitempty"`
	ProcurementCategory      string                    `json:"procurement_category,omitempty"`
	Method                   string                    `json:"method,omitempty"`
	Region                   string                    `json:"region,omitempty"`
	RegionName            string                    `json:"region_name,omitempty"`
	PublishedAt           *time.Time                `json:"published_at,omitempty"`
	PublishedAtSource     string                    `json:"published_at_source,omitempty"`
	PublishedAtEstimated  *bool                     `json:"published_at_estimated,omitempty"`
	ObservedAt            *time.Time                `json:"observed_at,omitempty"`
	DeadlineAt            *time.Time                `json:"deadline_at,omitempty"`
	DocObtainEndAt        *time.Time                `json:"doc_obtain_end_at,omitempty"`
	BudgetCNY             *float64                  `json:"budget_cny,omitempty"`
	MaxPriceCNY           *float64                  `json:"max_price_cny,omitempty"`
	AwardAmountCNY           *float64                  `json:"award_amount_cny,omitempty"`
	EffectiveAmountCNY       *float64                  `json:"effective_amount_cny,omitempty"`
	ProjectEffectiveAmountCNY *float64                 `json:"project_effective_amount_cny,omitempty"`
	Buyer                    string                    `json:"buyer,omitempty"`
	Winners               []string                  `json:"winners,omitempty"`
	Candidates            []string                  `json:"candidates,omitempty"`
	Categories            []string                  `json:"categories,omitempty"`
	EvaluationMethod      string                    `json:"evaluation_method,omitempty"`
	ConsortiumAllowed     *bool                     `json:"consortium_allowed,omitempty"`
	AuthorizationRequired *bool                     `json:"authorization_required,omitempty"`
	SMEReserved           *bool                     `json:"sme_reserved,omitempty"`
	SMEPolicy             string                    `json:"sme_policy,omitempty"`
	Brands                []string                  `json:"brands,omitempty"`
	SemanticTags          []string                  `json:"semantic_tags,omitempty"`
	SearchKeywords        []string                  `json:"search_keywords,omitempty"`
	DecisionBrief         string                    `json:"decision_brief,omitempty"`
	FlexibleAttributes    []PublicFlexibleAttribute `json:"flexible_attributes,omitempty"`
	PrimaryEvidenceID     string                    `json:"primary_evidence_id,omitempty"`
	ClusterID             string                    `json:"cluster_id,omitempty"`
	ProjectID             string                    `json:"project_id,omitempty"`
	ProjectStage          string                    `json:"project_stage,omitempty"`
	ProjectNoticeCount    *int64                    `json:"project_notice_count,omitempty"`
	HasOpenLots           *bool                     `json:"has_open_lots,omitempty"`
}

// PublicHit contains only fields produced by the authority for this request.
// Excerpt and Text must satisfy the current display rights for the exact version.
type PublicHit struct {
	Ref         PublicRef         `json:"ref"`
	Title       string            `json:"title,omitempty"`
	Excerpt     string            `json:"excerpt,omitempty"`
	Text        string            `json:"text,omitempty"`
	EvidenceRef string            `json:"evidence_ref,omitempty"`
	SnapshotRef string            `json:"snapshot_ref,omitempty"`
	Locator     *ChunkLocator     `json:"locator,omitempty"`
	Summary     *PublicHitSummary `json:"summary,omitempty"`
}

type ChunkLocator struct {
	Block     int64  `json:"block"`
	Row       *int64 `json:"row,omitempty"`
	Col       *int64 `json:"col,omitempty"`
	CharStart int64  `json:"char_start"`
	CharEnd   int64  `json:"char_end"`
}

type PublicFacetBucket struct {
	Value string `json:"value"`
	Label string `json:"label,omitempty"`
	Count int64  `json:"count"`
}

type PublicSearchFacets struct {
	Regions               []PublicFacetBucket `json:"regions,omitempty"`
	NoticeTypes           []PublicFacetBucket `json:"notice_types,omitempty"`
	ProcurementCategories []PublicFacetBucket `json:"procurement_categories,omitempty"`
	Categories            []PublicFacetBucket `json:"categories,omitempty"`
	ProjectStages         []PublicFacetBucket `json:"project_stages,omitempty"`
	SemanticTags          []PublicFacetBucket `json:"semantic_tags,omitempty"`
}

// PublicCoverageSourceHealth summarizes acquisition source health for search coverage transparency.
type PublicCoverageSourceHealth struct {
	ConfiguredActive int            `json:"configured_active"`
	CurrentlyHealthy int            `json:"currently_healthy"`
	Degraded         int            `json:"degraded"`
	Unavailable      int            `json:"unavailable"`
	HealthStatus     string         `json:"health_status,omitempty"`
	DegradedReasons  map[string]int `json:"degraded_reasons,omitempty"`
}

// PublicCoverageContext describes the runtime index and source scope behind search/analytics results.
type PublicCoverageContext struct {
	IndexGeneration        string                      `json:"index_generation"`
	IndexedAsOf            time.Time                   `json:"indexed_as_of"`
	MatchedEarliestAt      *time.Time                  `json:"matched_earliest_at,omitempty"`
	MatchedLatestAt        *time.Time                  `json:"matched_latest_at,omitempty"`
	ActiveSourceCount      int                         `json:"active_source_count"`
	MatchedSourceCount     int                         `json:"matched_source_count"`
	SourceHealthSummary    *PublicCoverageSourceHealth `json:"source_health_summary,omitempty"`
	AllocationMethodMix    map[string]int64            `json:"allocation_method_mix,omitempty"`
	AllocationAmountCNYMix map[string]float64          `json:"allocation_amount_cny_mix,omitempty"`
}

type PublicSearchPage struct {
	Hits            []PublicHit            `json:"hits"`
	IndexedAt       time.Time              `json:"indexed_as_of"`
	TotalHits       *int64                 `json:"total_hits,omitempty"`
	TotalRelation   string                 `json:"total_relation,omitempty"`
	Facets          *PublicSearchFacets    `json:"facets,omitempty"`
	CoverageContext *PublicCoverageContext `json:"coverage_context,omitempty"`
	// A cursor requires an authorized lookahead within the candidate window.
	// An absent cursor does not establish exhaustive coverage of the index.
	NextCursor string `json:"next_cursor,omitempty"`
}

type PublicSearcher interface {
	Search(context.Context, PublicSearchRequest) (PublicSearchPage, error)
}

const PublicSearchBinding = "search.PublicSearcher"

type PublicAmountField string

const (
	PublicAmountEffective    PublicAmountField = "effective"
	PublicAmountBudget       PublicAmountField = "budget"
	PublicAmountMaxPrice     PublicAmountField = "max_price"
	PublicAmountAward        PublicAmountField = "award"
	PublicAmountCandidateBid PublicAmountField = "candidate_bid"
)

// PublicBidEntry represents a structured candidate bid ranking row indexed in OpenSearch.
type PublicBidEntry struct {
	Rank       int      `json:"rank"`
	BidderName string   `json:"bidder_name,omitempty"`
	BidderUSCC string   `json:"bidder_uscc,omitempty"`
	PriceCNY   *float64 `json:"price_cny,omitempty"`
	PriceKind  string   `json:"price_kind,omitempty"`
}

// PublicBrandEntry represents a per-brand attributed amount row indexed in OpenSearch.
type PublicBrandEntry struct {
	Brand                   string   `json:"brand"`
	AttributionBasis        string   `json:"attribution_basis,omitempty"`
	IsProjectActive         bool     `json:"is_project_active"`
	IsStageActive           bool     `json:"is_stage_active"`
	IsBudgetActive          bool     `json:"is_budget_active"`
	BudgetCNY               *float64 `json:"budget_cny,omitempty"`
	MaxPriceCNY             *float64 `json:"max_price_cny,omitempty"`
	AwardAmountCNY          *float64 `json:"award_amount_cny,omitempty"`
	EffectiveAmountCNY      *float64 `json:"effective_amount_cny,omitempty"`
	CandidateRank1AmountCNY *float64 `json:"candidate_rank1_amount_cny,omitempty"`
}

// PublicWinnerEntry represents a normalized winner/consortium-member lot line indexed in OpenSearch.
type PublicWinnerEntry struct {
	WinnerName       string   `json:"winner_name"`
	WinnerOrgID      string   `json:"winner_org_id,omitempty"`
	WinnerRole       string   `json:"winner_role,omitempty"`
	ConsortiumRole   string   `json:"consortium_role,omitempty"`
	IsLead           bool     `json:"is_lead"`
	ConsortiumSize   int      `json:"consortium_size"`
	LotKeyNorm       string   `json:"lot_key_norm,omitempty"`
	Stage            string   `json:"stage,omitempty"`
	IsProjectActive  bool     `json:"is_project_active"`
	IsStageActive    bool     `json:"is_stage_active"`
	FullLotAwardCNY  *float64 `json:"full_lot_award_cny,omitempty"`
	ProRataAmountCNY *float64 `json:"pro_rata_amount_cny,omitempty"`
	BudgetCNY        *float64 `json:"budget_cny,omitempty"`
	MaxPriceCNY      *float64 `json:"max_price_cny,omitempty"`
	Brands           []string `json:"brands,omitempty"`
}

// PublicBuyerEntity represents a normalized split joint buyer row indexed in OpenSearch.
type PublicBuyerEntity struct {
	BuyerName               string   `json:"buyer_name"`
	BuyerOrgID              string   `json:"buyer_org_id,omitempty"`
	IsProjectActive         bool     `json:"is_project_active"`
	IsStageActive           bool     `json:"is_stage_active"`
	IsBudgetActive          bool     `json:"is_budget_active"`
	BudgetCNY               *float64 `json:"budget_cny,omitempty"`
	MaxPriceCNY             *float64 `json:"max_price_cny,omitempty"`
	AwardAmountCNY          *float64 `json:"award_amount_cny,omitempty"`
	EffectiveAmountCNY      *float64 `json:"effective_amount_cny,omitempty"`
	CandidateRank1AmountCNY *float64 `json:"candidate_rank1_amount_cny,omitempty"`
}

type PublicAnalyticsInterval string

const (
	PublicIntervalDay   PublicAnalyticsInterval = "day"
	PublicIntervalWeek  PublicAnalyticsInterval = "week"
	PublicIntervalMonth PublicAnalyticsInterval = "month"
)

type PublicAnalyticsRankBy string

const (
	PublicRankByCount    PublicAnalyticsRankBy = "count"
	PublicRankByProjects PublicAnalyticsRankBy = "projects"
	PublicRankByAmount   PublicAnalyticsRankBy = "amount"
)

type PublicDedupMode string

const (
	PublicDedupModeAuto    PublicDedupMode = "auto"
	PublicDedupModeProject PublicDedupMode = "project"
	PublicDedupModeStage   PublicDedupMode = "stage"
	PublicDedupModeRaw     PublicDedupMode = "raw"
)

type PublicAnalyticsRequest struct {
	Query       PublicQuery             `json:"query"`
	AmountField PublicAmountField       `json:"amount_field,omitempty"`
	Interval    PublicAnalyticsInterval `json:"interval,omitempty"`
	RankBy      PublicAnalyticsRankBy   `json:"rank_by,omitempty"`
	DedupMode   PublicDedupMode         `json:"dedup_mode,omitempty"`
	TopN        int                     `json:"top_n,omitempty"`
}

type PublicAmountStats struct {
	PricedCount int64    `json:"priced_count"`
	SumCNY      float64  `json:"sum_cny"`
	AvgCNY      *float64 `json:"avg_cny,omitempty"`
	MinCNY      *float64 `json:"min_cny,omitempty"`
	MaxCNY      *float64 `json:"max_cny,omitempty"`
	P25CNY      *float64 `json:"p25_cny,omitempty"`
	P50CNY      *float64 `json:"p50_cny,omitempty"`
	P75CNY      *float64 `json:"p75_cny,omitempty"`
	P90CNY      *float64 `json:"p90_cny,omitempty"`
}

type PublicAnalyticsBucket struct {
	Value               string           `json:"value"`
	Label               string           `json:"label,omitempty"`
	NoticeCount         int64            `json:"notice_count"`
	ProjectCount        int64            `json:"project_count"`
	AmountSumCNY        float64          `json:"amount_sum_cny"`
	AttributionBasisMix map[string]int64 `json:"attribution_basis_mix,omitempty"`
}

type PublicAnalyticsTrendPoint struct {
	BucketStart  time.Time `json:"bucket_start"`
	NoticeCount  int64     `json:"notice_count"`
	ProjectCount int64     `json:"project_count"`
	AmountSumCNY float64   `json:"amount_sum_cny"`
}

type PublicAnalyticsResponse struct {
	IndexedAt           time.Time                   `json:"indexed_as_of"`
	TotalNotices        int64                       `json:"total_notices"`
	TotalProjects       int64                       `json:"total_projects"`
	AmountField         PublicAmountField           `json:"amount_field"`
	Interval            PublicAnalyticsInterval     `json:"interval"`
	RankBy              PublicAnalyticsRankBy       `json:"rank_by"`
	DedupMode           PublicDedupMode             `json:"dedup_mode,omitempty"`
	AmountStats         PublicAmountStats           `json:"amount_stats"`
	CoverageContext     *PublicCoverageContext      `json:"coverage_context,omitempty"`
	TopBuyers           []PublicAnalyticsBucket     `json:"top_buyers,omitempty"`
	TopWinners          []PublicAnalyticsBucket     `json:"top_winners,omitempty"`
	TopCandidates       []PublicAnalyticsBucket     `json:"top_candidates,omitempty"`
	TopAgencies          []PublicAnalyticsBucket     `json:"top_agencies,omitempty"`
	TopBrands            []PublicAnalyticsBucket     `json:"top_brands,omitempty"`
	TopBrandsMethodology string                      `json:"top_brands_methodology,omitempty"`
	TopProvinces         []PublicAnalyticsBucket     `json:"top_provinces,omitempty"`
	TopCities           []PublicAnalyticsBucket     `json:"top_cities,omitempty"`
	TopCategories       []PublicAnalyticsBucket     `json:"top_categories,omitempty"`
	TopSemanticTags     []PublicAnalyticsBucket     `json:"top_semantic_tags,omitempty"`
	StageBreakdown      []PublicAnalyticsBucket     `json:"stage_breakdown,omitempty"`
	NoticeTypeBreakdown []PublicAnalyticsBucket     `json:"notice_type_breakdown,omitempty"`
	TopMethods          []PublicAnalyticsBucket     `json:"top_methods,omitempty"`
	Trend               []PublicAnalyticsTrendPoint `json:"trend,omitempty"`
}

type PublicAnalyzer interface {
	Analyze(context.Context, PublicAnalyticsRequest) (PublicAnalyticsResponse, error)
}

const PublicAnalyticsBinding = "search.PublicAnalyzer"

// PublicSourceHealthProvider is an optional extension on PublicAuthority that supplies
// short-cached source health summary metrics for search and analytics coverage_context.
type PublicSourceHealthProvider interface {
	SourceHealth(ctx context.Context) (*PublicCoverageSourceHealth, int)
}

// PublicAuthority checks the authenticated reqctx scope on every call, even
// when refs is empty. It verifies current discovery and display rights for the
// exact owner versions under their trusted source closure. A match can reveal
// indexed terms or structured values, so discoverability must cover the queried
// fields or be established by matching the allowed owner view. The authority
// omits inaccessible, expired, withdrawn, merged-away and superseded candidates.
// Incomplete or unavailable verification fails the batch. ErrPublicDenied is
// reserved for request-level admission failures.
type PublicAuthority interface {
	AuthorizePublicSearch(context.Context, PublicQuery, []PublicRef) ([]PublicHit, error)
}

// PublicSearchAuthBatch reports verified hits alongside whether any candidate in the batch
// was withheld for missing/withdrawn/stale-version/source-or-discovery-rights reasons
// (as opposed to post-authorization user query filter drift).
type PublicSearchAuthBatch struct {
	Hits                []PublicHit
	RightsDeniedOrStale bool
}

// PublicDetailedAuthority is optionally implemented by a PublicAuthority to separate
// fail-closed rights/withdrawal/staleness withholding from user query filter mismatches.
type PublicDetailedAuthority interface {
	PublicAuthority
	AuthorizePublicSearchDetailed(context.Context, PublicQuery, []PublicRef) (PublicSearchAuthBatch, error)
}

// PublicSourceScopeProvider optionally supplies the tenant's allowed public source IDs so OpenSearch queries and aggregations pre-filter disallowed sources before returning buckets.
type PublicSourceScopeProvider interface {
	AllowedPublicSources(context.Context) ([]string, error)
}
