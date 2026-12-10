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

func (watchSecurity) HandleBearer(ctx context.Context, _ searchcontract.OperationName, _ searchcontract.Bearer) (context.Context, error) {
	if _, ok := reqctx.From(ctx); !ok {
		return nil, reqctx.ErrMissing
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
		msg = "invalid watch query: " + cause + hint + "；query 可用字段：fact_types, regions, region, categories, category, exclude_categories, notice_types, notice_type, procurement_categories, procurement_category, query_text, text, kind, domain, stages, stage, project_stages, project_stage, keywords_any, keywords_all, exclude_keywords, title_keywords, brands, brand, buyers, buyer, winners, winner, methods, method, tags, tag, min_amount_cny, max_amount_cny, min_budget_cny, max_budget_cny, authorization_required, consortium_allowed, sme_reserved, exclude_sme_reserved, exclude_project_stages"
	}
	runes := []rune(msg)
	if len(runes) > 768 {
		return string(runes[:765]) + "..."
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
	"min_amount_cny": true, "max_amount_cny": true, "min_budget_cny": true, "max_budget_cny": true,
	"authorization_required": true,
	"procurement_categories": true, "procurement_category": true, "exclude_project_stages": true,
	"stages": true, "stage": true, "project_stages": true, "project_stage": true,
	"query_text": true, "text": true, "kind": true, "domain": true,
	"consortium_allowed": true, "sme_reserved": true, "exclude_sme_reserved": true,
	"methods": true, "method": true, "tags": true, "tag": true,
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
	case "method":
		return "methods"
	case "tag":
		return "tags"
	case "stage", "project_stage", "project_stages":
		return "stages"
	case "text":
		return "query_text"
	case "min_budget_cny":
		return "min_amount_cny"
	case "max_budget_cny":
		return "max_amount_cny"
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
	for _, topNullableKey := range []string{"query", "status", "enabled", "name", "description"} {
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
		ProcurementCategories: mergeWatchSliceAndSingle(q.ProcurementCategories, q.ProcurementCategory),
		ExcludeProjectStages:  q.ExcludeProjectStages,
		Stages:                stages,
		QueryText:             queryText,
		Methods:               mergeWatchSliceAndSingle(q.Methods, q.Method),
		Tags:                  mergeWatchSliceAndSingle(q.Tags, q.Tag),
	}
	if v, ok := q.MinAmountCny.Get(); ok {
		if vb, okB := q.MinBudgetCny.Get(); okB && v != vb {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_query", Detail: "min_amount_cny 与 min_budget_cny 取值冲突"}
		}
		out.MinAmountCNY = &v
	} else if vb, okB := q.MinBudgetCny.Get(); okB {
		out.MinAmountCNY = &vb
	}
	if v, ok := q.MaxAmountCny.Get(); ok {
		if vb, okB := q.MaxBudgetCny.Get(); okB && v != vb {
			return savedWatchQuery{}, &watchError{Status: http.StatusBadRequest, Code: "invalid_watch_query", Detail: "max_amount_cny 与 max_budget_cny 取值冲突"}
		}
		out.MaxAmountCNY = &v
	} else if vb, okB := q.MaxBudgetCny.Get(); okB {
		out.MaxAmountCNY = &vb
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
		ProcurementCategories: q.ProcurementCategories,
		ExcludeProjectStages:  q.ExcludeProjectStages,
		Stages:                q.Stages,
		Methods:               q.Methods,
		Tags:                  q.Tags,
	}
	if q.QueryText != "" {
		out.QueryText = searchcontract.NewOptString(q.QueryText)
	}
	if q.MinAmountCNY != nil {
		out.MinAmountCny = searchcontract.NewOptInt64(*q.MinAmountCNY)
	}
	if q.MaxAmountCNY != nil {
		out.MaxAmountCny = searchcontract.NewOptInt64(*q.MaxAmountCNY)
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
	page, err := s.svc.ListHits(ctx, p.WatchID, p.Limit.Or(defaultHitsLimit), p.Cursor.Or(""), since)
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
