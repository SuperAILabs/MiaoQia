package search

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"strconv"
	"strings"
	"sync"

	"github.com/jackc/pgx/v5"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

var ErrPercolatorNotReady = errors.New("search：订阅反查索引尚未就绪")

type percolator struct {
	db      *db.DB
	mu      sync.RWMutex
	queries map[string]api.WatchQuery
}

func newPercolator(database ...*db.DB) api.Percolator {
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
	query.NoticeTypes = cleanStringSlice(query.NoticeTypes)
	query.KeywordsAny = cleanStringSlice(query.KeywordsAny)
	query.KeywordsAll = cleanStringSlice(query.KeywordsAll)
	query.ExcludeKeywords = cleanStringSlice(query.ExcludeKeywords)
	query.Brands = cleanStringSlice(query.Brands)
	query.Buyers = cleanStringSlice(query.Buyers)
	query.Winners = cleanStringSlice(query.Winners)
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
		return p.db.Tx(ctx, func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, `INSERT INTO sea_watch_queries (
	id, tenant_id, cell, fact_types, regions, categories,
	notice_types, keywords_any, keywords_all, exclude_keywords,
	brands, buyers, winners, min_amount_cny, max_amount_cny, authorization_required, updated_at
) VALUES (
	$1, $2, $3, $4::jsonb, $5::jsonb, $6::jsonb,
	$7::jsonb, $8::jsonb, $9::jsonb, $10::jsonb,
	$11::jsonb, $12::jsonb, $13::jsonb, $14, $15, $16, now()
) ON CONFLICT (id) DO UPDATE SET
	tenant_id = EXCLUDED.tenant_id,
	cell = EXCLUDED.cell,
	fact_types = EXCLUDED.fact_types,
	regions = EXCLUDED.regions,
	categories = EXCLUDED.categories,
	notice_types = EXCLUDED.notice_types,
	keywords_any = EXCLUDED.keywords_any,
	keywords_all = EXCLUDED.keywords_all,
	exclude_keywords = EXCLUDED.exclude_keywords,
	brands = EXCLUDED.brands,
	buyers = EXCLUDED.buyers,
	winners = EXCLUDED.winners,
	min_amount_cny = EXCLUDED.min_amount_cny,
	max_amount_cny = EXCLUDED.max_amount_cny,
	authorization_required = EXCLUDED.authorization_required,
	updated_at = now()`,
				normalized.ID, normalized.Tenant, normalized.Cell, rawTypes, rawRegions, rawCategories,
				rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords,
				rawBrands, rawBuyers, rawWinners, normalized.MinAmountCNY, normalized.MaxAmountCNY, normalized.AuthorizationRequired)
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
	return []string{"000000", code[:2], code[:2] + "0000", code[:4], code[:4] + "00", code}
}

func (p *percolator) Percolate(ctx context.Context, fact api.Fact) ([]string, error) {
	if p.db != nil {
		var exists bool
		var coarse []string
		var queries []api.WatchQuery
		err := p.db.Tx(ctx, func(tx pgx.Tx) error {
			if err := tx.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM sea_watch_queries WHERE cell = $1)`, fact.Cell).Scan(&exists); err != nil {
				return err
			}
			if !exists {
				return nil
			}
			if fact.Units == nil {
				rows, err := tx.Query(ctx, `SELECT DISTINCT tenant_id FROM sea_watch_queries WHERE cell = $1 ORDER BY tenant_id`, fact.Cell)
				if err != nil {
					return err
				}
				defer rows.Close()
				for rows.Next() {
					var tenant string
					if err := rows.Scan(&tenant); err != nil {
						return err
					}
					coarse = append(coarse, tenant)
				}
				return rows.Err()
			}
			if len(fact.Units) == 0 {
				return nil
			}

			args := []any{fact.Cell}
			var conds []string
			conds = append(conds, "cell = $1")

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

			sqlQuery := `SELECT id, tenant_id, cell, fact_types, regions, categories,
	notice_types, keywords_any, keywords_all, exclude_keywords,
	brands, buyers, winners, min_amount_cny, max_amount_cny, authorization_required
FROM sea_watch_queries WHERE ` + strings.Join(conds, " AND ")
			rows, err := tx.Query(ctx, sqlQuery, args...)
			if err != nil {
				return err
			}
			defer rows.Close()
			for rows.Next() {
				query, err := scanWatchQuery(rows)
				if err != nil {
					return err
				}
				queries = append(queries, query)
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
			if coarse == nil {
				coarse = []string{}
			}
			return coarse, nil
		}
		if len(fact.Units) == 0 {
			return []string{}, nil
		}
		return matchQueries(queries, fact), nil
	}

	p.mu.RLock()
	defer p.mu.RUnlock()
	if len(p.queries) == 0 {
		return nil, ErrPercolatorNotReady
	}
	queries := make([]api.WatchQuery, 0, len(p.queries))
	cellExists := false
	for _, query := range p.queries {
		if query.Cell == fact.Cell {
			cellExists = true
		}
		queries = append(queries, query)
	}
	if !cellExists {
		return nil, ErrPercolatorNotReady
	}
	return matchQueries(queries, fact), nil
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

func scanWatchQuery(rows pgx.Rows) (api.WatchQuery, error) {
	var query api.WatchQuery
	var rawTypes, rawRegions, rawCategories []byte
	var rawNoticeTypes, rawKeywordsAny, rawKeywordsAll, rawExcludeKeywords []byte
	var rawBrands, rawBuyers, rawWinners []byte
	if err := rows.Scan(
		&query.ID, &query.Tenant, &query.Cell, &rawTypes, &rawRegions, &rawCategories,
		&rawNoticeTypes, &rawKeywordsAny, &rawKeywordsAll, &rawExcludeKeywords,
		&rawBrands, &rawBuyers, &rawWinners, &query.MinAmountCNY, &query.MaxAmountCNY, &query.AuthorizationRequired,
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
		{rawNoticeTypes, &query.NoticeTypes},
		{rawKeywordsAny, &query.KeywordsAny},
		{rawKeywordsAll, &query.KeywordsAll},
		{rawExcludeKeywords, &query.ExcludeKeywords},
		{rawBrands, &query.Brands},
		{rawBuyers, &query.Buyers},
		{rawWinners, &query.Winners},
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

// matchQueries 在没有求值单位时（Units 为 nil）只按 cell 粗筛：返回 cell 内登记了订阅的全部租户，不读取事实内容；
// 带求值单位时按多维搜索口径条件过滤。
func matchQueries(queries []api.WatchQuery, fact api.Fact) []string {
	matched := map[string]struct{}{}
	for _, query := range queries {
		if query.Cell == fact.Cell && (fact.Units == nil || anyUnitMatches(query, fact)) {
			matched[query.Tenant] = struct{}{}
		}
	}
	out := make([]string, 0, len(matched))
	for tenant := range matched {
		out = append(out, tenant)
	}
	slices.Sort(out)
	return out
}

func anyUnitMatches(query api.WatchQuery, fact api.Fact) bool {
	for _, unit := range fact.Units {
		if unitMatchesQuery(query, unit) {
			return true
		}
	}
	return false
}

func unitMatchesQuery(query api.WatchQuery, unit api.FactUnit) bool {
	if len(query.FactTypes) > 0 && !slices.Contains(query.FactTypes, unit.FactType) {
		return false
	}
	if len(query.Regions) > 0 && !anyRegionWithin(query.Regions, unitRegion(unit)) {
		return false
	}
	if len(query.Categories) > 0 && !anyCategoryMatch(query.Categories, unitCategories(unit)) {
		return false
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
		hit := false
		for _, term := range query.KeywordsAny {
			if containsTerm(c, term) {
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
		for _, term := range query.KeywordsAll {
			if !containsTerm(c, term) {
				return false
			}
		}
	}
	if len(query.Brands) > 0 {
		brands := unitBrands(unit)
		if len(brands) == 0 || !anyTermMatchesSlice(brands, query.Brands) {
			return false
		}
	}
	if len(query.Buyers) > 0 {
		buyer := unitBuyerName(unit)
		if buyer == "" || !anyTermMatchesSlice([]string{buyer}, query.Buyers) {
			return false
		}
	}
	if len(query.Winners) > 0 {
		winners := unitWinnerNames(unit)
		if len(winners) == 0 || !anyTermMatchesSlice(winners, query.Winners) {
			return false
		}
	}
	if query.MinAmountCNY != nil || query.MaxAmountCNY != nil {
		amt, ok := unitAmountCNY(unit)
		if !ok {
			return false
		}
		if query.MinAmountCNY != nil && amt < *query.MinAmountCNY {
			return false
		}
		if query.MaxAmountCNY != nil && amt > *query.MaxAmountCNY {
			return false
		}
	}
	if query.AuthorizationRequired != nil {
		if unit.AuthorizationRequired == nil || *unit.AuthorizationRequired != *query.AuthorizationRequired {
			return false
		}
	}
	return true
}

func anyRegionWithin(rules []string, value string) bool {
	value = strings.TrimSpace(value)
	if value == "" {
		return false
	}
	for _, rule := range rules {
		rule = strings.TrimSpace(rule)
		if rule == "" {
			continue
		}
		if rule == "000000" {
			return true
		}
		if isSixDigitRegion(rule) {
			switch {
			case strings.HasSuffix(rule, "0000"):
				if strings.HasPrefix(value, rule[:2]) {
					return true
				}
			case strings.HasSuffix(rule, "00"):
				if strings.HasPrefix(value, rule[:4]) {
					return true
				}
			default:
				if value == rule {
					return true
				}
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
	for _, c := range candidates {
		if strings.EqualFold(strings.TrimSpace(c), target) {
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

func containsTerm(parts []string, term string) bool {
	needle := strings.ToLower(strings.TrimSpace(term))
	if needle == "" {
		return false
	}
	shortASCII := isShortASCIIAlnumTerm(needle)
	for _, part := range parts {
		hay := strings.ToLower(strings.TrimSpace(part))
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

func unitCategories(unit api.FactUnit) []string {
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
	if unit.Fields != nil {
		switch raw := unit.Fields["categories"].(type) {
		case []string:
			for _, c := range raw {
				add(c)
			}
		case []any:
			for _, item := range raw {
				if s, ok := item.(string); ok {
					add(s)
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
	switch stringField(unit.Fields, "result_type") {
	case "awarded":
		return "award"
	case "candidate_published":
		return "candidate"
	default:
		return ""
	}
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
	return out
}

func awardedItemsMaps(fields map[string]any) []map[string]any {
	if fields == nil {
		return nil
	}
	switch items := fields["awarded_items"].(type) {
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

func unitAmountCNY(unit api.FactUnit) (int64, bool) {
	if unit.AmountCNY != nil {
		return *unit.AmountCNY, true
	}
	if unit.Fields == nil {
		return 0, false
	}
	amount, ok := unit.Fields["amount"].(map[string]any)
	if !ok || stringField(amount, "currency") != "CNY" {
		return 0, false
	}
	raw := stringField(amount, "value")
	if raw == "" {
		return 0, false
	}
	if i, err := strconv.ParseInt(raw, 10, 64); err == nil {
		return i, true
	}
	f, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return int64(math.Round(f)), true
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
	return parts
}
