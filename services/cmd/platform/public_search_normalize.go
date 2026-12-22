package main

import (
	"fmt"
	"math"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/subsystems/search"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	normMaxPublicAmountCNY   = 50_000_000_000.0
	normMaxPublicFilterItems = 32
	normMaxPublicCursor      = 16384
)

var (
	projectIDPattern              = regexp.MustCompile(`^pp_[0-9A-HJKMNP-TV-Z]{26}$`)
	noticeTypeCodeLabels          = search.NoticeTypeCodeLabels
	procurementCategoryCodeLabels = search.ProcurementCategoryCodeLabels
	subjectCategoryCodeLabels     = search.SubjectCategoryCodeLabels
	projectStageCodeLabels        = search.ProjectStageCodeLabels
)

func regionCodeToName(code string) string {
	return search.RegionCodeToName(code)
}

func regionDisplayName(code string) string {
	return search.RegionDisplayName(code)
}

func toHalfwidthASCII(s string) string {
	return search.ToHalfwidthASCII(s)
}

// normalizePublicQuery translates friendly Chinese region names, macro-regions, and
// procurement domain enums/aliases into canonical query codes.
func normalizePublicQuery(q searchapi.PublicQuery) (searchapi.PublicQuery, string) {
	q.Identifier = strings.TrimSpace(search.ToHalfwidthASCII(q.Identifier))
	q.Domain = strings.ToUpper(strings.TrimSpace(q.Domain))
	switch q.Domain {
	case "PROCUREMENT":
		q.Domain = "INF-PROC"
	case "ORGANIZATION", "ORG":
		q.Domain = "INF-ORG"
	}
	q.KeywordsAny = search.NormalizeKeywordSlice(q.KeywordsAny)
	var conflictDetail string
	if len(q.KeywordsAny) > 0 && !slices.Contains(q.KeywordsAny, "") {
		if split, err := search.SplitKeywordsAny(q.KeywordsAny); err != nil {
			conflictDetail = err.Error()
		} else {
			q.KeywordsAny = search.NormalizeKeywordSlice(split)
		}
	}
	q.KeywordsAll = search.NormalizeKeywordSlice(q.KeywordsAll)
	q.ExcludeKeywords = search.NormalizeKeywordSlice(q.ExcludeKeywords)
	q.TitleKeywords = search.NormalizeKeywordSlice(q.TitleKeywords)

	var regConflict string
	q.Region, q.Regions, regConflict = search.NormalizeRegionsSlice(q.Region, q.Regions)
	if conflictDetail == "" {
		conflictDetail = regConflict
	}

	q.NoticeType = search.MapScalarAlias(q.NoticeType, search.NoticeTypeAliases)
	q.NoticeTypes = search.MapSliceAliases(q.NoticeTypes, search.NoticeTypeAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.NoticeType, q.NoticeTypes) {
		conflictDetail = fmt.Sprintf("query.notice_type (%q) 与 query.notice_types 公告类型无交集", q.NoticeType)
	}

	q.ProcurementCategory = search.MapScalarAlias(q.ProcurementCategory, search.ProcurementCategoryAliases)
	q.ProcurementCategories = search.MapSliceAliases(q.ProcurementCategories, search.ProcurementCategoryAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.ProcurementCategory, q.ProcurementCategories) {
		conflictDetail = fmt.Sprintf("query.procurement_category (%q) 与 query.procurement_categories 采购大类无交集", q.ProcurementCategory)
	}

	var catConflict string
	q.Category, q.Categories, catConflict = search.NormalizeCategoriesSlice(q.Category, q.Categories)
	if len(q.ExcludeCategories) > 0 {
		_, q.ExcludeCategories, _ = search.NormalizeCategoriesSlice("", q.ExcludeCategories)
	}
	if conflictDetail == "" {
		conflictDetail = catConflict
	}
	if conflictDetail == "" && q.Category != "" && slices.Contains(q.ExcludeCategories, q.Category) {
		conflictDetail = fmt.Sprintf("query.category (%q) 与 query.exclude_categories 冲突", q.Category)
	}
	if conflictDetail == "" && len(q.Categories) > 0 && len(q.ExcludeCategories) > 0 && !slices.Contains(q.Categories, "") {
		allCatExcluded := true
		for _, cat := range q.Categories {
			if !slices.Contains(q.ExcludeCategories, cat) {
				allCatExcluded = false
				break
			}
		}
		if allCatExcluded {
			conflictDetail = "query.categories 与 query.exclude_categories 品类全部冲突"
		}
	}

	var methodConflict string
	q.Method, q.Methods, methodConflict = search.NormalizeMethodsSlice(q.Method, q.Methods)
	if len(q.ExcludeMethods) > 0 {
		_, q.ExcludeMethods, _ = search.NormalizeMethodsSlice("", q.ExcludeMethods)
	}
	if conflictDetail == "" {
		conflictDetail = methodConflict
	}
	if conflictDetail == "" && singlePluralDisjoint(q.Method, q.Methods) {
		conflictDetail = fmt.Sprintf("query.method (%q) 与 query.methods 采购方式无交集", q.Method)
	}
	if conflictDetail == "" && q.Method != "" && slices.Contains(q.ExcludeMethods, q.Method) {
		conflictDetail = fmt.Sprintf("query.method (%q) 与 query.exclude_methods 冲突", q.Method)
	}
	if conflictDetail == "" && len(q.Methods) > 0 && len(q.ExcludeMethods) > 0 && !slices.Contains(q.Methods, "") {
		allMethodExcluded := true
		for _, m := range q.Methods {
			if !slices.Contains(q.ExcludeMethods, m) {
				allMethodExcluded = false
				break
			}
		}
		if allMethodExcluded {
			conflictDetail = "query.methods 与 query.exclude_methods 采购方式全部冲突"
		}
	}

	q.TradingSystem = search.MapScalarAlias(q.TradingSystem, search.TradingSystemAliases)
	q.TradingSystems = search.MapSliceAliases(q.TradingSystems, search.TradingSystemAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.TradingSystem, q.TradingSystems) {
		conflictDetail = fmt.Sprintf("query.trading_system (%q) 与 query.trading_systems 交易体系无交集", q.TradingSystem)
	}

	q.EvaluationMethod = search.MapScalarAlias(q.EvaluationMethod, search.EvaluationMethodAliases)
	q.EvaluationMethods = search.MapSliceAliases(q.EvaluationMethods, search.EvaluationMethodAliases)

	q.ProjectID = strings.TrimSpace(q.ProjectID)
	q.ProjectStage = search.MapScalarAlias(q.ProjectStage, search.ProjectStageAliases)
	q.ProjectStages = search.MapSliceAliases(q.ProjectStages, search.ProjectStageAliases)
	q.ExcludeProjectStages = search.MapSliceAliases(q.ExcludeProjectStages, search.ProjectStageAliases)
	if conflictDetail == "" && singlePluralDisjoint(q.ProjectStage, q.ProjectStages) {
		conflictDetail = fmt.Sprintf("query.project_stage (%q) 与 query.project_stages 项目阶段无交集", q.ProjectStage)
	}
	if conflictDetail == "" && q.ProjectStage != "" && slices.Contains(q.ExcludeProjectStages, q.ProjectStage) {
		conflictDetail = fmt.Sprintf("query.project_stage (%q) 与 query.exclude_project_stages 冲突", q.ProjectStage)
	}
	if conflictDetail == "" && len(q.ProjectStages) > 0 && len(q.ExcludeProjectStages) > 0 && !slices.Contains(q.ProjectStages, "") {
		allExcluded := true
		for _, stage := range q.ProjectStages {
			if !slices.Contains(q.ExcludeProjectStages, stage) {
				allExcluded = false
				break
			}
		}
		if allExcluded {
			conflictDetail = "query.project_stages 与 query.exclude_project_stages 项目阶段全部冲突"
		}
	}

	if conflictDetail == "" && q.SMEReserved != nil && *q.SMEReserved && q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		conflictDetail = "query.sme_reserved=true 与 query.exclude_sme_reserved=true 冲突"
	}

	q.Tag = strings.TrimSpace(q.Tag)
	q.Tags = search.MapSliceAliases(q.Tags, nil)
	q.Brand = search.NormalizeBrand(q.Brand)
	if len(q.Brands) > 0 {
		norm := make([]string, 0, len(q.Brands))
		seen := make(map[string]bool, len(q.Brands))
		for _, v := range q.Brands {
			b := search.NormalizeBrand(v)
			if b != "" && !seen[b] {
				seen[b] = true
				norm = append(norm, b)
			}
		}
		q.Brands = norm
	}
	if len(q.Buyers) > 0 {
		for i, v := range q.Buyers {
			q.Buyers[i] = strings.TrimSpace(v)
		}
	}
	if len(q.Winners) > 0 {
		for i, v := range q.Winners {
			q.Winners[i] = strings.TrimSpace(v)
		}
	}
	switch strings.ToLower(strings.TrimSpace(q.ConsortiumRole)) {
	case "牵头人", "牵头方", "主办方", "lead":
		q.ConsortiumRole = "lead"
	case "成员", "成员方", "联合体成员", "member":
		q.ConsortiumRole = "member"
	default:
		q.ConsortiumRole = strings.ToLower(strings.TrimSpace(q.ConsortiumRole))
	}
	return q, conflictDetail
}

func singlePluralDisjoint(single string, list []string) bool {
	if single == "" || len(list) == 0 || slices.Contains(list, "") {
		return false
	}
	return !slices.Contains(list, single)
}

func normalizePublicSearchRequest(req searchapi.PublicSearchRequest) (searchapi.PublicSearchRequest, string) {
	q, conflictDetail := normalizePublicQuery(req.Query)
	req.GroupBy = searchapi.PublicGroupBy(strings.TrimSpace(string(req.GroupBy)))
	if req.GroupBy == "" && (q.Kind == "" || q.Kind == searchapi.PublicNotice) && q.ProjectID == "" && q.Identifier == "" && q.Domain != "INF-ORG" {
		req.GroupBy = searchapi.PublicGroupByProject
		q.Kind = searchapi.PublicNotice
	} else if req.GroupBy == searchapi.PublicGroupByProject && q.Kind == "" {
		q.Kind = searchapi.PublicNotice
	}
	req.Query = q
	return req, conflictDetail
}

func normalizePublicAnalyticsAmountAlias(raw searchapi.PublicAmountField) searchapi.PublicAmountField {
	switch strings.ToLower(strings.TrimSpace(string(raw))) {
	case "", string(searchapi.PublicAmountEffective), "effective_amount_cny":
		return searchapi.PublicAmountEffective
	case string(searchapi.PublicAmountBudget), "budget_cny":
		return searchapi.PublicAmountBudget
	case string(searchapi.PublicAmountMaxPrice), "max_price_cny":
		return searchapi.PublicAmountMaxPrice
	case string(searchapi.PublicAmountAward), "award_amount_cny":
		return searchapi.PublicAmountAward
	case string(searchapi.PublicAmountCandidateBid), "candidate_rank1_amount_cny":
		return searchapi.PublicAmountCandidateBid
	default:
		return searchapi.PublicAmountField(strings.ToLower(strings.TrimSpace(string(raw))))
	}
}

func normalizePublicAnalyticsRequest(req searchapi.PublicAnalyticsRequest) (searchapi.PublicAnalyticsRequest, string) {
	q, conflictDetail := normalizePublicQuery(req.Query)
	if q.Kind == "" {
		q.Kind = searchapi.PublicNotice
	}
	req.Query = q
	req.AmountField = normalizePublicAnalyticsAmountAlias(req.AmountField)
	req.Interval = searchapi.PublicAnalyticsInterval(strings.ToLower(strings.TrimSpace(string(req.Interval))))
	if req.Interval == "" {
		req.Interval = searchapi.PublicIntervalMonth
	}
	req.RankBy = searchapi.PublicAnalyticsRankBy(strings.ToLower(strings.TrimSpace(string(req.RankBy))))
	if req.RankBy == "" {
		req.RankBy = searchapi.PublicRankByCount
	}
	req.DedupMode = searchapi.PublicDedupMode(strings.ToLower(strings.TrimSpace(string(req.DedupMode))))
	if req.DedupMode == "" {
		req.DedupMode = searchapi.PublicDedupModeAuto
	} else if req.DedupMode == "none" {
		req.DedupMode = searchapi.PublicDedupModeRaw
	}
	return req, conflictDetail
}

func validatePublicAmountField(name string, v *float64) string {
	if v == nil {
		return ""
	}
	if math.IsNaN(*v) || math.IsInf(*v, 0) || *v < 0 || *v > normMaxPublicAmountCNY {
		return fmt.Sprintf("%s 必须为 0 至 %g 之间的有效数字", name, normMaxPublicAmountCNY)
	}
	return ""
}

func validatePublicSearchRequestDetail(req searchapi.PublicSearchRequest) string {
	if req.PageSize < 1 || req.PageSize > 50 {
		return fmt.Sprintf("page_size=%d 超出范围，必须在 1 到 50 之间", req.PageSize)
	}
	if len(req.Cursor) > normMaxPublicCursor || !utf8.ValidString(req.Cursor) {
		return fmt.Sprintf("cursor 长度不能超过 %d 字节", normMaxPublicCursor)
	}
	switch req.Sort {
	case "", searchapi.PublicSortRelevance, searchapi.PublicSortOpportunity, searchapi.PublicSortResearch,
		searchapi.PublicSortUrgent, searchapi.PublicSortHighValue,
		searchapi.PublicSortPublishedDesc, searchapi.PublicSortBudgetDesc, searchapi.PublicSortDeadlineAsc:
	default:
		return fmt.Sprintf("sort=%q 无效，支持: relevance, opportunity, research, urgent, high_value, published_desc, budget_desc, deadline_asc", req.Sort)
	}
	if req.GroupBy != "" && req.GroupBy != searchapi.PublicGroupByProject && req.GroupBy != searchapi.PublicGroupByNone {
		return fmt.Sprintf("group_by=%q 无效，支持: project, none", req.GroupBy)
	}
	if req.GroupBy == searchapi.PublicGroupByProject && req.Query.Kind != "" && req.Query.Kind != searchapi.PublicNotice {
		return "group_by=\"project\" 仅支持 query.kind=\"notice\""
	}
	if req.Query.ConsortiumRole != "" && req.Query.Winner == "" {
		return "POST /v1/search 中 query.consortium_role 需配合 query.winner 使用；如需按角色统计全部联合体中标排行，请使用 POST /v1/search/analytics"
	}
	return validatePublicQueryDetail(req.Query)
}

func validatePublicAnalyticsRequestDetail(req searchapi.PublicAnalyticsRequest) string {
	if req.TopN < 1 || req.TopN > 100 {
		return fmt.Sprintf("top_n=%d 超出范围，必须在 1 到 100 之间", req.TopN)
	}
	switch req.AmountField {
	case searchapi.PublicAmountEffective, searchapi.PublicAmountBudget, searchapi.PublicAmountMaxPrice, searchapi.PublicAmountAward, searchapi.PublicAmountCandidateBid:
	default:
		return fmt.Sprintf("amount_field=%q 无效，支持: effective, budget, max_price, award, candidate_bid", req.AmountField)
	}
	switch req.Interval {
	case searchapi.PublicIntervalDay, searchapi.PublicIntervalWeek, searchapi.PublicIntervalMonth:
	default:
		return fmt.Sprintf("interval=%q 无效，支持: day, week, month", req.Interval)
	}
	switch req.RankBy {
	case searchapi.PublicRankByCount, searchapi.PublicRankByProjects, searchapi.PublicRankByAmount:
	default:
		return fmt.Sprintf("rank_by=%q 无效，支持: count, projects, amount", req.RankBy)
	}
	switch req.DedupMode {
	case "", searchapi.PublicDedupModeAuto, searchapi.PublicDedupModeProject, searchapi.PublicDedupModeStage, searchapi.PublicDedupModeRaw:
	default:
		return fmt.Sprintf("dedup_mode=%q 无效，支持: auto, project, stage, raw", req.DedupMode)
	}
	if req.Query.Kind != "" && req.Query.Kind != searchapi.PublicNotice {
		return "POST /v1/search/analytics 仅支持 query.kind=\"notice\""
	}
	if req.Query.Domain != "" && req.Query.Domain != "INF-PROC" {
		return `POST /v1/search/analytics 仅支持 query.domain="INF-PROC"`
	}
	return validatePublicQueryDetail(req.Query)
}

func validatePublicQueryDetail(q searchapi.PublicQuery) string {
	if q.Kind != "" && q.Kind != searchapi.PublicNotice && q.Kind != searchapi.PublicFact && q.Kind != searchapi.PublicEntity && q.Kind != searchapi.PublicChunk {
		return fmt.Sprintf("query.kind=%q 无效，支持: notice, fact, entity, chunk", q.Kind)
	}
	if strings.TrimSpace(q.Text) != "" {
		if _, err := search.ParseTextExpr(q.Text); err != nil {
			return fmt.Sprintf("query.text 语法无效: %v", err)
		}
	}
	if q.From != nil && q.Before != nil && !q.From.Before(*q.Before) {
		return "query.from 必须严格早于 query.before"
	}
	if q.DeadlineFrom != nil && q.DeadlineBefore != nil && !q.DeadlineFrom.Before(*q.DeadlineBefore) {
		return "query.deadline_from 必须严格早于 query.deadline_before"
	}
	if q.DocObtainFrom != nil && q.DocObtainBefore != nil && !q.DocObtainFrom.Before(*q.DocObtainBefore) {
		return "query.doc_obtain_from 必须严格早于 query.doc_obtain_before"
	}
	for _, a := range []struct {
		name string
		val  *float64
	}{
		{"query.min_budget_cny", q.MinBudgetCNY}, {"query.max_budget_cny", q.MaxBudgetCNY},
		{"query.min_max_price_cny", q.MinMaxPriceCNY}, {"query.max_max_price_cny", q.MaxMaxPriceCNY},
		{"query.min_award_cny", q.MinAwardCNY}, {"query.max_award_cny", q.MaxAwardCNY},
		{"query.min_amount_cny", q.MinAmountCNY}, {"query.max_amount_cny", q.MaxAmountCNY},
	} {
		if msg := validatePublicAmountField(a.name, a.val); msg != "" {
			return msg
		}
	}
	if q.MinBudgetCNY != nil && q.MaxBudgetCNY != nil && *q.MinBudgetCNY > *q.MaxBudgetCNY {
		return "query.min_budget_cny 不能大于 query.max_budget_cny"
	}
	if q.MinMaxPriceCNY != nil && q.MaxMaxPriceCNY != nil && *q.MinMaxPriceCNY > *q.MaxMaxPriceCNY {
		return "query.min_max_price_cny 不能大于 query.max_max_price_cny"
	}
	if q.MinAwardCNY != nil && q.MaxAwardCNY != nil && *q.MinAwardCNY > *q.MaxAwardCNY {
		return "query.min_award_cny 不能大于 query.max_award_cny"
	}
	if q.MinAmountCNY != nil && q.MaxAmountCNY != nil && *q.MinAmountCNY > *q.MaxAmountCNY {
		return "query.min_amount_cny 不能大于 query.max_amount_cny"
	}
	if q.ConsortiumRole != "" && q.ConsortiumRole != "lead" && q.ConsortiumRole != "member" {
		return fmt.Sprintf("query.consortium_role=%q 无效，支持: lead, member", q.ConsortiumRole)
	}
	for _, f := range []struct {
		name string
		val  string
	}{
		{"query.text", q.Text}, {"query.identifier", q.Identifier}, {"query.domain", q.Domain},
		{"query.region", q.Region}, {"query.notice_type", q.NoticeType},
		{"query.procurement_category", q.ProcurementCategory}, {"query.category", q.Category},
		{"query.method", q.Method}, {"query.trading_system", q.TradingSystem},
		{"query.project_id", q.ProjectID}, {"query.project_stage", q.ProjectStage},
		{"query.buyer", q.Buyer}, {"query.agency", q.Agency}, {"query.project_owner", q.ProjectOwner},
		{"query.winner", q.Winner}, {"query.consortium_role", q.ConsortiumRole}, {"query.candidate", q.Candidate}, {"query.single_source_supplier", q.SingleSourceSupplier},
		{"query.funding_source", q.FundingSource}, {"query.brand", q.Brand},
		{"query.requirement", q.Requirement}, {"query.sme_policy", q.SMEPolicy},
		{"query.tag", q.Tag}, {"query.evaluation_method", q.EvaluationMethod},
	} {
		if len(f.val) > 512 || !utf8.ValidString(f.val) {
			return fmt.Sprintf("%s 必须为有效 UTF-8 字符串且长度不超过 512 字节", f.name)
		}
	}
	if q.Domain != "" && q.Domain != "INF-PROC" && q.Domain != "INF-ORG" {
		return fmt.Sprintf("query.domain=%q 无效，支持: INF-PROC, INF-ORG", q.Domain)
	}
	if q.ProjectID != "" && !projectIDPattern.MatchString(q.ProjectID) {
		return fmt.Sprintf("query.project_id=%q 无效，须为 pp_ 开头的项目标识", q.ProjectID)
	}
	for _, l := range []struct {
		name string
		vals []string
	}{
		{"query.keywords_any", q.KeywordsAny}, {"query.keywords_all", q.KeywordsAll},
		{"query.exclude_keywords", q.ExcludeKeywords}, {"query.title_keywords", q.TitleKeywords},
		{"query.regions", q.Regions}, {"query.notice_types", q.NoticeTypes},
		{"query.procurement_categories", q.ProcurementCategories}, {"query.categories", q.Categories},
		{"query.exclude_categories", q.ExcludeCategories},
		{"query.methods", q.Methods}, {"query.exclude_methods", q.ExcludeMethods}, {"query.trading_systems", q.TradingSystems},
		{"query.project_stages", q.ProjectStages},
		{"query.exclude_project_stages", q.ExcludeProjectStages},
		{"query.tags", q.Tags}, {"query.evaluation_methods", q.EvaluationMethods},
	} {
		if len(l.vals) > normMaxPublicFilterItems {
			return fmt.Sprintf("%s 元素数量（%d）超过上限 %d", l.name, len(l.vals), normMaxPublicFilterItems)
		}
		for idx, item := range l.vals {
			if item == "" || len(item) > 512 || !utf8.ValidString(item) {
				return fmt.Sprintf("%s[%d] 必须为非空有效 UTF-8 字符串且长度不超过 512 字节", l.name, idx)
			}
		}
	}
	if q.Region != "" && !canon.IsValidRegionCode6(q.Region) {
		return fmt.Sprintf("query.region=%q 无效，请传入有效的6位GB/T 2260行政区划代码或省/市/区县/大区名称（如 安徽省、合肥、长三角）", q.Region)
	}
	for idx, reg := range q.Regions {
		if !canon.IsValidRegionCode6(reg) {
			return fmt.Sprintf("query.regions[%d]=%q 无效，请传入有效的6位GB/T 2260行政区划代码或省/市/区县/大区名称（如 安徽省、合肥、长三角）", idx, reg)
		}
	}
	for _, spec := range []struct {
		singleName string
		singleVal  string
		sliceName  string
		sliceVals  []string
		allowed    string
		has        func(string) bool
	}{
		{"query.notice_type", q.NoticeType, "query.notice_types", q.NoticeTypes, search.SortedMapKeys(search.NoticeTypeCodeLabels), func(v string) bool { return search.NoticeTypeCodeLabels[v] != "" }},
		{"query.procurement_category", q.ProcurementCategory, "query.procurement_categories", q.ProcurementCategories, search.SortedMapKeys(search.ProcurementCategoryCodeLabels), func(v string) bool { return search.ProcurementCategoryCodeLabels[v] != "" }},
		{"query.category", q.Category, "query.categories", q.Categories, search.SortedMapKeys(search.SubjectCategoryCodeLabels), func(v string) bool { return search.SubjectCategoryCodeLabels[v] != "" }},
		{"query.method", q.Method, "query.methods", q.Methods, search.SortedBoolKeys(search.ValidMethodCodes), func(v string) bool { return search.ValidMethodCodes[v] }},
		{"query.trading_system", q.TradingSystem, "query.trading_systems", q.TradingSystems, search.SortedBoolKeys(search.ValidTradingSystemCodes), func(v string) bool { return search.ValidTradingSystemCodes[v] }},
		{"query.evaluation_method", q.EvaluationMethod, "query.evaluation_methods", q.EvaluationMethods, search.SortedBoolKeys(search.ValidEvaluationMethodCodes), func(v string) bool { return search.ValidEvaluationMethodCodes[v] }},
		{"query.project_stage", q.ProjectStage, "query.project_stages", q.ProjectStages, search.SortedMapKeys(search.ProjectStageCodeLabels), func(v string) bool { return search.ProjectStageCodeLabels[v] != "" }},
	} {
		if spec.singleVal != "" && !spec.has(spec.singleVal) {
			return fmt.Sprintf("%s=%q 无效，支持: %s", spec.singleName, spec.singleVal, spec.allowed)
		}
		for idx, val := range spec.sliceVals {
			if !spec.has(val) {
				return fmt.Sprintf("%s[%d]=%q 无效，支持: %s", spec.sliceName, idx, val, spec.allowed)
			}
		}
	}
	methodAllowed := search.SortedBoolKeys(search.ValidMethodCodes)
	for idx, val := range q.ExcludeMethods {
		if !search.ValidMethodCodes[val] {
			return fmt.Sprintf("query.exclude_methods[%d]=%q 无效，支持: %s", idx, val, methodAllowed)
		}
	}
	catAllowed := search.SortedMapKeys(search.SubjectCategoryCodeLabels)
	for idx, val := range q.ExcludeCategories {
		if search.SubjectCategoryCodeLabels[val] == "" {
			return fmt.Sprintf("query.exclude_categories[%d]=%q 无效，支持: %s", idx, val, catAllowed)
		}
	}
	stageAllowed := search.SortedMapKeys(search.ProjectStageCodeLabels)
	for idx, val := range q.ExcludeProjectStages {
		if search.ProjectStageCodeLabels[val] == "" {
			return fmt.Sprintf("query.exclude_project_stages[%d]=%q 无效，支持: %s", idx, val, stageAllowed)
		}
	}
	return ""
}

func labelFacetBuckets(buckets []searchapi.PublicFacetBucket, lookup func(string) string) {
	for i := range buckets {
		if buckets[i].Label == "" {
			if lookup != nil {
				if label := lookup(buckets[i].Value); label != "" {
					buckets[i].Label = label
					continue
				}
			}
			buckets[i].Label = truncateUTF8Bytes(buckets[i].Value, 512)
		}
	}
}

func enrichPublicSearchPageLabels(page *searchapi.PublicSearchPage) {
	if page == nil || page.Facets == nil {
		return
	}
	labelFacetBuckets(page.Facets.Regions, search.RegionDisplayName)
	labelFacetBuckets(page.Facets.NoticeTypes, func(v string) string { return search.NoticeTypeCodeLabels[v] })
	labelFacetBuckets(page.Facets.ProcurementCategories, func(v string) string { return search.ProcurementCategoryCodeLabels[v] })
	labelFacetBuckets(page.Facets.Categories, func(v string) string { return search.SubjectCategoryCodeLabels[v] })
	labelFacetBuckets(page.Facets.ProjectStages, func(v string) string { return search.ProjectStageCodeLabels[v] })
	labelFacetBuckets(page.Facets.SemanticTags, nil)
}

func labelAnalyticsBuckets(buckets []searchapi.PublicAnalyticsBucket, lookup func(string) string) {
	for i := range buckets {
		if buckets[i].Label == "" {
			if lookup != nil {
				if label := lookup(buckets[i].Value); label != "" {
					buckets[i].Label = label
					continue
				}
			}
			buckets[i].Label = truncateUTF8Bytes(buckets[i].Value, 512)
		}
	}
}

func enrichPublicAnalyticsLabels(resp *searchapi.PublicAnalyticsResponse) {
	if resp == nil {
		return
	}
	labelAnalyticsBuckets(resp.TopProvinces, search.RegionCodeToName)
	labelAnalyticsBuckets(resp.TopCities, search.RegionCodeToName)
	labelAnalyticsBuckets(resp.TopCategories, func(v string) string { return search.SubjectCategoryCodeLabels[v] })
	labelAnalyticsBuckets(resp.StageBreakdown, func(v string) string { return search.ProjectStageCodeLabels[v] })
	labelAnalyticsBuckets(resp.NoticeTypeBreakdown, func(v string) string { return search.NoticeTypeCodeLabels[v] })
	labelAnalyticsBuckets(resp.TopMethods, func(v string) string { return search.MethodCodeLabels[v] })
	labelAnalyticsBuckets(resp.TopBuyers, nil)
	labelAnalyticsBuckets(resp.TopWinners, nil)
	labelAnalyticsBuckets(resp.TopCandidates, nil)
	labelAnalyticsBuckets(resp.TopAgencies, nil)
	labelAnalyticsBuckets(resp.TopBrands, nil)
	labelAnalyticsBuckets(resp.TopSemanticTags, nil)
}
