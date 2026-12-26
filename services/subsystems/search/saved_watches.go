package search

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
)

const (
	maxWatchesPerTenant = 100
	maxWatchFilterItems = 32
	maxWatchFilterBytes = 512
	maxWatchNameRunes   = 128
	maxWatchDescRunes   = 512
	defaultHitsLimit    = 20
	maxHitsLimit        = 50
)

var (
	swtIDPattern = regexp.MustCompile(`^swt_[0-9A-HJKMNP-TV-Z]{26}$`)
	swhIDPattern = regexp.MustCompile(`^swh_[0-9A-HJKMNP-TV-Z]{26}$`)
)

type watchError struct {
	Status int
	Code   string
	Detail string
}

func (e *watchError) Error() string {
	if e.Detail != "" {
		return e.Code + ": " + e.Detail
	}
	return e.Code
}

type savedWatchQuery struct {
	FactTypes             []string `json:"fact_types,omitempty"`
	Regions               []string `json:"regions,omitempty"`
	Categories            []string `json:"categories,omitempty"`
	ExcludeCategories     []string `json:"exclude_categories,omitempty"`
	NoticeTypes           []string `json:"notice_types,omitempty"`
	KeywordsAny           []string `json:"keywords_any,omitempty"`
	KeywordsAll           []string `json:"keywords_all,omitempty"`
	ExcludeKeywords       []string `json:"exclude_keywords,omitempty"`
	TitleKeywords         []string `json:"title_keywords,omitempty"`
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

type watchQueryPatchMask struct {
	Present map[string]bool
	Cleared map[string]bool
}

type watchQueryPatchMaskKey struct{}

func withWatchQueryPatchMask(ctx context.Context, mask watchQueryPatchMask) context.Context {
	return context.WithValue(ctx, watchQueryPatchMaskKey{}, mask)
}

func watchQueryPatchMaskFromContext(ctx context.Context) (watchQueryPatchMask, bool) {
	mask, ok := ctx.Value(watchQueryPatchMaskKey{}).(watchQueryPatchMask)
	return mask, ok
}

func mergeSavedWatchQueryPatch(cur, patch savedWatchQuery, mask watchQueryPatchMask) savedWatchQuery {
	out := cur
	pickSlice := func(key string, dst *[]string, src []string) {
		if mask.Cleared[key] {
			*dst = nil
			return
		}
		if mask.Present[key] {
			*dst = src
		}
	}
	pickSlice("fact_types", &out.FactTypes, patch.FactTypes)
	pickSlice("regions", &out.Regions, patch.Regions)
	pickSlice("categories", &out.Categories, patch.Categories)
	pickSlice("exclude_categories", &out.ExcludeCategories, patch.ExcludeCategories)
	pickSlice("notice_types", &out.NoticeTypes, patch.NoticeTypes)
	pickSlice("keywords_any", &out.KeywordsAny, patch.KeywordsAny)
	pickSlice("keywords_all", &out.KeywordsAll, patch.KeywordsAll)
	pickSlice("exclude_keywords", &out.ExcludeKeywords, patch.ExcludeKeywords)
	pickSlice("title_keywords", &out.TitleKeywords, patch.TitleKeywords)
	pickSlice("brands", &out.Brands, patch.Brands)
	pickSlice("buyers", &out.Buyers, patch.Buyers)
	pickSlice("winners", &out.Winners, patch.Winners)
	pickSlice("procurement_categories", &out.ProcurementCategories, patch.ProcurementCategories)
	pickSlice("exclude_project_stages", &out.ExcludeProjectStages, patch.ExcludeProjectStages)
	pickSlice("stages", &out.Stages, patch.Stages)
	if mask.Cleared["query_text"] {
		out.QueryText = ""
	} else if mask.Present["query_text"] {
		out.QueryText = patch.QueryText
	}
	pickSlice("methods", &out.Methods, patch.Methods)
	pickSlice("exclude_methods", &out.ExcludeMethods, patch.ExcludeMethods)
	pickSlice("trading_systems", &out.TradingSystems, patch.TradingSystems)
	pickSlice("evaluation_methods", &out.EvaluationMethods, patch.EvaluationMethods)
	pickSlice("candidates", &out.Candidates, patch.Candidates)
	pickSlice("agencies", &out.Agencies, patch.Agencies)
	pickSlice("project_owners", &out.ProjectOwners, patch.ProjectOwners)
	pickSlice("single_source_suppliers", &out.SingleSourceSuppliers, patch.SingleSourceSuppliers)
	pickSlice("tags", &out.Tags, patch.Tags)

	pickString := func(key string, dst *string, src string) {
		if mask.Cleared[key] {
			*dst = ""
		} else if mask.Present[key] {
			*dst = src
		}
	}
	pickString("funding_source", &out.FundingSource, patch.FundingSource)
	pickString("requirement", &out.Requirement, patch.Requirement)
	pickString("sme_policy", &out.SMEPolicy, patch.SMEPolicy)
	pickString("identifier", &out.Identifier, patch.Identifier)
	pickString("project_id", &out.ProjectID, patch.ProjectID)

	pickIntPtr := func(key string, dst **int64, src *int64) {
		if mask.Cleared[key] {
			*dst = nil
		} else if mask.Present[key] {
			*dst = src
		}
	}
	pickIntPtr("min_amount_cny", &out.MinAmountCNY, patch.MinAmountCNY)
	pickIntPtr("max_amount_cny", &out.MaxAmountCNY, patch.MaxAmountCNY)
	pickIntPtr("min_budget_cny", &out.MinBudgetCNY, patch.MinBudgetCNY)
	pickIntPtr("max_budget_cny", &out.MaxBudgetCNY, patch.MaxBudgetCNY)
	pickIntPtr("min_max_price_cny", &out.MinMaxPriceCNY, patch.MinMaxPriceCNY)
	pickIntPtr("max_max_price_cny", &out.MaxMaxPriceCNY, patch.MaxMaxPriceCNY)
	pickIntPtr("min_award_cny", &out.MinAwardCNY, patch.MinAwardCNY)
	pickIntPtr("max_award_cny", &out.MaxAwardCNY, patch.MaxAwardCNY)

	pickTimePtr := func(key string, dst **time.Time, src *time.Time) {
		if mask.Cleared[key] {
			*dst = nil
		} else if mask.Present[key] {
			*dst = src
		}
	}
	pickTimePtr("from", &out.From, patch.From)
	pickTimePtr("before", &out.Before, patch.Before)
	pickTimePtr("deadline_from", &out.DeadlineFrom, patch.DeadlineFrom)
	pickTimePtr("deadline_before", &out.DeadlineBefore, patch.DeadlineBefore)
	pickTimePtr("doc_obtain_from", &out.DocObtainFrom, patch.DocObtainFrom)
	pickTimePtr("doc_obtain_before", &out.DocObtainBefore, patch.DocObtainBefore)
	if mask.Cleared["authorization_required"] {
		out.AuthorizationRequired = nil
	} else if mask.Present["authorization_required"] {
		out.AuthorizationRequired = patch.AuthorizationRequired
	}
	if mask.Cleared["consortium_allowed"] {
		out.ConsortiumAllowed = nil
	} else if mask.Present["consortium_allowed"] {
		out.ConsortiumAllowed = patch.ConsortiumAllowed
	}
	if mask.Cleared["sme_reserved"] {
		out.SMEReserved = nil
	} else if mask.Present["sme_reserved"] {
		out.SMEReserved = patch.SMEReserved
	}
	if mask.Cleared["exclude_sme_reserved"] {
		out.ExcludeSMEReserved = nil
	} else if mask.Present["exclude_sme_reserved"] {
		out.ExcludeSMEReserved = patch.ExcludeSMEReserved
	}
	return out
}

type savedWatch struct {
	ID          string          `json:"id"`
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Status      string          `json:"status"`
	Query       savedWatchQuery `json:"query"`
	CreatedBy   string          `json:"created_by"`
	CreatedAt   time.Time       `json:"created_at"`
	UpdatedAt   time.Time       `json:"updated_at"`
}

type createWatchInput struct {
	Name        string
	Description string
	Status      string
	Query       savedWatchQuery
}

type updateWatchInput struct {
	Name        *string
	Description *string
	Status      *string
	Query       *savedWatchQuery
	PatchMask   *watchQueryPatchMask
}

type savedWatchHit struct {
	ID                   string    `json:"id"`
	WatchID              string    `json:"watch_id"`
	FactID               string    `json:"fact_id"`
	FactVersion          int64     `json:"fact_version"`
	FactType             string    `json:"fact_type,omitempty"`
	NoticeType           string    `json:"notice_type,omitempty"`
	Title                string    `json:"title,omitempty"`
	Region               string    `json:"region,omitempty"`
	BuyerName            string    `json:"buyer_name,omitempty"`
	WinnerName           string    `json:"winner_name,omitempty"`
	AmountCNY            *int64    `json:"amount_cny,omitempty"`
	DecisionBrief        string     `json:"decision_brief,omitempty"`
	ProcurementProjectID string     `json:"procurement_project_id,omitempty"`
	DeadlineAt           *time.Time `json:"deadline_at,omitempty"`
	MatchedAt            time.Time  `json:"matched_at"`
}

type savedWatchHitPage struct {
	Hits       []savedWatchHit
	NextCursor string
}

type hitsCursor struct {
	WatchID   string `json:"w"`
	MatchedAt string `json:"t"`
	ID        string `json:"i"`
}

type savedWatchOption func(*savedWatchService)

func withWatchBackfiller(b WatchBackfiller) savedWatchOption {
	return func(s *savedWatchService) {
		s.backfiller = b
	}
}

func withWatchLogger(l *slog.Logger) savedWatchOption {
	return func(s *savedWatchService) {
		s.log = l
	}
}

func withWatchAuthorizer(a identityapi.Authorizer) savedWatchOption {
	return func(s *savedWatchService) {
		s.authz = a
	}
}

type savedWatchService struct {
	db         *db.DB
	now        func() time.Time
	backfiller WatchBackfiller
	log        *slog.Logger
	authz      identityapi.Authorizer
}

func newSavedWatchService(database *db.DB, opts ...savedWatchOption) *savedWatchService {
	svc := &savedWatchService{db: database, now: time.Now}
	for _, opt := range opts {
		if opt != nil {
			opt(svc)
		}
	}
	return svc
}

func watchUserContext(ctx context.Context) (reqctx.Context, error) {
	rc, ok := reqctx.From(ctx)
	if !ok {
		return rc, reqctx.ErrMissing
	}
	if rc.Validate() != nil || rc.Tenant == "" || rc.Cell == "" {
		return rc, &watchError{Status: http.StatusForbidden, Code: "invalid_tenant_context"}
	}
	if rc.Principal.Kind != "user" || strings.TrimSpace(rc.Principal.ID) == "" {
		return rc, &watchError{Status: http.StatusForbidden, Code: "forbidden"}
	}
	return rc, nil
}

func (s *savedWatchService) userContext(ctx context.Context) (reqctx.Context, error) {
	rc, err := watchUserContext(ctx)
	if err != nil {
		return rc, err
	}
	if s.authz == nil {
		return rc, &watchError{Status: http.StatusServiceUnavailable, Code: "identity_unavailable"}
	}
	ok, err := s.authz.Check(ctx, authz.Request{
		Subject:  authz.Subject(rc.Principal),
		Relation: "can_search_public",
		Object:   "tenant:" + rc.Tenant,
	})
	if err != nil {
		return rc, &watchError{Status: http.StatusServiceUnavailable, Code: "identity_unavailable"}
	}
	if !ok {
		return rc, &watchError{Status: http.StatusForbidden, Code: "forbidden"}
	}
	return rc, nil
}

func normalizeFilterList(field string, items []string) ([]string, error) {
	if len(items) > maxWatchFilterItems {
		return nil, &watchError{
			Status: http.StatusBadRequest,
			Code:   "invalid_watch_filter",
			Detail: fmt.Sprintf("%s 最多允许 %d 项", field, maxWatchFilterItems),
		}
	}
	out := make([]string, 0, len(items))
	seen := make(map[string]struct{}, len(items))
	for _, raw := range items {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" || len(trimmed) > maxWatchFilterBytes {
			return nil, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: fmt.Sprintf("%s 包含空字符串或超长项（上限 %d 字节）", field, maxWatchFilterBytes),
			}
		}
		if _, exists := seen[trimmed]; exists {
			continue
		}
		seen[trimmed] = struct{}{}
		out = append(out, trimmed)
	}
	return out, nil
}

var (
	validProcurementCategories = map[string]struct{}{
		"goods":    {},
		"works":    {},
		"services": {},
	}
	validExcludeProjectStages = map[string]struct{}{
		"intent":              {},
		"announced":           {},
		"amended":             {},
		"evaluating":          {},
		"candidate_published": {},
		"awarded":             {},
		"failed":              {},
		"terminated":          {},
		"contracted":          {},
		"accepted":            {},
		"shortlisted":         {},
		"acceptance_failed":   {},
		"partially_accepted":  {},
		"acceptance_pending":  {},
	}
)

func normalizeEnumFilterList(field string, items []string, allowed map[string]struct{}) ([]string, error) {
	cleaned, err := normalizeFilterList(field, items)
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, len(cleaned))
	seen := make(map[string]struct{}, len(cleaned))
	for _, raw := range cleaned {
		val := strings.ToLower(raw)
		if _, ok := allowed[val]; !ok {
			detail := fmt.Sprintf("%s 包含不支持的枚举值 %q", field, raw)
			if field == "stages" || field == "exclude_project_stages" {
				if NoticeTypeCodeLabels[val] != "" || NoticeTypeAliases[val] != "" {
					detail = fmt.Sprintf(
						"%s 包含不支持的项目阶段枚举值 %q（%q 是公告类型，请改用 query.notice_types: [%q]，或使用项目阶段枚举值：intent, announced, amended, candidate_published, awarded, contracted, failed, terminated）",
						field, raw, raw, val,
					)
				} else {
					detail = fmt.Sprintf(
						"%s 包含不支持的项目阶段枚举值 %q（支持的项目阶段：intent, announced, amended, evaluating, candidate_published, shortlisted, awarded, contracted, acceptance_pending, partially_accepted, accepted, acceptance_failed, failed, terminated）",
						field, raw,
					)
				}
			}
			return nil, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: detail,
			}
		}
		if _, dup := seen[val]; dup {
			continue
		}
		seen[val] = struct{}{}
		out = append(out, val)
	}
	return out, nil
}

func normalizeSavedWatchQuery(q savedWatchQuery) (savedWatchQuery, error) {
	var err error
	if q.FactTypes, err = normalizeFilterList("fact_types", q.FactTypes); err != nil {
		return savedWatchQuery{}, err
	}
	if q.Regions, err = normalizeFilterList("regions", q.Regions); err != nil {
		return savedWatchQuery{}, err
	}
	q.Regions = NormalizeWatchRegionList(q.Regions)
	if len(q.Regions) > maxWatchFilterItems {
		return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("regions 最多允许 %d 项", maxWatchFilterItems)}
	}
	for _, reg := range q.Regions {
		if !IsSixDigits(reg) {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("regions 包含无效行政区划 %q", reg)}
		}
	}
	if q.Categories, err = normalizeFilterList("categories", q.Categories); err != nil {
		return savedWatchQuery{}, err
	}
	_, q.Categories, _ = NormalizeCategoriesSlice("", q.Categories)
	for _, cat := range q.Categories {
		if SubjectCategoryCodeLabels[cat] == "" {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("categories 包含不支持的枚举值 %q", cat)}
		}
	}
	if q.ExcludeCategories, err = normalizeFilterList("exclude_categories", q.ExcludeCategories); err != nil {
		return savedWatchQuery{}, err
	}
	_, q.ExcludeCategories, _ = NormalizeCategoriesSlice("", q.ExcludeCategories)
	for _, cat := range q.ExcludeCategories {
		if SubjectCategoryCodeLabels[cat] == "" {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("exclude_categories 包含不支持的枚举值 %q", cat)}
		}
	}
	if len(q.Categories) > 0 && len(q.ExcludeCategories) > 0 {
		allExcluded := true
		for _, cat := range q.Categories {
			excluded := false
			for _, ex := range q.ExcludeCategories {
				if strings.EqualFold(cat, ex) {
					excluded = true
					break
				}
			}
			if !excluded {
				allExcluded = false
				break
			}
		}
		if allExcluded {
			return savedWatchQuery{}, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: "categories 与 exclude_categories 品类全部冲突",
			}
		}
	}
	if q.NoticeTypes, err = normalizeFilterList("notice_types", q.NoticeTypes); err != nil {
		return savedWatchQuery{}, err
	}
	q.NoticeTypes = MapSliceAliases(q.NoticeTypes, NoticeTypeAliases)
	for _, nt := range q.NoticeTypes {
		if NoticeTypeCodeLabels[nt] == "" {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("notice_types 包含不支持的枚举值 %q", nt)}
		}
	}
	if q.KeywordsAny, err = normalizeFilterList("keywords_any", q.KeywordsAny); err != nil {
		return savedWatchQuery{}, err
	}
	q.KeywordsAny = NormalizeKeywordSlice(q.KeywordsAny)
	if len(q.KeywordsAny) > 0 {
		split, splitErr := SplitKeywordsAny(q.KeywordsAny)
		if splitErr != nil {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: splitErr.Error()}
		}
		q.KeywordsAny = NormalizeKeywordSlice(split)
		if len(q.KeywordsAny) > maxWatchFilterItems {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("keywords_any 最多允许 %d 项", maxWatchFilterItems)}
		}
	}
	if q.KeywordsAll, err = normalizeFilterList("keywords_all", q.KeywordsAll); err != nil {
		return savedWatchQuery{}, err
	}
	q.KeywordsAll = NormalizeKeywordSlice(q.KeywordsAll)
	if q.ExcludeKeywords, err = normalizeFilterList("exclude_keywords", q.ExcludeKeywords); err != nil {
		return savedWatchQuery{}, err
	}
	q.ExcludeKeywords = NormalizeKeywordSlice(q.ExcludeKeywords)
	if q.TitleKeywords, err = normalizeFilterList("title_keywords", q.TitleKeywords); err != nil {
		return savedWatchQuery{}, err
	}
	q.TitleKeywords = NormalizeKeywordSlice(q.TitleKeywords)
	if q.Brands, err = normalizeFilterList("brands", q.Brands); err != nil {
		return savedWatchQuery{}, err
	}
	if len(q.Brands) > 0 {
		seenBrands := make(map[string]struct{}, len(q.Brands))
		normBrands := make([]string, 0, len(q.Brands))
		for _, b := range q.Brands {
			nb := NormalizeBrand(b)
			if nb == "" {
				continue
			}
			if _, ok := seenBrands[nb]; !ok {
				seenBrands[nb] = struct{}{}
				normBrands = append(normBrands, nb)
			}
		}
		q.Brands = normBrands
	}
	if q.Buyers, err = normalizeFilterList("buyers", q.Buyers); err != nil {
		return savedWatchQuery{}, err
	}
	q.Buyers = NormalizeKeywordSlice(q.Buyers)
	if q.Winners, err = normalizeFilterList("winners", q.Winners); err != nil {
		return savedWatchQuery{}, err
	}
	q.Winners = NormalizeKeywordSlice(q.Winners)
	if q.ProcurementCategories, err = normalizeFilterList("procurement_categories", q.ProcurementCategories); err != nil {
		return savedWatchQuery{}, err
	}
	q.ProcurementCategories = MapSliceAliases(q.ProcurementCategories, ProcurementCategoryAliases)
	if q.ProcurementCategories, err = normalizeEnumFilterList("procurement_categories", q.ProcurementCategories, validProcurementCategories); err != nil {
		return savedWatchQuery{}, err
	}
	if q.ExcludeProjectStages, err = normalizeFilterList("exclude_project_stages", q.ExcludeProjectStages); err != nil {
		return savedWatchQuery{}, err
	}
	q.ExcludeProjectStages = MapSliceAliases(q.ExcludeProjectStages, ProjectStageAliases)
	if q.ExcludeProjectStages, err = normalizeEnumFilterList("exclude_project_stages", q.ExcludeProjectStages, validExcludeProjectStages); err != nil {
		return savedWatchQuery{}, err
	}
	if q.Stages, err = normalizeFilterList("stages", q.Stages); err != nil {
		return savedWatchQuery{}, err
	}
	q.Stages = MapSliceAliases(q.Stages, ProjectStageAliases)
	if q.Stages, err = normalizeEnumFilterList("stages", q.Stages, validExcludeProjectStages); err != nil {
		return savedWatchQuery{}, err
	}
	if len(q.Stages) > 0 && len(q.ExcludeProjectStages) > 0 {
		allExcluded := true
		for _, st := range q.Stages {
			excluded := false
			for _, ex := range q.ExcludeProjectStages {
				if strings.EqualFold(st, ex) {
					excluded = true
					break
				}
			}
			if !excluded {
				allExcluded = false
				break
			}
		}
		if allExcluded {
			return savedWatchQuery{}, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: "stages 与 exclude_project_stages 阶段全部冲突",
			}
		}
	}
	q.QueryText = strings.TrimSpace(q.QueryText)
	if utf8.RuneCountInString(q.QueryText) > 512 {
		return savedWatchQuery{}, &watchError{
			Status: http.StatusBadRequest,
			Code:   "invalid_watch_filter",
			Detail: "query_text 最多允许 512 个字符",
		}
	}
	if q.QueryText != "" {
		if _, exprErr := ParseTextExpr(q.QueryText); exprErr != nil {
			return savedWatchQuery{}, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: "query_text 语法无效: " + exprErr.Error(),
			}
		}
	}
	if q.Methods, err = normalizeFilterList("methods", q.Methods); err != nil {
		return savedWatchQuery{}, err
	}
	_, q.Methods, _ = NormalizeMethodsSlice("", q.Methods)
	if len(q.Methods) > maxWatchFilterItems {
		return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("methods 最多允许 %d 项", maxWatchFilterItems)}
	}
	for _, m := range q.Methods {
		if !ValidMethodCodes[m] {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("methods 包含不支持的枚举值 %q", m)}
		}
	}
	if q.ExcludeMethods, err = normalizeFilterList("exclude_methods", q.ExcludeMethods); err != nil {
		return savedWatchQuery{}, err
	}
	_, q.ExcludeMethods, _ = NormalizeMethodsSlice("", q.ExcludeMethods)
	if len(q.ExcludeMethods) > maxWatchFilterItems {
		return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("exclude_methods 最多允许 %d 项", maxWatchFilterItems)}
	}
	for _, m := range q.ExcludeMethods {
		if !ValidMethodCodes[m] {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("exclude_methods 包含不支持的枚举值 %q", m)}
		}
	}
	if q.TradingSystems, err = normalizeValidBoolCodeList("trading_systems", q.TradingSystems, TradingSystemAliases, ValidTradingSystemCodes); err != nil {
		return savedWatchQuery{}, err
	}
	if q.EvaluationMethods, err = normalizeValidBoolCodeList("evaluation_methods", q.EvaluationMethods, EvaluationMethodAliases, ValidEvaluationMethodCodes); err != nil {
		return savedWatchQuery{}, err
	}
	if q.Candidates, err = normalizeFilterList("candidates", q.Candidates); err != nil {
		return savedWatchQuery{}, err
	}
	q.Candidates = NormalizeKeywordSlice(q.Candidates)
	if q.Agencies, err = normalizeFilterList("agencies", q.Agencies); err != nil {
		return savedWatchQuery{}, err
	}
	q.Agencies = NormalizeKeywordSlice(q.Agencies)
	if q.ProjectOwners, err = normalizeFilterList("project_owners", q.ProjectOwners); err != nil {
		return savedWatchQuery{}, err
	}
	q.ProjectOwners = NormalizeKeywordSlice(q.ProjectOwners)
	if q.SingleSourceSuppliers, err = normalizeFilterList("single_source_suppliers", q.SingleSourceSuppliers); err != nil {
		return savedWatchQuery{}, err
	}
	q.SingleSourceSuppliers = NormalizeKeywordSlice(q.SingleSourceSuppliers)
	for _, sp := range []struct {
		field string
		val   *string
	}{
		{"funding_source", &q.FundingSource},
		{"requirement", &q.Requirement},
		{"sme_policy", &q.SMEPolicy},
		{"identifier", &q.Identifier},
		{"project_id", &q.ProjectID},
	} {
		*sp.val = strings.TrimSpace(*sp.val)
		if len(*sp.val) > maxWatchFilterBytes {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: fmt.Sprintf("%s 长度不能超过 %d 字节", sp.field, maxWatchFilterBytes)}
		}
	}
	if q.ProjectID != "" && !ppIDPattern.MatchString(q.ProjectID) {
		return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: "project_id 格式无效"}
	}
	if q.Tags, err = normalizeFilterList("tags", q.Tags); err != nil {
		return savedWatchQuery{}, err
	}
	q.Tags = MapSliceAliases(q.Tags, nil)
	for _, b := range []struct {
		minName string
		maxName string
		minVal  **int64
		maxVal  **int64
	}{
		{"min_amount_cny", "max_amount_cny", &q.MinAmountCNY, &q.MaxAmountCNY},
		{"min_budget_cny", "max_budget_cny", &q.MinBudgetCNY, &q.MaxBudgetCNY},
		{"min_max_price_cny", "max_max_price_cny", &q.MinMaxPriceCNY, &q.MaxMaxPriceCNY},
		{"min_award_cny", "max_award_cny", &q.MinAwardCNY, &q.MaxAwardCNY},
	} {
		if *b.minVal != nil {
			v := **b.minVal
			if v < 0 || v > maxWatchAmountCNY {
				return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: b.minName + " 超出合法范围"}
			}
			*b.minVal = &v
		}
		if *b.maxVal != nil {
			v := **b.maxVal
			if v < 0 || v > maxWatchAmountCNY {
				return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: b.maxName + " 超出合法范围"}
			}
			*b.maxVal = &v
		}
		if *b.minVal != nil && *b.maxVal != nil && **b.minVal > **b.maxVal {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: b.minName + " 不能大于 " + b.maxName}
		}
	}
	for _, tb := range []struct {
		fromName string
		toName   string
		fromVal  **time.Time
		toVal    **time.Time
	}{
		{"from", "before", &q.From, &q.Before},
		{"deadline_from", "deadline_before", &q.DeadlineFrom, &q.DeadlineBefore},
		{"doc_obtain_from", "doc_obtain_before", &q.DocObtainFrom, &q.DocObtainBefore},
	} {
		if *tb.fromVal != nil {
			v := (*tb.fromVal).UTC()
			*tb.fromVal = &v
		}
		if *tb.toVal != nil {
			v := (*tb.toVal).UTC()
			*tb.toVal = &v
		}
		if *tb.fromVal != nil && *tb.toVal != nil && (*tb.fromVal).After(**tb.toVal) {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: tb.fromName + " 不能晚于 " + tb.toName}
		}
	}
	if q.AuthorizationRequired != nil {
		v := *q.AuthorizationRequired
		q.AuthorizationRequired = &v
	}
	if q.ConsortiumAllowed != nil {
		v := *q.ConsortiumAllowed
		q.ConsortiumAllowed = &v
	}
	if q.SMEReserved != nil {
		v := *q.SMEReserved
		q.SMEReserved = &v
	}
	if q.ExcludeSMEReserved != nil {
		v := *q.ExcludeSMEReserved
		q.ExcludeSMEReserved = &v
	}
	if q.SMEReserved != nil && *q.SMEReserved && q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_filter", Detail: "sme_reserved=true 与 exclude_sme_reserved=true 冲突"}
	}
	hasEffectiveFilter := len(q.Regions) > 0 ||
		len(q.Categories) > 0 ||
		len(q.NoticeTypes) > 0 ||
		len(q.KeywordsAny) > 0 ||
		len(q.KeywordsAll) > 0 ||
		len(q.TitleKeywords) > 0 ||
		len(q.Brands) > 0 ||
		len(q.Buyers) > 0 ||
		len(q.Winners) > 0 ||
		len(q.ProcurementCategories) > 0 ||
		len(q.Stages) > 0 ||
		q.QueryText != "" ||
		len(q.Methods) > 0 ||
		len(q.TradingSystems) > 0 ||
		len(q.EvaluationMethods) > 0 ||
		len(q.Candidates) > 0 ||
		len(q.Agencies) > 0 ||
		len(q.ProjectOwners) > 0 ||
		len(q.SingleSourceSuppliers) > 0 ||
		q.FundingSource != "" ||
		q.Requirement != "" ||
		q.SMEPolicy != "" ||
		q.Identifier != "" ||
		q.ProjectID != "" ||
		len(q.Tags) > 0 ||
		q.MinAmountCNY != nil ||
		q.MaxAmountCNY != nil ||
		q.MinBudgetCNY != nil ||
		q.MaxBudgetCNY != nil ||
		q.MinMaxPriceCNY != nil ||
		q.MaxMaxPriceCNY != nil ||
		q.MinAwardCNY != nil ||
		q.MaxAwardCNY != nil ||
		q.From != nil ||
		q.Before != nil ||
		q.DeadlineFrom != nil ||
		q.DeadlineBefore != nil ||
		q.DocObtainFrom != nil ||
		q.DocObtainBefore != nil ||
		q.AuthorizationRequired != nil ||
		q.ConsortiumAllowed != nil ||
		q.SMEReserved != nil
	if !hasEffectiveFilter {
		return savedWatchQuery{}, &watchError{
			Status: http.StatusBadRequest,
			Code:   "invalid_watch_filter",
			Detail: "至少须指定一个有效过滤维度（region/category/notice_type/procurement_category/keywords/title_keywords/brand/buyer/winner/method/tag/amount/authorization/consortium/sme_reserved）",
		}
	}
	return q, nil
}

func validateWatchName(raw string) (string, error) {
	name := strings.TrimSpace(raw)
	n := utf8.RuneCountInString(name)
	if n < 1 || n > maxWatchNameRunes {
		return "", &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_name"}
	}
	return name, nil
}

func validateWatchDescription(raw string) (string, error) {
	desc := strings.TrimSpace(raw)
	if utf8.RuneCountInString(desc) > maxWatchDescRunes {
		return "", &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_description"}
	}
	return desc, nil
}

func validateWatchStatus(raw string) (string, error) {
	status := strings.TrimSpace(raw)
	if status != "active" && status != "paused" {
		return "", &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_status"}
	}
	return status, nil
}

func normalizeValidBoolCodeList(field string, items []string, aliases map[string]string, valid map[string]bool) ([]string, error) {
	cleaned, err := normalizeFilterList(field, items)
	if err != nil {
		return nil, err
	}
	mapped := MapSliceAliases(cleaned, aliases)
	out := make([]string, 0, len(mapped))
	seen := make(map[string]struct{}, len(mapped))
	for _, raw := range mapped {
		val := strings.ToLower(strings.TrimSpace(raw))
		if !valid[val] {
			return nil, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_filter",
				Detail: fmt.Sprintf("%s 包含不支持的枚举值 %q", field, raw),
			}
		}
		if _, dup := seen[val]; dup {
			continue
		}
		seen[val] = struct{}{}
		out = append(out, val)
	}
	return out, nil
}

func scanSavedWatchRow(scanner interface{ Scan(...any) error }) (savedWatch, error) {
	var w savedWatch
	var rawTypes, rawRegions, rawCategories, rawExcludeCategories []byte
	var rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords, rawTitleKeywords []byte
	var rawBrands, rawBuyers, rawWinners []byte
	var rawProcCats, rawExcludeStages, rawStages, rawMethods, rawTags []byte
	var rawExcludeMethods, rawTradingSystems, rawEvaluationMethods, rawCandidates []byte
	var rawAgencies, rawProjectOwners, rawSingleSourceSuppliers []byte
	if err := scanner.Scan(
		&w.ID, &w.Name, &w.Description, &w.Status,
		&rawTypes, &rawRegions, &rawCategories, &rawExcludeCategories,
		&rawNoticeTypes, &rawKeywordsAny, &rawKeywordsAll, &rawExcludeKeywords, &rawTitleKeywords,
		&rawBrands, &rawBuyers, &rawWinners, &rawProcCats, &rawExcludeStages,
		&rawMethods, &rawTags,
		&w.Query.MinAmountCNY, &w.Query.MaxAmountCNY, &w.Query.AuthorizationRequired, &w.Query.ConsortiumAllowed,
		&w.Query.SMEReserved, &w.Query.ExcludeSMEReserved,
		&w.Query.QueryText, &rawStages,
		&rawExcludeMethods, &rawTradingSystems, &rawEvaluationMethods, &rawCandidates,
		&rawAgencies, &rawProjectOwners, &rawSingleSourceSuppliers,
		&w.Query.FundingSource, &w.Query.Requirement, &w.Query.SMEPolicy, &w.Query.Identifier, &w.Query.ProjectID,
		&w.Query.MinBudgetCNY, &w.Query.MaxBudgetCNY, &w.Query.MinMaxPriceCNY, &w.Query.MaxMaxPriceCNY, &w.Query.MinAwardCNY, &w.Query.MaxAwardCNY,
		&w.Query.From, &w.Query.Before, &w.Query.DeadlineFrom, &w.Query.DeadlineBefore, &w.Query.DocObtainFrom, &w.Query.DocObtainBefore,
		&w.CreatedBy, &w.CreatedAt, &w.UpdatedAt,
	); err != nil {
		return savedWatch{}, err
	}
	for _, pair := range []struct {
		raw []byte
		dst *[]string
	}{
		{rawTypes, &w.Query.FactTypes},
		{rawRegions, &w.Query.Regions},
		{rawCategories, &w.Query.Categories},
		{rawExcludeCategories, &w.Query.ExcludeCategories},
		{rawNoticeTypes, &w.Query.NoticeTypes},
		{rawKeywordsAny, &w.Query.KeywordsAny},
		{rawKeywordsAll, &w.Query.KeywordsAll},
		{rawExcludeKeywords, &w.Query.ExcludeKeywords},
		{rawTitleKeywords, &w.Query.TitleKeywords},
		{rawBrands, &w.Query.Brands},
		{rawBuyers, &w.Query.Buyers},
		{rawWinners, &w.Query.Winners},
		{rawProcCats, &w.Query.ProcurementCategories},
		{rawExcludeStages, &w.Query.ExcludeProjectStages},
		{rawStages, &w.Query.Stages},
		{rawMethods, &w.Query.Methods},
		{rawExcludeMethods, &w.Query.ExcludeMethods},
		{rawTradingSystems, &w.Query.TradingSystems},
		{rawEvaluationMethods, &w.Query.EvaluationMethods},
		{rawCandidates, &w.Query.Candidates},
		{rawAgencies, &w.Query.Agencies},
		{rawProjectOwners, &w.Query.ProjectOwners},
		{rawSingleSourceSuppliers, &w.Query.SingleSourceSuppliers},
		{rawTags, &w.Query.Tags},
	} {
		if len(pair.raw) == 0 {
			continue
		}
		if err := json.Unmarshal(pair.raw, pair.dst); err != nil {
			return savedWatch{}, err
		}
	}
	w.CreatedAt = w.CreatedAt.UTC()
	w.UpdatedAt = w.UpdatedAt.UTC()
	return w, nil
}

const savedWatchSelectCols = `id, name, description, status,
	fact_types, regions, categories, exclude_categories,
	notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
	brands, buyers, winners, procurement_categories, exclude_project_stages,
	methods, tags,
	min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
	sme_reserved, exclude_sme_reserved,
	query_text, stages,
	exclude_methods, trading_systems, evaluation_methods, candidates,
	agencies, project_owners, single_source_suppliers,
	funding_source, requirement, sme_policy, identifier, project_id,
	min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
	from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before,
	created_by, created_at, updated_at`

func (s *savedWatchService) tx(ctx context.Context, fn func(pgx.Tx) error) error {
	if s == nil || s.db == nil {
		return &watchError{Status: http.StatusServiceUnavailable, Code: "search_unavailable"}
	}
	tctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	err := s.db.Tx(tctx, fn)
	var safe *watchError
	if err == nil || errors.As(err, &safe) || errors.Is(err, reqctx.ErrMissing) {
		return err
	}
	return &watchError{Status: http.StatusServiceUnavailable, Code: "search_unavailable"}
}

func (s *savedWatchService) List(ctx context.Context, statusFilter string) ([]savedWatch, error) {
	rc, err := s.userContext(ctx)
	if err != nil {
		return nil, err
	}
	if statusFilter != "" {
		statusFilter, err = validateWatchStatus(statusFilter)
		if err != nil {
			return nil, err
		}
	}
	out := []savedWatch{}
	err = s.tx(ctx, func(tx pgx.Tx) error {
		query := `SELECT ` + savedWatchSelectCols + ` FROM sea_saved_watches WHERE tenant_id = $1`
		args := []any{rc.Tenant}
		if statusFilter != "" {
			args = append(args, statusFilter)
			query += ` AND status = $2`
		}
		query += ` ORDER BY created_at DESC, id DESC LIMIT 200`
		rows, err := tx.Query(ctx, query, args...)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			w, err := scanSavedWatchRow(rows)
			if err != nil {
				return err
			}
			out = append(out, w)
		}
		return rows.Err()
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (s *savedWatchService) Create(ctx context.Context, in createWatchInput) (savedWatch, error) {
	rc, err := s.userContext(ctx)
	if err != nil {
		return savedWatch{}, err
	}
	name, err := validateWatchName(in.Name)
	if err != nil {
		return savedWatch{}, err
	}
	desc, err := validateWatchDescription(in.Description)
	if err != nil {
		return savedWatch{}, err
	}
	query, err := normalizeSavedWatchQuery(in.Query)
	if err != nil {
		return savedWatch{}, err
	}
	status := "active"
	if strings.TrimSpace(in.Status) != "" {
		status, err = validateWatchStatus(in.Status)
		if err != nil {
			return savedWatch{}, err
		}
	}

	rawTypes, _ := marshalStringArrayJSON(query.FactTypes)
	rawRegions, _ := marshalStringArrayJSON(query.Regions)
	rawCategories, _ := marshalStringArrayJSON(query.Categories)
	rawExcludeCategories, _ := marshalStringArrayJSON(query.ExcludeCategories)
	rawNoticeTypes, _ := marshalStringArrayJSON(query.NoticeTypes)
	rawKeywordsAny, _ := marshalStringArrayJSON(query.KeywordsAny)
	rawKeywordsAll, _ := marshalStringArrayJSON(query.KeywordsAll)
	rawExcludeKeywords, _ := marshalStringArrayJSON(query.ExcludeKeywords)
	rawTitleKeywords, _ := marshalStringArrayJSON(query.TitleKeywords)
	rawBrands, _ := marshalStringArrayJSON(query.Brands)
	rawBuyers, _ := marshalStringArrayJSON(query.Buyers)
	rawWinners, _ := marshalStringArrayJSON(query.Winners)
	rawProcCats, _ := marshalStringArrayJSON(query.ProcurementCategories)
	rawExcludeStages, _ := marshalStringArrayJSON(query.ExcludeProjectStages)
	rawStages, _ := marshalStringArrayJSON(query.Stages)
	rawMethods, _ := marshalStringArrayJSON(query.Methods)
	rawExcludeMethods, _ := marshalStringArrayJSON(query.ExcludeMethods)
	rawTradingSystems, _ := marshalStringArrayJSON(query.TradingSystems)
	rawEvaluationMethods, _ := marshalStringArrayJSON(query.EvaluationMethods)
	rawCandidates, _ := marshalStringArrayJSON(query.Candidates)
	rawAgencies, _ := marshalStringArrayJSON(query.Agencies)
	rawProjectOwners, _ := marshalStringArrayJSON(query.ProjectOwners)
	rawSingleSourceSuppliers, _ := marshalStringArrayJSON(query.SingleSourceSuppliers)
	rawTags, _ := marshalStringArrayJSON(query.Tags)

	now := s.now().UTC()
	id := ids.New("swt")
	var created savedWatch
	err = s.tx(ctx, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))`, "sea-watch-create/"+rc.Tenant); err != nil {
			return err
		}
		var count int
		if err := tx.QueryRow(ctx, `SELECT count(*) FROM sea_saved_watches WHERE tenant_id = $1`, rc.Tenant).Scan(&count); err != nil {
			return err
		}
		if count >= maxWatchesPerTenant {
			return &watchError{
				Status: http.StatusConflict,
				Code:   "watch_limit_exceeded",
				Detail: fmt.Sprintf("单租户最多允许创建 %d 条检索订阅", maxWatchesPerTenant),
			}
		}
		row := tx.QueryRow(ctx, `INSERT INTO sea_saved_watches (
	id, tenant_id, cell, created_by, name, description, status,
	fact_types, regions, categories, exclude_categories,
	notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
	brands, buyers, winners, procurement_categories, exclude_project_stages,
	methods, tags,
	min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
	sme_reserved, exclude_sme_reserved,
	query_text, stages,
	exclude_methods, trading_systems, evaluation_methods, candidates,
	agencies, project_owners, single_source_suppliers,
	funding_source, requirement, sme_policy, identifier, project_id,
	min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
	from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before,
	created_at, updated_at
) VALUES (
	$1, $2, $3, $4, $5, $6, $32,
	$7::jsonb, $8::jsonb, $9::jsonb, $10::jsonb,
	$11::jsonb, $12::jsonb, $13::jsonb, $14::jsonb, $15::jsonb,
	$16::jsonb, $17::jsonb, $18::jsonb, $19::jsonb, $20::jsonb,
	$21::jsonb, $22::jsonb,
	$23, $24, $25, $26,
	$27, $28,
	$29, $30::jsonb,
	$33::jsonb, $34::jsonb, $35::jsonb, $36::jsonb,
	$37::jsonb, $38::jsonb, $39::jsonb,
	$40, $41, $42, $43, $44,
	$45, $46, $47, $48, $49, $50,
	$51, $52, $53, $54, $55, $56,
	$31, $31
) RETURNING `+savedWatchSelectCols,
			id, rc.Tenant, rc.Cell, rc.Principal.ID, name, desc,
			rawTypes, rawRegions, rawCategories, rawExcludeCategories,
			rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords, rawTitleKeywords,
			rawBrands, rawBuyers, rawWinners, rawProcCats, rawExcludeStages,
			rawMethods, rawTags,
			query.MinAmountCNY, query.MaxAmountCNY, query.AuthorizationRequired, query.ConsortiumAllowed,
			query.SMEReserved, query.ExcludeSMEReserved,
			query.QueryText, rawStages,
			now, status,
			rawExcludeMethods, rawTradingSystems, rawEvaluationMethods, rawCandidates,
			rawAgencies, rawProjectOwners, rawSingleSourceSuppliers,
			query.FundingSource, query.Requirement, query.SMEPolicy, query.Identifier, query.ProjectID,
			query.MinBudgetCNY, query.MaxBudgetCNY, query.MinMaxPriceCNY, query.MaxMaxPriceCNY, query.MinAwardCNY, query.MaxAwardCNY,
			query.From, query.Before, query.DeadlineFrom, query.DeadlineBefore, query.DocObtainFrom, query.DocObtainBefore)
		w, err := scanSavedWatchRow(row)
		if err != nil {
			return err
		}
		created = w
		return nil
	})
	if err != nil {
		return savedWatch{}, err
	}
	if created.Status == "active" && s.backfiller != nil {
		s.backfillWatchHits(ctx, rc, created.ID, created.Query)
	}
	return created, nil
}

func (s *savedWatchService) Get(ctx context.Context, watchID string) (savedWatch, error) {
	rc, err := s.userContext(ctx)
	if err != nil {
		return savedWatch{}, err
	}
	if !swtIDPattern.MatchString(watchID) {
		return savedWatch{}, &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
	}
	var out savedWatch
	err = s.tx(ctx, func(tx pgx.Tx) error {
		row := tx.QueryRow(ctx, `SELECT `+savedWatchSelectCols+` FROM sea_saved_watches WHERE tenant_id = $1 AND id = $2`, rc.Tenant, watchID)
		w, err := scanSavedWatchRow(row)
		if errors.Is(err, pgx.ErrNoRows) {
			return &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
		}
		if err != nil {
			return err
		}
		out = w
		return nil
	})
	if err != nil {
		return savedWatch{}, err
	}
	return out, nil
}

func (s *savedWatchService) Update(ctx context.Context, watchID string, in updateWatchInput) (savedWatch, error) {
	rc, err := s.userContext(ctx)
	if err != nil {
		return savedWatch{}, err
	}
	if !swtIDPattern.MatchString(watchID) {
		return savedWatch{}, &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
	}
	var updated savedWatch
	var prevStatus string
	err = s.tx(ctx, func(tx pgx.Tx) error {
		row := tx.QueryRow(ctx, `SELECT `+savedWatchSelectCols+` FROM sea_saved_watches WHERE tenant_id = $1 AND id = $2 FOR UPDATE`, rc.Tenant, watchID)
		cur, err := scanSavedWatchRow(row)
		if errors.Is(err, pgx.ErrNoRows) {
			return &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
		}
		if err != nil {
			return err
		}
		prevStatus = cur.Status
		name := cur.Name
		if in.Name != nil {
			name, err = validateWatchName(*in.Name)
			if err != nil {
				return err
			}
		}
		desc := cur.Description
		if in.Description != nil {
			desc, err = validateWatchDescription(*in.Description)
			if err != nil {
				return err
			}
		}
		status := cur.Status
		if in.Status != nil {
			status, err = validateWatchStatus(*in.Status)
			if err != nil {
				return err
			}
		}
		query := cur.Query
		queryChanged := false
		if in.Query != nil {
			candidate := *in.Query
			if in.PatchMask != nil {
				candidate = mergeSavedWatchQueryPatch(cur.Query, *in.Query, *in.PatchMask)
			} else if mask, ok := watchQueryPatchMaskFromContext(ctx); ok {
				candidate = mergeSavedWatchQueryPatch(cur.Query, *in.Query, mask)
			}
			query, err = normalizeSavedWatchQuery(candidate)
			if err != nil {
				return err
			}
			normCur, normErr := normalizeSavedWatchQuery(cur.Query)
			if normErr != nil {
				queryChanged = true
			} else {
				curRaw, _ := json.Marshal(normCur)
				newRaw, _ := json.Marshal(query)
				queryChanged = !bytes.Equal(curRaw, newRaw)
			}
		}
		if queryChanged {
			if _, err := tx.Exec(ctx, `DELETE FROM sea_watch_hits WHERE tenant_id = $1 AND watch_id = $2`, rc.Tenant, watchID); err != nil {
				return err
			}
		}

		rawTypes, _ := marshalStringArrayJSON(query.FactTypes)
		rawRegions, _ := marshalStringArrayJSON(query.Regions)
		rawCategories, _ := marshalStringArrayJSON(query.Categories)
		rawExcludeCategories, _ := marshalStringArrayJSON(query.ExcludeCategories)
		rawNoticeTypes, _ := marshalStringArrayJSON(query.NoticeTypes)
		rawKeywordsAny, _ := marshalStringArrayJSON(query.KeywordsAny)
		rawKeywordsAll, _ := marshalStringArrayJSON(query.KeywordsAll)
		rawExcludeKeywords, _ := marshalStringArrayJSON(query.ExcludeKeywords)
		rawTitleKeywords, _ := marshalStringArrayJSON(query.TitleKeywords)
		rawBrands, _ := marshalStringArrayJSON(query.Brands)
		rawBuyers, _ := marshalStringArrayJSON(query.Buyers)
		rawWinners, _ := marshalStringArrayJSON(query.Winners)
		rawProcCats, _ := marshalStringArrayJSON(query.ProcurementCategories)
		rawExcludeStages, _ := marshalStringArrayJSON(query.ExcludeProjectStages)
		rawStages, _ := marshalStringArrayJSON(query.Stages)
		rawMethods, _ := marshalStringArrayJSON(query.Methods)
		rawExcludeMethods, _ := marshalStringArrayJSON(query.ExcludeMethods)
		rawTradingSystems, _ := marshalStringArrayJSON(query.TradingSystems)
		rawEvaluationMethods, _ := marshalStringArrayJSON(query.EvaluationMethods)
		rawCandidates, _ := marshalStringArrayJSON(query.Candidates)
		rawAgencies, _ := marshalStringArrayJSON(query.Agencies)
		rawProjectOwners, _ := marshalStringArrayJSON(query.ProjectOwners)
		rawSingleSourceSuppliers, _ := marshalStringArrayJSON(query.SingleSourceSuppliers)
		rawTags, _ := marshalStringArrayJSON(query.Tags)

		now := s.now().UTC()
		uRow := tx.QueryRow(ctx, `UPDATE sea_saved_watches SET
	name = $3,
	description = $4,
	status = $5,
	fact_types = $6::jsonb,
	regions = $7::jsonb,
	categories = $8::jsonb,
	exclude_categories = $9::jsonb,
	notice_types = $10::jsonb,
	keywords_any = $11::jsonb,
	keywords_all = $12::jsonb,
	exclude_keywords = $13::jsonb,
	title_keywords = $14::jsonb,
	brands = $15::jsonb,
	buyers = $16::jsonb,
	winners = $17::jsonb,
	procurement_categories = $18::jsonb,
	exclude_project_stages = $19::jsonb,
	methods = $20::jsonb,
	tags = $21::jsonb,
	min_amount_cny = $22,
	max_amount_cny = $23,
	authorization_required = $24,
	consortium_allowed = $25,
	sme_reserved = $26,
	exclude_sme_reserved = $27,
	query_text = $28,
	stages = $29::jsonb,
	exclude_methods = $31::jsonb,
	trading_systems = $32::jsonb,
	evaluation_methods = $33::jsonb,
	candidates = $34::jsonb,
	agencies = $35::jsonb,
	project_owners = $36::jsonb,
	single_source_suppliers = $37::jsonb,
	funding_source = $38,
	requirement = $39,
	sme_policy = $40,
	identifier = $41,
	project_id = $42,
	min_budget_cny = $43,
	max_budget_cny = $44,
	min_max_price_cny = $45,
	max_max_price_cny = $46,
	min_award_cny = $47,
	max_award_cny = $48,
	from_at = $49,
	before_at = $50,
	deadline_from = $51,
	deadline_before = $52,
	doc_obtain_from = $53,
	doc_obtain_before = $54,
	updated_at = $30
WHERE tenant_id = $1 AND id = $2
RETURNING `+savedWatchSelectCols,
			rc.Tenant, watchID, name, desc, status,
			rawTypes, rawRegions, rawCategories, rawExcludeCategories,
			rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords, rawTitleKeywords,
			rawBrands, rawBuyers, rawWinners, rawProcCats, rawExcludeStages,
			rawMethods, rawTags,
			query.MinAmountCNY, query.MaxAmountCNY, query.AuthorizationRequired, query.ConsortiumAllowed,
			query.SMEReserved, query.ExcludeSMEReserved,
			query.QueryText, rawStages,
			now,
			rawExcludeMethods, rawTradingSystems, rawEvaluationMethods, rawCandidates,
			rawAgencies, rawProjectOwners, rawSingleSourceSuppliers,
			query.FundingSource, query.Requirement, query.SMEPolicy, query.Identifier, query.ProjectID,
			query.MinBudgetCNY, query.MaxBudgetCNY, query.MinMaxPriceCNY, query.MaxMaxPriceCNY, query.MinAwardCNY, query.MaxAwardCNY,
			query.From, query.Before, query.DeadlineFrom, query.DeadlineBefore, query.DocObtainFrom, query.DocObtainBefore)
		w, err := scanSavedWatchRow(uRow)
		if err != nil {
			return err
		}
		updated = w
		return nil
	})
	if err != nil {
		return savedWatch{}, err
	}
	if updated.Status == "active" && (in.Query != nil || prevStatus != "active") && s.backfiller != nil {
		s.backfillWatchHits(ctx, rc, updated.ID, updated.Query)
	}
	return updated, nil
}

func (s *savedWatchService) backfillWatchHits(ctx context.Context, rc reqctx.Context, watchID string, query savedWatchQuery) {
	if s.backfiller == nil {
		return
	}
	hits, err := s.backfiller.Backfill(ctx, query)
	if err != nil {
		if s.log != nil {
			s.log.Warn("search: watch backfill failed", "watch_id", watchID, "tenant_id", rc.Tenant, "error", err)
		}
		return
	}
	if len(hits) == 0 {
		return
	}
	now := s.now().UTC()
	if err := s.tx(ctx, func(tx pgx.Tx) error {
		for _, hit := range hits {
			if strings.TrimSpace(hit.FactID) == "" || hit.FactVersion < 1 {
				continue
			}
			matchedAt := now
			if hit.PublishedAt != nil && !hit.PublishedAt.After(now) {
				matchedAt = hit.PublishedAt.UTC()
			}
			var ppID *string
			if ppIDPattern.MatchString(hit.ProcurementProjectID) {
				pp := hit.ProcurementProjectID
				ppID = &pp
			}
			if _, err := tx.Exec(ctx, `INSERT INTO sea_watch_hits (
	id, tenant_id, watch_id, fact_id, fact_version,
	fact_type, notice_type, title, region, buyer_name, winner_name,
	amount_cny, decision_brief, procurement_project_id, deadline_at, matched_at, status, updated_at
)
SELECT
	$1, $2, $3, $4, $5,
	$6, $7, $8, $9, $10, $11,
	$12, $13, $14, $15, $16, 'active', now()
WHERE EXISTS (
	SELECT 1 FROM sea_saved_watches
	WHERE id = $3 AND tenant_id = $2 AND status = 'active'
)
ON CONFLICT (watch_id, fact_id) DO UPDATE SET
	fact_version = EXCLUDED.fact_version,
	title = EXCLUDED.title,
	amount_cny = EXCLUDED.amount_cny,
	decision_brief = EXCLUDED.decision_brief,
	deadline_at = EXCLUDED.deadline_at,
	matched_at = EXCLUDED.matched_at,
	status = 'active',
	updated_at = now()
WHERE sea_watch_hits.status = 'retracted'`,
				ids.New("swh"), rc.Tenant, watchID, hit.FactID, hit.FactVersion,
				hit.FactType, hit.NoticeType, hit.Title, hit.Region, hit.BuyerName, hit.WinnerName,
				hit.AmountCNY, hit.DecisionBrief, ppID, hit.DeadlineAt, matchedAt); err != nil {
				return err
			}
		}
		return nil
	}); err != nil && s.log != nil {
		s.log.Warn("search: failed to persist watch backfill hits", "watch_id", watchID, "tenant_id", rc.Tenant, "error", err)
	}
}

func (s *savedWatchService) Delete(ctx context.Context, watchID string) error {
	rc, err := s.userContext(ctx)
	if err != nil {
		return err
	}
	if !swtIDPattern.MatchString(watchID) {
		return &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
	}
	return s.tx(ctx, func(tx pgx.Tx) error {
		var deletedID string
		err := tx.QueryRow(ctx, `DELETE FROM sea_saved_watches WHERE tenant_id = $1 AND id = $2 RETURNING id`, rc.Tenant, watchID).Scan(&deletedID)
		if errors.Is(err, pgx.ErrNoRows) {
			return &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
		}
		return err
	})
}

func encodeHitsCursor(watchID string, matchedAt time.Time, hitID string) string {
	raw, _ := json.Marshal(hitsCursor{
		WatchID:   watchID,
		MatchedAt: matchedAt.UTC().Format(time.RFC3339Nano),
		ID:        hitID,
	})
	return base64.RawURLEncoding.EncodeToString(raw)
}

func decodeHitsCursor(rawCursor, watchID string) (time.Time, string, error) {
	decoded, err := base64.RawURLEncoding.DecodeString(rawCursor)
	if err != nil {
		return time.Time{}, "", &watchError{Status: http.StatusBadRequest, Code: "invalid_cursor"}
	}
	var c hitsCursor
	if err := json.Unmarshal(decoded, &c); err != nil {
		return time.Time{}, "", &watchError{Status: http.StatusBadRequest, Code: "invalid_cursor"}
	}
	if c.WatchID != watchID || !swhIDPattern.MatchString(c.ID) {
		return time.Time{}, "", &watchError{Status: http.StatusBadRequest, Code: "invalid_cursor"}
	}
	ts, err := time.Parse(time.RFC3339Nano, c.MatchedAt)
	if err != nil {
		return time.Time{}, "", &watchError{Status: http.StatusBadRequest, Code: "invalid_cursor"}
	}
	return ts.UTC(), c.ID, nil
}

func (s *savedWatchService) ListHits(ctx context.Context, watchID string, limit int, cursor string, since *time.Time) (savedWatchHitPage, error) {
	rc, err := s.userContext(ctx)
	if err != nil {
		return savedWatchHitPage{}, err
	}
	if !swtIDPattern.MatchString(watchID) {
		return savedWatchHitPage{}, &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
	}
	if limit <= 0 {
		limit = defaultHitsLimit
	} else if limit > maxHitsLimit {
		limit = maxHitsLimit
	}
	var cursorTime time.Time
	var cursorID string
	if cursor != "" {
		cursorTime, cursorID, err = decodeHitsCursor(cursor, watchID)
		if err != nil {
			return savedWatchHitPage{}, err
		}
	}

	page := savedWatchHitPage{Hits: []savedWatchHit{}}
	err = s.tx(ctx, func(tx pgx.Tx) error {
		var watchExists int
		if err := tx.QueryRow(ctx, `SELECT 1 FROM sea_saved_watches WHERE tenant_id = $1 AND id = $2`, rc.Tenant, watchID).Scan(&watchExists); err != nil {
			if errors.Is(err, pgx.ErrNoRows) {
				return &watchError{Status: http.StatusNotFound, Code: "watch_not_found"}
			}
			return err
		}

		args := []any{rc.Tenant, watchID}
		conds := []string{"tenant_id = $1", "watch_id = $2", "status = 'active'"}
		if since != nil {
			args = append(args, since.UTC())
			conds = append(conds, fmt.Sprintf("matched_at >= $%d", len(args)))
		}
		if cursor != "" {
			tIdx := len(args) + 1
			iIdx := len(args) + 2
			args = append(args, cursorTime, cursorID)
			conds = append(conds, fmt.Sprintf("(matched_at, id) < ($%d, $%d)", tIdx, iIdx))
		}
		args = append(args, limit+1)
		sqlQuery := `SELECT id, watch_id, fact_id, fact_version, fact_type, notice_type,
	title, region, buyer_name, winner_name, amount_cny, decision_brief,
	COALESCE(procurement_project_id, ''), deadline_at, matched_at
FROM sea_watch_hits
WHERE ` + strings.Join(conds, " AND ") + `
ORDER BY matched_at DESC, id DESC
LIMIT $` + strconv.Itoa(len(args))

		rows, err := tx.Query(ctx, sqlQuery, args...)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var h savedWatchHit
			if err := rows.Scan(
				&h.ID, &h.WatchID, &h.FactID, &h.FactVersion, &h.FactType, &h.NoticeType,
				&h.Title, &h.Region, &h.BuyerName, &h.WinnerName, &h.AmountCNY, &h.DecisionBrief,
				&h.ProcurementProjectID, &h.DeadlineAt, &h.MatchedAt,
			); err != nil {
				return err
			}
			if h.DeadlineAt != nil {
				t := h.DeadlineAt.UTC()
				h.DeadlineAt = &t
			}
			h.MatchedAt = h.MatchedAt.UTC()
			page.Hits = append(page.Hits, h)
		}
		if err := rows.Err(); err != nil {
			return err
		}
		if len(page.Hits) > limit {
			page.Hits = page.Hits[:limit]
			last := page.Hits[limit-1]
			page.NextCursor = encodeHitsCursor(watchID, last.MatchedAt, last.ID)
		}
		return nil
	})
	if err != nil {
		return savedWatchHitPage{}, err
	}
	return page, nil
}
