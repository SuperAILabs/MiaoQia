package bff

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/ogen-go/ogen/ogenerrors"

	gw "github.com/superailabs/miaoqia/services/contracts/apis/gateway"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

// Server 实现由 OpenAPI 生成的服务端接口（contracts/apis/gateway/openapi.yaml）。
type Server struct{ Service *Service }

var _ gw.Handler = (*Server)(nil)

func sanitizeProtocolErrorDetail(r *http.Request, err error) string {
	if err == nil {
		return ""
	}
	msg := strings.Join(strings.Fields(err.Error()), " ")
	path := ""
	if r != nil && r.URL != nil {
		path = r.URL.Path
	}
	switch {
	case strings.Contains(path, "/v1/objects/batch"):
		msg += "；POST /v1/objects/batch 仅接受 {\"object_ids\": [...], \"sections\": [...]}，object_ids 须为 1..20 个 pp_/prj_/org_/ntc_ 开头的 26 位 Crockford ULID（ntc_ 将解析至其关联的 pp_ 项目）"
	case strings.Contains(path, "/v1/award-items/search"):
		msg += "；POST /v1/award-items/search 使用单数参数：query, brand, model, category, region, buyer, winner, unit, tax_regime, quote_sources, date_from/date_to(RFC 3339), limit(1..50)"
	case strings.Contains(path, "/v1/objects/ntc_") || (strings.Contains(msg, "objectID") && strings.Contains(msg, "ntc_")):
		msg = "invalid objectID: /v1/objects/{objectID} 仅支持 pp_/prj_/org_ 对象（请使用检索结果中的 procurement_project_id）；如需查看单条或未归属项目的公告，请调用 GET /v1/notices/{noticeID} 或 GET /v1/evidence/{primary_evidence_id}"
	case strings.Contains(msg, "objectID"):
		msg += "；支持的对象前缀：pp_ / prj_ / org_（公告请调用 GET /v1/notices/{noticeID}）"
	case strings.Contains(msg, "section") && strings.Contains(path, "/v1/objects/org_"):
		msg += "；organization 可用分区：summary, registration, people, won_history, supplied_brands, procured_history, statistics, credit"
	case strings.Contains(msg, "section"):
		msg += "；procurement_project 可用分区：summary, lots, bid_schedule, eligibility, parent_projects, notice_timeline"
	}
	runes := []rune(msg)
	if len(runes) > 360 {
		return string(runes[:357]) + "..."
	}
	return msg
}

// WriteProtocolError 使生成服务端的解码与校验错误遵循同一 Problem 契约。
func WriteProtocolError(_ context.Context, w http.ResponseWriter, r *http.Request, err error) {
	status := ogenerrors.ErrorCode(err)
	p := gw.Problem{
		Type:   "https://errors.miaoqia.com/invalid_request",
		Title:  "invalid_request",
		Status: status,
		Code:   gw.NewOptString("invalid_request"),
	}
	if status >= 400 && status < 500 && status != http.StatusUnauthorized && status != http.StatusForbidden {
		if detail := sanitizeProtocolErrorDetail(r, err); detail != "" {
			p.Detail = gw.NewOptString(detail)
		}
	}
	w.Header().Set("Content-Type", "application/problem+json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(&p)
}

// NewError 把错误转换为 RFC 9457 Problem Details；未识别的错误不外泄细节。
func (s *Server) NewError(_ context.Context, err error) *gw.ProblemStatusCode {
	status, code := http.StatusInternalServerError, "internal"
	p := gw.Problem{}
	var safe *Error
	if errors.As(err, &safe) {
		status, code = safe.Status, safe.Code
		if safe.Detail != "" {
			p.Detail = gw.NewOptString(safe.Detail)
		}
		if safe.Object != nil {
			p.Object = gw.NewOptObjectName(gw.ObjectName{ID: safe.Object.ID, Type: gw.ObjectType(safe.Object.Type), Name: safe.Object.Name})
		}
		if safe.Code == "quota.exhausted" {
			p.Used, p.Limit, p.ResetsAt = gw.NewOptInt64(safe.Used), gw.NewOptInt64(safe.Limit), gw.NewOptDateTime(safe.ResetsAt)
		}
	}
	if errors.Is(err, reqctx.ErrMissing) {
		status, code = http.StatusUnauthorized, "missing_context"
	}
	p.Type, p.Title, p.Status, p.Code = "https://errors.miaoqia.com/"+code, code, status, gw.NewOptString(code)
	return &gw.ProblemStatusCode{StatusCode: status, Response: p}
}

// convert 把用例类型转换为契约类型（字段同名，经 JSON 转换）。
func convert[T any](v any) (*T, error) {
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	var out T
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

func (s *Server) GetObjectPage(ctx context.Context, p gw.GetObjectPageParams) (*gw.ObjectPage, error) {
	page, err := s.Service.PageComposite(
		ctx,
		p.ObjectID,
		string(p.View.Or(gw.ViewCurrent)),
		p.SignalID.Or(""),
		p.IdempotencyKey.Or(""),
		p.Sections.Or(""),
		p.SectionLimit.Or(pageLimit),
		p.Mine.Or(false),
	)
	if err != nil {
		return nil, err
	}
	return convert[gw.ObjectPage](page)
}

func (s *Server) BatchGetObjects(ctx context.Context, req *gw.BatchObjectsRequest, p gw.BatchGetObjectsParams) (*gw.BatchObjectsResponse, error) {
	if req == nil {
		return nil, failure(400, "invalid_request")
	}
	secs := make([]string, 0, len(req.Sections))
	for _, sec := range req.Sections {
		secs = append(secs, string(sec))
	}
	out, err := s.Service.BatchObjects(ctx, BatchObjectsInput{
		ObjectIDs:    req.ObjectIds,
		View:         string(req.View.Or(gw.ViewCurrent)),
		SignalID:     req.SignalID.Or(""),
		Sections:     secs,
		SectionLimit: req.SectionLimit.Or(5),
		Mine:         req.Mine.Or(false),
	}, p.IdempotencyKey.Or(""))
	if err != nil {
		return nil, err
	}
	return convert[gw.BatchObjectsResponse](out)
}

func (s *Server) BatchResolveEvidence(ctx context.Context, req *gw.BatchEvidenceResolveRequest, p gw.BatchResolveEvidenceParams) (*gw.BatchEvidenceResolveResponse, error) {
	if req == nil {
		return nil, failure(400, "invalid_request")
	}
	out, err := s.Service.ResolveEvidenceBatch(ctx, req.EvidenceIds, p.IdempotencyKey.Or(""))
	if err != nil {
		return nil, err
	}
	return convert[gw.BatchEvidenceResolveResponse](out)
}

func (s *Server) GetCapabilities(ctx context.Context) (*gw.CapabilitiesResponse, error) {
	out, err := s.Service.GetCapabilities(ctx)
	if err != nil {
		return nil, err
	}
	return convert[gw.CapabilitiesResponse](out)
}

func (s *Server) SearchAwardItems(ctx context.Context, req *gw.AwardItemSearchRequest) (*gw.AwardItemSearchResponse, error) {
	if req == nil {
		return nil, failure(400, "invalid_request")
	}
	qs := make([]string, 0, len(req.QuoteSources))
	for _, src := range req.QuoteSources {
		qs = append(qs, string(src))
	}
	var dateFrom, dateTo *time.Time
	if v, ok := req.DateFrom.Get(); ok {
		t := v.UTC()
		dateFrom = &t
	}
	if v, ok := req.DateTo.Get(); ok {
		t := v.UTC()
		dateTo = &t
	}
	out, err := s.Service.SearchAwardItems(ctx, AwardItemSearchInput{
		Query:          req.Query.Or(""),
		Brand:          req.Brand.Or(""),
		Model:          req.Model.Or(""),
		Category:       req.Category.Or(""),
		Region:         req.Region.Or(""),
		Buyer:          req.Buyer.Or(""),
		Winner:         req.Winner.Or(""),
		Unit:           req.Unit.Or(""),
		TaxRegime:      string(req.TaxRegime.Or("")),
		QuoteSources:   qs,
		DateFrom:       dateFrom,
		DateTo:         dateTo,
		ComparableOnly:  req.ComparableOnly.Or(false),
		IncludeUnpriced: req.IncludeUnpriced.Or(false),
		Sort:            string(req.Sort.Or("")),
		Limit:          req.Limit.Or(awardItemsDefaultLimit),
		Cursor:         req.Cursor.Or(""),
	})
	if err != nil {
		return nil, err
	}
	return convert[gw.AwardItemSearchResponse](out)
}

func (s *Server) GetObjectSection(ctx context.Context, p gw.GetObjectSectionParams) (*gw.ObjectSection, error) {
	sec, err := s.Service.GetSection(ctx, p.ObjectID, string(p.Section), string(p.View.Or(gw.ViewCurrent)), p.SignalID.Or(""), p.IdempotencyKey.Or(""),
		p.Mine.Or(false), p.Limit.Or(pageLimit), p.Cursor.Or(""))
	if err != nil {
		return nil, err
	}
	return convert[gw.ObjectSection](sec)
}

func (s *Server) ResolveEvidence(ctx context.Context, p gw.ResolveEvidenceParams) (*gw.EvidenceView, error) {
	e, err := s.Service.GetEvidence(ctx, p.EvidenceID, p.IdempotencyKey.Or(""))
	if err != nil {
		return nil, err
	}
	return convert[gw.EvidenceView](e)
}

func (s *Server) GetNoticeDetail(ctx context.Context, p gw.GetNoticeDetailParams) (*gw.NoticeDetail, error) {
	n, err := s.Service.GetNotice(ctx, p.NoticeID, string(p.View.Or(gw.ViewCurrent)), p.IdempotencyKey.Or(""))
	if err != nil {
		return nil, err
	}
	return convert[gw.NoticeDetail](n)
}

func (s *Server) LookupOrganizations(ctx context.Context, p gw.LookupOrganizationsParams) (*gw.OrganizationLookupResponse, error) {
	q := p.Q.Or("")
	if strings.TrimSpace(q) == "" {
		q = p.Query.Or("")
	}
	out, err := s.Service.LookupOrganizations(ctx, q, p.Name.Or(""), p.Uscc.Or(""), p.Limit.Or(10))
	if err != nil {
		return nil, err
	}
	return convert[gw.OrganizationLookupResponse](out)
}

func (s *Server) ListSearchPresets(ctx context.Context, p gw.ListSearchPresetsParams) (*gw.SearchPresetList, error) {
	tier := ""
	if v, ok := p.Tier.Get(); ok {
		tier = string(v)
	}
	out, err := s.Service.ListSearchPresets(
		ctx,
		p.Role.Or(""),
		p.Objective.Or(""),
		tier,
		p.ApplyProfile.Or(true),
	)
	if err != nil {
		return nil, err
	}
	return convert[gw.SearchPresetList](out)
}
