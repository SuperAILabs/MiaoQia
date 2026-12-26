package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"mime"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/superailabs/miaoqia/services/kernel/outbox"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/kernel/runtime"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	"github.com/superailabs/miaoqia/services/subsystems/search"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	publicSearchRoute      = "POST /v1/search"
	publicAnalyticsRoute   = "POST /v1/search/analytics"
	publicIndexStatusRoute = "GET /v1/search/index-status"
)

func registerPublicSearchRoutes(env *runtime.Env, public, _ *http.ServeMux) {
	authzChecker, ok := runtime.Lookup[identityapi.Authorizer](env.Bindings, identityapi.AuthorizerBinding)
	if !ok || authzChecker == nil {
		panic("public-search-api：缺少 " + identityapi.AuthorizerBinding + " 绑定")
	}
	searcher, _ := runtime.Lookup[searchapi.PublicSearcher](env.Bindings, searchapi.PublicSearchBinding)
	public.Handle(publicSearchRoute, publicSearchHandler(searcher, authzChecker))
	analyzer, _ := runtime.Lookup[searchapi.PublicAnalyzer](env.Bindings, searchapi.PublicAnalyticsBinding)
	public.Handle(publicAnalyticsRoute, publicAnalyticsHandler(analyzer, authzChecker))
	currentIndex, _ := runtime.Lookup[func(context.Context) (search.PublicPublication, error)](env.Bindings, publicIndexStatusBinding)
	public.Handle(publicIndexStatusRoute, publicIndexStatusHandler(currentIndex, authzChecker))
}

func publicIndexStatusHandler(currentIndex func(context.Context) (search.PublicPublication, error), authzChecker identityapi.Authorizer) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if err := checkCanSearchPublic(r.Context(), authzChecker); err != nil {
			if errors.Is(err, searchapi.ErrPublicUnavailable) {
				writePlatformProblem(w, http.StatusServiceUnavailable, "identity_unavailable")
			} else {
				writePlatformProblem(w, http.StatusForbidden, "search_denied")
			}
			return
		}
		if currentIndex == nil {
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
			return
		}
		pub, err := currentIndex(r.Context())
		if errors.Is(err, search.ErrPublicIndexUnpublished) {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"available": false})
			return
		}
		if err != nil {
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(struct {
			Available      bool       `json:"available"`
			Generation     string     `json:"generation"`
			AsOf           time.Time  `json:"as_of"`
			LastReplayedAt *time.Time `json:"last_replayed_at,omitempty"`
		}{
			Available:      true,
			Generation:     pub.Generation,
			AsOf:           pub.IndexedAt,
			LastReplayedAt: pub.LastReplayedAt,
		})
	})
}

func publicAnalyticsHandler(analyzer searchapi.PublicAnalyzer, authzChecker identityapi.Authorizer) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if err := checkCanSearchPublic(r.Context(), authzChecker); err != nil {
			if errors.Is(err, searchapi.ErrPublicUnavailable) {
				writePlatformProblem(w, http.StatusServiceUnavailable, "identity_unavailable")
			} else {
				writePlatformProblem(w, http.StatusForbidden, "search_denied")
			}
			return
		}
		contentType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if err != nil || contentType != "application/json" {
			writePlatformProblem(w, http.StatusUnsupportedMediaType, "invalid_content_type")
			return
		}
		var input struct {
			Query       *searchapi.PublicQuery            `json:"query"`
			AmountField searchapi.PublicAmountField       `json:"amount_field"`
			Interval    searchapi.PublicAnalyticsInterval `json:"interval"`
			RankBy      searchapi.PublicAnalyticsRankBy   `json:"rank_by"`
			DedupMode   searchapi.PublicDedupMode         `json:"dedup_mode"`
			TopN        *int                              `json:"top_n"`
		}
		body := http.MaxBytesReader(w, r.Body, 16<<10)
		if err := decodeStrictJSON(body, &input); err != nil {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", formatDecodeJSONError(err))
			return
		}
		if input.Query == nil {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", "缺少必填字段 query（请使用 {\"query\": {\"kind\": \"notice\", \"domain\": \"INF-PROC\", ...}} 嵌套结构）")
			return
		}
		if analyzer == nil {
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
			return
		}
		topN := 10
		if input.TopN != nil {
			topN = *input.TopN
		}
		req, conflictDetail := normalizePublicAnalyticsRequest(searchapi.PublicAnalyticsRequest{
			Query:       *input.Query,
			AmountField: input.AmountField,
			Interval:    input.Interval,
			RankBy:      input.RankBy,
			DedupMode:   input.DedupMode,
			TopN:        topN,
		})
		if detail := validatePublicAnalyticsRequestDetail(req); detail != "" {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", detail)
			return
		}
		if conflictDetail != "" {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", conflictDetail)
			return
		}
		resp, err := analyzer.Analyze(r.Context(), req)
		switch {
		case errors.Is(err, searchapi.ErrPublicRequest):
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", "聚合分析请求参数校验未通过")
		case errors.Is(err, searchapi.ErrPublicDenied):
			writePlatformProblem(w, http.StatusForbidden, "search_denied")
		case err != nil:
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
		default:
			enrichPublicAnalyticsLabels(&resp)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(resp)
		}
	})
}

func publicSearchHandler(searcher searchapi.PublicSearcher, authzChecker identityapi.Authorizer) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if err := checkCanSearchPublic(r.Context(), authzChecker); err != nil {
			if errors.Is(err, searchapi.ErrPublicUnavailable) {
				writePlatformProblem(w, http.StatusServiceUnavailable, "identity_unavailable")
			} else {
				writePlatformProblem(w, http.StatusForbidden, "search_denied")
			}
			return
		}
		contentType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if err != nil || contentType != "application/json" {
			writePlatformProblem(w, http.StatusUnsupportedMediaType, "invalid_content_type")
			return
		}
		var input struct {
			Query    *searchapi.PublicQuery  `json:"query"`
			Sort     searchapi.PublicSort    `json:"sort"`
			GroupBy  searchapi.PublicGroupBy `json:"group_by"`
			PageSize *int                    `json:"page_size"`
			Cursor   string                  `json:"cursor"`
		}
		body := http.MaxBytesReader(w, r.Body, 16<<10)
		if err := decodeStrictJSON(body, &input); err != nil {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", formatDecodeJSONError(err))
			return
		}
		if input.Query == nil {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", "缺少必填字段 query（请使用 {\"query\": {\"kind\": \"notice\", \"domain\": \"INF-PROC\", ...}} 嵌套结构）")
			return
		}
		if searcher == nil {
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
			return
		}
		pageSize := 20
		if input.PageSize != nil {
			pageSize = *input.PageSize
		}
		req, conflictDetail := normalizePublicSearchRequest(searchapi.PublicSearchRequest{
			Query: *input.Query, Sort: input.Sort, GroupBy: input.GroupBy, PageSize: pageSize, Cursor: input.Cursor,
		})
		if detail := validatePublicSearchRequestDetail(req); detail != "" {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", detail)
			return
		}
		if conflictDetail != "" {
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", conflictDetail)
			return
		}
		page, err := searcher.Search(r.Context(), req)
		switch {
		case errors.Is(err, searchapi.ErrPublicRequest):
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_request", "检索请求参数校验未通过")
		case errors.Is(err, searchapi.ErrPublicCursor):
			writePlatformProblemDetail(w, http.StatusBadRequest, "invalid_search_cursor", "分页游标 cursor 无效、已过期或与当前查询条件不匹配")
		case errors.Is(err, searchapi.ErrPublicDenied):
			writePlatformProblem(w, http.StatusForbidden, "search_denied")
		case err != nil:
			writePlatformProblem(w, http.StatusServiceUnavailable, "search_unavailable")
		default:
			enrichPublicSearchPageLabels(&page)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(page)
		}
	})
}

func writePlatformProblem(w http.ResponseWriter, status int, code string) {
	writePlatformProblemDetail(w, status, code, "")
}

func writePlatformProblemDetail(w http.ResponseWriter, status int, code, detail string) {
	w.Header().Set("Content-Type", "application/problem+json")
	w.WriteHeader(status)
	body := map[string]any{
		"type": "https://errors.miaoqia.com/" + code, "title": code, "status": status, "code": code,
	}
	if detail != "" {
		body["detail"] = detail
	}
	_ = json.NewEncoder(w).Encode(body)
}

func formatDecodeJSONError(err error) string {
	msg := err.Error()
	const prefix = `json: unknown field "`
	if idx := strings.Index(msg, prefix); idx >= 0 {
		rest := msg[idx+len(prefix):]
		if end := strings.IndexByte(rest, '"'); end >= 0 {
			field := rest[:end]
			switch field {
			case "keywords", "keyword", "q":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：请使用 query.text 检索关键词）", msg)
			case "province":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：请使用 query.region 或 query.regions 传入行政区划代码或省份名称）", msg)
			case "stages", "stage":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：公共检索请使用 query.project_stage 或 query.project_stages，如 announced/awarded）", msg)
			case "notice_types":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：单数/数组公告类型请按 OpenAPI 使用 query.notice_type 或 query.notice_types）", msg)
			case "dedup_mode":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：公共检索请使用 group_by: project|none；dedup_mode 仅用于 /v1/search/analytics，支持 auto|project|stage|raw）", msg)
			case "sort":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：聚合分析请使用 rank_by: count|projects|amount；检索接口支持 sort）", msg)
			case "group_by":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：聚合分析请使用 dedup_mode: auto|project|stage|raw）", msg)
			case "rank_by":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：公共检索请使用 sort: relevance|opportunity|research|urgent|high_value|published_desc|budget_desc|deadline_asc）", msg)
			case "sections":
				return fmt.Sprintf("请求 JSON 无效: %s（提示：请检查 sections 枚举值）", msg)
			}
		}
	}
	return "请求 JSON 无效: " + msg
}

func decodeStrictJSON(body io.Reader, target any) error {
	decoder := json.NewDecoder(body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return errors.New("expected a single JSON value")
	}
	return nil
}

type publicProjectionSource struct {
	endpoint string
	client   *http.Client
}

var _ search.PublicProjectionSource = (*publicProjectionSource)(nil)
var publicProjectionFactID = regexp.MustCompile(`^(ntc|pp)_[0-9A-HJKMNP-TV-Z]{26}$`)
var publicProjectionOrgCursor = regexp.MustCompile(`^~org:(org_[0-9A-HJKMNP-TV-Z]{26})?$`)
var publicClusterID = regexp.MustCompile(`^pcl_[0-9A-HJKMNP-TV-Z]{26}$`)

const publicOrgPhase = "~org:"

func validProjectionCursor(cursor string) bool {
	return cursor == "" || publicProjectionFactID.MatchString(cursor) || publicProjectionOrgCursor.MatchString(cursor)
}

func (s *publicProjectionSource) LoadPublicMutationPage(ctx context.Context, event outbox.Envelope, after string) (search.PublicMutationPage, error) {
	var page search.PublicMutationPage
	if event.Zone != reqctx.ZonePublic || event.Validate() != nil {
		return page, errors.New("public search owner export requires a public event")
	}
	var input any = event
	if after != "" {
		input = struct {
			Event outbox.Envelope `json:"event"`
			After string          `json:"after"`
		}{event, after}
	}
	body, err := json.Marshal(input)
	if err != nil {
		return page, err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, s.endpoint, bytes.NewReader(body))
	if err != nil {
		return page, err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := s.client.Do(request)
	if err != nil {
		return page, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return page, fmt.Errorf("public search owner export returned HTTP %d", response.StatusCode)
	}
	const maxBody = 1 << 20
	raw, err := io.ReadAll(io.LimitReader(response.Body, maxBody+1))
	if err != nil || len(raw) > maxBody {
		return page, errors.New("public search owner export response exceeds its read boundary")
	}
	return decodePublicMutationPage(bytes.NewReader(raw), after)
}

func validMutationAmount(v *float64) bool {
	return v == nil || (!math.IsNaN(*v) && !math.IsInf(*v, 0) && *v >= 0 && *v <= 50_000_000_000)
}

func validMutationSourceIDs(ids []string) bool {
	if len(ids) == 0 || len(ids) > 64 {
		return false
	}
	seen := make(map[string]bool, len(ids))
	for _, id := range ids {
		if !publicDiscoverySource.MatchString(id) || seen[id] {
			return false
		}
		seen[id] = true
	}
	return true
}

func validMutationBidEntries(entries []searchapi.PublicBidEntry) bool {
	if len(entries) > 32 {
		return false
	}
	for _, entry := range entries {
		if entry.Rank < 1 || strings.TrimSpace(entry.BidderName) == "" || !validMutationAmount(entry.PriceCNY) {
			return false
		}
	}
	return true
}

func validMutationBrandEntries(entries []searchapi.PublicBrandEntry) bool {
	if len(entries) > 16 {
		return false
	}
	for _, entry := range entries {
		b := strings.TrimSpace(entry.Brand)
		if b == "" || !utf8.ValidString(b) || utf8.RuneCountInString(b) > 256 {
			return false
		}
		switch entry.AttributionBasis {
		case "", "item", "bid_result", "equal_split":
		default:
			return false
		}
		if !validMutationAmount(entry.BudgetCNY) ||
			!validMutationAmount(entry.MaxPriceCNY) ||
			!validMutationAmount(entry.AwardAmountCNY) ||
			!validMutationAmount(entry.EffectiveAmountCNY) ||
			!validMutationAmount(entry.CandidateRank1AmountCNY) {
			return false
		}
	}
	return true
}

func validMutationDedupRoles(roles []string) bool {
	if len(roles) > 8 {
		return false
	}
	seen := make(map[string]bool, len(roles))
	for _, r := range roles {
		switch r {
		case "cluster_rep", "stage_rep", "budget_active":
		default:
			return false
		}
		if seen[r] {
			return false
		}
		seen[r] = true
	}
	return true
}

func validMutationWinnerEntries(entries []searchapi.PublicWinnerEntry) bool {
	if len(entries) > 64 {
		return false
	}
	for _, e := range entries {
		w := strings.TrimSpace(e.WinnerName)
		if w == "" || !utf8.ValidString(w) || utf8.RuneCountInString(w) > 512 ||
			!utf8.ValidString(e.LotKeyNorm) || utf8.RuneCountInString(e.LotKeyNorm) > 256 ||
			len(e.WinnerOrgID) > 128 || e.ConsortiumSize < 1 {
			return false
		}
		switch e.WinnerRole {
		case "", "winner", "consortium_member", "supplier":
		default:
			return false
		}
		switch e.ConsortiumRole {
		case "", "solo", "lead", "member":
		default:
			return false
		}
		switch e.Stage {
		case "", "award", "contract":
		default:
			return false
		}
		if !validMutationAmount(e.FullLotAwardCNY) ||
			!validMutationAmount(e.ProRataAmountCNY) ||
			!validMutationAmount(e.BudgetCNY) ||
			!validMutationAmount(e.MaxPriceCNY) {
			return false
		}
	}
	return true
}

func validMutationBuyerEntities(entries []searchapi.PublicBuyerEntity) bool {
	if len(entries) > 64 {
		return false
	}
	for _, e := range entries {
		b := strings.TrimSpace(e.BuyerName)
		if b == "" || !utf8.ValidString(b) || utf8.RuneCountInString(b) > 512 || len(e.BuyerOrgID) > 128 {
			return false
		}
		if !validMutationAmount(e.BudgetCNY) ||
			!validMutationAmount(e.MaxPriceCNY) ||
			!validMutationAmount(e.AwardAmountCNY) ||
			!validMutationAmount(e.EffectiveAmountCNY) ||
			!validMutationAmount(e.CandidateRank1AmountCNY) {
			return false
		}
	}
	return true
}

func decodePublicMutationPage(body io.Reader, after string) (search.PublicMutationPage, error) {
	var page search.PublicMutationPage
	var payload struct {
		NextAfter string `json:"next_after"`
		Mutations []struct {
			Ref                   searchapi.PublicRef `json:"ref"`
			Revision              int64               `json:"revision"`
			Withdrawn             *bool               `json:"withdrawn"`
			SourceIDs             []string            `json:"source_ids"`
			Identifiers           []string            `json:"identifiers"`
			Region                string              `json:"region"`
			NoticeType            string              `json:"notice_type"`
			ProcurementCategory   string              `json:"procurement_category"`
			Categories            []string            `json:"categories"`
			Method                string              `json:"method"`
			TradingSystem         string              `json:"trading_system"`
			ClusterID             string              `json:"cluster_id"`
			IsContentDup          *bool               `json:"is_content_dup"`
			IsClusterRep          *bool               `json:"is_cluster_rep"`
			DedupRoles            []string            `json:"dedup_roles"`
			ProjectID             string              `json:"project_id"`
			ProjectGroupKey       string              `json:"project_group_key"`
			ProjectStage          string              `json:"project_stage"`
			ProjectNoticeCount    *int64              `json:"project_notice_count"`
			HasOpenLots           *bool               `json:"has_open_lots"`
			ProjectSMEReserved    *bool               `json:"project_sme_reserved"`
			Buyer                 string              `json:"buyer"`
			Buyers                []string            `json:"buyers"`
			BuyerEntities         []searchapi.PublicBuyerEntity `json:"buyer_entities"`
			Agency                string              `json:"agency"`
			ProjectOwner          string              `json:"project_owner"`
			Winners                 []string                    `json:"winners"`
			WinnerEntries           []searchapi.PublicWinnerEntry `json:"winner_entries"`
			Candidates              []string                    `json:"candidates"`
			Rank1Candidates         []string                   `json:"rank1_candidates"`
			BidEntries              []searchapi.PublicBidEntry `json:"bid_entries"`
			SingleSourceSupplier    string                  `json:"single_source_supplier"`
			FundingSource           string                  `json:"funding_source"`
			LotNames                []string                `json:"lot_names"`
			ItemNames               []string                `json:"item_names"`
			ItemSpecs               []string                `json:"item_specs"`
			Brands                  []string                     `json:"brands"`
			BrandEntries            []searchapi.PublicBrandEntry `json:"brand_entries"`
			Requirements            []string                `json:"requirements"`
			Scopes                  []string                `json:"scopes"`
			SMEPolicies             []string                `json:"sme_policies"`
			EvaluationMethods       []string                `json:"evaluation_methods"`
			SemanticTags            []string                `json:"semantic_tags"`
			SearchKeywords          []string                `json:"search_keywords"`
			FlexibleAttributes      []string                `json:"flexible_attributes"`
			DecisionBrief           string                  `json:"decision_brief"`
			ConsortiumAllowed       *bool                   `json:"consortium_allowed"`
			AuthorizationRequired   *bool                   `json:"authorization_required"`
			SMEReserved             *bool                   `json:"sme_reserved"`
			BudgetCNY                *float64                `json:"budget_cny"`
			MaxPriceCNY              *float64                `json:"max_price_cny"`
			AwardAmountCNY            *float64                `json:"award_amount_cny"`
			EffectiveAmountCNY        *float64                `json:"effective_amount_cny"`
			ProjectEffectiveAmountCNY *float64                `json:"project_effective_amount_cny"`
			ActiveBudgetCNY           *float64                `json:"active_budget_cny"`
			ActiveMaxPriceCNY        *float64                `json:"active_max_price_cny"`
			ActiveAwardAmountCNY     *float64                `json:"active_award_amount_cny"`
			ActiveEffectiveAmountCNY *float64                `json:"active_effective_amount_cny"`
			CandidateRank1AmountCNY  *float64                `json:"candidate_rank1_amount_cny"`
			PublishedAt             *time.Time              `json:"published_at"`
			PublishedAtSource       string                  `json:"published_at_source"`
			PublishedAtEstimated    *bool                   `json:"published_at_estimated"`
			ObservedAt              *time.Time              `json:"observed_at"`
			BidSubmissionAt         *time.Time              `json:"bid_submission_at"`
			DocObtainEndAt        *time.Time          `json:"doc_obtain_end_at"`
			Title                 string              `json:"title"`
			Text                  string              `json:"text"`
		} `json:"mutations"`
	}
	if err := decodeStrictJSON(body, &payload); err != nil || payload.Mutations == nil || len(payload.Mutations) > 32 ||
		!validProjectionCursor(after) || !validProjectionCursor(payload.NextAfter) ||
		(payload.NextAfter != "" && payload.NextAfter <= after) {
		return page, errors.New("public search owner export returned an invalid mutation batch")
	}
	orgPhase := strings.HasPrefix(after, publicOrgPhase) ||
		(strings.HasPrefix(payload.NextAfter, publicOrgPhase) && payload.NextAfter != publicOrgPhase)
	if orgPhase && (publicProjectionFactID.MatchString(after) || publicProjectionFactID.MatchString(payload.NextAfter)) {
		return page, errors.New("public search owner export returned an invalid owner continuation")
	}
	previous := strings.TrimPrefix(after, publicOrgPhase)
	bound := strings.TrimPrefix(payload.NextAfter, publicOrgPhase)
	mutations := make([]search.PublicMutation, 0, len(payload.Mutations))
	lastID := previous
	for _, row := range payload.Mutations {
		_, fact := publicFactRequest(row.Ref)
		chunk, isChunk := publicChunkRequest(row.Ref)
		_, org := publicOrganizationRequest(row.Ref)
		parent := row.Ref.ID
		if isChunk {
			parent = chunk.FactID
		}
		hasRichMeta := row.ProcurementCategory != "" || len(row.Categories) != 0 || row.Method != "" ||
			row.TradingSystem != "" || row.ClusterID != "" || row.IsContentDup != nil || row.IsClusterRep != nil || len(row.DedupRoles) != 0 ||
			row.ProjectID != "" || row.ProjectGroupKey != "" ||
			row.ProjectStage != "" || row.ProjectNoticeCount != nil || row.HasOpenLots != nil || row.ProjectSMEReserved != nil ||
			row.Buyer != "" || len(row.Buyers) != 0 || len(row.BuyerEntities) != 0 || row.Agency != "" || row.ProjectOwner != "" ||
			len(row.Winners) != 0 || len(row.WinnerEntries) != 0 || len(row.Candidates) != 0 || len(row.Rank1Candidates) != 0 || len(row.BidEntries) != 0 || row.SingleSourceSupplier != "" || row.FundingSource != "" ||
			len(row.LotNames) != 0 || len(row.ItemNames) != 0 || len(row.ItemSpecs) != 0 ||
			len(row.Brands) != 0 || len(row.BrandEntries) != 0 || len(row.Requirements) != 0 || len(row.Scopes) != 0 ||
			len(row.SMEPolicies) != 0 || len(row.EvaluationMethods) != 0 ||
			len(row.SemanticTags) != 0 || len(row.SearchKeywords) != 0 || len(row.FlexibleAttributes) != 0 || row.DecisionBrief != "" ||
			row.ConsortiumAllowed != nil || row.AuthorizationRequired != nil || row.SMEReserved != nil ||
			row.BudgetCNY != nil || row.MaxPriceCNY != nil || row.AwardAmountCNY != nil ||
			row.EffectiveAmountCNY != nil || row.ProjectEffectiveAmountCNY != nil || row.ActiveBudgetCNY != nil || row.ActiveMaxPriceCNY != nil ||
			row.ActiveAwardAmountCNY != nil || row.ActiveEffectiveAmountCNY != nil ||
			row.CandidateRank1AmountCNY != nil || row.BidSubmissionAt != nil || row.DocObtainEndAt != nil
		if (!fact && !isChunk && !org) || (orgPhase && !org) ||
			(org && !orgPhase && (after != "" || payload.NextAfter != "")) ||
			row.Revision < 1 || row.Withdrawn == nil ||
			(!*row.Withdrawn && !validMutationSourceIDs(row.SourceIDs)) ||
			(*row.Withdrawn && len(row.SourceIDs) != 0) ||
			len(row.Identifiers) > 65 || len(row.Categories) > 64 || len(row.Buyers) > 16 || len(row.Winners) > 64 || len(row.Candidates) > 64 || len(row.Rank1Candidates) > 32 || !validMutationBidEntries(row.BidEntries) || !validMutationBrandEntries(row.BrandEntries) || !validMutationWinnerEntries(row.WinnerEntries) || !validMutationBuyerEntities(row.BuyerEntities) ||
			len(row.ProjectID) > 128 || len(row.ProjectGroupKey) > 128 || len(row.ProjectStage) > 64 ||
			(row.ClusterID != "" && !publicClusterID.MatchString(row.ClusterID)) || !validMutationDedupRoles(row.DedupRoles) ||
			(row.ProjectNoticeCount != nil && *row.ProjectNoticeCount < 1) ||
			len(row.LotNames) > 32 || len(row.ItemNames) > 32 || len(row.ItemSpecs) > 32 ||
			len(row.Brands) > 32 || len(row.Requirements) > 32 || len(row.Scopes) > 32 ||
			len(row.SMEPolicies) > 32 || len(row.EvaluationMethods) > 16 ||
			len(row.SemanticTags) > 16 || len(row.SearchKeywords) > 32 || len(row.FlexibleAttributes) > 16 || len(row.DecisionBrief) > 1536 ||
			!validMutationAmount(row.BudgetCNY) || !validMutationAmount(row.MaxPriceCNY) ||
			!validMutationAmount(row.AwardAmountCNY) || !validMutationAmount(row.EffectiveAmountCNY) || !validMutationAmount(row.ProjectEffectiveAmountCNY) ||
			!validMutationAmount(row.ActiveBudgetCNY) || !validMutationAmount(row.ActiveMaxPriceCNY) ||
			!validMutationAmount(row.ActiveAwardAmountCNY) || !validMutationAmount(row.ActiveEffectiveAmountCNY) ||
			!validMutationAmount(row.CandidateRank1AmountCNY) ||
			(!isChunk && row.Text != "") ||
			(isChunk && !*row.Withdrawn && (row.Text == "" || utf8.RuneCountInString(row.Text) > 768 || len(row.Identifiers) > 4 || hasRichMeta)) ||
			(org && !*row.Withdrawn && (len(row.Identifiers) != 2 || row.Identifiers[0] != row.Ref.ID ||
				len(row.Identifiers[1]) != 18 || strings.TrimSpace(row.Title) == "" ||
				row.Region != "" || row.NoticeType != "" || row.PublishedAt != nil || row.PublishedAtSource != "" || row.PublishedAtEstimated != nil || row.ObservedAt != nil || hasRichMeta)) ||
			(*row.Withdrawn && (len(row.Identifiers) != 0 || row.Region != "" || row.NoticeType != "" ||
				row.PublishedAt != nil || row.PublishedAtSource != "" || row.PublishedAtEstimated != nil || row.ObservedAt != nil || row.Title != "" || row.Text != "" || hasRichMeta)) {
			return page, errors.New("public search owner export returned an invalid mutation")
		}
		if parent <= previous || row.Ref.ID <= lastID || (bound != "" && parent > bound) {
			return page, errors.New("public search owner export returned an unordered mutation")
		}
		lastID = row.Ref.ID
		mutations = append(mutations, search.PublicMutation{
			Ref:                   row.Ref,
			Revision:              row.Revision,
			Withdrawn:             *row.Withdrawn,
			SourceIDs:             row.SourceIDs,
			Identifiers:           row.Identifiers,
			Region:                row.Region,
			NoticeType:            row.NoticeType,
			ProcurementCategory:   row.ProcurementCategory,
			Categories:            row.Categories,
			Method:                row.Method,
			TradingSystem:         row.TradingSystem,
			ClusterID:             row.ClusterID,
			IsContentDup:          row.IsContentDup,
			IsClusterRep:          row.IsClusterRep,
			DedupRoles:            row.DedupRoles,
			ProjectID:             row.ProjectID,
			ProjectGroupKey:       row.ProjectGroupKey,
			ProjectStage:          row.ProjectStage,
			ProjectNoticeCount:    row.ProjectNoticeCount,
			HasOpenLots:           row.HasOpenLots,
			ProjectSMEReserved:    row.ProjectSMEReserved,
			Buyer:                 row.Buyer,
			Buyers:                row.Buyers,
			BuyerEntities:         row.BuyerEntities,
			Agency:                row.Agency,
			ProjectOwner:          row.ProjectOwner,
			Winners:                 row.Winners,
			WinnerEntries:           row.WinnerEntries,
			Candidates:              row.Candidates,
			BidEntries:              row.BidEntries,
			SingleSourceSupplier:    row.SingleSourceSupplier,
			FundingSource:           row.FundingSource,
			LotNames:                row.LotNames,
			ItemNames:               row.ItemNames,
			ItemSpecs:               row.ItemSpecs,
			Brands:                  row.Brands,
			BrandEntries:            row.BrandEntries,
			Requirements:            row.Requirements,
			Scopes:                  row.Scopes,
			SMEPolicies:             row.SMEPolicies,
			EvaluationMethods:       row.EvaluationMethods,
			SemanticTags:            row.SemanticTags,
			SearchKeywords:          row.SearchKeywords,
			FlexibleAttributes:      row.FlexibleAttributes,
			DecisionBrief:           row.DecisionBrief,
			ConsortiumAllowed:       row.ConsortiumAllowed,
			AuthorizationRequired:   row.AuthorizationRequired,
			SMEReserved:             row.SMEReserved,
			BudgetCNY:                row.BudgetCNY,
			MaxPriceCNY:              row.MaxPriceCNY,
			AwardAmountCNY:            row.AwardAmountCNY,
			EffectiveAmountCNY:        row.EffectiveAmountCNY,
			ProjectEffectiveAmountCNY: row.ProjectEffectiveAmountCNY,
			ActiveBudgetCNY:           row.ActiveBudgetCNY,
			ActiveMaxPriceCNY:        row.ActiveMaxPriceCNY,
			ActiveAwardAmountCNY:     row.ActiveAwardAmountCNY,
			ActiveEffectiveAmountCNY: row.ActiveEffectiveAmountCNY,
			CandidateRank1AmountCNY:  row.CandidateRank1AmountCNY,
			PublishedAt:             row.PublishedAt,
			PublishedAtSource:       row.PublishedAtSource,
			ObservedAt:              row.ObservedAt,
			BidSubmissionAt:         row.BidSubmissionAt,
			DocObtainEndAt:        row.DocObtainEndAt,
			Title:                 row.Title,
			Text:                  row.Text,
		})
	}
	return search.PublicMutationPage{Mutations: mutations, NextAfter: payload.NextAfter}, nil
}
