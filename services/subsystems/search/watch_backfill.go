package search

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/transportsecurity"
)

const (
	defaultWatchBackfillTimeout  = 1500 * time.Millisecond
	defaultWatchBackfillWindow   = 30 * 24 * time.Hour
	defaultWatchBackfillPageSize = 50
	maxWatchBackfillRespBytes    = 4 << 20
)

type watchBackfillAuthKey struct{}

func withWatchBackfillAuth(ctx context.Context, authorization string) context.Context {
	trimmed := strings.TrimSpace(authorization)
	if trimmed == "" {
		return ctx
	}
	return context.WithValue(ctx, watchBackfillAuthKey{}, trimmed)
}

func watchBackfillAuthFromContext(ctx context.Context) string {
	v, _ := ctx.Value(watchBackfillAuthKey{}).(string)
	return strings.TrimSpace(v)
}

// WatchBackfillHit represents a recently matched public notice returned during watch backfill.
type WatchBackfillHit struct {
	FactID               string
	FactVersion          int64
	FactType             string
	NoticeType           string
	Title                string
	Region               string
	BuyerName            string
	WinnerName           string
	AmountCNY            *int64
	DecisionBrief        string
	ProcurementProjectID string
	PublishedAt          *time.Time
}

// WatchBackfiller synchronously seeds recent public matches into sea_watch_hits when a watch becomes active.
type WatchBackfiller interface {
	Backfill(ctx context.Context, q savedWatchQuery) ([]WatchBackfillHit, error)
}

type httpWatchBackfiller struct {
	searchURL string
	client    *http.Client
	log       *slog.Logger
	timeout   time.Duration
	now       func() time.Time
}

func resolveWatchBackfillCA() string {
	for _, v := range []string{
		strings.TrimSpace(os.Getenv("MIAOQIA_GATEWAY_PUBLIC_SEARCH_CA_FILE")),
		strings.TrimSpace(os.Getenv("MIAOQIA_INTERNAL_TLS_CA")),
		strings.TrimSpace(os.Getenv("MIAOQIA_GATEWAY_CA_FILE")),
	} {
		if v != "" {
			return v
		}
	}
	return ""
}

func newHTTPWatchBackfillerFromEnv(log *slog.Logger) WatchBackfiller {
	rawURL := strings.TrimSpace(os.Getenv("MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL"))
	if rawURL == "" {
		return nil
	}
	u, err := url.Parse(rawURL)
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" ||
		(u.Path != "" && u.Path != "/") ||
		(u.Scheme != "https" && !(transportsecurity.Plaintext() && u.Scheme == "http")) {
		if log != nil {
			log.Warn("search: invalid MIAOQIA_GATEWAY_PUBLIC_SEARCH_URL for watch backfill", "url", rawURL)
		}
		return nil
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	if u.Scheme == "https" {
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		if caPath := resolveWatchBackfillCA(); caPath != "" {
			pemBytes, err := os.ReadFile(caPath)
			if err != nil {
				if log != nil {
					log.Warn("search: failed to read CA file for watch backfill", "ca_file", caPath, "error", err)
				}
				return nil
			}
			if !roots.AppendCertsFromPEM(pemBytes) {
				if log != nil {
					log.Warn("search: invalid CA PEM for watch backfill", "ca_file", caPath)
				}
				return nil
			}
		}
		// Match gateway/search_proxy.go: CA verification only under TLS 1.3.
		transport.TLSClientConfig = &tls.Config{
			MinVersion: tls.VersionTLS13,
			RootCAs:    roots,
		}
	}
	client := &http.Client{
		Timeout:   defaultWatchBackfillTimeout,
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	target := strings.TrimRight(u.Scheme+"://"+u.Host, "/") + "/v1/search"
	return newHTTPWatchBackfiller(target, client, log)
}

func newHTTPWatchBackfiller(searchEndpoint string, client *http.Client, log *slog.Logger) *httpWatchBackfiller {
	if client == nil {
		client = &http.Client{Timeout: defaultWatchBackfillTimeout}
	}
	return &httpWatchBackfiller{
		searchURL: strings.TrimSpace(searchEndpoint),
		client:    client,
		log:       log,
		timeout:   defaultWatchBackfillTimeout,
		now:       time.Now,
	}
}

func hasMultiSingularOnlyPublicFilter(q savedWatchQuery) bool {
	return len(q.Buyers) > 1 ||
		len(q.Winners) > 1 ||
		len(q.Brands) > 1 ||
		len(q.Candidates) > 1 ||
		len(q.Agencies) > 1 ||
		len(q.ProjectOwners) > 1 ||
		len(q.SingleSourceSuppliers) > 1
}

func buildPublicSearchPayloadForWatch(q savedWatchQuery, now time.Time) map[string]any {
	pq := map[string]any{
		"kind":   "notice",
		"domain": "INF-PROC",
	}
	if q.QueryText != "" {
		pq["text"] = q.QueryText
	}
	if q.Identifier != "" {
		pq["identifier"] = q.Identifier
	}
	if len(q.KeywordsAny) > 0 {
		pq["keywords_any"] = q.KeywordsAny
	}
	if len(q.KeywordsAll) > 0 {
		pq["keywords_all"] = q.KeywordsAll
	}
	if len(q.ExcludeKeywords) > 0 {
		pq["exclude_keywords"] = q.ExcludeKeywords
	}
	if len(q.TitleKeywords) > 0 {
		pq["title_keywords"] = q.TitleKeywords
	}
	if len(q.Regions) > 0 {
		pq["regions"] = q.Regions
	}
	if len(q.NoticeTypes) > 0 {
		pq["notice_types"] = q.NoticeTypes
	}
	if len(q.ProcurementCategories) > 0 {
		pq["procurement_categories"] = q.ProcurementCategories
	}
	if len(q.Categories) > 0 {
		pq["categories"] = q.Categories
	}
	if len(q.ExcludeCategories) > 0 {
		pq["exclude_categories"] = q.ExcludeCategories
	}
	if len(q.Methods) > 0 {
		pq["methods"] = q.Methods
	}
	if len(q.ExcludeMethods) > 0 {
		pq["exclude_methods"] = q.ExcludeMethods
	}
	if len(q.TradingSystems) > 0 {
		pq["trading_systems"] = q.TradingSystems
	}
	if len(q.EvaluationMethods) > 0 {
		pq["evaluation_methods"] = q.EvaluationMethods
	}
	if q.ProjectID != "" {
		pq["project_id"] = q.ProjectID
	}
	if len(q.Stages) > 0 {
		pq["project_stages"] = q.Stages
	}
	if len(q.ExcludeProjectStages) > 0 {
		pq["exclude_project_stages"] = q.ExcludeProjectStages
	}
	if len(q.Tags) > 0 {
		pq["tags"] = q.Tags
	}
	if q.FundingSource != "" {
		pq["funding_source"] = q.FundingSource
	}
	if q.Requirement != "" {
		pq["requirement"] = q.Requirement
	}
	if q.SMEPolicy != "" {
		pq["sme_policy"] = q.SMEPolicy
	}
	if q.ConsortiumAllowed != nil {
		pq["consortium_allowed"] = *q.ConsortiumAllowed
	}
	if q.AuthorizationRequired != nil {
		pq["authorization_required"] = *q.AuthorizationRequired
	}
	if q.SMEReserved != nil {
		pq["sme_reserved"] = *q.SMEReserved
	}
	if q.ExcludeSMEReserved != nil {
		pq["exclude_sme_reserved"] = *q.ExcludeSMEReserved
	}
	if q.MinAmountCNY != nil {
		pq["min_amount_cny"] = *q.MinAmountCNY
	}
	if q.MaxAmountCNY != nil {
		pq["max_amount_cny"] = *q.MaxAmountCNY
	}
	if q.MinBudgetCNY != nil {
		pq["min_budget_cny"] = *q.MinBudgetCNY
	}
	if q.MaxBudgetCNY != nil {
		pq["max_budget_cny"] = *q.MaxBudgetCNY
	}
	if q.MinMaxPriceCNY != nil {
		pq["min_max_price_cny"] = *q.MinMaxPriceCNY
	}
	if q.MaxMaxPriceCNY != nil {
		pq["max_max_price_cny"] = *q.MaxMaxPriceCNY
	}
	if q.MinAwardCNY != nil {
		pq["min_award_cny"] = *q.MinAwardCNY
	}
	if q.MaxAwardCNY != nil {
		pq["max_award_cny"] = *q.MaxAwardCNY
	}

	if len(q.Buyers) == 1 {
		pq["buyer"] = q.Buyers[0]
	}
	if len(q.Winners) == 1 {
		pq["winner"] = q.Winners[0]
	}
	if len(q.Brands) == 1 {
		pq["brand"] = q.Brands[0]
	}
	if len(q.Candidates) == 1 {
		pq["candidate"] = q.Candidates[0]
	}
	if len(q.Agencies) == 1 {
		pq["agency"] = q.Agencies[0]
	}
	if len(q.ProjectOwners) == 1 {
		pq["project_owner"] = q.ProjectOwners[0]
	}
	if len(q.SingleSourceSuppliers) == 1 {
		pq["single_source_supplier"] = q.SingleSourceSuppliers[0]
	}

	hasAnyTimeWindow := q.From != nil || q.Before != nil || q.DeadlineFrom != nil ||
		q.DeadlineBefore != nil || q.DocObtainFrom != nil || q.DocObtainBefore != nil
	if q.From != nil {
		pq["from"] = q.From.UTC().Format(time.RFC3339)
	} else if !hasAnyTimeWindow {
		pq["from"] = now.UTC().Add(-defaultWatchBackfillWindow).Format(time.RFC3339)
	}
	if q.Before != nil {
		pq["before"] = q.Before.UTC().Format(time.RFC3339)
	}
	if q.DeadlineFrom != nil {
		pq["deadline_from"] = q.DeadlineFrom.UTC().Format(time.RFC3339)
	}
	if q.DeadlineBefore != nil {
		pq["deadline_before"] = q.DeadlineBefore.UTC().Format(time.RFC3339)
	}
	if q.DocObtainFrom != nil {
		pq["doc_obtain_from"] = q.DocObtainFrom.UTC().Format(time.RFC3339)
	}
	if q.DocObtainBefore != nil {
		pq["doc_obtain_before"] = q.DocObtainBefore.UTC().Format(time.RFC3339)
	}

	return map[string]any{
		"query":     pq,
		"sort":      "published_desc",
		"page_size": defaultWatchBackfillPageSize,
	}
}

type publicSearchWireResponse struct {
	Hits []struct {
		Ref struct {
			Kind    string `json:"kind"`
			Domain  string `json:"domain"`
			ID      string `json:"id"`
			Version string `json:"version"`
		} `json:"ref"`
		Title         string   `json:"title"`
		Region        string   `json:"region"`
		Buyer         string   `json:"buyer"`
		NoticeType    string   `json:"notice_type"`
		ProjectID     string   `json:"project_id"`
		Winners       []string `json:"winners"`
		AmountCNY     *float64 `json:"amount_cny"`
		BudgetCNY     *float64 `json:"budget_cny"`
		AwardAmount   *float64 `json:"award_amount_cny"`
		MaxPriceCNY   *float64 `json:"max_price_cny"`
		DecisionBrief string   `json:"decision_brief"`
		PublishedAt   string   `json:"published_at"`
	} `json:"hits"`
}

func floatPtrToWatchAmountCNY(v *float64) *int64 {
	if v == nil || math.IsNaN(*v) || math.IsInf(*v, 0) {
		return nil
	}
	n := int64(math.Round(*v))
	if n < 0 || n > maxWatchAmountCNY {
		return nil
	}
	return &n
}

func (b *httpWatchBackfiller) Backfill(ctx context.Context, q savedWatchQuery) ([]WatchBackfillHit, error) {
	if b == nil || b.searchURL == "" {
		return nil, nil
	}
	if hasMultiSingularOnlyPublicFilter(q) {
		return nil, nil
	}
	authz := watchBackfillAuthFromContext(ctx)
	if authz == "" {
		return nil, errors.New("search: watch backfill skipped without caller bearer token")
	}
	timeout := b.timeout
	if timeout <= 0 {
		timeout = defaultWatchBackfillTimeout
	}
	now := time.Now
	if b.now != nil {
		now = b.now
	}
	payload := buildPublicSearchPayloadForWatch(q, now())
	rawReq, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	callCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	req, err := http.NewRequestWithContext(callCtx, http.MethodPost, b.searchURL, bytes.NewReader(rawReq))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", authz)

	resp, err := b.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("search: watch backfill status %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxWatchBackfillRespBytes))
	if err != nil {
		return nil, err
	}
	var parsed publicSearchWireResponse
	if err := json.Unmarshal(body, &parsed); err != nil {
		return nil, err
	}

	out := make([]WatchBackfillHit, 0, len(parsed.Hits))
	seen := make(map[string]struct{}, len(parsed.Hits))
	for _, item := range parsed.Hits {
		factID := strings.TrimSpace(item.Ref.ID)
		if factID == "" {
			continue
		}
		if _, dup := seen[factID]; dup {
			continue
		}
		ver, err := strconv.ParseInt(strings.TrimSpace(item.Ref.Version), 10, 64)
		if err != nil || ver < 1 {
			ver = 1
		}
		seen[factID] = struct{}{}

		factType := ""
		switch strings.TrimSpace(item.NoticeType) {
		case "award", "candidate", "termination":
			factType = "tendering.bid_result"
		case "contract", "acceptance":
			factType = "tendering.contract"
		default:
			factType = "tendering.notice"
		}
		winner := ""
		if len(item.Winners) > 0 {
			winner = truncateRunes(strings.TrimSpace(item.Winners[0]), 512)
		}
		amt := floatPtrToWatchAmountCNY(item.AmountCNY)
		if amt == nil {
			amt = floatPtrToWatchAmountCNY(item.AwardAmount)
		}
		if amt == nil {
			amt = floatPtrToWatchAmountCNY(item.BudgetCNY)
		}
		if amt == nil {
			amt = floatPtrToWatchAmountCNY(item.MaxPriceCNY)
		}
		var pubAt *time.Time
		if t, ok := parseWatchTime(item.PublishedAt); ok {
			pubAt = &t
		}
		ppID := strings.TrimSpace(item.ProjectID)
		if !ppIDPattern.MatchString(ppID) {
			ppID = ""
		}
		out = append(out, WatchBackfillHit{
			FactID:               factID,
			FactVersion:          ver,
			FactType:             factType,
			NoticeType:           truncateRunes(strings.TrimSpace(item.NoticeType), 64),
			Title:                truncateRunes(strings.TrimSpace(item.Title), 512),
			Region:               truncateRunes(strings.TrimSpace(item.Region), 64),
			BuyerName:            truncateRunes(strings.TrimSpace(item.Buyer), 512),
			WinnerName:           winner,
			AmountCNY:            amt,
			DecisionBrief:        truncateRunes(strings.TrimSpace(item.DecisionBrief), 1536),
			ProcurementProjectID: ppID,
			PublishedAt:          pubAt,
		})
	}
	return out, nil
}
