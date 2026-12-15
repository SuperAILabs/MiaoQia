package search

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const maxWatchAmountCNY int64 = 50_000_000_000

var ErrPercolatorNotReady = api.ErrPercolatorNotReady

var ppIDPattern = regexp.MustCompile(`^pp_[0-9A-HJKMNP-TV-Z]{26}$`)

type percolator struct {
	db      *db.DB
	mu      sync.RWMutex
	queries map[string]api.WatchQuery
}

func newPercolator(database ...*db.DB) api.WatchPercolator {
	var handle *db.DB
	if len(database) > 0 {
		handle = database[0]
	}
	return &percolator{db: handle, queries: map[string]api.WatchQuery{}}
}

func normalizeWatchQuery(query api.WatchQuery) (api.WatchQuery, error) {
	query.ID = strings.TrimSpace(query.ID)
	query.Tenant = strings.TrimSpace(query.Tenant)
	query.Cell = strings.TrimSpace(query.Cell)
	if query.ID == "" || query.Tenant == "" || query.Cell == "" {
		return api.WatchQuery{}, errors.New("search：订阅缺少标识、租户或 cell")
	}
	if query.MinAmountCNY != nil && *query.MinAmountCNY < 0 {
		return api.WatchQuery{}, errors.New("search：订阅最小金额不能为负")
	}
	if query.MaxAmountCNY != nil && *query.MaxAmountCNY < 0 {
		return api.WatchQuery{}, errors.New("search：订阅最大金额不能为负")
	}
	if query.MinAmountCNY != nil && query.MaxAmountCNY != nil && *query.MinAmountCNY > *query.MaxAmountCNY {
		return api.WatchQuery{}, errors.New("search：订阅最小金额不能大于最大金额")
	}
	query.FactTypes = cleanStringSlice(query.FactTypes)
	query.Regions = cleanStringSlice(query.Regions)
	query.Categories = cleanStringSlice(query.Categories)
	query.ExcludeCategories = cleanStringSlice(query.ExcludeCategories)
	query.NoticeTypes = cleanStringSlice(query.NoticeTypes)
	query.KeywordsAny = cleanStringSlice(query.KeywordsAny)
	query.KeywordsAll = cleanStringSlice(query.KeywordsAll)
	query.ExcludeKeywords = cleanStringSlice(query.ExcludeKeywords)
	query.TitleKeywords = cleanStringSlice(query.TitleKeywords)
	query.Brands = cleanStringSlice(query.Brands)
	query.Buyers = cleanStringSlice(query.Buyers)
	query.Winners = cleanStringSlice(query.Winners)
	query.ProcurementCategories = cleanStringSlice(query.ProcurementCategories)
	query.ExcludeProjectStages = cleanStringSlice(query.ExcludeProjectStages)
	query.Stages = cleanStringSlice(query.Stages)
	query.QueryText = strings.TrimSpace(query.QueryText)
	if query.QueryText != "" {
		if _, err := ParseTextExpr(query.QueryText); err != nil {
			return api.WatchQuery{}, errors.New("search：订阅 query_text 语法无效: " + err.Error())
		}
	}
	query.Methods = cleanStringSlice(query.Methods)
	query.ExcludeMethods = cleanStringSlice(query.ExcludeMethods)
	query.TradingSystems = cleanStringSlice(query.TradingSystems)
	query.EvaluationMethods = cleanStringSlice(query.EvaluationMethods)
	query.Candidates = cleanStringSlice(query.Candidates)
	query.Agencies = cleanStringSlice(query.Agencies)
	query.ProjectOwners = cleanStringSlice(query.ProjectOwners)
	query.SingleSourceSuppliers = cleanStringSlice(query.SingleSourceSuppliers)
	query.FundingSource = strings.TrimSpace(query.FundingSource)
	query.Requirement = strings.TrimSpace(query.Requirement)
	query.SMEPolicy = strings.TrimSpace(query.SMEPolicy)
	query.Identifier = strings.TrimSpace(query.Identifier)
	query.ProjectID = strings.TrimSpace(query.ProjectID)
	query.Tags = cleanStringSlice(query.Tags)
	for _, bound := range []struct {
		name string
		minP **int64
		maxP **int64
	}{
		{"预算金额", &query.MinBudgetCNY, &query.MaxBudgetCNY},
		{"最高限价", &query.MinMaxPriceCNY, &query.MaxMaxPriceCNY},
		{"中标金额", &query.MinAwardCNY, &query.MaxAwardCNY},
	} {
		if *bound.minP != nil && **bound.minP < 0 {
			return api.WatchQuery{}, errors.New("search：订阅最小" + bound.name + "不能为负")
		}
		if *bound.maxP != nil && **bound.maxP < 0 {
			return api.WatchQuery{}, errors.New("search：订阅最大" + bound.name + "不能为负")
		}
		if *bound.minP != nil && *bound.maxP != nil && **bound.minP > **bound.maxP {
			return api.WatchQuery{}, errors.New("search：订阅最小" + bound.name + "不能大于最大" + bound.name)
		}
		if *bound.minP != nil {
			v := **bound.minP
			*bound.minP = &v
		}
		if *bound.maxP != nil {
			v := **bound.maxP
			*bound.maxP = &v
		}
	}
	for _, tb := range []struct {
		name string
		from **time.Time
		to   **time.Time
	}{
		{"发布时间", &query.From, &query.Before},
		{"截止时间", &query.DeadlineFrom, &query.DeadlineBefore},
		{"获取文件截止时间", &query.DocObtainFrom, &query.DocObtainBefore},
	} {
		if *tb.from != nil {
			v := (*tb.from).UTC()
			*tb.from = &v
		}
		if *tb.to != nil {
			v := (*tb.to).UTC()
			*tb.to = &v
		}
		if *tb.from != nil && *tb.to != nil && (*tb.from).After(**tb.to) {
			return api.WatchQuery{}, errors.New("search：订阅" + tb.name + "起止范围无效")
		}
	}
	if query.MinAmountCNY != nil {
		v := *query.MinAmountCNY
		query.MinAmountCNY = &v
	}
	if query.MaxAmountCNY != nil {
		v := *query.MaxAmountCNY
		query.MaxAmountCNY = &v
	}
	if query.AuthorizationRequired != nil {
		v := *query.AuthorizationRequired
		query.AuthorizationRequired = &v
	}
	if query.ConsortiumAllowed != nil {
		v := *query.ConsortiumAllowed
		query.ConsortiumAllowed = &v
	}
	if query.SMEReserved != nil {
		v := *query.SMEReserved
		query.SMEReserved = &v
	}
	if query.ExcludeSMEReserved != nil {
		v := *query.ExcludeSMEReserved
		query.ExcludeSMEReserved = &v
	}
	if query.SMEReserved != nil && *query.SMEReserved && query.ExcludeSMEReserved != nil && *query.ExcludeSMEReserved {
		return api.WatchQuery{}, errors.New("search：订阅 sme_reserved=true 与 exclude_sme_reserved=true 冲突")
	}
	return query, nil
}

func cleanStringSlice(in []string) []string {
	out := make([]string, 0, len(in))
	seen := make(map[string]struct{}, len(in))
	for _, item := range in {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" {
			continue
		}
		if _, ok := seen[trimmed]; ok {
			continue
		}
		seen[trimmed] = struct{}{}
		out = append(out, trimmed)
	}
	return out
}

func marshalStringArrayJSON(items []string) ([]byte, error) {
	if items == nil {
		items = []string{}
	}
	return json.Marshal(items)
}

func (p *percolator) Register(ctx context.Context, query api.WatchQuery) error {
	normalized, err := normalizeWatchQuery(query)
	if err != nil {
		return err
	}
	if p.db != nil {
		rawTypes, err := marshalStringArrayJSON(normalized.FactTypes)
		if err != nil {
			return err
		}
		rawRegions, err := marshalStringArrayJSON(normalized.Regions)
		if err != nil {
			return err
		}
		rawCategories, err := marshalStringArrayJSON(normalized.Categories)
		if err != nil {
			return err
		}
		rawNoticeTypes, err := marshalStringArrayJSON(normalized.NoticeTypes)
		if err != nil {
			return err
		}
		rawKeywordsAny, err := marshalStringArrayJSON(normalized.KeywordsAny)
		if err != nil {
			return err
		}
		rawKeywordsAll, err := marshalStringArrayJSON(normalized.KeywordsAll)
		if err != nil {
			return err
		}
		rawExcludeKeywords, err := marshalStringArrayJSON(normalized.ExcludeKeywords)
		if err != nil {
			return err
		}
		rawBrands, err := marshalStringArrayJSON(normalized.Brands)
		if err != nil {
			return err
		}
		rawBuyers, err := marshalStringArrayJSON(normalized.Buyers)
		if err != nil {
			return err
		}
		rawWinners, err := marshalStringArrayJSON(normalized.Winners)
		if err != nil {
			return err
		}
		rawProcCats, err := marshalStringArrayJSON(normalized.ProcurementCategories)
		if err != nil {
			return err
		}
		rawExcludeStages, err := marshalStringArrayJSON(normalized.ExcludeProjectStages)
		if err != nil {
			return err
		}
		rawStages, err := marshalStringArrayJSON(normalized.Stages)
		if err != nil {
			return err
		}
		rawExcludeCategories, err := marshalStringArrayJSON(normalized.ExcludeCategories)
		if err != nil {
			return err
		}
		rawTitleKeywords, err := marshalStringArrayJSON(normalized.TitleKeywords)
		if err != nil {
			return err
		}
		rawMethods, err := marshalStringArrayJSON(normalized.Methods)
		if err != nil {
			return err
		}
		rawExcludeMethods, err := marshalStringArrayJSON(normalized.ExcludeMethods)
		if err != nil {
			return err
		}
		rawTradingSystems, err := marshalStringArrayJSON(normalized.TradingSystems)
		if err != nil {
			return err
		}
		rawEvaluationMethods, err := marshalStringArrayJSON(normalized.EvaluationMethods)
		if err != nil {
			return err
		}
		rawCandidates, err := marshalStringArrayJSON(normalized.Candidates)
		if err != nil {
			return err
		}
		rawAgencies, err := marshalStringArrayJSON(normalized.Agencies)
		if err != nil {
			return err
		}
		rawProjectOwners, err := marshalStringArrayJSON(normalized.ProjectOwners)
		if err != nil {
			return err
		}
		rawSingleSourceSuppliers, err := marshalStringArrayJSON(normalized.SingleSourceSuppliers)
		if err != nil {
			return err
		}
		rawTags, err := marshalStringArrayJSON(normalized.Tags)
		if err != nil {
			return err
		}
		return p.db.Tx(ctx, func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, `INSERT INTO sea_watch_queries (
	id, tenant_id, cell, fact_types, regions, categories, exclude_categories,
	notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
	brands, buyers, winners, procurement_categories, exclude_project_stages, methods, tags,
	min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
	sme_reserved, exclude_sme_reserved, query_text, stages,
	exclude_methods, trading_systems, evaluation_methods, candidates,
	agencies, project_owners, single_source_suppliers,
	funding_source, requirement, sme_policy, identifier, project_id,
	min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
	from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before,
	updated_at
) VALUES (
	$1, $2, $3, $4::jsonb, $5::jsonb, $6::jsonb, $7::jsonb,
	$8::jsonb, $9::jsonb, $10::jsonb, $11::jsonb, $12::jsonb,
	$13::jsonb, $14::jsonb, $15::jsonb, $16::jsonb, $17::jsonb, $18::jsonb, $19::jsonb,
	$20, $21, $22, $23, $24, $25, $26, $27::jsonb,
	$28::jsonb, $29::jsonb, $30::jsonb, $31::jsonb,
	$32::jsonb, $33::jsonb, $34::jsonb,
	$35, $36, $37, $38, $39,
	$40, $41, $42, $43, $44, $45,
	$46, $47, $48, $49, $50, $51,
	now()
) ON CONFLICT (id) DO UPDATE SET
	tenant_id = EXCLUDED.tenant_id,
	cell = EXCLUDED.cell,
	fact_types = EXCLUDED.fact_types,
	regions = EXCLUDED.regions,
	categories = EXCLUDED.categories,
	exclude_categories = EXCLUDED.exclude_categories,
	notice_types = EXCLUDED.notice_types,
	keywords_any = EXCLUDED.keywords_any,
	keywords_all = EXCLUDED.keywords_all,
	exclude_keywords = EXCLUDED.exclude_keywords,
	title_keywords = EXCLUDED.title_keywords,
	brands = EXCLUDED.brands,
	buyers = EXCLUDED.buyers,
	winners = EXCLUDED.winners,
	procurement_categories = EXCLUDED.procurement_categories,
	exclude_project_stages = EXCLUDED.exclude_project_stages,
	methods = EXCLUDED.methods,
	tags = EXCLUDED.tags,
	min_amount_cny = EXCLUDED.min_amount_cny,
	max_amount_cny = EXCLUDED.max_amount_cny,
	authorization_required = EXCLUDED.authorization_required,
	consortium_allowed = EXCLUDED.consortium_allowed,
	sme_reserved = EXCLUDED.sme_reserved,
	exclude_sme_reserved = EXCLUDED.exclude_sme_reserved,
	query_text = EXCLUDED.query_text,
	stages = EXCLUDED.stages,
	exclude_methods = EXCLUDED.exclude_methods,
	trading_systems = EXCLUDED.trading_systems,
	evaluation_methods = EXCLUDED.evaluation_methods,
	candidates = EXCLUDED.candidates,
	agencies = EXCLUDED.agencies,
	project_owners = EXCLUDED.project_owners,
	single_source_suppliers = EXCLUDED.single_source_suppliers,
	funding_source = EXCLUDED.funding_source,
	requirement = EXCLUDED.requirement,
	sme_policy = EXCLUDED.sme_policy,
	identifier = EXCLUDED.identifier,
	project_id = EXCLUDED.project_id,
	min_budget_cny = EXCLUDED.min_budget_cny,
	max_budget_cny = EXCLUDED.max_budget_cny,
	min_max_price_cny = EXCLUDED.min_max_price_cny,
	max_max_price_cny = EXCLUDED.max_max_price_cny,
	min_award_cny = EXCLUDED.min_award_cny,
	max_award_cny = EXCLUDED.max_award_cny,
	from_at = EXCLUDED.from_at,
	before_at = EXCLUDED.before_at,
	deadline_from = EXCLUDED.deadline_from,
	deadline_before = EXCLUDED.deadline_before,
	doc_obtain_from = EXCLUDED.doc_obtain_from,
	doc_obtain_before = EXCLUDED.doc_obtain_before,
	updated_at = now()`,
				normalized.ID, normalized.Tenant, normalized.Cell, rawTypes, rawRegions, rawCategories, rawExcludeCategories,
				rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords, rawTitleKeywords,
				rawBrands, rawBuyers, rawWinners, rawProcCats, rawExcludeStages, rawMethods, rawTags,
				normalized.MinAmountCNY, normalized.MaxAmountCNY, normalized.AuthorizationRequired, normalized.ConsortiumAllowed,
				normalized.SMEReserved, normalized.ExcludeSMEReserved, normalized.QueryText, rawStages,
				rawExcludeMethods, rawTradingSystems, rawEvaluationMethods, rawCandidates,
				rawAgencies, rawProjectOwners, rawSingleSourceSuppliers,
				normalized.FundingSource, normalized.Requirement, normalized.SMEPolicy, normalized.Identifier, normalized.ProjectID,
				normalized.MinBudgetCNY, normalized.MaxBudgetCNY, normalized.MinMaxPriceCNY, normalized.MaxMaxPriceCNY, normalized.MinAwardCNY, normalized.MaxAwardCNY,
				normalized.From, normalized.Before, normalized.DeadlineFrom, normalized.DeadlineBefore, normalized.DocObtainFrom, normalized.DocObtainBefore)
			return err
		})
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	p.queries[normalized.ID] = normalized
	return nil
}

func (p *percolator) Remove(ctx context.Context, id string) error {
	if p.db != nil {
		return p.db.Tx(ctx, func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, `DELETE FROM sea_watch_queries WHERE id = $1`, id)
			return err
		})
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	delete(p.queries, id)
	return nil
}

func isSixDigitRegion(code string) bool {
	if len(code) != 6 {
		return false
	}
	for i := 0; i < 6; i++ {
		if code[i] < '0' || code[i] > '9' {
			return false
		}
	}
	return true
}

func regionAncestors(code string) []string {
	if code == "100000" {
		return []string{"000000", "100000"}
	}
	return []string{"000000", code[:2], code[:2] + "0000", code[:4], code[:4] + "00", code}
}

func scopedTenantFromContext(ctx context.Context) string {
	if rc, ok := reqctx.From(ctx); ok && strings.TrimSpace(rc.Tenant) != "" {
		return strings.TrimSpace(rc.Tenant)
	}
	return ""
}

func sortWatchMatches(matches []api.WatchMatch) {
	slices.SortFunc(matches, func(a, b api.WatchMatch) int {
		if c := strings.Compare(a.TenantID, b.TenantID); c != 0 {
			return c
		}
		if c := strings.Compare(string(a.Kind), string(b.Kind)); c != 0 {
			return c
		}
		return strings.Compare(a.WatchID, b.WatchID)
	})
}

func (p *percolator) Percolate(ctx context.Context, fact api.Fact) ([]string, error) {
	matches, err := p.MatchWatches(ctx, fact)
	if err != nil {
		return nil, err
	}
	if len(matches) == 0 {
		return []string{}, nil
	}
	seen := make(map[string]struct{}, len(matches))
	out := make([]string, 0, len(matches))
	for _, m := range matches {
		if _, ok := seen[m.TenantID]; ok {
			continue
		}
		seen[m.TenantID] = struct{}{}
		out = append(out, m.TenantID)
	}
	slices.Sort(out)
	return out, nil
}

type watchCandidate struct {
	kind  api.WatchKind
	query api.WatchQuery
}

func (p *percolator) MatchWatches(ctx context.Context, fact api.Fact) ([]api.WatchMatch, error) {
	scopedTenant := scopedTenantFromContext(ctx)
	if p.db != nil {
		var exists bool
		var matches []api.WatchMatch
		var candidates []watchCandidate
		err := p.db.Tx(ctx, func(tx pgx.Tx) error {
			if scopedTenant != "" {
				if err := tx.QueryRow(ctx, `SELECT
	EXISTS(SELECT 1 FROM sea_watch_queries WHERE cell = $1 AND tenant_id = $2)
	OR EXISTS(SELECT 1 FROM sea_saved_watches WHERE cell = $1 AND tenant_id = $2 AND status = 'active')`,
					fact.Cell, scopedTenant).Scan(&exists); err != nil {
					return err
				}
			} else {
				if err := tx.QueryRow(ctx, `SELECT
	EXISTS(SELECT 1 FROM sea_watch_queries WHERE cell = $1)
	OR EXISTS(SELECT 1 FROM sea_saved_watches WHERE cell = $1 AND status = 'active')`,
					fact.Cell).Scan(&exists); err != nil {
					return err
				}
			}
			if !exists {
				return nil
			}
			if fact.Units == nil {
				var rows pgx.Rows
				var err error
				if scopedTenant != "" {
					rows, err = tx.Query(ctx, `
SELECT tenant_id, id, 'objective'::text AS kind FROM sea_watch_queries WHERE cell = $1 AND tenant_id = $2
UNION ALL
SELECT tenant_id, id, 'saved_search'::text AS kind FROM sea_saved_watches WHERE cell = $1 AND tenant_id = $2 AND status = 'active'`,
						fact.Cell, scopedTenant)
				} else {
					rows, err = tx.Query(ctx, `
SELECT tenant_id, id, 'objective'::text AS kind FROM sea_watch_queries WHERE cell = $1
UNION ALL
SELECT tenant_id, id, 'saved_search'::text AS kind FROM sea_saved_watches WHERE cell = $1 AND status = 'active'`,
						fact.Cell)
				}
				if err != nil {
					return err
				}
				defer rows.Close()
				for rows.Next() {
					var m api.WatchMatch
					var kindStr string
					if err := rows.Scan(&m.TenantID, &m.WatchID, &kindStr); err != nil {
						return err
					}
					m.Kind = api.WatchKind(kindStr)
					m.UnitIndex = -1
					matches = append(matches, m)
				}
				return rows.Err()
			}
			if len(fact.Units) == 0 {
				return nil
			}

			args := []any{fact.Cell}
			conds := []string{"cell = $1"}
			if scopedTenant != "" {
				args = append(args, scopedTenant)
				conds = append(conds, fmt.Sprintf("tenant_id = $%d", len(args)))
			}

			factTypes, allHaveTypes := collectAllUnitFactTypes(fact.Units)
			if allHaveTypes {
				args = append(args, factTypes)
				conds = append(conds, fmt.Sprintf("(fact_types = '[]'::jsonb OR fact_types ?| $%d)", len(args)))
			}
			regions, allHaveRegions := collectAllUnitRegionAncestors(fact.Units)
			if allHaveRegions {
				args = append(args, regions)
				conds = append(conds, fmt.Sprintf("(regions = '[]'::jsonb OR regions ?| $%d)", len(args)))
			}

			whereClause := strings.Join(conds, " AND ")
			sqlQuery := `SELECT kind, id, tenant_id, cell, fact_types, regions, categories, exclude_categories,
	notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
	brands, buyers, winners, procurement_categories, exclude_project_stages, methods, tags,
	min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
	sme_reserved, exclude_sme_reserved, query_text, stages,
	exclude_methods, trading_systems, evaluation_methods, candidates,
	agencies, project_owners, single_source_suppliers,
	funding_source, requirement, sme_policy, identifier, project_id,
	min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
	from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before
FROM (
	SELECT 'objective'::text AS kind, id, tenant_id, cell, fact_types, regions, categories, exclude_categories,
		notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
		brands, buyers, winners, procurement_categories, exclude_project_stages, methods, tags,
		min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
		sme_reserved, exclude_sme_reserved, query_text, stages,
		exclude_methods, trading_systems, evaluation_methods, candidates,
		agencies, project_owners, single_source_suppliers,
		funding_source, requirement, sme_policy, identifier, project_id,
		min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
		from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before
	FROM sea_watch_queries
	WHERE ` + whereClause + `
	UNION ALL
	SELECT 'saved_search'::text AS kind, id, tenant_id, cell, fact_types, regions, categories, exclude_categories,
		notice_types, keywords_any, keywords_all, exclude_keywords, title_keywords,
		brands, buyers, winners, procurement_categories, exclude_project_stages, methods, tags,
		min_amount_cny, max_amount_cny, authorization_required, consortium_allowed,
		sme_reserved, exclude_sme_reserved, query_text, stages,
		exclude_methods, trading_systems, evaluation_methods, candidates,
		agencies, project_owners, single_source_suppliers,
		funding_source, requirement, sme_policy, identifier, project_id,
		min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny,
		from_at, before_at, deadline_from, deadline_before, doc_obtain_from, doc_obtain_before
	FROM sea_saved_watches
	WHERE status = 'active' AND ` + whereClause + `
) w`
			rows, err := tx.Query(ctx, sqlQuery, args...)
			if err != nil {
				return err
			}
			defer rows.Close()
			for rows.Next() {
				var kindStr string
				query, err := scanWatchQueryWithKind(rows, &kindStr)
				if err != nil {
					return err
				}
				candidates = append(candidates, watchCandidate{
					kind:  api.WatchKind(kindStr),
					query: query,
				})
			}
			return rows.Err()
		})
		if err != nil {
			return nil, err
		}
		if !exists {
			return nil, ErrPercolatorNotReady
		}
		if fact.Units == nil {
			if matches == nil {
				matches = []api.WatchMatch{}
			}
			sortWatchMatches(matches)
			return matches, nil
		}
		if len(fact.Units) == 0 {
			return []api.WatchMatch{}, nil
		}
		return matchCandidates(candidates, fact), nil
	}

	p.mu.RLock()
	defer p.mu.RUnlock()
	if len(p.queries) == 0 {
		return nil, ErrPercolatorNotReady
	}
	candidates := make([]watchCandidate, 0, len(p.queries))
	cellExists := false
	for _, query := range p.queries {
		if query.Cell != fact.Cell {
			continue
		}
		if scopedTenant != "" && query.Tenant != scopedTenant {
			continue
		}
		cellExists = true
		kind := api.WatchKindObjective
		if strings.HasPrefix(query.ID, "swt_") {
			kind = api.WatchKindSavedSearch
		}
		candidates = append(candidates, watchCandidate{kind: kind, query: query})
	}
	if !cellExists {
		return nil, ErrPercolatorNotReady
	}
	return matchCandidates(candidates, fact), nil
}

func (p *percolator) RecordSavedWatchHits(ctx context.Context, fact api.Fact, matches []api.WatchMatch) error {
	if p.db == nil {
		return nil
	}
	rc, ok := reqctx.From(ctx)
	if !ok || strings.TrimSpace(rc.Tenant) == "" {
		return reqctx.ErrMissing
	}
	if strings.TrimSpace(fact.FactID) == "" || fact.Version < 1 {
		return errors.New("search：写入订阅命中缺少合法 fact_id 或 fact_version")
	}
	seen := make(map[string]struct{}, len(matches))
	filtered := make([]api.WatchMatch, 0, len(matches))
	matchedIDs := make([]string, 0, len(matches))
	for _, m := range matches {
		if m.Kind != api.WatchKindSavedSearch || m.TenantID != rc.Tenant || strings.TrimSpace(m.WatchID) == "" {
			continue
		}
		if _, exists := seen[m.WatchID]; exists {
			continue
		}
		seen[m.WatchID] = struct{}{}
		filtered = append(filtered, m)
		matchedIDs = append(matchedIDs, m.WatchID)
	}
	factID := strings.TrimSpace(fact.FactID)
	return p.db.Tx(ctx, func(tx pgx.Tx) error {
		for _, m := range filtered {
			var unit api.FactUnit
			if len(fact.Units) > 0 {
				idx := m.UnitIndex
				if idx < 0 || idx >= len(fact.Units) {
					idx = 0
				}
				unit = fact.Units[idx]
			}
			factType := strings.TrimSpace(unit.FactType)
			noticeType := truncateRunes(unitNoticeType(unit), 64)
			title := strings.TrimSpace(unit.Title)
			if title == "" {
				title = stringField(unit.Fields, "title")
			}
			if title == "" {
				title = factID
			}
			title = truncateRunes(title, 512)
			region := truncateRunes(unitRegion(unit), 64)
			buyerName := truncateRunes(unitBuyerName(unit), 512)
			winnerName := ""
			if winners := unitWinnerNames(unit); len(winners) > 0 {
				winnerName = truncateRunes(winners[0], 512)
			}
			var amountCNY *int64
			if amt, ok := unitAmountCNY(unit, true); ok && amt >= 0 && amt <= maxWatchAmountCNY {
				amountCNY = &amt
			}
			decisionBrief := truncateRunes(strings.TrimSpace(unit.DecisionBrief), 1536)
			var ppID *string
			candidatePP := strings.TrimSpace(unit.ProcurementProjectID)
			if candidatePP == "" {
				candidatePP = stringField(unit.Fields, "project_id")
			}
			if ppIDPattern.MatchString(candidatePP) {
				ppID = &candidatePP
			}
			var deadlineAt *time.Time
			if ts, ok := unitDeadlineAt(unit); ok {
				deadlineAt = &ts
			}
			if _, err := tx.Exec(ctx, `INSERT INTO sea_watch_hits (
	id, tenant_id, watch_id, fact_id, fact_version,
	fact_type, notice_type, title, region, buyer_name, winner_name,
	amount_cny, decision_brief, procurement_project_id, deadline_at, matched_at, status, updated_at
)
SELECT
	$1, $2, $3, $4, $5,
	$6, $7, $8, $9, $10, $11,
	$12, $13, $14, $15, now(), 'active', now()
WHERE EXISTS (
	SELECT 1 FROM sea_saved_watches
	WHERE id = $3 AND tenant_id = $2 AND status = 'active'
)
ON CONFLICT (watch_id, fact_id) DO UPDATE SET
	fact_version = EXCLUDED.fact_version,
	fact_type = EXCLUDED.fact_type,
	notice_type = EXCLUDED.notice_type,
	title = EXCLUDED.title,
	region = EXCLUDED.region,
	buyer_name = EXCLUDED.buyer_name,
	winner_name = EXCLUDED.winner_name,
	amount_cny = EXCLUDED.amount_cny,
	decision_brief = EXCLUDED.decision_brief,
	procurement_project_id = EXCLUDED.procurement_project_id,
	deadline_at = COALESCE(EXCLUDED.deadline_at, sea_watch_hits.deadline_at),
	status = 'active',
	matched_at = CASE WHEN sea_watch_hits.status = 'retracted' THEN EXCLUDED.matched_at ELSE sea_watch_hits.matched_at END,
	updated_at = now()
WHERE sea_watch_hits.fact_version <= EXCLUDED.fact_version`,
				ids.New("swh"), rc.Tenant, m.WatchID, factID, fact.Version,
				factType, noticeType, title, region, buyerName, winnerName,
				amountCNY, decisionBrief, ppID, deadlineAt); err != nil {
				return err
			}
		}
		_, err := tx.Exec(ctx, `UPDATE sea_watch_hits
SET status = 'retracted', fact_version = $3, updated_at = now()
WHERE tenant_id = $1
  AND fact_id = $2
  AND fact_version <= $3
  AND status = 'active'
  AND watch_id IN (SELECT id FROM sea_saved_watches WHERE tenant_id = $1 AND status = 'active')
  AND NOT (watch_id = ANY($4::text[]))`,
			rc.Tenant, factID, fact.Version, matchedIDs)
		return err
	})
}

func (p *percolator) RetractSavedWatchHits(ctx context.Context, factID string, factVersion int64) error {
	if p.db == nil {
		return nil
	}
	rc, ok := reqctx.From(ctx)
	if !ok || strings.TrimSpace(rc.Tenant) == "" {
		return reqctx.ErrMissing
	}
	if strings.TrimSpace(factID) == "" || factVersion < 1 {
		return errors.New("search：撤回订阅命中缺少合法 fact_id 或 fact_version")
	}
	return p.db.Tx(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE sea_watch_hits
SET status = 'retracted', fact_version = GREATEST(fact_version, $3), updated_at = now()
WHERE tenant_id = $1
  AND fact_id = $2
  AND status = 'active'`,
			rc.Tenant, factID, factVersion)
		return err
	})
}

func truncateRunes(s string, maxRunes int) string {
	s = strings.TrimSpace(s)
	if maxRunes <= 0 || s == "" {
		return ""
	}
	runes := []rune(s)
	if len(runes) <= maxRunes {
		return s
	}
	return string(runes[:maxRunes])
}

func collectAllUnitFactTypes(units []api.FactUnit) ([]string, bool) {
	seen := map[string]struct{}{}
	out := make([]string, 0, len(units))
	for _, u := range units {
		ft := strings.TrimSpace(u.FactType)
		if ft == "" {
			return nil, false
		}
		if _, ok := seen[ft]; !ok {
			seen[ft] = struct{}{}
			out = append(out, ft)
		}
	}
	return out, len(out) > 0
}

func collectAllUnitRegionAncestors(units []api.FactUnit) ([]string, bool) {
	seen := map[string]struct{}{}
	out := make([]string, 0, len(units)*6)
	for _, u := range units {
		code := unitRegion(u)
		if !isSixDigitRegion(code) {
			return nil, false
		}
		for _, anc := range regionAncestors(code) {
			if _, ok := seen[anc]; !ok {
				seen[anc] = struct{}{}
				out = append(out, anc)
			}
		}
	}
	return out, len(out) > 0
}

func scanWatchQueryWithKind(rows pgx.Rows, kind *string) (api.WatchQuery, error) {
	var query api.WatchQuery
	var rawTypes, rawRegions, rawCategories, rawExcludeCategories []byte
	var rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords, rawTitleKeywords []byte
	var rawBrands, rawBuyers, rawWinners []byte
	var rawProcCats, rawExcludeStages, rawStages, rawMethods, rawTags []byte
	var rawExcludeMethods, rawTradingSystems, rawEvaluationMethods, rawCandidates []byte
	var rawAgencies, rawProjectOwners, rawSingleSourceSuppliers []byte
	if err := rows.Scan(
		kind,
		&query.ID, &query.Tenant, &query.Cell, &rawTypes, &rawRegions, &rawCategories, &rawExcludeCategories,
		&rawNoticeTypes, &rawKeywordsAny, &rawKeywordsAll, &rawExcludeKeywords, &rawTitleKeywords,
		&rawBrands, &rawBuyers, &rawWinners, &rawProcCats, &rawExcludeStages, &rawMethods, &rawTags,
		&query.MinAmountCNY, &query.MaxAmountCNY, &query.AuthorizationRequired, &query.ConsortiumAllowed,
		&query.SMEReserved, &query.ExcludeSMEReserved, &query.QueryText, &rawStages,
		&rawExcludeMethods, &rawTradingSystems, &rawEvaluationMethods, &rawCandidates,
		&rawAgencies, &rawProjectOwners, &rawSingleSourceSuppliers,
		&query.FundingSource, &query.Requirement, &query.SMEPolicy, &query.Identifier, &query.ProjectID,
		&query.MinBudgetCNY, &query.MaxBudgetCNY, &query.MinMaxPriceCNY, &query.MaxMaxPriceCNY, &query.MinAwardCNY, &query.MaxAwardCNY,
		&query.From, &query.Before, &query.DeadlineFrom, &query.DeadlineBefore, &query.DocObtainFrom, &query.DocObtainBefore,
	); err != nil {
		return api.WatchQuery{}, err
	}
	for _, pair := range []struct {
		raw []byte
		dst *[]string
	}{
		{rawTypes, &query.FactTypes},
		{rawRegions, &query.Regions},
		{rawCategories, &query.Categories},
		{rawExcludeCategories, &query.ExcludeCategories},
		{rawNoticeTypes, &query.NoticeTypes},
		{rawKeywordsAny, &query.KeywordsAny},
		{rawKeywordsAll, &query.KeywordsAll},
		{rawExcludeKeywords, &query.ExcludeKeywords},
		{rawTitleKeywords, &query.TitleKeywords},
		{rawBrands, &query.Brands},
		{rawBuyers, &query.Buyers},
		{rawWinners, &query.Winners},
		{rawProcCats, &query.ProcurementCategories},
		{rawExcludeStages, &query.ExcludeProjectStages},
		{rawStages, &query.Stages},
		{rawMethods, &query.Methods},
		{rawExcludeMethods, &query.ExcludeMethods},
		{rawTradingSystems, &query.TradingSystems},
		{rawEvaluationMethods, &query.EvaluationMethods},
		{rawCandidates, &query.Candidates},
		{rawAgencies, &query.Agencies},
		{rawProjectOwners, &query.ProjectOwners},
		{rawSingleSourceSuppliers, &query.SingleSourceSuppliers},
		{rawTags, &query.Tags},
	} {
		if len(pair.raw) == 0 {
			continue
		}
		if err := json.Unmarshal(pair.raw, pair.dst); err != nil {
			return api.WatchQuery{}, err
		}
	}
	return query, nil
}

func matchCandidates(candidates []watchCandidate, fact api.Fact) []api.WatchMatch {
	out := make([]api.WatchMatch, 0, len(candidates))
	for _, c := range candidates {
		if c.query.Cell != fact.Cell {
			continue
		}
		if fact.Units == nil {
			out = append(out, api.WatchMatch{
				TenantID:  c.query.Tenant,
				WatchID:   c.query.ID,
				Kind:      c.kind,
				UnitIndex: -1,
			})
			continue
		}
		if idx := firstMatchingUnitIndex(c.kind, c.query, fact.Units); idx >= 0 {
			out = append(out, api.WatchMatch{
				TenantID:  c.query.Tenant,
				WatchID:   c.query.ID,
				Kind:      c.kind,
				UnitIndex: idx,
			})
		}
	}
	sortWatchMatches(out)
	return out
}

func firstMatchingUnitIndex(kind api.WatchKind, query api.WatchQuery, units []api.FactUnit) int {
	for i, unit := range units {
		if unitMatchesQuery(kind, query, unit) {
			return i
		}
	}
	return -1
}

func unitMatchesQuery(kind api.WatchKind, query api.WatchQuery, unit api.FactUnit) bool {
	if len(query.FactTypes) > 0 && !slices.Contains(query.FactTypes, unit.FactType) {
		return false
	}
	if len(query.Regions) > 0 {
		region := unitRegion(unit)
		if kind == api.WatchKindObjective {
			if region != "" && !anyRegionWithin(query.Regions, region) {
				return false
			}
		} else if !anyRegionWithin(query.Regions, region) {
			return false
		}
	}
	if len(query.Categories) > 0 {
		cats := unitCategories(unit, kind == api.WatchKindSavedSearch)
		if kind == api.WatchKindObjective {
			if len(cats) > 0 && !anyCategoryMatch(query.Categories, cats) {
				return false
			}
		} else if !anyCategoryMatch(query.Categories, cats) {
			return false
		}
	}
	if len(query.ExcludeCategories) > 0 {
		cats := unitCategories(unit, kind == api.WatchKindSavedSearch)
		if len(cats) > 0 && anyCategoryMatch(query.ExcludeCategories, cats) {
			return false
		}
	}
	if len(query.NoticeTypes) > 0 {
		nt := unitNoticeType(unit)
		if nt == "" || !anyEqualFold(query.NoticeTypes, nt) {
			return false
		}
	}
	var corpus []string
	corpusLoaded := false
	getCorpus := func() []string {
		if !corpusLoaded {
			corpus = buildUnitCorpus(unit)
			corpusLoaded = true
		}
		return corpus
	}
	if len(query.ExcludeKeywords) > 0 {
		c := getCorpus()
		for _, term := range query.ExcludeKeywords {
			if containsTerm(c, term) {
				return false
			}
		}
	}
	if len(query.KeywordsAny) > 0 {
		c := getCorpus()
		b := unitBrands(unit)
		hit := false
		for _, term := range query.KeywordsAny {
			if matchExpandedTextTerm(c, b, term) {
				hit = true
				break
			}
		}
		if !hit {
			return false
		}
	}
	if len(query.KeywordsAll) > 0 {
		c := getCorpus()
		b := unitBrands(unit)
		for _, term := range query.KeywordsAll {
			if !matchExpandedTextTerm(c, b, term) {
				return false
			}
		}
	}
	if query.QueryText != "" {
		node, err := ParseTextExpr(query.QueryText)
		if err != nil {
			return false
		}
		if node != nil && !evalWatchTextExpr(node, getCorpus(), unitBrands(unit)) {
			return false
		}
	}
	if len(query.TitleKeywords) > 0 {
		title := unitTitle(unit)
		if title == "" {
			return false
		}
		hit := false
		for _, kw := range query.TitleKeywords {
			if matchExpandedTitleTerm(title, kw) {
				hit = true
				break
			}
		}
		if !hit {
			return false
		}
	}
	if len(query.Brands) > 0 {
		brands := unitBrands(unit)
		hit := false
		for _, want := range query.Brands {
			if matchExpandedBrandFilter(brands, want) {
				hit = true
				break
			}
		}
		if !hit {
			return false
		}
	}
	if len(query.Buyers) > 0 {
		buyer := unitBuyerName(unit)
		if buyer == "" || !anyExpandedOrgMatches([]string{buyer}, query.Buyers) {
			return false
		}
	}
	if len(query.Winners) > 0 {
		winners := unitWinnerNames(unit)
		if len(winners) == 0 || !anyExpandedOrgMatches(winners, query.Winners) {
			return false
		}
	}
	if query.MinAmountCNY != nil || query.MaxAmountCNY != nil {
		amt, ok := unitAmountCNY(unit, kind == api.WatchKindSavedSearch)
		if !ok {
			if kind != api.WatchKindObjective {
				return false
			}
		} else {
			if query.MinAmountCNY != nil && amt < *query.MinAmountCNY {
				return false
			}
			if query.MaxAmountCNY != nil && amt > *query.MaxAmountCNY {
				return false
			}
		}
	}
	if query.AuthorizationRequired != nil {
		if unit.AuthorizationRequired == nil || *unit.AuthorizationRequired != *query.AuthorizationRequired {
			return false
		}
	}
	if len(query.ProcurementCategories) > 0 {
		pc := unitProcurementCategory(unit)
		if pc == "" || !anyEqualFold(query.ProcurementCategories, pc) {
			return false
		}
	}
	if len(query.ExcludeProjectStages) > 0 {
		stage := unitProjectStage(unit)
		if stage != "" && anyEqualFold(query.ExcludeProjectStages, stage) {
			return false
		}
	}
	if len(query.Stages) > 0 {
		stage := unitProjectStage(unit)
		if stage == "" || !anyEqualFold(query.Stages, stage) {
			return false
		}
	}
	if query.ConsortiumAllowed != nil {
		ca := unitConsortiumAllowed(unit)
		if ca == nil || *ca != *query.ConsortiumAllowed {
			return false
		}
	}
	if len(query.Methods) > 0 {
		method := unitMethod(unit)
		if method == "" || !anyEqualFold(query.Methods, method) {
			return false
		}
	}
	if len(query.ExcludeMethods) > 0 {
		method := unitMethod(unit)
		if method != "" && anyEqualFold(query.ExcludeMethods, method) {
			return false
		}
	}
	if len(query.TradingSystems) > 0 {
		ts := unitTradingSystem(unit)
		if ts == "" || !anyEqualFold(query.TradingSystems, ts) {
			return false
		}
	}
	if len(query.EvaluationMethods) > 0 {
		evMethods := unitEvaluationMethods(unit)
		if len(evMethods) == 0 || !anySliceOverlapFold(query.EvaluationMethods, evMethods) {
			return false
		}
	}
	if len(query.Candidates) > 0 {
		cands := unitCandidateNames(unit)
		if len(cands) == 0 || !anyExpandedOrgMatches(cands, query.Candidates) {
			return false
		}
	}
	if len(query.Agencies) > 0 {
		agencies := unitOrgFieldNames(unit.Fields, "agency")
		if len(agencies) == 0 || !anyExpandedOrgMatches(agencies, query.Agencies) {
			return false
		}
	}
	if len(query.ProjectOwners) > 0 {
		owners := unitOrgFieldNames(unit.Fields, "project_owner")
		if len(owners) == 0 || !anyExpandedOrgMatches(owners, query.ProjectOwners) {
			return false
		}
	}
	if len(query.SingleSourceSuppliers) > 0 {
		suppliers := unitOrgFieldNames(unit.Fields, "single_source_supplier")
		if len(suppliers) == 0 || !anyExpandedOrgMatches(suppliers, query.SingleSourceSuppliers) {
			return false
		}
	}
	if query.FundingSource != "" {
		fs := unitFundingSource(unit)
		if fs == "" || !containsTerm([]string{fs}, query.FundingSource) {
			return false
		}
	}
	if query.Requirement != "" {
		reqs := unitRequirements(unit)
		if len(reqs) == 0 || !containsTerm(reqs, query.Requirement) {
			return false
		}
	}
	if query.SMEPolicy != "" {
		policies := unitSMEPolicies(unit)
		matched := len(policies) > 0 && containsTerm(policies, query.SMEPolicy)
		if !matched && strings.Contains(query.SMEPolicy, "中小企业") {
			if sme := unitSMEReserved(unit); sme != nil && *sme {
				matched = true
			}
		}
		if !matched {
			return false
		}
	}
	if query.Identifier != "" && !unitHasIdentifier(unit, query.Identifier) {
		return false
	}
	if query.ProjectID != "" {
		pp := strings.TrimSpace(unit.ProcurementProjectID)
		if pp == "" {
			pp = stringField(unit.Fields, "project_id")
		}
		if pp != query.ProjectID {
			return false
		}
	}
	for _, spec := range []struct {
		low  *int64
		high *int64
		key  string
	}{
		{query.MinBudgetCNY, query.MaxBudgetCNY, "budget"},
		{query.MinMaxPriceCNY, query.MaxMaxPriceCNY, "max_price"},
		{query.MinAwardCNY, query.MaxAwardCNY, "amount"},
	} {
		if spec.low == nil && spec.high == nil {
			continue
		}
		amt, ok := parseAmountKeys(unit.Fields, spec.key)
		if !ok {
			if kind != api.WatchKindObjective {
				return false
			}
		} else {
			if spec.low != nil && amt < *spec.low {
				return false
			}
			if spec.high != nil && amt > *spec.high {
				return false
			}
		}
	}
	if query.From != nil || query.Before != nil {
		ts, ok := unitPublishedAt(unit)
		if !ok {
			if kind != api.WatchKindObjective {
				return false
			}
		} else {
			if query.From != nil && ts.Before(*query.From) {
				return false
			}
			if query.Before != nil && !ts.Before(*query.Before) {
				return false
			}
		}
	}
	if query.DeadlineFrom != nil || query.DeadlineBefore != nil {
		ts, ok := unitDeadlineAt(unit)
		if !ok {
			if kind != api.WatchKindObjective {
				return false
			}
		} else {
			if query.DeadlineFrom != nil && ts.Before(*query.DeadlineFrom) {
				return false
			}
			if query.DeadlineBefore != nil && !ts.Before(*query.DeadlineBefore) {
				return false
			}
		}
	}
	if query.DocObtainFrom != nil || query.DocObtainBefore != nil {
		ts, ok := unitDocObtainEndAt(unit)
		if !ok {
			if kind != api.WatchKindObjective {
				return false
			}
		} else {
			if query.DocObtainFrom != nil && ts.Before(*query.DocObtainFrom) {
				return false
			}
			if query.DocObtainBefore != nil && !ts.Before(*query.DocObtainBefore) {
				return false
			}
		}
	}
	if len(query.Tags) > 0 {
		tags := unitSemanticTags(unit)
		if len(tags) == 0 {
			return false
		}
		tagMatched := false
		for _, want := range query.Tags {
			if anyEqualFold(tags, want) {
				tagMatched = true
				break
			}
		}
		if !tagMatched {
			return false
		}
	}
	if query.SMEReserved != nil {
		sme := unitSMEReserved(unit)
		if sme == nil || *sme != *query.SMEReserved {
			return false
		}
	}
	if query.ExcludeSMEReserved != nil && *query.ExcludeSMEReserved {
		if sme := unitSMEReserved(unit); sme != nil && *sme {
			return false
		}
	}
	return true
}

func anyRegionWithin(rules []string, value string) bool {
	for _, rule := range rules {
		if strings.TrimSpace(rule) == "000000" {
			return true
		}
	}
	value = strings.TrimSpace(value)
	if value == "" {
		return false
	}
	for _, rule := range rules {
		rule = strings.TrimSpace(rule)
		if rule == "" {
			continue
		}
		if IsSixDigits(rule) {
			if RegionMatches(value, rule) {
				return true
			}
			continue
		}
		if value == rule || strings.HasPrefix(value, rule) {
			return true
		}
	}
	return false
}

func anyCategoryMatch(rules, values []string) bool {
	for _, rule := range rules {
		for _, value := range values {
			if rule != "" && (value == rule || strings.HasPrefix(value, rule+"-")) {
				return true
			}
		}
	}
	return false
}

func anyEqualFold(candidates []string, target string) bool {
	targetNorm := strings.TrimSpace(ToHalfwidthASCII(target))
	for _, c := range candidates {
		if strings.EqualFold(strings.TrimSpace(ToHalfwidthASCII(c)), targetNorm) {
			return true
		}
	}
	return false
}

func isASCIIAlnum(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9')
}

func isShortASCIIAlnumTerm(term string) bool {
	if len(term) == 0 || len(term) > 3 {
		return false
	}
	for i := 0; i < len(term); i++ {
		if !isASCIIAlnum(term[i]) {
			return false
		}
	}
	return true
}

func evalWatchTextExpr(node *TextExprNode, corpus, brands []string) bool {
	if node == nil {
		return true
	}
	switch node.Op {
	case "term", "phrase":
		return matchExpandedTextTerm(corpus, brands, node.Value)
	case "and":
		for _, ch := range node.Children {
			if !evalWatchTextExpr(ch, corpus, brands) {
				return false
			}
		}
		return true
	case "or":
		for _, ch := range node.Children {
			if evalWatchTextExpr(ch, corpus, brands) {
				return true
			}
		}
		return false
	case "not":
		if len(node.Children) == 0 {
			return true
		}
		return !evalWatchTextExpr(node.Children[0], corpus, brands)
	default:
		return false
	}
}

func matchExpandedTextTerm(corpus, brands []string, term string) bool {
	trimmedLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(term)))
	aliases, excludes, isBrand := PositiveTextQuery(term)
	for _, alias := range aliases {
		if isBrand && anyEqualFold(brands, alias) {
			return true
		}
		isLiteral := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) == trimmedLow
		if !isLiteral && IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		targetCorpus := corpus
		if apEx := AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			targetCorpus = MaskExcludedSubstrings(corpus, apEx)
		}
		if containsTerm(targetCorpus, alias) {
			return true
		}
	}
	return false
}

func matchExpandedTitleTerm(title, kw string) bool {
	trimmedLow := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(kw)))
	aliases, excludes, _ := PositiveTextQuery(kw)
	titleParts := []string{title}
	for _, alias := range aliases {
		isLiteral := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(alias))) == trimmedLow
		if !isLiteral && IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		targetParts := titleParts
		if apEx := AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			targetParts = MaskExcludedSubstrings(titleParts, apEx)
		}
		if containsTerm(targetParts, alias) {
			return true
		}
	}
	return false
}

func matchExpandedBrandFilter(brands []string, want string) bool {
	trimmed := strings.TrimSpace(want)
	if trimmed == "" || len(brands) == 0 {
		return false
	}
	seen := make(map[string]bool, 8)
	terms := make([]string, 0, 8)
	add := func(v string) {
		v = strings.TrimSpace(v)
		if v == "" {
			return
		}
		low := strings.ToLower(ToHalfwidthASCII(v))
		if !seen[low] {
			seen[low] = true
			terms = append(terms, v)
		}
	}
	add(trimmed)
	add(ToHalfwidthASCII(trimmed))
	for _, a := range ExpandBrandAliases(trimmed, false) {
		add(a)
	}
	if IsTierABrand(trimmed) {
		for _, t := range terms {
			if anyEqualFold(brands, t) {
				return true
			}
		}
		return false
	}
	return anyTermMatchesSlice(brands, terms)
}

func anyExpandedOrgMatches(candidates, wants []string) bool {
	for _, want := range wants {
		aliases, excludes := ExpandOrgFilterQuery(want)
		for _, alias := range aliases {
			target := candidates
			if apEx := AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
				target = MaskExcludedSubstrings(candidates, apEx)
			}
			if containsTerm(target, alias) {
				return true
			}
		}
	}
	return false
}

func containsTerm(parts []string, term string) bool {
	needle := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(term)))
	if needle == "" {
		return false
	}
	shortASCII := isShortASCIIAlnumTerm(needle)
	for _, part := range parts {
		hay := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(part)))
		if hay == "" {
			continue
		}
		if !shortASCII {
			if strings.Contains(hay, needle) {
				return true
			}
			continue
		}
		offset := 0
		for {
			idx := strings.Index(hay[offset:], needle)
			if idx < 0 {
				break
			}
			absIdx := offset + idx
			endIdx := absIdx + len(needle)
			leftOK := absIdx == 0 || !isASCIIAlnum(hay[absIdx-1])
			rightOK := endIdx == len(hay) || !isASCIIAlnum(hay[endIdx])
			if leftOK && rightOK {
				return true
			}
			offset = absIdx + 1
			if offset >= len(hay) {
				break
			}
		}
	}
	return false
}

func anyTermMatchesSlice(parts, terms []string) bool {
	for _, term := range terms {
		if containsTerm(parts, term) {
			return true
		}
	}
	return false
}

func stringField(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	v, ok := m[key].(string)
	if !ok {
		return ""
	}
	return strings.TrimSpace(v)
}

func textOrStringValue(v any) string {
	switch x := v.(type) {
	case string:
		return strings.TrimSpace(x)
	case map[string]any:
		return stringField(x, "value")
	default:
		return ""
	}
}

func unitRegion(unit api.FactUnit) string {
	if r := strings.TrimSpace(unit.Region); r != "" {
		return r
	}
	return stringField(unit.Fields, "location")
}

func unitCategories(unit api.FactUnit, includeSubject bool) []string {
	var out []string
	seen := map[string]struct{}{}
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	for _, c := range unit.Categories {
		add(c)
	}
	if includeSubject {
		for _, c := range unit.SubjectCategories {
			add(c)
		}
	}
	if unit.Fields != nil {
		switch raw := unit.Fields["categories"].(type) {
		case []string:
			for _, c := range raw {
				add(c)
			}
		case []map[string]any:
			for _, m := range raw {
				code := stringField(m, "code")
				if code == "" {
					continue
				}
				if includeSubject || stringField(m, "scheme") != "miaoqia:procurement-subject" {
					add(code)
				}
			}
		case []any:
			for _, item := range raw {
				switch v := item.(type) {
				case string:
					add(v)
				case map[string]any:
					code := stringField(v, "code")
					if code == "" {
						continue
					}
					if includeSubject || stringField(v, "scheme") != "miaoqia:procurement-subject" {
						add(code)
					}
				}
			}
		}
	}
	return out
}

func unitNoticeType(unit api.FactUnit) string {
	if nt := strings.TrimSpace(unit.NoticeType); nt != "" {
		return nt
	}
	if nt := stringField(unit.Fields, "notice_type"); nt != "" {
		return nt
	}
	switch stringField(unit.Fields, "result_type") {
	case "awarded":
		return "award"
	case "candidate_published":
		return "candidate"
	default:
		return ""
	}
}

func unitProcurementCategory(unit api.FactUnit) string {
	if pc := strings.TrimSpace(unit.ProcurementCategory); pc != "" {
		return pc
	}
	return stringField(unit.Fields, "procurement_category")
}

func unitProjectStage(unit api.FactUnit) string {
	if st := strings.TrimSpace(unit.ProjectStage); st != "" {
		return st
	}
	if st := stringField(unit.Fields, "project_stage"); st != "" {
		return st
	}
	return stringField(unit.Fields, "stage")
}

func unitConsortiumAllowed(unit api.FactUnit) *bool {
	if unit.ConsortiumAllowed != nil {
		return unit.ConsortiumAllowed
	}
	if unit.Fields != nil {
		if v, ok := unit.Fields["consortium_allowed"].(bool); ok {
			return &v
		}
	}
	return nil
}

func unitTitle(unit api.FactUnit) string {
	if t := strings.TrimSpace(unit.Title); t != "" {
		return t
	}
	return stringField(unit.Fields, "title")
}

func unitMethod(unit api.FactUnit) string {
	if m := strings.TrimSpace(unit.Method); m != "" {
		return m
	}
	return stringField(unit.Fields, "method")
}

func unitSemanticTags(unit api.FactUnit) []string {
	if len(unit.SemanticTags) > 0 {
		return unit.SemanticTags
	}
	if unit.Fields == nil {
		return nil
	}
	raw, _ := unit.Fields["semantic_tags"].([]any)
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		switch v := item.(type) {
		case string:
			if s := strings.TrimSpace(v); s != "" {
				out = append(out, s)
			}
		case map[string]any:
			if s := stringField(v, "tag"); s != "" {
				out = append(out, s)
			}
		}
	}
	return out
}

func unitSMEReserved(unit api.FactUnit) *bool {
	if unit.SMEReserved != nil {
		return unit.SMEReserved
	}
	if unit.Fields != nil {
		if v, ok := unit.Fields["sme_reserved"].(bool); ok {
			return &v
		}
	}
	return nil
}

func unitBuyerName(unit api.FactUnit) string {
	if name := strings.TrimSpace(unit.BuyerName); name != "" {
		return name
	}
	if unit.Fields != nil {
		if buyer, ok := unit.Fields["buyer"].(map[string]any); ok {
			return stringField(buyer, "name_raw")
		}
	}
	return ""
}

func unitWinnerNames(unit api.FactUnit) []string {
	var out []string
	seen := map[string]struct{}{}
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	add(unit.WinnerName)
	for _, c := range unit.Candidates {
		add(c)
	}
	if unit.Fields != nil {
		if winner, ok := unit.Fields["winner"].(map[string]any); ok {
			add(stringField(winner, "name_raw"))
		}
		switch cands := unit.Fields["candidates"].(type) {
		case []map[string]any:
			for _, cand := range cands {
				if bidder, ok := cand["bidder"].(map[string]any); ok {
					add(stringField(bidder, "name_raw"))
				}
			}
		case []any:
			for _, item := range cands {
				if cand, ok := item.(map[string]any); ok {
					if bidder, ok := cand["bidder"].(map[string]any); ok {
						add(stringField(bidder, "name_raw"))
					}
				}
			}
		}
	}
	return out
}

func unitBrands(unit api.FactUnit) []string {
	var out []string
	seen := map[string]struct{}{}
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	for _, b := range unit.Brands {
		add(b)
	}
	for _, item := range awardedItemsMaps(unit.Fields) {
		add(textOrStringValue(item["brand"]))
	}
	for _, item := range itemMaps(unit.Fields, "items") {
		add(textOrStringValue(item["brand_required"]))
		add(textOrStringValue(item["brand"]))
	}
	return out
}

func awardedItemsMaps(fields map[string]any) []map[string]any {
	return itemMaps(fields, "awarded_items")
}

func itemMaps(fields map[string]any, key string) []map[string]any {
	if fields == nil {
		return nil
	}
	switch items := fields[key].(type) {
	case []map[string]any:
		return items
	case []any:
		out := make([]map[string]any, 0, len(items))
		for _, item := range items {
			if m, ok := item.(map[string]any); ok {
				out = append(out, m)
			}
		}
		return out
	default:
		return nil
	}
}

func parseAmountKeys(fields map[string]any, keys ...string) (int64, bool) {
	if fields == nil {
		return 0, false
	}
	for _, key := range keys {
		amount, ok := fields[key].(map[string]any)
		if !ok || stringField(amount, "currency") != "CNY" {
			continue
		}
		raw := stringField(amount, "value")
		if raw == "" {
			continue
		}
		if i, err := strconv.ParseInt(raw, 10, 64); err == nil {
			return i, true
		}
		f, err := strconv.ParseFloat(raw, 64)
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			continue
		}
		return int64(math.Round(f)), true
	}
	return 0, false
}

func unitAmountCNY(unit api.FactUnit, includeMaxPrice bool) (int64, bool) {
	if !includeMaxPrice {
		// Objective watches check fact.amount / fact.budget only (never max_price).
		// For tendering.lot_opportunity, display.amount_cny falls back to max_price when budget is absent,
		// so read amount/budget directly and never fall back to unit.AmountCNY for lot_opportunity when max_price is present.
		if amt, ok := parseAmountKeys(unit.Fields, "amount", "budget"); ok {
			return amt, true
		}
		if unit.FactType != "tendering.lot_opportunity" && unit.AmountCNY != nil && (unit.Fields == nil || unit.Fields["max_price"] == nil) {
			return *unit.AmountCNY, true
		}
		return 0, false
	}
	if unit.AmountCNY != nil {
		return *unit.AmountCNY, true
	}
	return parseAmountKeys(unit.Fields, "amount", "budget", "max_price")
}

func buildUnitCorpus(unit api.FactUnit) []string {
	var parts []string
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s != "" {
			parts = append(parts, s)
		}
	}
	add(unit.Title)
	if unit.Title == "" {
		add(stringField(unit.Fields, "title"))
	}
	add(unit.DecisionBrief)
	add(stringField(unit.Fields, "summary"))
	for _, s := range unit.SearchKeywords {
		add(s)
	}
	for _, s := range unit.SemanticTags {
		add(s)
	}
	for _, b := range unitBrands(unit) {
		add(b)
	}
	add(unitBuyerName(unit))
	for _, w := range unitWinnerNames(unit) {
		add(w)
	}
	for _, item := range awardedItemsMaps(unit.Fields) {
		for _, k := range []string{"name", "brand", "model", "spec"} {
			add(textOrStringValue(item[k]))
		}
	}
	for _, item := range itemMaps(unit.Fields, "items") {
		for _, k := range []string{"name", "brand_required", "brand", "model_required", "model", "spec"} {
			add(textOrStringValue(item[k]))
		}
	}
	for _, req := range itemMaps(unit.Fields, "requirements") {
		for _, k := range []string{"text", "code"} {
			add(textOrStringValue(req[k]))
		}
	}
	return parts
}

func anySliceOverlapFold(rules, values []string) bool {
	for _, r := range rules {
		if anyEqualFold(values, r) {
			return true
		}
	}
	return false
}

func unitTradingSystem(unit api.FactUnit) string {
	return stringField(unit.Fields, "trading_system")
}

func unitEvaluationMethods(unit api.FactUnit) []string {
	var out []string
	seen := map[string]struct{}{}
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	add(stringField(unit.Fields, "evaluation_method"))
	if cond, ok := unit.Fields["conditions"].(map[string]any); ok {
		add(stringField(cond, "evaluation_method"))
	}
	return out
}

func unitOrgFieldNames(fields map[string]any, key string) []string {
	if fields == nil {
		return nil
	}
	var out []string
	if org, ok := fields[key].(map[string]any); ok {
		if n := stringField(org, "name_raw"); n != "" {
			out = append(out, n)
		}
	}
	return out
}

func unitCandidateNames(unit api.FactUnit) []string {
	var out []string
	seen := map[string]struct{}{}
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	for _, c := range unit.Candidates {
		add(c)
	}
	if unit.Fields != nil {
		for _, item := range itemMaps(unit.Fields, "candidates") {
			if bidder, ok := item["bidder"].(map[string]any); ok {
				add(stringField(bidder, "name_raw"))
			}
			add(stringField(item, "name_raw"))
		}
	}
	return out
}

func unitFundingSource(unit api.FactUnit) string {
	return textOrStringValue(unit.Fields["funding_source"])
}

func unitRequirements(unit api.FactUnit) []string {
	var out []string
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s != "" {
			out = append(out, s)
		}
	}
	add(textOrStringValue(unit.Fields["requirement"]))
	for _, req := range itemMaps(unit.Fields, "requirements") {
		add(textOrStringValue(req["text"]))
		add(textOrStringValue(req["code"]))
	}
	if cond, ok := unit.Fields["conditions"].(map[string]any); ok {
		for _, req := range itemMaps(cond, "requirements") {
			add(textOrStringValue(req["text"]))
			add(textOrStringValue(req["code"]))
		}
	}
	return out
}

func unitSMEPolicies(unit api.FactUnit) []string {
	var out []string
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s != "" {
			out = append(out, s)
		}
	}
	add(textOrStringValue(unit.Fields["sme_policy"]))
	if raw, ok := unit.Fields["sme_policies"].([]any); ok {
		for _, item := range raw {
			add(textOrStringValue(item))
		}
	}
	if raw, ok := unit.Fields["sme_policies"].([]string); ok {
		for _, item := range raw {
			add(item)
		}
	}
	return out
}

func unitHasIdentifier(unit api.FactUnit, target string) bool {
	needle := strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(target)))
	if needle == "" {
		return true
	}
	eq := func(v string) bool {
		return strings.ToLower(strings.TrimSpace(ToHalfwidthASCII(v))) == needle
	}
	for _, k := range []string{"notice_code", "project_code", "approval_code", "project_id"} {
		if eq(stringField(unit.Fields, k)) {
			return true
		}
	}
	if eq(unit.ProcurementProjectID) {
		return true
	}
	for _, orgKey := range []string{"buyer", "agency", "project_owner", "single_source_supplier", "winner"} {
		if org, ok := unit.Fields[orgKey].(map[string]any); ok && eq(stringField(org, "uscc")) {
			return true
		}
	}
	for _, cand := range itemMaps(unit.Fields, "candidates") {
		if bidder, ok := cand["bidder"].(map[string]any); ok && eq(stringField(bidder, "uscc")) {
			return true
		}
	}
	return false
}

func parseWatchTime(raw string) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339, "2006-01-02"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), true
		}
	}
	return time.Time{}, false
}

func unitPublishedAt(unit api.FactUnit) (time.Time, bool) {
	return parseWatchTime(stringField(unit.Fields, "published_at"))
}

func unitDeadlineAt(unit api.FactUnit) (time.Time, bool) {
	if t, ok := parseWatchTime(unit.DeadlineAt); ok {
		return t, true
	}
	return unitNamedDeadline(unit, "bid_submission")
}

func unitDocObtainEndAt(unit api.FactUnit) (time.Time, bool) {
	return unitNamedDeadline(unit, "doc_obtain_end")
}

func unitNamedDeadline(unit api.FactUnit, kind string) (time.Time, bool) {
	for _, d := range itemMaps(unit.Fields, "deadlines") {
		if stringField(d, "type") != kind {
			continue
		}
		if t, ok := parseWatchTime(stringField(d, "at")); ok {
			return t, true
		}
	}
	return time.Time{}, false
}
