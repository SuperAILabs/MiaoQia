package search

import (
	"context"
	"encoding/json"
	"errors"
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
		msg = "invalid watch query: " + cause + "；query 可用字段：fact_types, regions, categories, exclude_categories, notice_types, procurement_categories, keywords_any, keywords_all, exclude_keywords, brands, buyers, winners, min_amount_cny, max_amount_cny, authorization_required, consortium_allowed, exclude_project_stages"
	}
	runes := []rune(msg)
	if len(runes) > 480 {
		return string(runes[:477]) + "..."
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

func queryFromContract(q searchcontract.SavedSearchWatchQuery) savedWatchQuery {
	out := savedWatchQuery{
		FactTypes:         q.FactTypes,
		Regions:           q.Regions,
		Categories:        q.Categories,
		ExcludeCategories: q.ExcludeCategories,
		NoticeTypes:       q.NoticeTypes,
		KeywordsAny:     q.KeywordsAny,
		KeywordsAll:     q.KeywordsAll,
		ExcludeKeywords: q.ExcludeKeywords,
		Brands:          q.Brands,
		Buyers:                q.Buyers,
		Winners:               q.Winners,
		ProcurementCategories: q.ProcurementCategories,
		ExcludeProjectStages:  q.ExcludeProjectStages,
	}
	if v, ok := q.MinAmountCny.Get(); ok {
		out.MinAmountCNY = &v
	}
	if v, ok := q.MaxAmountCny.Get(); ok {
		out.MaxAmountCNY = &v
	}
	if v, ok := q.AuthorizationRequired.Get(); ok {
		out.AuthorizationRequired = &v
	}
	if v, ok := q.ConsortiumAllowed.Get(); ok {
		out.ConsortiumAllowed = &v
	}
	return out
}

func queryToContract(q savedWatchQuery) searchcontract.SavedSearchWatchQuery {
	out := searchcontract.SavedSearchWatchQuery{
		FactTypes:         q.FactTypes,
		Regions:           q.Regions,
		Categories:        q.Categories,
		ExcludeCategories: q.ExcludeCategories,
		NoticeTypes:       q.NoticeTypes,
		KeywordsAny:     q.KeywordsAny,
		KeywordsAll:     q.KeywordsAll,
		ExcludeKeywords: q.ExcludeKeywords,
		Brands:          q.Brands,
		Buyers:                q.Buyers,
		Winners:               q.Winners,
		ProcurementCategories: q.ProcurementCategories,
		ExcludeProjectStages:  q.ExcludeProjectStages,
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
	created, err := s.svc.Create(ctx, createWatchInput{
		Name:        req.Name,
		Description: req.Description.Or(""),
		Query:       queryFromContract(req.Query),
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
	if v, ok := req.Status.Get(); ok {
		st := string(v)
		in.Status = &st
	}
	if v, ok := req.Query.Get(); ok {
		q := queryFromContract(v)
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
