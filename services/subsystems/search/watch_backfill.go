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
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/transportsecurity"
)

const (
	defaultWatchBackfillTimeout  = 8 * time.Second
	defaultWatchBackfillWindow   = 180 * 24 * time.Hour
	defaultWatchBackfillPageSize = 25
	maxWatchBackfillFanout       = 5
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
	DeadlineAt           *time.Time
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

func expandWatchBackfillQueries(q savedWatchQuery) ([]savedWatchQuery, bool) {
	fanout := 1
	dims := [][]string{
		q.Buyers,
		q.Winners,
		q.Brands,
		q.Candidates,
		q.Agencies,
		q.ProjectOwners,
		q.SingleSourceSuppliers,
	}
	for _, d := range dims {
		if len(d) > 1 {
			if fanout > maxWatchBackfillFanout/len(d) {
				return nil, false
			}
			fanout *= len(d)
		}
	}
	if fanout > maxWatchBackfillFanout {
		return nil, false
	}
	if fanout == 1 {
		return []savedWatchQuery{q}, true
	}
	variants := []savedWatchQuery{q}
	expand := func(vals []string, assign func(*savedWatchQuery, string)) {
		if len(vals) <= 1 {
			return
		}
		next := make([]savedWatchQuery, 0, len(variants)*len(vals))
		for _, base := range variants {
			for _, v := range vals {
				c := base
				assign(&c, v)
				next = append(next, c)
			}
		}
		variants = next
	}
	expand(q.Buyers, func(c *savedWatchQuery, v string) { c.Buyers = []string{v} })
	expand(q.Winners, func(c *savedWatchQuery, v string) { c.Winners = []string{v} })
	expand(q.Brands, func(c *savedWatchQuery, v string) { c.Brands = []string{v} })
	expand(q.Candidates, func(c *savedWatchQuery, v string) { c.Candidates = []string{v} })
	expand(q.Agencies, func(c *savedWatchQuery, v string) { c.Agencies = []string{v} })
	expand(q.ProjectOwners, func(c *savedWatchQuery, v string) { c.ProjectOwners = []string{v} })
	expand(q.SingleSourceSuppliers, func(c *savedWatchQuery, v string) { c.SingleSourceSuppliers = []string{v} })
	return variants, true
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

type publicSearchWireSummary struct {
	NoticeType         string   `json:"notice_type"`
	Region             string   `json:"region"`
	ProjectID          string   `json:"project_id"`
	PublishedAt        string   `json:"published_at"`
	DeadlineAt         string   `json:"deadline_at"`
	BudgetCNY          *float64 `json:"budget_cny"`
	MaxPriceCNY        *float64 `json:"max_price_cny"`
	AwardAmount        *float64 `json:"award_amount_cny"`
	EffectiveAmountCNY *float64 `json:"effective_amount_cny"`
	Buyer              string   `json:"buyer"`
	Winners            []string `json:"winners"`
	DecisionBrief      string   `json:"decision_brief"`
}

type publicSearchWireResponse struct {
	Hits []struct {
		Ref struct {
			Kind    string `json:"kind"`
			Domain  string `json:"domain"`
			ID      string `json:"id"`
			Version string `json:"version"`
		} `json:"ref"`
		Title   string                   `json:"title"`
		Summary *publicSearchWireSummary `json:"summary"`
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
	variants, ok := expandWatchBackfillQueries(q)
	if !ok {
		return nil, nil
	}
	authz := watchBackfillAuthFromContext(ctx)
	if authz == "" {
		return nil, errors.New("search: watch backfill skipped without caller bearer token")
	}
	now := time.Now
	if b.now != nil {
		now = b.now
	}
	ts := now()
	timeout := b.timeout
	if timeout <= 0 {
		timeout = defaultWatchBackfillTimeout
	}
	fanCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	if len(variants) == 1 {
		return b.backfillSingle(fanCtx, authz, variants[0], ts)
	}

	batches := make([][]WatchBackfillHit, len(variants))
	errs := make([]error, len(variants))
	sem := make(chan struct{}, maxWatchBackfillFanout)
	var wg sync.WaitGroup
	for idx, vq := range variants {
		wg.Add(1)
		go func(slot int, qVar savedWatchQuery) {
			defer wg.Done()
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
			case <-fanCtx.Done():
				errs[slot] = fanCtx.Err()
				return
			}
			batches[slot], errs[slot] = b.backfillSingle(fanCtx, authz, qVar, ts)
		}(idx, vq)
	}
	wg.Wait()

	var merged []WatchBackfillHit
	seen := make(map[string]struct{}, defaultWatchBackfillPageSize)
	var firstErr error
	succeeded := 0
	for idx := range variants {
		if errs[idx] != nil {
			if firstErr == nil {
				firstErr = errs[idx]
			}
			continue
		}
		succeeded++
		for _, h := range batches[idx] {
			if _, dup := seen[h.FactID]; dup {
				continue
			}
			seen[h.FactID] = struct{}{}
			merged = append(merged, h)
		}
	}
	if succeeded == 0 && firstErr != nil {
		return nil, firstErr
	}
	if len(variants) > 1 && len(merged) > 1 {
		sort.SliceStable(merged, func(i, j int) bool {
			ti, tj := merged[i].PublishedAt, merged[j].PublishedAt
			if ti != nil && tj != nil && !ti.Equal(*tj) {
				return ti.After(*tj)
			}
			if (ti != nil) != (tj != nil) {
				return ti != nil
			}
			return merged[i].FactID < merged[j].FactID
		})
	}
	if len(merged) > defaultWatchBackfillPageSize {
		merged = merged[:defaultWatchBackfillPageSize]
	}
	return merged, nil
}

func (b *httpWatchBackfiller) backfillSingle(ctx context.Context, authz string, q savedWatchQuery, now time.Time) ([]WatchBackfillHit, error) {
	timeout := b.timeout
	if timeout <= 0 {
		timeout = defaultWatchBackfillTimeout
	}
	payload := buildPublicSearchPayloadForWatch(q, now)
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

		var summary publicSearchWireSummary
		if item.Summary != nil {
			summary = *item.Summary
		}

		factType := ""
		switch strings.TrimSpace(summary.NoticeType) {
		case "award", "candidate", "termination":
			factType = "tendering.bid_result"
		case "contract", "acceptance":
			factType = "tendering.contract"
		default:
			factType = "tendering.notice"
		}
		winner := ""
		if len(summary.Winners) > 0 {
			winner = truncateRunes(strings.TrimSpace(summary.Winners[0]), 512)
		}
		var amt *int64
		for _, candidate := range []*float64{summary.EffectiveAmountCNY, summary.AwardAmount, summary.BudgetCNY, summary.MaxPriceCNY} {
			if amt = floatPtrToWatchAmountCNY(candidate); amt != nil {
				break
			}
		}
		var pubAt *time.Time
		if t, ok := parseWatchTime(summary.PublishedAt); ok {
			pubAt = &t
		}
		var deadlineAt *time.Time
		if t, ok := parseWatchTime(summary.DeadlineAt); ok {
			deadlineAt = &t
		}
		ppID := strings.TrimSpace(summary.ProjectID)
		if !ppIDPattern.MatchString(ppID) {
			ppID = ""
		}
		out = append(out, WatchBackfillHit{
			FactID:               factID,
			FactVersion:          ver,
			FactType:             factType,
			NoticeType:           truncateRunes(strings.TrimSpace(summary.NoticeType), 64),
			Title:                truncateRunes(strings.TrimSpace(item.Title), 512),
			Region:               truncateRunes(strings.TrimSpace(summary.Region), 64),
			BuyerName:            truncateRunes(strings.TrimSpace(summary.Buyer), 512),
			WinnerName:           winner,
			AmountCNY:            amt,
			DecisionBrief:        truncateRunes(strings.TrimSpace(summary.DecisionBrief), 1536),
			ProcurementProjectID: ppID,
			PublishedAt:          pubAt,
			DeadlineAt:           deadlineAt,
		})
	}
	return out, nil
}
