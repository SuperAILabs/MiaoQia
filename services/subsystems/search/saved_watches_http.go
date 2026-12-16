package search

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/ogen-go/ogen/ogenerrors"
	searchcontract "github.com/superailabs/miaoqia/services/contracts/apis/search"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

type watchSecurity struct{}

var _ searchcontract.SecurityHandler = watchSecurity{}

func (watchSecurity) HandleBearer(ctx context.Context, _ searchcontract.OperationName, t searchcontract.Bearer) (context.Context, error) {
	if _, ok := reqctx.From(ctx); !ok {
		return nil, reqctx.ErrMissing
	}
	if tok := strings.TrimSpace(t.Token); tok != "" {
		ctx = withWatchBackfillAuth(ctx, "Bearer "+tok)
	}
	return ctx, nil
}

type watchServer struct {
	svc *savedWatchService
}

var _ searchcontract.Handler = (*watchServer)(nil)

func sanitizeWatchProtocolDetail(status int, err error) string {
	if err == nil {
		return ""
	}
	msg := strings.Join(strings.Fields(err.Error()), " ")
	if status == http.StatusBadRequest && (strings.Contains(msg, "SavedSearchWatchQuery") || strings.Contains(msg, `decode field "query"`)) {
		cause := msg
		for _, marker := range []string{"decode SavedSearchWatchQuery:", `decode field "query":`} {
			if _, after, ok := strings.Cut(cause, marker); ok {
				cause = strings.TrimSpace(after)
			}
		}
		cause = strings.TrimPrefix(cause, "callback: ")
		hint := ""
		switch {
		case strings.Contains(cause, `"keywords"`) || strings.Contains(cause, `"keyword"`):
			hint = "（提示：请使用 keywords_any / query_text）"
		case strings.Contains(cause, `"province"`):
			hint = "（提示：请使用 region 或 regions）"
		}
		msg = "invalid watch query: " + cause + hint + "；query 可用字段：fact_types, regions, region, categories, category, exclude_categories, notice_types, notice_type, procurement_categories, procurement_category, query_text, text, kind, domain, stages, stage, project_stages, project_stage, keywords_any, keywords_all, exclude_keywords, title_keywords, brands, brand, buyers, buyer, winners, winner, candidates, candidate, agencies, agency, project_owners, project_owner, single_source_suppliers, single_source_supplier, methods, method, exclude_methods, trading_systems, trading_system, evaluation_methods, evaluation_method, tags, tag, funding_source, requirement, sme_policy, identifier, project_id, min_amount_cny, max_amount_cny, min_budget_cny, max_budget_cny, min_max_price_cny, max_max_price_cny, min_award_cny, max_award_cny, from, before, published_from, published_to, deadline_from, deadline_before, deadline_to, doc_obtain_from, doc_obtain_before, doc_obtain_to, authorization_required, consortium_allowed, sme_reserved, exclude_sme_reserved, exclude_project_stages"
	}
	runes := []rune(msg)
	if len(runes) > 1536 {
		return string(runes[:1533]) + "..."
	}
	return msg
}

func writeWatchProtocolError(_ context.Context, w http.ResponseWriter, _ *http.Request, err error) {
	status := ogenerrors.ErrorCode(err)
	code := "invalid_request"
	switch {
	case errors.Is(err, reqctx.ErrMissing), status == http.StatusUnauthorized:
		status = http.StatusUnauthorized
		code = "unauthenticated"
	case status == http.StatusForbidden:
		code = "forbidden"
	case status == http.StatusNotFound:
		code = "not_found"
	case status == http.StatusMethodNotAllowed:
		code = "method_not_allowed"
	}
	p := searchcontract.Problem{
		Type:   searchcontract.NewOptString("https://errors.miaoqia.com/" + code),
		Title:  code,
		Status: status,
		Code:   searchcontract.NewOptString(code),
	}
	if status >= 400 && status < 500 && status != http.StatusUnauthorized && status != http.StatusForbidden {
		if detail := sanitizeWatchProtocolDetail(status, err); detail != "" {
			p.Detail = searchcontract.NewOptString(detail)
		}
	}
	w.Header().Set("Content-Type", "application/problem+json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(&p)
}

func (s *watchServer) NewError(_ context.Context, err error) *searchcontract.ProblemStatusCode {
	status, code, detail := http.StatusInternalServerError, "internal", ""
	var safe *watchError
	var secErr *ogenerrors.SecurityError
	switch {
	case errors.As(err, &safe):
		status, code, detail = safe.Status, safe.Code, safe.Detail
	case errors.Is(err, reqctx.ErrMissing), errors.Is(err, ogenerrors.ErrSecurityRequirementIsNotSatisfied), errors.As(err, &secErr):
		status, code = http.StatusUnauthorized, "unauthenticated"
	}
	p := searchcontract.Problem{
		Type:   searchcontract.NewOptString("https://errors.miaoqia.com/" + code),
		Title:  code,
		Status: status,
		Code:   searchcontract.NewOptString(code),
	}
	if detail != "" {
		p.Detail = searchcontract.NewOptString(detail)
	}
	return &searchcontract.ProblemStatusCode{StatusCode: status, Response: p}
}

func (*watchServer) SearchPublic(context.Context, *searchcontract.PublicSearchRequest) (*searchcontract.PublicSearchPage, error) {
	return nil, &watchError{Status: http.StatusNotFound, Code: "not_found"}
}

func (*watchServer) AnalyzePublicSearch(context.Context, *searchcontract.PublicAnalyticsRequest) (*searchcontract.PublicAnalyticsResponse, error) {
	return nil, &watchError{Status: http.StatusNotFound, Code: "not_found"}
}

func mergeWatchSliceAndSingle(list []string, single searchcontract.OptString) []string {
	v, ok := single.Get()
	if !ok {
		return list
	}
	out := append([]string(nil), list...)
	return append(out, v)
}

var knownWatchQueryFields = map[string]bool{
	"fact_types": true, "regions": true, "region": true,
	"categories": true, "category": true, "exclude_categories": true,
	"notice_types": true, "notice_type": true,
	"keywords_any": true, "keywords_all": true, "exclude_keywords": true, "title_keywords": true,
	"brands": true, "brand": true, "buyers": true, "buyer": true, "winners": true, "winner": true,
	"candidates": true, "candidate": true, "agencies": true, "agency": true,
	"project_owners": true, "project_owner": true, "single_source_suppliers": true, "single_source_supplier": true,
	"min_amount_cny": true, "max_amount_cny": true, "min_budget_cny": true, "max_budget_cny": true,
	"min_max_price_cny": true, "max_max_price_cny": true, "min_award_cny": true, "max_award_cny": true,
	"authorization_required": true,
	"procurement_categories": true, "procurement_category": true, "exclude_project_stages": true,
	"stages": true, "stage": true, "project_stages": true, "project_stage": true,
	"query_text": true, "text": true, "kind": true, "domain": true,
	"identifier": true, "project_id": true,
	"funding_source": true, "requirement": true, "sme_policy": true,
	"consortium_allowed": true, "sme_reserved": true, "exclude_sme_reserved": true,
	"methods": true, "method": true, "exclude_methods": true,
	"trading_systems": true, "trading_system": true,
	"evaluation_methods": true, "evaluation_method": true,
	"tags": true, "tag": true,
	"from": true, "before": true, "published_from": true, "published_to": true,
	"deadline_from": true, "deadline_before": true, "deadline_to": true,
	"doc_obtain_from": true, "doc_obtain_before": true, "doc_obtain_to": true,
}

func watchPatchCanonicalField(key string) string {
	switch key {
	case "region":
		return "regions"
	case "category":
		return "categories"
	case "notice_type":
		return "notice_types"
	case "procurement_category":
		return "procurement_categories"
	case "brand":
		return "brands"
	case "buyer":
		return "buyers"
	case "winner":
		return "winners"
	case "candidate":
		return "candidates"
	case "agency":
		return "agencies"
	case "project_owner":
		return "project_owners"
	case "single_source_supplier":
		return "single_source_suppliers"
	case "method":
		return "methods"
	case "trading_system":
		return "trading_systems"
	case "evaluation_method":
		return "evaluation_methods"
	case "tag":
		return "tags"
	case "stage", "project_stage", "project_stages":
		return "stages"
	case "text":
		return "query_text"
	case "published_from":
		return "from"
	case "published_to":
		return "before"
	case "deadline_to":
		return "deadline_before"
	case "doc_obtain_to":
		return "doc_obtain_before"
	default:
		return key
	}
}

func prepareWatchPatchRequest(r *http.Request) (*http.Request, error) {
	if r.Method != http.MethodPatch || r.Body == nil {
		return r, nil
	}
	const maxWatchPatchBytes = 64 << 10
	raw, err := io.ReadAll(io.LimitReader(r.Body, maxWatchPatchBytes+1))
	if err != nil {
		return r, err
	}
	if len(raw) > maxWatchPatchBytes {
		r.Body = io.NopCloser(bytes.NewReader(raw))
		return r, nil
	}
	var top map[string]json.RawMessage
	if json.Unmarshal(raw, &top) != nil {
		r.Body = io.NopCloser(bytes.NewReader(raw))
		return r, nil
	}
	topChanged := false
	for _, topNullableKey := range []string{"query", "status", "enabled", "name", "description", "sort", "group_by"} {
		if rawTopNull, exists := top[topNullableKey]; exists && bytes.Equal(bytes.TrimSpace(rawTopNull), []byte("null")) {
			delete(top, topNullableKey)
			topChanged = true
		}
	}
	rawQuery, hasQuery := top["query"]
	if !hasQuery {
		if !topChanged {
			r.Body = io.NopCloser(bytes.NewReader(raw))
			return r, nil
		}
		encodedTop, err := json.Marshal(top)
		if err != nil {
			return r, err
		}
		r.Body = io.NopCloser(bytes.NewReader(encodedTop))
		r.ContentLength = int64(len(encodedTop))
		return r, nil
	}
	var qMap map[string]json.RawMessage
	if json.Unmarshal(rawQuery, &qMap) != nil || qMap == nil {
		r.Body = io.NopCloser(bytes.NewReader(raw))
		return r, nil
	}
	mask := watchQueryPatchMask{
		Present: make(map[string]bool, len(qMap)),
		Cleared: make(map[string]bool, len(qMap)),
	}
	nonNullPresent := make(map[string]bool, len(qMap))
	nullKeys := make(map[string]bool)
	for k, v := range qMap {
		if !knownWatchQueryFields[k] {
			continue
		}
		canon := watchPatchCanonicalField(k)
		mask.Present[canon] = true
		if bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
			nullKeys[canon] = true
			delete(qMap, k)
		} else {
			nonNullPresent[canon] = true
		}
	}
	for canon := range nullKeys {
		if !nonNullPresent[canon] {
			mask.Cleared[canon] = true
		}
	}
	encodedQuery, err := json.Marshal(qMap)
	if err != nil {
		return r, err
	}
	top["query"] = encodedQuery
	encodedTop, err := json.Marshal(top)
	if err != nil {
		return r, err
	}
	r.Body = io.NopCloser(bytes.NewReader(encodedTop))
	r.ContentLength = int64(len(encodedTop))
	return r.WithContext(withWatchQueryPatchMask(r.Context(), mask)), nil
}

func queryFromContract(q searchcontract.SavedSearchWatchQuery) (savedWatchQuery, error) {
	if dom, okDom := q.Domain.Get(); okDom {
		trimmed := strings.ToUpper(strings.TrimSpace(dom))
		if trimmed != "" && trimmed != "INF-PROC" {
			return savedWatchQuery{}, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_query",
				Detail: "保存的订阅当前仅支持 domain=INF-PROC，不支持 INF-ORG 或其他领域",
			}
		}
	}
	if kindVal, okKind := q.Kind.Get(); okKind {
		trimmed := strings.ToLower(strings.TrimSpace(string(kindVal)))
		if trimmed != "" && trimmed != "notice" {
			return savedWatchQuery{}, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_query",
				Detail: "保存的订阅当前仅支持 kind=notice，不支持 entity/chunk/fact",
			}
		}
	}
	qt, hasQT := q.QueryText.Get()
	txt, hasTxt := q.Text.Get()
	if hasQT && hasTxt && strings.TrimSpace(qt) != strings.TrimSpace(txt) {
		return savedWatchQuery{}, &watchError{
			Status: http.StatusBadRequest,
			Code:   "invalid_watch_query",
			Detail: "query_text 与 text 取值冲突",
		}
	}
	queryText := qt
	if !hasQT && hasTxt {
		queryText = txt
	}
	stages := mergeWatchSliceAndSingle(q.Stages, q.Stage)
	stages = mergeWatchSliceAndSingle(stages, q.ProjectStage)
	if len(q.ProjectStages) > 0 {
		combined := make([]string, 0, len(stages)+len(q.ProjectStages))
		combined = append(combined, stages...)
		combined = append(combined, q.ProjectStages...)
		stages = combined
	}

	out := savedWatchQuery{
		FactTypes:             q.FactTypes,
		Regions:               mergeWatchSliceAndSingle(q.Regions, q.Region),
		Categories:            mergeWatchSliceAndSingle(q.Categories, q.Category),
		ExcludeCategories:     q.ExcludeCategories,
		NoticeTypes:           mergeWatchSliceAndSingle(q.NoticeTypes, q.NoticeType),
		KeywordsAny:           q.KeywordsAny,
		KeywordsAll:           q.KeywordsAll,
		ExcludeKeywords:       q.ExcludeKeywords,
		TitleKeywords:         q.TitleKeywords,
		Brands:                mergeWatchSliceAndSingle(q.Brands, q.Brand),
		Buyers:                mergeWatchSliceAndSingle(q.Buyers, q.Buyer),
		Winners:               mergeWatchSliceAndSingle(q.Winners, q.Winner),
		Candidates:            mergeWatchSliceAndSingle(q.Candidates, q.Candidate),
		Agencies:              mergeWatchSliceAndSingle(q.Agencies, q.Agency),
		ProjectOwners:         mergeWatchSliceAndSingle(q.ProjectOwners, q.ProjectOwner),
		SingleSourceSuppliers: mergeWatchSliceAndSingle(q.SingleSourceSuppliers, q.SingleSourceSupplier),
		ProcurementCategories: mergeWatchSliceAndSingle(q.ProcurementCategories, q.ProcurementCategory),
		ExcludeProjectStages:  q.ExcludeProjectStages,
		Stages:                stages,
		QueryText:             queryText,
		Methods:               mergeWatchSliceAndSingle(q.Methods, q.Method),
		ExcludeMethods:        q.ExcludeMethods,
		TradingSystems:        mergeWatchSliceAndSingle(q.TradingSystems, q.TradingSystem),
		EvaluationMethods:     mergeWatchSliceAndSingle(q.EvaluationMethods, q.EvaluationMethod),
		FundingSource:         q.FundingSource.Or(""),
		Requirement:           q.Requirement.Or(""),
		SMEPolicy:             q.SmePolicy.Or(""),
		Identifier:            q.Identifier.Or(""),
		ProjectID:             q.ProjectID.Or(""),
		Tags:                  mergeWatchSliceAndSingle(q.Tags, q.Tag),
	}
	if v, ok := q.MinAmountCny.Get(); ok {
		out.MinAmountCNY = &v
	}
	if v, ok := q.MaxAmountCny.Get(); ok {
		out.MaxAmountCNY = &v
	}
	if v, ok := q.MinBudgetCny.Get(); ok {
		out.MinBudgetCNY = &v
	}
	if v, ok := q.MaxBudgetCny.Get(); ok {
		out.MaxBudgetCNY = &v
	}
	if v, ok := q.MinMaxPriceCny.Get(); ok {
		out.MinMaxPriceCNY = &v
	}
	if v, ok := q.MaxMaxPriceCny.Get(); ok {
		out.MaxMaxPriceCNY = &v
	}
	if v, ok := q.MinAwardCny.Get(); ok {
		out.MinAwardCNY = &v
	}
	if v, ok := q.MaxAwardCny.Get(); ok {
		out.MaxAwardCNY = &v
	}
	pickTimeAlias := func(primaryName string, primaryOpt searchcontract.OptDateTime, aliasName string, aliasOpt searchcontract.OptDateTime) (*time.Time, error) {
		p, hasP := primaryOpt.Get()
		if hasP {
			p = p.UTC()
			if a, hasA := aliasOpt.Get(); hasA && !p.Equal(a.UTC()) {
				return nil, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_query", Detail: primaryName + " 与 " + aliasName + " 取值冲突"}
			}
			return &p, nil
		}
		if a, hasA := aliasOpt.Get(); hasA {
			a = a.UTC()
			return &a, nil
		}
		return nil, nil
	}
	var timeErr error
	if out.From, timeErr = pickTimeAlias("from", q.From, "published_from", q.PublishedFrom); timeErr != nil {
		return savedWatchQuery{}, timeErr
	}
	if out.Before, timeErr = pickTimeAlias("before", q.Before, "published_to", q.PublishedTo); timeErr != nil {
		return savedWatchQuery{}, timeErr
	}
	out.DeadlineFrom = nil
	if v, ok := q.DeadlineFrom.Get(); ok {
		utc := v.UTC()
		out.DeadlineFrom = &utc
	}
	if out.DeadlineBefore, timeErr = pickTimeAlias("deadline_before", q.DeadlineBefore, "deadline_to", q.DeadlineTo); timeErr != nil {
		return savedWatchQuery{}, timeErr
	}
	out.DocObtainFrom = nil
	if v, ok := q.DocObtainFrom.Get(); ok {
		utc := v.UTC()
		out.DocObtainFrom = &utc
	}
	if out.DocObtainBefore, timeErr = pickTimeAlias("doc_obtain_before", q.DocObtainBefore, "doc_obtain_to", q.DocObtainTo); timeErr != nil {
		return savedWatchQuery{}, timeErr
	}
	if v, ok := q.AuthorizationRequired.Get(); ok {
		out.AuthorizationRequired = &v
	}
	if v, ok := q.ConsortiumAllowed.Get(); ok {
		out.ConsortiumAllowed = &v
	}
	if v, ok := q.SmeReserved.Get(); ok {
		out.SMEReserved = &v
	}
	if v, ok := q.ExcludeSmeReserved.Get(); ok {
		out.ExcludeSMEReserved = &v
	}
	return out, nil
}

func resolveWatchStatusAlias(statusOpt searchcontract.OptSavedSearchWatchStatus, enabledOpt searchcontract.OptBool) (*string, error) {
	st, hasSt := statusOpt.Get()
	en, hasEn := enabledOpt.Get()
	if hasSt && hasEn {
		if (st == searchcontract.SavedSearchWatchStatusActive) != en {
			return nil, &watchError{
				Status: http.StatusBadRequest,
				Code:   "invalid_watch_status",
				Detail: "status 与 enabled 取值冲突",
			}
		}
	}
	if hasSt {
		val := string(st)
		return &val, nil
	}
	if hasEn {
		val := "paused"
		if en {
			val = "active"
		}
		return &val, nil
	}
	return nil, nil
}

func queryToContract(q savedWatchQuery) searchcontract.SavedSearchWatchQuery {
	out := searchcontract.SavedSearchWatchQuery{
		FactTypes:             q.FactTypes,
		Regions:               q.Regions,
		Categories:            q.Categories,
		ExcludeCategories:     q.ExcludeCategories,
		NoticeTypes:           q.NoticeTypes,
		KeywordsAny:           q.KeywordsAny,
		KeywordsAll:           q.KeywordsAll,
		ExcludeKeywords:       q.ExcludeKeywords,
		TitleKeywords:         q.TitleKeywords,
		Brands:                q.Brands,
		Buyers:                q.Buyers,
		Winners:               q.Winners,
		Candidates:            q.Candidates,
		Agencies:              q.Agencies,
		ProjectOwners:         q.ProjectOwners,
		SingleSourceSuppliers: q.SingleSourceSuppliers,
		ProcurementCategories: q.ProcurementCategories,
		ExcludeProjectStages:  q.ExcludeProjectStages,
		Stages:                q.Stages,
		Methods:               q.Methods,
		ExcludeMethods:        q.ExcludeMethods,
		TradingSystems:        q.TradingSystems,
		EvaluationMethods:     q.EvaluationMethods,
		Tags:                  q.Tags,
	}
	if q.QueryText != "" {
		out.QueryText = searchcontract.NewOptString(q.QueryText)
	}
	if q.FundingSource != "" {
		out.FundingSource = searchcontract.NewOptString(q.FundingSource)
	}
	if q.Requirement != "" {
		out.Requirement = searchcontract.NewOptString(q.Requirement)
	}
	if q.SMEPolicy != "" {
		out.SmePolicy = searchcontract.NewOptString(q.SMEPolicy)
	}
	if q.Identifier != "" {
		out.Identifier = searchcontract.NewOptString(q.Identifier)
	}
	if q.ProjectID != "" {
		out.ProjectID = searchcontract.NewOptString(q.ProjectID)
	}
	if q.MinAmountCNY != nil {
		out.MinAmountCny = searchcontract.NewOptInt64(*q.MinAmountCNY)
	}
	if q.MaxAmountCNY != nil {
		out.MaxAmountCny = searchcontract.NewOptInt64(*q.MaxAmountCNY)
	}
	if q.MinBudgetCNY != nil {
		out.MinBudgetCny = searchcontract.NewOptInt64(*q.MinBudgetCNY)
	}
	if q.MaxBudgetCNY != nil {
		out.MaxBudgetCny = searchcontract.NewOptInt64(*q.MaxBudgetCNY)
	}
	if q.MinMaxPriceCNY != nil {
		out.MinMaxPriceCny = searchcontract.NewOptInt64(*q.MinMaxPriceCNY)
	}
	if q.MaxMaxPriceCNY != nil {
		out.MaxMaxPriceCny = searchcontract.NewOptInt64(*q.MaxMaxPriceCNY)
	}
	if q.MinAwardCNY != nil {
		out.MinAwardCny = searchcontract.NewOptInt64(*q.MinAwardCNY)
	}
	if q.MaxAwardCNY != nil {
		out.MaxAwardCny = searchcontract.NewOptInt64(*q.MaxAwardCNY)
	}
	if q.From != nil {
		out.From = searchcontract.NewOptDateTime(*q.From)
	}
	if q.Before != nil {
		out.Before = searchcontract.NewOptDateTime(*q.Before)
	}
	if q.DeadlineFrom != nil {
		out.DeadlineFrom = searchcontract.NewOptDateTime(*q.DeadlineFrom)
	}
	if q.DeadlineBefore != nil {
		out.DeadlineBefore = searchcontract.NewOptDateTime(*q.DeadlineBefore)
	}
	if q.DocObtainFrom != nil {
		out.DocObtainFrom = searchcontract.NewOptDateTime(*q.DocObtainFrom)
	}
	if q.DocObtainBefore != nil {
		out.DocObtainBefore = searchcontract.NewOptDateTime(*q.DocObtainBefore)
	}
	if q.AuthorizationRequired != nil {
		out.AuthorizationRequired = searchcontract.NewOptBool(*q.AuthorizationRequired)
	}
	if q.ConsortiumAllowed != nil {
		out.ConsortiumAllowed = searchcontract.NewOptBool(*q.ConsortiumAllowed)
	}
	if q.SMEReserved != nil {
		out.SmeReserved = searchcontract.NewOptBool(*q.SMEReserved)
	}
	if q.ExcludeSMEReserved != nil {
		out.ExcludeSmeReserved = searchcontract.NewOptBool(*q.ExcludeSMEReserved)
	}
	return out
}

func watchToContract(w savedWatch) searchcontract.SavedSearchWatch {
	out := searchcontract.SavedSearchWatch{
		ID:        w.ID,
		Name:      w.Name,
		Status:    searchcontract.SavedSearchWatchStatus(w.Status),
		Query:     queryToContract(w.Query),
		CreatedBy: w.CreatedBy,
		CreatedAt: w.CreatedAt,
		UpdatedAt: w.UpdatedAt,
	}
	if w.Description != "" {
		out.Description = searchcontract.NewOptString(w.Description)
	}
	return out
}

func hitToContract(h savedWatchHit) searchcontract.SavedSearchWatchHit {
	out := searchcontract.SavedSearchWatchHit{
		ID:          h.ID,
		WatchID:     h.WatchID,
		FactID:      h.FactID,
		FactVersion: h.FactVersion,
		MatchedAt:   h.MatchedAt,
	}
	if h.FactType != "" {
		out.FactType = searchcontract.NewOptString(h.FactType)
	}
	if h.NoticeType != "" {
		out.NoticeType = searchcontract.NewOptString(h.NoticeType)
	}
	if h.Title != "" {
		out.Title = searchcontract.NewOptString(h.Title)
	}
	if h.Region != "" {
		out.Region = searchcontract.NewOptString(h.Region)
	}
	if h.BuyerName != "" {
		out.BuyerName = searchcontract.NewOptString(h.BuyerName)
	}
	if h.WinnerName != "" {
		out.WinnerName = searchcontract.NewOptString(h.WinnerName)
	}
	if h.AmountCNY != nil {
		out.AmountCny = searchcontract.NewOptInt64(*h.AmountCNY)
	}
	if h.DecisionBrief != "" {
		out.DecisionBrief = searchcontract.NewOptString(h.DecisionBrief)
	}
	if h.ProcurementProjectID != "" {
		out.ProcurementProjectID = searchcontract.NewOptString(h.ProcurementProjectID)
	}
	if strings.HasPrefix(h.FactID, "ntc_") {
		out.NoticeID = searchcontract.NewOptString(h.FactID)
	}
	if h.DeadlineAt != nil {
		out.DeadlineAt = searchcontract.NewOptDateTime(h.DeadlineAt.UTC())
	}
	return out
}

func (s *watchServer) ListSavedSearchWatches(ctx context.Context, p searchcontract.ListSavedSearchWatchesParams) (*searchcontract.SavedSearchWatchList, error) {
	statusFilter := ""
	if st, ok := p.Status.Get(); ok {
		statusFilter = string(st)
	}
	watches, err := s.svc.List(ctx, statusFilter)
	if err != nil {
		return nil, err
	}
	res := &searchcontract.SavedSearchWatchList{
		Watches: make([]searchcontract.SavedSearchWatch, 0, len(watches)),
	}
	for _, w := range watches {
		res.Watches = append(res.Watches, watchToContract(w))
	}
	return res, nil
}

func (s *watchServer) CreateSavedSearchWatch(ctx context.Context, req *searchcontract.CreateSavedSearchWatchRequest) (*searchcontract.SavedSearchWatch, error) {
	q, err := queryFromContract(req.Query)
	if err != nil {
		return nil, err
	}
	stPtr, err := resolveWatchStatusAlias(req.Status, req.Enabled)
	if err != nil {
		return nil, err
	}
	initialStatus := ""
	if stPtr != nil {
		initialStatus = *stPtr
	}
	created, err := s.svc.Create(ctx, createWatchInput{
		Name:        req.Name,
		Description: req.Description.Or(""),
		Status:      initialStatus,
		Query:       q,
	})
	if err != nil {
		return nil, err
	}
	out := watchToContract(created)
	return &out, nil
}

func (s *watchServer) GetSavedSearchWatch(ctx context.Context, p searchcontract.GetSavedSearchWatchParams) (*searchcontract.SavedSearchWatch, error) {
	w, err := s.svc.Get(ctx, p.WatchID)
	if err != nil {
		return nil, err
	}
	out := watchToContract(w)
	return &out, nil
}

func (s *watchServer) UpdateSavedSearchWatch(ctx context.Context, req *searchcontract.UpdateSavedSearchWatchRequest, p searchcontract.UpdateSavedSearchWatchParams) (*searchcontract.SavedSearchWatch, error) {
	var in updateWatchInput
	if v, ok := req.Name.Get(); ok {
		in.Name = &v
	}
	if v, ok := req.Description.Get(); ok {
		in.Description = &v
	}
	stPtr, err := resolveWatchStatusAlias(req.Status, req.Enabled)
	if err != nil {
		return nil, err
	}
	if stPtr != nil {
		in.Status = stPtr
	}
	if v, ok := req.Query.Get(); ok {
		q, err := queryFromContract(v)
		if err != nil {
			return nil, err
		}
		in.Query = &q
	}
	updated, err := s.svc.Update(ctx, p.WatchID, in)
	if err != nil {
		return nil, err
	}
	out := watchToContract(updated)
	return &out, nil
}

func (s *watchServer) DeleteSavedSearchWatch(ctx context.Context, p searchcontract.DeleteSavedSearchWatchParams) error {
	return s.svc.Delete(ctx, p.WatchID)
}

func (s *watchServer) ListSavedSearchWatchHits(ctx context.Context, p searchcontract.ListSavedSearchWatchHitsParams) (*searchcontract.SavedSearchWatchHitPage, error) {
	var since *time.Time
	if v, ok := p.Since.Get(); ok {
		since = &v
	}
	limit := p.Limit.Or(p.PageSize.Or(defaultHitsLimit))
	page, err := s.svc.ListHits(ctx, p.WatchID, limit, p.Cursor.Or(""), since)
	if err != nil {
		return nil, err
	}
	out := &searchcontract.SavedSearchWatchHitPage{
		Hits: make([]searchcontract.SavedSearchWatchHit, 0, len(page.Hits)),
	}
	for _, h := range page.Hits {
		out.Hits = append(out.Hits, hitToContract(h))
	}
	if page.NextCursor != "" {
		out.NextCursor = searchcontract.NewOptString(page.NextCursor)
	}
	return out, nil
}
