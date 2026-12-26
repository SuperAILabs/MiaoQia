package search

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const deniedFixtureText = "只存在于未授权索引响应的保密片段"

type publicAuthorityFunc func(context.Context, api.PublicQuery, []api.PublicRef) ([]api.PublicHit, error)

func (f publicAuthorityFunc) AuthorizePublicSearch(ctx context.Context, query api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
	return f(ctx, query, refs)
}

func publicUser() reqctx.Context {
	return reqctx.Context{
		Principal: reqctx.Principal{ID: "user-a", Kind: "user"},
		Tenant:    "tenant-a", Cell: "cell-01", Purpose: "interactive",
	}
}

func publicFixtureRef(id string) api.PublicRef {
	return api.PublicRef{Kind: api.PublicFact, Domain: "procurement", ID: id, Version: "3"}
}

func putPublicJSON(t *testing.T, w http.ResponseWriter, value any) {
	t.Helper()
	w.Header().Set("Content-Type", "application/json")
	if err := json.NewEncoder(w).Encode(value); err != nil {
		t.Error(err)
	}
}

func publicAliasFixture(t *testing.T, w http.ResponseWriter, index, alias, activation string) {
	t.Helper()
	putPublicJSON(t, w, map[string]any{index: map[string]any{
		"aliases": map[string]any{alias: map[string]any{"filter": map[string]any{
			"match_all": map[string]string{"_name": activation},
		}}},
	}})
}

func TestPublicSearchOnlyReturnsCurrentAuthorizedDTOs(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-test-"+generation, "mq-public-test-current"
	var activation atomic.Value
	activation.Store(generation + ":1795068000000")
	refs := []api.PublicRef{
		publicFixtureRef("hidden-before"), publicFixtureRef("visible-a"),
		publicFixtureRef("revoke-next"), publicFixtureRef("hidden-end"),
	}
	pit := "private-opensearch-pit"
	var findCalls atomic.Int64
	var expirePIT, hideAll atomic.Bool
	authority, admitted := error(nil), publicUser()
	allowed := map[api.PublicRef]bool{refs[1]: true, refs[2]: true}
	authorityCalls := 0
	extraRef := api.PublicRef{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation.Load().(string))
		case "/" + physical + "/_search/point_in_time":
			if r.Method != http.MethodPost || r.URL.Query().Get("allow_partial_pit_creation") != "false" {
				t.Error("request created an unbounded or partial PIT")
			}
			putPublicJSON(t, w, map[string]string{"pit_id": pit})
		case "/_search", "/" + physical + "/_search":
			findCalls.Add(1)
			if expirePIT.Load() {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			var query struct {
				After  []json.RawMessage   `json:"search_after"`
				Source []string            `json:"_source"`
				Query  json.RawMessage     `json:"query"`
				PIT    struct{ ID string } `json:"pit"`
				Total  int                 `json:"track_total_hits"`
			}
			if err := json.NewDecoder(r.Body).Decode(&query); err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			expectedPIT := pit
			if r.URL.Path == "/"+physical+"/_search" {
				expectedPIT = ""
			}
			if r.URL.Query().Get("allow_partial_search_results") != "false" || query.Total != 10000 || query.PIT.ID != expectedPIT ||
				len(query.Source) != 1 || query.Source[0] != "ref" {
				t.Error("search requested unnecessary or incomplete candidate data")
			}
			for _, field := range []string{`"领航项目"`, `"identifiers":{"case_insensitive":true,"value":"P-01"}`, `"ref.kind":"fact"`,
				`"ref.domain":"procurement"`, `"region":"340000"`, `"notice_type":"award"`,
				`"withdrawn":false`, `"effective_published_at":{"gte":"2026-11-01T00:00:00Z"}`} {
				if !bytes.Contains(query.Query, []byte(field)) {
					t.Errorf("missing query constraint %s in %s", field, query.Query)
				}
			}
			docs := make([]map[string]any, 0, len(refs))
			after := len(query.After) != 0
			for _, ref := range refs {
				if hideAll.Load() {
					break
				}
				key := publicKey(ref)
				if after {
					if string(query.After[1]) == `"`+key+`"` {
						after = false
					}
					continue
				}
				docs = append(docs, map[string]any{
					"_source":   map[string]any{"ref": ref, "text": deniedFixtureText},
					"highlight": map[string][]string{"text": {deniedFixtureText}},
					"sort":      []any{1.0, key},
				})
			}
			putPublicJSON(t, w, map[string]any{"hits": map[string]any{"hits": docs, "total": 937},
				"aggregations": map[string]string{"sensitive_bucket": deniedFixtureText}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	index, err := NewPublicOpenSearch(srv.URL, "test", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(ctx context.Context, query api.PublicQuery, candidates []api.PublicRef) ([]api.PublicHit, error) {
		authorityCalls++
		if query.Text != "领航项目" || query.Identifier != "P-01" {
			t.Error("authority did not receive the query that discovered the candidates")
		}
		if scope, _ := reqctx.From(ctx); scope != admitted {
			return nil, api.ErrPublicDenied
		}
		hits := []api.PublicHit{}
		for _, ref := range candidates {
			if allowed[ref] {
				hits = append(hits, api.PublicHit{Ref: ref, Excerpt: "权威许可的摘录"})
			}
		}
		if extraRef != (api.PublicRef{}) {
			hits = append(hits, api.PublicHit{Ref: extraRef, Excerpt: deniedFixtureText})
		}
		return hits, authority
	}), bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}

	base := publicUser()
	ctx := reqctx.With(t.Context(), base)
	from := time.Date(2026, 11, 1, 8, 0, 0, 0, time.FixedZone("CST", 8*60*60))
	initial := api.PublicSearchRequest{PageSize: 1, Query: api.PublicQuery{
		Text: "领航项目", Identifier: "P-01", Kind: api.PublicFact, Domain: "procurement",
		Region: "340000", NoticeType: "award", From: &from,
	}}
	first, err := searcher.Search(ctx, initial)
	if err != nil || len(first.Hits) != 1 || first.Hits[0].Ref != refs[1] ||
		first.Hits[0].Excerpt != "权威许可的摘录" || first.NextCursor == "" || first.IndexedAt.UnixMilli() != 1795068000000 {
		t.Fatalf("initial authorized page: %+v, %v", first, err)
	}
	encoded, err := json.Marshal(first)
	if err != nil {
		t.Fatal(err)
	}
	for _, private := range []string{deniedFixtureText, "hidden-before", "hidden-end", "revoke-next", pit, `"total":937`, "937", "sensitive_bucket"} {
		if strings.Contains(string(encoded), private) {
			t.Fatalf("page leaked %q", private)
		}
	}
	next := initial
	next.Cursor = first.NextCursor
	for _, change := range []func(*reqctx.Context){
		func(rc *reqctx.Context) { rc.Tenant = "tenant-b" },
		func(rc *reqctx.Context) { rc.Cell = "cell-02" },
		func(rc *reqctx.Context) { rc.Principal.ID = "user-b" },
		func(rc *reqctx.Context) { rc.Purpose = "simulation" },
	} {
		other := base
		change(&other)
		if _, err := searcher.Search(reqctx.With(ctx, other), next); !errors.Is(err, api.ErrPublicCursor) {
			t.Fatalf("cursor reused in scope %+v: %v", other, err)
		}
	}
	changedQuery := next
	changedQuery.Query.Text += "其他"
	if _, err := searcher.Search(ctx, changedQuery); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("cursor reused for different query: %v", err)
	}
	tampered := next
	tampered.Cursor = "7" + tampered.Cursor
	if _, err := searcher.Search(ctx, tampered); !errors.Is(err, api.ErrPublicCursor) || findCalls.Load() != 1 || authorityCalls != 1 {
		t.Fatalf("invalid cursor reached an authority or query: calls=%d/%d, err=%v", findCalls.Load(), authorityCalls, err)
	}
	expired, err := searcher.(*publicSearcher).decode(next.Cursor)
	if err != nil {
		t.Fatal(err)
	}
	expired.Expires = time.Now().Add(-time.Second)
	expiredCursor := next
	expiredCursor.Cursor, err = searcher.(*publicSearcher).encode(expired)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := searcher.Search(ctx, expiredCursor); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("expired cursor: %v", err)
	}
	delete(allowed, refs[2])
	second, err := searcher.Search(ctx, next)
	if err != nil || len(second.Hits) != 0 || second.NextCursor != "" || authorityCalls != 2 {
		t.Fatalf("revoked lookahead was reused or leaked: %+v %v", second, err)
	}
	last, err := searcher.Search(ctx, initial)
	if err != nil || len(last.Hits) != 1 || last.NextCursor != "" {
		t.Fatalf("denied remainder produced continuation: %+v %v", last, err)
	}
	different := base
	different.Tenant = "tenant-b"
	if page, err := searcher.Search(reqctx.With(ctx, different), initial); !errors.Is(err, api.ErrPublicDenied) || len(page.Hits) != 0 {
		t.Fatalf("cross-tenant first page: %+v %v", page, err)
	}
	authority = errors.New(deniedFixtureText)
	if page, err := searcher.Search(ctx, initial); !errors.Is(err, api.ErrPublicUnavailable) || len(page.Hits) != 0 ||
		strings.Contains(err.Error(), deniedFixtureText) {
		t.Fatalf("authority outage returned partial data or details: %+v %v", page, err)
	}
	authority = nil
	extraRef = refs[1]
	extraRef.Version = "wrong-version"
	if page, err := searcher.Search(ctx, initial); !errors.Is(err, api.ErrPublicUnavailable) || len(page.Hits) != 0 {
		t.Fatalf("authority returned unknown fixed version: %+v %v", page, err)
	}
	extraRef = api.PublicRef{}
	expirePIT.Store(true)
	if _, err := searcher.Search(ctx, next); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("evicted PIT cursor: %v", err)
	}
	expirePIT.Store(false)
	activation.Store(randomPublicID() + ":1795068000000")
	if _, err := searcher.Search(ctx, next); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("cursor survived an alias reactivation: %v", err)
	}
	hideAll.Store(true) // an empty candidate page still needs request admission
	authority = api.ErrPublicDenied
	if _, err := searcher.Search(ctx, initial); !errors.Is(err, api.ErrPublicDenied) {
		t.Fatalf("empty page skipped admission: %v", err)
	}
}

func TestPublicSearchAuthorizesProgressively(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-prog-"+generation, "mq-public-prog-current"
	activation := generation + ":1795068000000"
	refs := make([]api.PublicRef, 40)
	for i := range refs {
		refs[i] = publicFixtureRef("doc-" + string(rune('a'+i/26)) + string(rune('a'+i%26)))
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "prog-pit"})
		case "/_search", "/" + physical + "/_search":
			docs := make([]map[string]any, 0, len(refs))
			for _, ref := range refs {
				docs = append(docs, map[string]any{
					"_source": map[string]any{"ref": ref},
					"sort":    []any{1.0, publicKey(ref)},
				})
			}
			putPublicJSON(t, w, map[string]any{"hits": map[string]any{"hits": docs}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	index, err := NewPublicOpenSearch(srv.URL, "prog", srv.Client())
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(t.Context(), publicUser())
	req := api.PublicSearchRequest{PageSize: 3, Query: api.PublicQuery{Text: "医院"}}

	// 1. All candidates allowed -> must stop after the first chunk (8 refs), never checking all 40.
	var checked, calls int
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, batch []api.PublicRef) ([]api.PublicHit, error) {
		calls++
		checked += len(batch)
		hits := make([]api.PublicHit, 0, len(batch))
		for _, ref := range batch {
			hits = append(hits, api.PublicHit{Ref: ref})
		}
		return hits, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	page, err := searcher.Search(ctx, req)
	if err != nil || len(page.Hits) != 3 || page.NextCursor == "" {
		t.Fatalf("progressive first chunk: page=%+v err=%v", page, err)
	}
	if calls != 1 || checked != minPublicAuthChunk {
		t.Fatalf("expected 1 chunk of %d refs, got calls=%d checked=%d", minPublicAuthChunk, calls, checked)
	}
	for i := range 3 {
		if page.Hits[i].Ref != refs[i] {
			t.Fatalf("order mismatch at %d: got %+v want %+v", i, page.Hits[i].Ref, refs[i])
		}
	}

	// 2. First 10 candidates filtered out -> must advance across chunks until 3 hits + 1 lookahead are verified.
	checked, calls = 0, 0
	allowed := map[api.PublicRef]bool{refs[10]: true, refs[11]: true, refs[12]: true, refs[13]: true}
	searcher2, err := NewPublicSearcher(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, batch []api.PublicRef) ([]api.PublicHit, error) {
		calls++
		checked += len(batch)
		hits := make([]api.PublicHit, 0, len(batch))
		for _, ref := range batch {
			if allowed[ref] {
				hits = append(hits, api.PublicHit{Ref: ref})
			}
		}
		return hits, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	page2, err := searcher2.Search(ctx, req)
	if err != nil || len(page2.Hits) != 3 || page2.NextCursor == "" {
		t.Fatalf("progressive multi-chunk: page=%+v err=%v", page2, err)
	}
	if calls != 2 || checked != 16 {
		t.Fatalf("expected 2 chunks (16 refs), got calls=%d checked=%d", calls, checked)
	}
	for i := range 3 {
		if page2.Hits[i].Ref != refs[10+i] {
			t.Fatalf("multi-chunk order mismatch at %d: got %+v want %+v", i, page2.Hits[i].Ref, refs[10+i])
		}
	}

	// 3. Denial in a subsequent chunk must still withhold the entire page.
	searcher3, err := NewPublicSearcher(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, batch []api.PublicRef) ([]api.PublicHit, error) {
		for _, ref := range batch {
			if ref == refs[10] {
				return nil, api.ErrPublicDenied
			}
		}
		return nil, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	if denied, err := searcher3.Search(ctx, req); !errors.Is(err, api.ErrPublicDenied) || len(denied.Hits) != 0 {
		t.Fatalf("subsequent chunk denial did not withhold page: %+v %v", denied, err)
	}
}

func TestPublicSearchRichMetadataQueryAndValidation(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-meta-"+generation, "mq-public-meta-current"
	activation := generation + ":1795068000000"
	var capturedBody []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "meta-pit"})
		case "/_search", "/" + physical + "/_search":
			buf := new(bytes.Buffer)
			_, _ = buf.ReadFrom(r.Body)
			capturedBody = buf.Bytes()
			putPublicJSON(t, w, map[string]any{"hits": map[string]any{"hits": []any{}}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	index, err := NewPublicOpenSearch(srv.URL, "meta", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, _ []api.PublicRef) ([]api.PublicHit, error) {
		return nil, nil
	}), bytes.Repeat([]byte{8}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(t.Context(), publicUser())
	minB, maxB := 100000.0, 5000000.0
	minA, maxA := 50000.0, 4500000.0
	ddlFrom := time.Date(2026, 11, 26, 0, 0, 0, 0, time.UTC)
	ddlBefore := time.Date(2026, 12, 31, 0, 0, 0, 0, time.UTC)
	req := api.PublicSearchRequest{
		PageSize: 5,
		Query: api.PublicQuery{
			Text:                "软件",
			Region:              "340000",
			NoticeType:          "tender",
			ProcurementCategory: "services",
			Category:            "security_weak_current",
			Method:              "open_tender",
			TradingSystem:       "government_procurement",
			Buyer:               "中心医院",
			Agency:              "招标代理",
			ProjectOwner:        "建设中心",
			Winner:              "科技公司",
			FundingSource:       "财政资金",
			MinBudgetCNY:        &minB,
			MaxBudgetCNY:        &maxB,
			MinAwardCNY:         &minA,
			MaxAwardCNY:         &maxA,
			DeadlineFrom:        &ddlFrom,
			DeadlineBefore:      &ddlBefore,
		},
	}
	if _, err := searcher.Search(ctx, req); err != nil {
		t.Fatalf("rich metadata query failed: %v", err)
	}
	for _, needle := range []string{
		`"procurement_category":"services"`,
		`"categories":"security_weak_current"`,
		`"method":"open_tender"`,
		`"trading_system":"government_procurement"`,
		`"budget_cny":{"gte":100000,"lte":5000000}`,
		`"award_amount_cny":{"gte":50000,"lte":4500000}`,
		`"bid_submission_at":{"gte":"2026-11-26T00:00:00Z","lt":"2026-12-31T00:00:00Z"}`,
		`"match_phrase":{"buyer":"中心医院"}`,
		`"match_phrase":{"agency":"招标代理"}`,
		`"match_phrase":{"project_owner":"建设中心"}`,
		`"match_phrase":{"winners":"科技公司"}`,
		`"funding_source":{"operator":"and","query":"财政资金"}`,
	} {
		if !bytes.Contains(capturedBody, []byte(needle)) {
			t.Fatalf("OpenSearch DSL missing %s in %s", needle, capturedBody)
		}
	}

	// Validation rejects negative amounts, NaN/Inf/>1e15, >512B strings, inverted ranges, and inverted deadlines.
	neg := -1.0
	huge := 1e16
	nan := math.NaN()
	inf := math.Inf(1)
	over512 := strings.Repeat("a", 513)
	for name, bad := range map[string]api.PublicQuery{
		"negative budget":   {MinBudgetCNY: &neg},
		"huge budget":       {MaxBudgetCNY: &huge},
		"nan award":         {MinAwardCNY: &nan},
		"inf award":         {MaxAwardCNY: &inf},
		"oversized buyer":   {Buyer: over512},
		"inverted budget":   {MinBudgetCNY: &maxB, MaxBudgetCNY: &minB},
		"inverted award":    {MinAwardCNY: &maxA, MaxAwardCNY: &minA},
		"inverted deadline": {DeadlineFrom: &ddlBefore, DeadlineBefore: &ddlFrom},
		"inverted doc end":  {DocObtainFrom: &ddlBefore, DocObtainBefore: &ddlFrom},
		"inverted amount":   {MinAmountCNY: &maxB, MaxAmountCNY: &minB},
		"empty region item": {Regions: []string{""}},
		"too many regions":  {Regions: make([]string, 33)},
	} {
		if _, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 5, Query: bad}); !errors.Is(err, api.ErrPublicRequest) {
			t.Fatalf("%s: expected ErrPublicRequest, got %v", name, err)
		}
	}
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 5, Sort: "unsupported"}); !errors.Is(err, api.ErrPublicRequest) {
		t.Fatalf("invalid sort: expected ErrPublicRequest, got %v", err)
	}
}

func TestPublicSearchMultiValueFiltersSortAndCursorBinding(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-sort-"+generation, "mq-public-sort-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01M89W00000000000000000001", Version: "1"}
	ref2 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01M89W00000000000000000002", Version: "1"}

	var capturedBodies [][]byte
	var sortVal any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "sort-pit"})
		case "/_search", "/" + physical + "/_search":
			buf := new(bytes.Buffer)
			_, _ = buf.ReadFrom(r.Body)
			reqBytes := buf.Bytes()
			capturedBodies = append(capturedBodies, reqBytes)
			sort1 := []any{sortVal, publicKey(ref1)}
			sort2 := []any{"-Infinity", publicKey(ref2)}
			if bytes.Contains(reqBytes, []byte(`"published_day_cst"`)) {
				sort1 = []any{20261201, 2, sortVal, publicKey(ref1)}
				sort2 = []any{0, 0, "-Infinity", publicKey(ref2)}
			}
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"total": map[string]any{"value": 42, "relation": "eq"},
					"hits": []any{
						map[string]any{"_source": map[string]any{"ref": ref1}, "sort": sort1},
						map[string]any{"_source": map[string]any{"ref": ref2}, "sort": sort2},
					},
				},
				"aggregations": map[string]any{
					"regions": map[string]any{"buckets": []map[string]any{{"key": "340100", "doc_count": 12}}},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "sort", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, batch []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(batch))
		for _, r := range batch {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}), bytes.Repeat([]byte{6}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(t.Context(), publicUser())
	consortiumFalse := false
	authTrue := true
	minAmt, maxAmt := 100000.0, 9000000.0
	docFrom := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	docBefore := time.Date(2026, 12, 20, 0, 0, 0, 0, time.UTC)

	// 1. budget_desc sort with multi-value OR filters, rich business filters, and PIT cursor continuation.
	sortVal = 3500000.5
	req := api.PublicSearchRequest{
		PageSize: 1,
		Sort:     api.PublicSortBudgetDesc,
		Query: api.PublicQuery{
			Text:                  "超声 迈瑞",
			Regions:               []string{"340000", "430000"},
			NoticeTypes:           []string{"tender", "award"},
			ProcurementCategories: []string{"goods", "services"},
			Categories:            []string{"medical_equipment", "it_software"},
			Methods:               []string{"open_tender", "single_source"},
			TradingSystems:        []string{"government_procurement", "soe_procurement"},
			SingleSourceSupplier:  "迈瑞医疗",
			Brand:                 "迈瑞",
			Requirement:           "医疗器械经营许可证",
			SMEPolicy:             "中小企业",
			Tag:                   "三甲医院",
			Tags:                  []string{"智慧医疗", "维保服务"},
			EvaluationMethod:      "comprehensive_scoring",
			ConsortiumAllowed:     &consortiumFalse,
			AuthorizationRequired: &authTrue,
			MinAmountCNY:          &minAmt,
			MaxAmountCNY:          &maxAmt,
			DocObtainFrom:         &docFrom,
			DocObtainBefore:       &docBefore,
		},
	}
	page, err := searcher.Search(ctx, req)
	if err != nil || len(page.Hits) != 1 || page.NextCursor == "" {
		t.Fatalf("budget_desc search failed: page=%+v err=%v", page, err)
	}
	body := capturedBodies[0]
	for _, needle := range []string{
		`"terms":{"region":["340000","430000"]}`,
		`"terms":{"notice_type":["tender","award"]}`,
		`"terms":{"procurement_category":["goods","services"]}`,
		`"terms":{"categories":["medical_equipment","it_software"]}`,
		`"terms":{"method":["open_tender","single_source"]}`,
		`"terms":{"trading_system":["government_procurement","soe_procurement"]}`,
		`"term":{"evaluation_methods":"comprehensive_scoring"}`,
		`"term":{"consortium_allowed":false}`,
		`"term":{"authorization_required":true}`,
		`"effective_amount_cny":{"gte":100000,"lte":9000000}`,
		`"doc_obtain_end_at":{"gte":"2026-12-01T00:00:00Z","lt":"2026-12-20T00:00:00Z"}`,
		`"type":"phrase"`,
		`"lot_names^2"`,
		`"item_names^2"`,
		`"brands^2"`,
		`"brands.raw":{"case_insensitive":true,"value":"迈瑞"}`,
		`"match_phrase":{"requirements":"医疗器械经营许可证"}`,
		`"sme_policies":{"operator":"and","query":"中小企业"}`,
		`"term":{"semantic_tags.raw":"三甲医院"}`,
		`"terms":{"semantic_tags.raw":["智慧医疗","维保服务"]}`,
		`"semantic_tags^2"`,
		`"flexible_attributes^1.5"`,
		`"decision_brief"`,
		`"match_phrase":{"single_source_supplier":"迈瑞医疗"}`,
		`"sort":[{"effective_amount_cny":{"missing":"_last","order":"desc"}},{"key":"asc"}]`,
	} {
		if !bytes.Contains(body, []byte(needle)) {
			t.Fatalf("OpenSearch DSL missing %s in %s", needle, body)
		}
	}

	// 2. Cursor is bound to sort mode: changing sort must fail with ErrPublicCursor!
	reqChangedSort := req
	reqChangedSort.Sort = api.PublicSortPublishedDesc
	reqChangedSort.Cursor = page.NextCursor
	if _, err := searcher.Search(ctx, reqChangedSort); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("changing sort with cursor: want ErrPublicCursor, got %v", err)
	}

	// 3. Reusing cursor with same sort succeeds and sends search_after.
	reqNext := req
	reqNext.Cursor = page.NextCursor
	if _, err := searcher.Search(ctx, reqNext); err != nil {
		t.Fatalf("paginating budget_desc failed: %v", err)
	}
	if !bytes.Contains(capturedBodies[1], []byte(`"search_after":[3500000.5,"`+publicKey(ref1)+`"]`)) {
		t.Fatalf("expected search_after in second request: %s", capturedBodies[1])
	}

	// 4. published_desc and deadline_asc accept epoch-millis and MinInt64 missing sentinels cleanly.
	sortVal = int64(-9223372036854775808)
	for mode, expectedSort := range map[api.PublicSort]string{
		api.PublicSortPublishedDesc: `"sort":[{"published_day_cst":{"missing":"_last","order":"desc"}},{"published_provenance_rank":{"missing":"_last","order":"desc"}},{"effective_published_at":{"missing":"_last","order":"desc"}},{"key":"asc"}]`,
		api.PublicSortDeadlineAsc:   `"sort":[{"bid_submission_at":{"missing":"_last","order":"asc"}},{"key":"asc"}]`,
	} {
		p, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 1, Sort: mode, Query: api.PublicQuery{Kind: api.PublicNotice}})
		if err != nil || len(p.Hits) != 1 {
			t.Fatalf("sort mode %s failed: page=%+v err=%v", mode, p, err)
		}
		lastBody := capturedBodies[len(capturedBodies)-1]
		if !bytes.Contains(lastBody, []byte(expectedSort)) {
			t.Fatalf("sort mode %s missing %s in %s", mode, expectedSort, lastBody)
		}
	}

	// 5. Single-token text query includes case-insensitive identifiers fallback; multi-token text does not.
	sortVal = 1.0
	pSingle, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 1, Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice, Text: "ahcg-2026-001"}})
	if err != nil || len(pSingle.Hits) != 1 {
		t.Fatalf("single-token text query failed: page=%+v err=%v", pSingle, err)
	}
	singleBody := capturedBodies[len(capturedBodies)-1]
	if !bytes.Contains(singleBody, []byte(`"identifiers":{"case_insensitive":true,"value":"ahcg-2026-001"}`)) ||
		!bytes.Contains(singleBody, []byte(`"minimum_should_match":1`)) {
		t.Fatalf("single-token text missing case-insensitive identifiers fallback: %s", singleBody)
	}
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 1, Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice, Text: "ahcg 2026"}}); err != nil {
		t.Fatalf("multi-token text query failed: %v", err)
	}
	multiBody := capturedBodies[len(capturedBodies)-1]
	if !bytes.Contains(multiBody, []byte(`"query":"ahcg"`)) || !bytes.Contains(multiBody, []byte(`"query":"2026"`)) {
		t.Fatalf("multi-token text missing AST term clauses: %s", multiBody)
	}

	// 6. Verify requirements in multi_match, track_total_hits, aggregations, and evaluation_methods filter.
	for _, needle := range []string{
		`"requirements^1.5"`,
		`"track_total_hits":10000`,
		`"semantic_tags.raw"`,
	} {
		if !bytes.Contains(body, []byte(needle)) {
			t.Fatalf("OpenSearch DSL missing %s in %s", needle, body)
		}
	}
	if pEval, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 1,
		Sort:     api.PublicSortPublishedDesc,
		Query:    api.PublicQuery{Kind: api.PublicNotice, EvaluationMethods: []string{"comprehensive_scoring"}},
	}); err != nil || len(pEval.Hits) != 1 || pEval.TotalHits == nil || *pEval.TotalHits != 42 || pEval.TotalRelation != "eq" ||
		pEval.Facets == nil || len(pEval.Facets.Regions) != 1 || pEval.Facets.Regions[0].Value != "340100" || pEval.Facets.Regions[0].Count != 12 {
		t.Fatalf("evaluation_methods/total/facets search failed: page=%+v err=%v", pEval, err)
	}
	evalBody := capturedBodies[len(capturedBodies)-1]
	if !bytes.Contains(evalBody, []byte(`{"terms":{"evaluation_methods":["comprehensive_scoring"]}}`)) {
		t.Fatalf("expected evaluation_methods terms filter in %s", evalBody)
	}
}

func TestPublicSearchZeroAuthorizedHitsSuppressesTotalHitsAndFacets(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-mask-"+generation, "mq-public-mask-current"
	activation := generation + ":1795068000000"
	ref := api.PublicRef{Kind: api.PublicNotice, Domain: "procurement", ID: "ntc_01TEST00000000000000000001", Version: "1"}
	var returnDocs, authorizeDocs bool

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "pit-mask-1"})
		case "/_search/point_in_time":
			putPublicJSON(t, w, map[string]any{"succeeded": true})
		case "/_search", "/" + physical + "/_search":
			hits := []map[string]any{}
			if returnDocs {
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": ref},
					"sort":    []any{20261201, 2, 1795068000000, publicKey(ref)},
				})
			}
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"hits":  hits,
					"total": map[string]any{"value": 937, "relation": "eq"},
				},
				"aggregations": map[string]any{
					"regions": map[string]any{
						"buckets": []map[string]any{{"key": "330100", "doc_count": 937}},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "mask", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(ctx context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		if !authorizeDocs {
			return []api.PublicHit{}, nil
		}
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r, Excerpt: "ok"})
		}
		return out, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(t.Context(), publicUser())
	req := api.PublicSearchRequest{PageSize: 10, Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice}}

	// 1. Authorized hits preserve real OpenSearch totals & facets.
	returnDocs, authorizeDocs = true, true
	okPage, err := searcher.Search(ctx, req)
	if err != nil || len(okPage.Hits) != 1 || okPage.TotalHits == nil || *okPage.TotalHits != 937 || okPage.TotalRelation != "eq" ||
		okPage.Facets == nil || len(okPage.Facets.Regions) != 1 || okPage.Facets.Regions[0].Value != "330100" {
		t.Fatalf("authorized page mismatch: %+v err=%v", okPage, err)
	}

	// 2. Non-empty candidates withheld by authority must zero total_hits and strip facets.
	returnDocs, authorizeDocs = true, false
	maskedPage, err := searcher.Search(ctx, req)
	if err != nil || len(maskedPage.Hits) != 0 || maskedPage.TotalHits == nil || *maskedPage.TotalHits != 0 ||
		maskedPage.TotalRelation != "eq" || maskedPage.Facets != nil {
		t.Fatalf("authority-withheld zero hits leaked total/facets: %+v err=%v", maskedPage, err)
	}

	// 3. Empty OpenSearch candidates must also zero total_hits and strip facets.
	returnDocs, authorizeDocs = false, false
	emptyPage, err := searcher.Search(ctx, req)
	if err != nil || len(emptyPage.Hits) != 0 || emptyPage.TotalHits == nil || *emptyPage.TotalHits != 0 ||
		emptyPage.TotalRelation != "eq" || emptyPage.Facets != nil {
		t.Fatalf("zero-candidate page leaked total/facets: %+v err=%v", emptyPage, err)
	}
}

func TestPublicSearchKeywordListsAndIntentRanking(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-kw-"+generation, "mq-public-kw-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01TEST00000000000000000011", Version: "1"}
	ref2 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01TEST00000000000000000012", Version: "1"}

	var capturedBodies [][]byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/" + alias + "/_alias/" + alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case "/" + physical + "/_search/point_in_time":
			putPublicJSON(t, w, map[string]string{"pit_id": "kw-pit-1"})
		case "/_search", "/" + physical + "/_search":
			raw, _ := io.ReadAll(r.Body)
			capturedBodies = append(capturedBodies, raw)
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"hits": []map[string]any{
						{"_source": map[string]any{"ref": ref1}, "sort": []any{12.5, publicKey(ref1)}},
						{"_source": map[string]any{"ref": ref2}, "sort": []any{9.25, publicKey(ref2)}},
					},
					"total": map[string]any{"value": 2, "relation": "eq"},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	index, err := NewPublicOpenSearch(srv.URL, "kw", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(index, publicAuthorityFunc(func(ctx context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r, Excerpt: "ok"})
		}
		return out, nil
	}), bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(t.Context(), publicUser())

	// 1. Validate keyword list clauses (exact .raw + phrase + title + must_not) and opportunity ranking + AnchoredAt stability.
	req := api.PublicSearchRequest{
		PageSize: 1,
		Sort:     api.PublicSortOpportunity,
		Query: api.PublicQuery{
			Kind:            api.PublicNotice,
			KeywordsAny:     []string{"磁共振", "MRI"},
			KeywordsAll:     []string{"医院"},
			TitleKeywords:   []string{"设备采购"},
			ExcludeKeywords: []string{"维保"},
		},
	}
	p1, err := searcher.Search(ctx, req)
	if err != nil || len(p1.Hits) != 1 || p1.NextCursor == "" {
		t.Fatalf("opportunity keyword search page 1 failed: page=%+v err=%v", p1, err)
	}
	oppBody := capturedBodies[0]
	for _, needle := range []string{
		`"function_score":`,
		`"boost_mode":"multiply"`,
		`"score_mode":"multiply"`,
		`"search_keywords.raw":{"boost":3.5,"case_insensitive":true,"value":"磁共振"}`,
		`"brands.raw":{"boost":3,"case_insensitive":true,"value":"MRI"}`,
		`"semantic_tags.raw":{"boost":2.5,"case_insensitive":true,"value":"磁共振"}`,
		`"identifiers":{"boost":4,"case_insensitive":true,"value":"磁共振"}`,
		`"type":"phrase"`,
		`"search_keywords^2.5"`,
		`"match_phrase":{"title":{"query":"设备采购"}}`,
		`"must_not":[`,
		`"effective_published_at":{"decay":0.5,"offset":"2d","origin":"`,
		`"exists":{"field":"effective_published_at"}`,
		`"scale":"10d"`,
		`"weight":0.3`,
		`"weight":1.35`,
		`"weight":0.55`,
		`"doc_obtain_end_at"`,
		`"weight":0.45`,
		`"sort":[{"_score":"desc"},{"key":"asc"}]`,
	} {
		if !bytes.Contains(oppBody, []byte(needle)) {
			t.Fatalf("opportunity DSL missing %s in %s", needle, oppBody)
		}
	}

	// Extract origin from page 1 and confirm page 2 cursor freezes the exact same AnchoredAt origin!
	extractOrigin := func(body []byte) string {
		marker := []byte(`"origin":"`)
		idx := bytes.Index(body, marker)
		if idx < 0 {
			return ""
		}
		rest := body[idx+len(marker):]
		end := bytes.IndexByte(rest, '"')
		if end < 0 {
			return ""
		}
		return string(rest[:end])
	}
	origin1 := extractOrigin(oppBody)
	if origin1 == "" {
		t.Fatalf("missing origin timestamp in %s", oppBody)
	}
	time.Sleep(1100 * time.Millisecond)
	req2 := req
	req2.Cursor = p1.NextCursor
	if _, err := searcher.Search(ctx, req2); err != nil {
		t.Fatalf("opportunity cursor page 2 failed: %v", err)
	}
	origin2 := extractOrigin(capturedBodies[1])
	if origin2 != origin1 {
		t.Fatalf("expected PIT cursor to freeze anchored_at origin (%s), got %s", origin1, origin2)
	}

	// 2. Verify research, urgent, high_value, and relevance ranking payloads.
	cases := []struct {
		sort    api.PublicSort
		needles []string
		absent  []string
	}{
		{
			sort: api.PublicSortResearch,
			needles: []string{
				`"function_score":`, `"effective_published_at":{"decay":0.85,"offset":"30d"`, `"scale":"180d"`,
				`"notice_type":["award","candidate","contract"]`, `"weight":2.5`,
				`"notice_type":["tender","amendment","intent"]`, `"weight":0.4`,
				`"exists":{"field":"candidates"}`, `"exists":{"field":"winners"}`, `"exists":{"field":"award_amount_cny"}`,
			},
		},
		{
			sort:    api.PublicSortUrgent,
			needles: []string{`"function_score":`, `"bid_submission_at":{"decay":0.5,"offset":"0s"`, `"weight":2`, `"weight":0.15`},
		},
		{
			sort:    api.PublicSortHighValue,
			needles: []string{`"bool":{`, `"sort":[{"effective_amount_cny":{"missing":"_last","order":"desc"}},{"key":"asc"}]`},
			absent:  []string{`"function_score":`},
		},
		{
			sort:    api.PublicSortRelevance,
			needles: []string{`"bool":{`},
			absent:  []string{`"function_score":`},
		},
	}
	for _, tc := range cases {
		beforeLen := len(capturedBodies)
		p, err := searcher.Search(ctx, api.PublicSearchRequest{
			PageSize: 2,
			Sort:     tc.sort,
			Query:    api.PublicQuery{Kind: api.PublicNotice, KeywordsAny: []string{"超声"}},
		})
		if err != nil || len(p.Hits) != 2 {
			t.Fatalf("sort %s failed: page=%+v err=%v", tc.sort, p, err)
		}
		dsl := capturedBodies[beforeLen]
		for _, needle := range tc.needles {
			if !bytes.Contains(dsl, []byte(needle)) {
				t.Fatalf("sort %s DSL missing %s in %s", tc.sort, needle, dsl)
			}
		}
		for _, abs := range tc.absent {
			if bytes.Contains(dsl, []byte(abs)) {
				t.Fatalf("sort %s DSL unexpectedly contained %s in %s", tc.sort, abs, dsl)
			}
		}
	}

	// 3. Reject empty keyword element and >32 keyword list items cleanly.
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		Query:    api.PublicQuery{KeywordsAny: []string{"超声", ""}},
	}); !errors.Is(err, api.ErrPublicRequest) {
		t.Fatalf("empty keyword element: want ErrPublicRequest, got %v", err)
	}
	tooMany := make([]string, 33)
	for i := range tooMany {
		tooMany[i] = "kw"
	}
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		Query:    api.PublicQuery{KeywordsAll: tooMany},
	}); !errors.Is(err, api.ErrPublicRequest) {
		t.Fatalf(">32 keyword items: want ErrPublicRequest, got %v", err)
	}

	// 4. Filter-only queries under function_score ranking modes inject match_all for non-zero base scores.
	for _, sortMode := range []api.PublicSort{
		api.PublicSortOpportunity,
		api.PublicSortResearch,
		api.PublicSortUrgent,
	} {
		beforeLen := len(capturedBodies)
		if _, err := searcher.Search(ctx, api.PublicSearchRequest{
			PageSize: 2,
			Sort:     sortMode,
			Query:    api.PublicQuery{Kind: api.PublicNotice, Category: "medical_equipment"},
		}); err != nil {
			t.Fatalf("filter-only sort %s failed: %v", sortMode, err)
		}
		dsl := capturedBodies[beforeLen]
		if !bytes.Contains(dsl, []byte(`"must":{"match_all":{}}`)) {
			t.Fatalf("filter-only sort %s missing match_all base clause in %s", sortMode, dsl)
		}
	}
	beforeHVProj := len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortHighValue,
		GroupBy:  api.PublicGroupByProject,
		Query:    api.PublicQuery{Kind: api.PublicNotice, Category: "medical_equipment"},
	}); err != nil {
		t.Fatalf("group_by=project high_value failed: %v", err)
	}
	if dsl := capturedBodies[beforeHVProj]; !bytes.Contains(dsl, []byte(`"sort":[{"project_effective_amount_cny":{"missing":"_last","order":"desc"}},{"key":"asc"}]`)) || bytes.Contains(dsl, []byte(`"function_score":`)) {
		t.Fatalf("expected group_by=project high_value monotonic project_effective_amount_cny sort, got %s", dsl)
	}
	beforeLen := len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortRelevance,
		Query:    api.PublicQuery{Kind: api.PublicNotice, Category: "medical_equipment"},
	}); err != nil {
		t.Fatalf("filter-only relevance failed: %v", err)
	}
	if dsl := capturedBodies[beforeLen]; bytes.Contains(dsl, []byte(`"function_score":`)) || bytes.Contains(dsl, []byte(`"match_all"`)) {
		t.Fatalf("filter-only relevance should not use function_score or match_all: %s", dsl)
	}
	beforeLen = len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortOpportunity,
		Query:    api.PublicQuery{Kind: api.PublicNotice, KeywordsAny: []string{"超声"}},
	}); err != nil {
		t.Fatalf("keyword opportunity failed: %v", err)
	}
	if dsl := capturedBodies[beforeLen]; bytes.Contains(dsl, []byte(`"match_all"`)) || !bytes.Contains(dsl, []byte(`"must":`)) {
		t.Fatalf("keyword query should preserve keyword must without match_all: %s", dsl)
	}

	// 5. Winner filter matches ONLY winners in OpenSearch DSL; Candidate filter matches ONLY candidates.
	beforeLen = len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortResearch,
		Query:    api.PublicQuery{Kind: api.PublicNotice, Winner: "山西一建集团有限公司"},
	}); err != nil {
		t.Fatalf("winner search failed: %v", err)
	}
	if dsl := capturedBodies[beforeLen]; !bytes.Contains(dsl, []byte(`"match_phrase":{"winners":"山西一建集团有限公司"}`)) ||
		bytes.Contains(dsl, []byte(`"candidates":`)) {
		t.Fatalf("winner search should match winners only without candidates clause: %s", dsl)
	}
	beforeLen = len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortResearch,
		Query:    api.PublicQuery{Kind: api.PublicNotice, Candidate: "某候选建工集团"},
	}); err != nil {
		t.Fatalf("candidate search failed: %v", err)
	}
	if dsl := capturedBodies[beforeLen]; !bytes.Contains(dsl, []byte(`"match_phrase":{"candidates":"某候选建工集团"}`)) ||
		bytes.Contains(dsl, []byte(`"winners":`)) {
		t.Fatalf("candidate search should match candidates only without winners clause: %s", dsl)
	}
	// WS-R32-1: Hikvision winner filter uses match_phrase and omits ambiguous 2-rune "海康" alias.
	beforeLen = len(capturedBodies)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 2,
		Sort:     api.PublicSortResearch,
		Query:    api.PublicQuery{Kind: api.PublicNotice, Winner: "海康威视"},
	}); err != nil {
		t.Fatalf("hikvision winner search failed: %v", err)
	}
	if dsl := capturedBodies[beforeLen]; !bytes.Contains(dsl, []byte(`"match_phrase":{"winners":"海康威视"}`)) ||
		bytes.Contains(dsl, []byte(`"match_phrase":{"winners":"海康"}`)) ||
		!bytes.Contains(dsl, []byte(`"match_phrase":{"winners":"杭州海康"}`)) {
		t.Fatalf("hikvision winner DSL must use match_phrase without bare 2-rune 海康: %s", dsl)
	}
	// Infix overlap in AliasPrefixExcludes (e.g. "海康" inside "上海康", "安恒" inside "西安恒").
	if got := AliasPrefixExcludes("海康", []string{"上海康厦", "望海康信", "中铁建工"}); !slices.Equal(got, []string{"上海康厦", "望海康信"}) {
		t.Fatalf("AliasPrefixExcludes infix = %v, want [上海康厦 望海康信]", got)
	}
}

func TestPublicSearchGroupByProjectCollapseAndPagination(t *testing.T) {
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
		Tenant:    "tenant-1",
		Cell:      "cell-1",
		Purpose:   "interactive",
	})
	docs := []publicDocument{
		{
			Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_1", Version: "1"},
			Key: "k1", ProjectID: "pp_1", ProjectGroupKey: "pp_1", ProjectStage: "awarded", Title: "Project 1 Award",
		},
		{
			Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_2", Version: "1"},
			Key: "k2", ProjectID: "pp_2", ProjectGroupKey: "pp_2", ProjectStage: "announced", Title: "Project 2 Tender",
		},
		{
			Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_3", Version: "1"},
			Key: "k3", ProjectGroupKey: "ntc_3", Title: "Standalone Notice 3",
		},
	}
	var searchRequests []map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias"):
			_, _ = w.Write([]byte(`{"mq-public-t-0123456789abcdef0123456789abcdef":{"aliases":{"mq-public-t-current":{"filter":{"match_all":{"_name":"0123456789abcdef0123456789abcdef:1700000000000"}}}}}}`))
		case r.Method == http.MethodPost && strings.Contains(r.URL.Path, "_search/point_in_time"):
			_, _ = w.Write([]byte(`{"pit_id":"pit-collapse-1","_shards":{"failed":0}}`))
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			var req map[string]any
			_ = json.NewDecoder(r.Body).Decode(&req)
			searchRequests = append(searchRequests, req)
			from := int(0)
			if v, ok := req["from"].(float64); ok {
				from = int(v)
			}
			hits := make([]map[string]any, 0)
			for i := from; i < len(docs); i++ {
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": docs[i].Ref},
					"sort":    []any{float64(10 - i), docs[i].Key},
				})
			}
			resp := map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 5, "relation": "eq"},
					"hits":  hits,
				},
			}
			if _, hasAggs := req["aggs"]; hasAggs {
				resp["aggregations"] = map[string]any{
					"project_stages": map[string]any{"buckets": []map[string]any{{"key": "awarded", "doc_count": 2}, {"key": "announced", "doc_count": 1}}},
					"project_groups": map[string]any{"value": len(docs)},
				}
			}
			_ = json.NewEncoder(w).Encode(resp)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	for i := range docs {
		docs[i].Key = publicKey(docs[i].Ref)
	}
	idx, err := NewPublicOpenSearch(srv.URL, "t", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(idx, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r, Title: r.ID})
		}
		return out, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}

	req1 := api.PublicSearchRequest{
		PageSize: 2,
		GroupBy:  api.PublicGroupByProject,
		Sort:     api.PublicSortRelevance,
		Query: api.PublicQuery{
			Domain:        "INF-PROC",
			ProjectID:     "pp_1",
			ProjectStage:  "awarded",
			ProjectStages: []string{"awarded", "announced"},
		},
	}
	page1, err := searcher.Search(ctx, req1)
	if err != nil {
		t.Fatalf("page1 Search failed: %v", err)
	}
	if len(page1.Hits) != 2 || page1.NextCursor == "" || page1.TotalHits == nil || *page1.TotalHits != 3 {
		t.Fatalf("unexpected page1: hits=%d total=%v next=%q", len(page1.Hits), page1.TotalHits, page1.NextCursor)
	}
	if page1.Facets == nil || len(page1.Facets.ProjectStages) != 2 || page1.Facets.ProjectStages[0].Value != "awarded" {
		t.Fatalf("unexpected project_stages facets: %+v", page1.Facets)
	}
	dsl1, _ := json.Marshal(searchRequests[0])
	if !bytes.Contains(dsl1, []byte(`"collapse":{"field":"project_group_key","inner_hits":{"_source":["ref"],"name":"cluster_rep","size":1,"sort":[{"is_cluster_rep":{"order":"desc"}},{"published_day_cst":{"missing":"_last","order":"desc"}}]}}`)) ||
		bytes.Contains(dsl1, []byte(`"search_after"`)) ||
		!bytes.Contains(dsl1, []byte(`"project_groups":{"cardinality":{"field":"project_group_key","precision_threshold":40000}}`)) ||
		!bytes.Contains(dsl1, []byte(`"project_id":"pp_1"`)) ||
		!bytes.Contains(dsl1, []byte(`"ref.kind":"notice"`)) {
		t.Fatalf("unexpected collapse DSL page1: %s", dsl1)
	}

	req2 := req1
	req2.Cursor = page1.NextCursor
	page2, err := searcher.Search(ctx, req2)
	if err != nil {
		t.Fatalf("page2 Search failed: %v", err)
	}
	if len(page2.Hits) != 1 || page2.Hits[0].Ref.ID != "ntc_3" || page2.NextCursor != "" {
		t.Fatalf("unexpected page2: %+v", page2)
	}
	if page2.TotalHits == nil || *page2.TotalHits != *page1.TotalHits || page2.TotalRelation != page1.TotalRelation {
		t.Fatalf("expected page2 collapse search to preserve TotalHits=%d TotalRelation=%q, got %v %q", *page1.TotalHits, page1.TotalRelation, page2.TotalHits, page2.TotalRelation)
	}
	dsl2, _ := json.Marshal(searchRequests[1])
	if !bytes.Contains(dsl2, []byte(`"from":2`)) || bytes.Contains(dsl2, []byte(`"search_after"`)) {
		t.Fatalf("unexpected collapse DSL page2: %s", dsl2)
	}

	// Changing group_by invalidates cursor binding.
	reqBad := req2
	reqBad.GroupBy = ""
	if _, err := searcher.Search(ctx, reqBad); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("expected ErrPublicCursor on group_by change, got %v", err)
	}
	// Reject group_by=project with non-notice kind.
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 5,
		GroupBy:  api.PublicGroupByProject,
		Query:    api.PublicQuery{Kind: api.PublicChunk},
	}); !errors.Is(err, api.ErrPublicRequest) {
		t.Fatalf("expected ErrPublicRequest for group_by=project with kind=chunk, got %v", err)
	}

	// Offset advance across authority-withheld candidates (deny ntc_1, return ntc_2 on page 1 -> offset=2, then ntc_3 on page 2).
	withholdingSearcher, err := NewPublicSearcher(idx, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			if r.ID == "ntc_1" {
				continue
			}
			out = append(out, api.PublicHit{Ref: r, Title: r.ID})
		}
		return out, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	wp1, err := withholdingSearcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 1,
		GroupBy:  api.PublicGroupByProject,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
	})
	if err != nil || len(wp1.Hits) != 1 || wp1.Hits[0].Ref.ID != "ntc_2" || wp1.NextCursor == "" {
		t.Fatalf("expected wp1=[ntc_2] with cursor, got %+v err=%v", wp1, err)
	}
	wp2, err := withholdingSearcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 1,
		GroupBy:  api.PublicGroupByProject,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
		Cursor:   wp1.NextCursor,
	})
	if err != nil || len(wp2.Hits) != 1 || wp2.Hits[0].Ref.ID != "ntc_3" || wp2.NextCursor != "" {
		t.Fatalf("expected wp2=[ntc_3] with empty cursor, got %+v err=%v", wp2, err)
	}

	// maxCollapseWindow (10000) cap stops pagination cleanly at offset >= 10000.
	ps := searcher.(*publicSearcher)
	reqCap := api.PublicSearchRequest{PageSize: 2, GroupBy: api.PublicGroupByProject, Sort: api.PublicSortRelevance, Query: api.PublicQuery{Domain: "INF-PROC"}}
	scope, _ := reqctx.From(ctx)
	capBind, _ := json.Marshal(struct {
		Query             api.PublicQuery
		Sort              api.PublicSort
		GroupBy           api.PublicGroupBy
		DefaultNoticeKind bool
		Size              int
		Scope             reqctx.Context
	}{reqCap.Query, api.PublicSortRelevance, reqCap.GroupBy, shouldDefaultNoticeKind(reqCap.Query, reqCap.GroupBy, reqCap.GroupBy), reqCap.PageSize, scope})
	capCursor, err := ps.encode(publicPageToken{
		BoundTo:    sha256.Sum256(capBind),
		Generation: "0123456789abcdef0123456789abcdef",
		Activation: "0123456789abcdef0123456789abcdef:1700000000000",
		Expires:    time.Now().Add(time.Minute),
		PIT:        "pit-collapse-1",
		Offset:     9998,
	})
	if err != nil {
		t.Fatal(err)
	}
	capIdxSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias") {
			_, _ = w.Write([]byte(`{"mq-public-t-0123456789abcdef0123456789abcdef":{"aliases":{"mq-public-t-current":{"filter":{"match_all":{"_name":"0123456789abcdef0123456789abcdef:1700000000000"}}}}}}`))
			return
		}
		if r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")) {
			var req map[string]any
			_ = json.NewDecoder(r.Body).Decode(&req)
			if int(req["size"].(float64)) != 2 || int(req["from"].(float64)) != 9998 {
				http.Error(w, "unexpected window", http.StatusBadRequest)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 10050, "relation": "gte"},
					"hits": []map[string]any{
						{"_source": map[string]any{"ref": docs[0].Ref}, "sort": []any{float64(2), docs[0].Key}},
						{"_source": map[string]any{"ref": docs[1].Ref}, "sort": []any{float64(1), docs[1].Key}},
					},
				},
			})
			return
		}
		http.NotFound(w, r)
	}))
	defer capIdxSrv.Close()
	capIdx, _ := NewPublicOpenSearch(capIdxSrv.URL, "t", capIdxSrv.Client())
	capSearcher, _ := NewPublicSearcher(capIdx, ps.authority, bytes.Repeat([]byte{9}, 32))
	reqCap.Cursor = capCursor
	capPage, err := capSearcher.Search(ctx, reqCap)
	if err != nil || len(capPage.Hits) != 2 || capPage.NextCursor != "" {
		t.Fatalf("expected maxCollapseWindow cap page without NextCursor, got %+v err=%v", capPage, err)
	}
}

type scopedPublicAuthority struct {
	publicAuthorityFunc
	allowed func(context.Context) ([]string, error)
}

func (s scopedPublicAuthority) AllowedPublicSources(ctx context.Context) ([]string, error) {
	return s.allowed(ctx)
}

func TestPublicSearchSourceScopeAndExcludeProjectStagesDSL(t *testing.T) {
	dslAllow := buildPublicBoolQuery(api.PublicQuery{
		Domain:               "INF-PROC",
		ExcludeProjectStages: []string{"awarded", "contracted"},
	}, true, []string{"src-a", "src-b"})
	rawAllow, _ := json.Marshal(dslAllow)
	if !bytes.Contains(rawAllow, []byte(`"terms":{"source_ids":["src-a","src-b"]}`)) {
		t.Fatalf("expected source_ids terms filter in DSL: %s", rawAllow)
	}
	if !bytes.Contains(rawAllow, []byte(`{"terms":{"project_stage":["awarded","contracted"]}}`)) ||
		!bytes.Contains(rawAllow, []byte(`{"term":{"is_content_dup":true}}`)) {
		t.Fatalf("expected exclude_project_stages and is_content_dup in must_not DSL: %s", rawAllow)
	}
	if !bytes.Contains(rawAllow, []byte(`"term":{"ref.kind":"notice"}`)) {
		t.Fatalf("expected ref.kind=notice restriction when exclude_project_stages set: %s", rawAllow)
	}

	dslEmpty := buildPublicBoolQuery(api.PublicQuery{Domain: "INF-PROC"}, true, []string{})
	rawEmpty, _ := json.Marshal(dslEmpty)
	if !bytes.Contains(rawEmpty, []byte(`{"match_none":{}}`)) {
		t.Fatalf("expected match_none fail-closed filter when allowedSources is empty: %s", rawEmpty)
	}

	var capturedBodies []string
	idxSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias"):
			_, _ = w.Write([]byte(`{"mq-public-t-0123456789abcdef0123456789abcdef":{"aliases":{"mq-public-t-current":{"filter":{"match_all":{"_name":"0123456789abcdef0123456789abcdef:1700000000000"}}}}}}`))
		case strings.Contains(r.URL.Path, "_search/point_in_time"):
			_, _ = w.Write([]byte(`{"pit_id":"pit-scope-1","_shards":{"failed":0}}`))
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			raw, _ := io.ReadAll(r.Body)
			capturedBodies = append(capturedBodies, string(raw))
			_, _ = w.Write([]byte(`{"_shards":{"failed":0},"hits":{"total":{"value":0,"relation":"eq"},"hits":[]}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer idxSrv.Close()
	idx, err := NewPublicOpenSearch(idxSrv.URL, "t", idxSrv.Client())
	if err != nil {
		t.Fatal(err)
	}
	scopeMode := "empty"
	searcher, err := NewPublicSearcher(idx, scopedPublicAuthority{
		publicAuthorityFunc: func(context.Context, api.PublicQuery, []api.PublicRef) ([]api.PublicHit, error) {
			return nil, nil
		},
		allowed: func(context.Context) ([]string, error) {
			switch scopeMode {
			case "deny":
				return nil, api.ErrPublicDenied
			case "empty":
				return nil, nil // must normalize to []string{} -> match_none
			default:
				return []string{"anhui"}, nil
			}
		},
	}, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
		Tenant:    "t1",
		Cell:      "c1",
		Purpose:   "interactive",
	})
	page, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 5,
		Query:    api.PublicQuery{Domain: "INF-PROC", ExcludeProjectStages: []string{" terminated ", "failed"}},
	})
	if err != nil || len(page.Hits) != 0 {
		t.Fatalf("empty source scope Search unexpected: page=%+v err=%v", page, err)
	}
	if !strings.Contains(capturedBodies[0], `"match_none"`) ||
		!strings.Contains(capturedBodies[0], `"project_stage":["terminated","failed"]`) {
		t.Fatalf("expected match_none and trimmed exclude_project_stages in query: %s", capturedBodies[0])
	}
	scopeMode = "deny"
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 5}); !errors.Is(err, api.ErrPublicDenied) {
		t.Fatalf("expected ErrPublicDenied from AllowedPublicSources, got %v", err)
	}

	// Wave 3.5: Kind=PublicFact must include painless subset filter for multi-source defense,
	// whereas notice-scoped queries omit it.
	dslFact, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicFact, Domain: "INF-PROC"}, false, []string{"src-a"}))
	if !bytes.Contains(dslFact, []byte(`"lang":"painless"`)) || !bytes.Contains(dslFact, []byte(`doc['source_ids']`)) {
		t.Fatalf("expected painless source_ids subset filter for Kind=PublicFact: %s", dslFact)
	}
	dslNoticeOnly, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicNotice, Domain: "INF-PROC"}, false, []string{"src-a"}))
	if bytes.Contains(dslNoticeOnly, []byte(`painless`)) {
		t.Fatalf("notice-only query should not include multi-source script filter: %s", dslNoticeOnly)
	}
}

func TestPublicSearchStripsUnverifiedTotalsWhenPartialCandidatesWithheld(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-part-"+generation, "mq-public-part-current"
	activation := generation + ":1795068000000"
	refOK := api.PublicRef{Kind: api.PublicFact, Domain: "INF-PROC", ID: "pp_01TEST00000000000000000001", Version: "1"}
	refDenied := api.PublicRef{Kind: api.PublicFact, Domain: "INF-PROC", ID: "pp_01TEST00000000000000000002", Version: "1"}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias"):
			_ = json.NewEncoder(w).Encode(map[string]any{physical: map[string]any{"aliases": map[string]any{alias: map[string]any{"filter": map[string]any{"match_all": map[string]any{"_name": activation}}}}}})
		case strings.Contains(r.URL.Path, "_search/point_in_time"):
			_ = json.NewEncoder(w).Encode(map[string]any{"pit_id": "pit-part-1", "_shards": map[string]any{"failed": 0}})
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			_ = json.NewEncoder(w).Encode(map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 99, "relation": "eq"},
					"hits": []any{
						map[string]any{"_source": map[string]any{"ref": refOK}, "sort": []any{1.0, publicKey(refOK)}},
						map[string]any{"_source": map[string]any{"ref": refDenied}, "sort": []any{0.9, publicKey(refDenied)}},
					},
				},
				"aggregations": map[string]any{"regions": map[string]any{"buckets": []any{map[string]any{"key": "330100", "doc_count": 99}}}},
			})
		}
	}))
	defer srv.Close()
	idx, err := NewPublicOpenSearch(srv.URL, "part", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(idx, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		var out []api.PublicHit
		for _, r := range refs {
			if r.ID == refOK.ID {
				out = append(out, api.PublicHit{Ref: r})
			}
		}
		return out, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Principal: reqctx.Principal{ID: "u1", Kind: "user"}, Tenant: "t1", Cell: "c1", Purpose: "interactive"})
	page, err := searcher.Search(ctx, api.PublicSearchRequest{PageSize: 5, Query: api.PublicQuery{Kind: api.PublicFact}})
	if err != nil || len(page.Hits) != 1 || page.Facets != nil || page.TotalHits != nil {
		t.Fatalf("expected unverified facets and total_hits stripped on partial withhold, got %+v err=%v", page, err)
	}
}

func TestPublicSearchRequirementMatchPhrase(t *testing.T) {
	dsl, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Requirement: "一级建造师 建筑工程"}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	for _, needle := range []string{
		`"match_phrase":{"requirements":"一级建造师"}`,
		`"match_phrase":{"requirements":"建筑工程"}`,
	} {
		if !bytes.Contains(dsl, []byte(needle)) {
			t.Fatalf("expected requirement match_phrase %s in %s", needle, dsl)
		}
	}
	if bytes.Contains(dsl, []byte(`"operator":"and"`)) {
		t.Fatalf("requirement query must not use operator:and bigram match: %s", dsl)
	}
}

func TestWave8AExcludeCategoriesDSLTrimAndValidation(t *testing.T) {
	q := trimPublicQuery(api.PublicQuery{
		Domain:            "INF-PROC",
		Categories:        []string{"it_software"},
		ExcludeCategories: []string{" medical_equipment ", "property_service"},
	})
	if !slices.Equal(q.ExcludeCategories, []string{"medical_equipment", "property_service"}) {
		t.Fatalf("expected trimmed ExcludeCategories, got %+v", q.ExcludeCategories)
	}
	dsl, err := json.Marshal(buildPublicBoolQuery(q, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dsl), `"terms":{"categories":["medical_equipment","property_service"]}`) ||
		!strings.Contains(string(dsl), `"ref.kind":"notice"`) {
		t.Fatalf("expected exclude_categories must_not terms clause and notice kind guard in DSL: %s", dsl)
	}
	// Analytics uses buildPublicBoolQuery underneath and therefore enforces exclude_categories as well.
	if validPublicQueryFilters(api.PublicQuery{ExcludeCategories: []string{"   "}}) {
		t.Fatalf("expected empty item in ExcludeCategories to fail validPublicQueryFilters")
	}

	// Wave 9A: sme_reserved filter semantics (true -> term sme_reserved=true, false -> must_not term sme_reserved=true, both set ref.kind=notice).
	smeTrue, smeFalse := true, false
	dslTrue, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{SMEReserved: &smeTrue}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dslTrue), `"term":{"sme_reserved":true}`) ||
		!strings.Contains(string(dslTrue), `"ref.kind":"notice"`) {
		t.Fatalf("expected sme_reserved=true term filter + notice kind guard, got %s", dslTrue)
	}
	dslFalse, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{SMEReserved: &smeFalse}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dslFalse), `"term":{"sme_reserved":false}`) ||
		!strings.Contains(string(dslFalse), `"ref.kind":"notice"`) {
		t.Fatalf("expected strict sme_reserved=false term filter + notice kind guard, got %s", dslFalse)
	}
	dslExclSME, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{ExcludeSMEReserved: &smeTrue}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dslExclSME), `{"term":{"sme_reserved":true}}`) ||
		!strings.Contains(string(dslExclSME), `{"term":{"is_content_dup":true}}`) ||
		!strings.Contains(string(dslExclSME), `"ref.kind":"notice"`) {
		t.Fatalf("expected exclude_sme_reserved=true must_not filter + is_content_dup + notice kind guard, got %s", dslExclSME)
	}
	dslFactSME, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicFact, SMEReserved: &smeFalse}, false, []string{"src-a"}))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dslFactSME), `"ref.kind":"fact"`) || !strings.Contains(string(dslFactSME), `"lang":"painless"`) {
		t.Fatalf("expected explicit kind=fact with sme_reserved=false to preserve multi-source painless guard, got %s", dslFactSME)
	}

	for _, orQuery := range []string{"CT OR 核磁", "CT | 核磁"} {
		dslOR, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicFact, Text: orQuery}, false, []string{"src-a"}))
		if err != nil {
			t.Fatal(err)
		}
		raw := string(dslOR)
		if !strings.Contains(raw, `"minimum_should_match":1`) || !strings.Contains(raw, `"CT"`) || !strings.Contains(raw, `"核磁"`) {
			t.Fatalf("expected OR bool.should DSL for %q, got %s", orQuery, raw)
		}
	}
	dslMultiTokenOR, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicFact, Text: "华为 交换机 OR 锐捷 交换机"}, false, []string{"src-a"}))
	if err != nil {
		t.Fatal(err)
	}
	rawMulti := string(dslMultiTokenOR)
	if !strings.Contains(rawMulti, `"minimum_should_match":1`) || !strings.Contains(rawMulti, `"query":"华为"`) || !strings.Contains(rawMulti, `"query":"锐捷"`) || !strings.Contains(rawMulti, `"query":"交换机"`) {
		t.Fatalf("expected multi-token OR bool.should AST DSL, got %s", rawMulti)
	}

	// Commit 2B: bidirectional Brand & Org alias expansion, Tier C item_specs fallback,
	// Tier A non-item_specs precision, and NO expansion on NOT / ExcludeKeywords / short ASCII aliases.
	dslBrandExp, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicNotice, Brand: "Mindray"}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	rawBrandExp := string(dslBrandExp)
	if !strings.Contains(rawBrandExp, `"brands.raw":{"case_insensitive":true,"value":"迈瑞"}`) || !strings.Contains(rawBrandExp, `"brands.raw":{"case_insensitive":true,"value":"Mindray"}`) {
		t.Fatalf("expected Mindray brand query to expand canonically to exact brands.raw clauses, got %s", rawBrandExp)
	}
	dslKylinBrand, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicNotice, Brand: "麒麟"}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(dslKylinBrand), `"item_specs"`) {
		t.Fatalf("expected Tier A brand query 麒麟 not to match unfielded item_specs, got %s", dslKylinBrand)
	}
	dslTierCBrand, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicNotice, Brand: "新锐科技牌未知品牌X"}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dslTierCBrand), `"item_specs":{"query":"新锐科技牌未知品牌X"}`) {
		t.Fatalf("expected Tier C brand query to include item_specs fallback, got %s", dslTierCBrand)
	}
	dslBuyerWinner, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{
		Kind: api.PublicNotice, Buyer: "中建三局", Winner: "安医一附院",
	}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	rawBW := string(dslBuyerWinner)
	if !strings.Contains(rawBW, `"中国建筑第三工程局有限公司"`) || !strings.Contains(rawBW, `"安徽医科大学第一附属医院"`) {
		t.Fatalf("expected buyer/winner org alias expansion, got %s", rawBW)
	}
	// Exact legal entity names must NOT expand downward to short bare roots that match subsidiaries.
	fullAliases, _ := ExpandOrgFilterQuery("中国建筑第八工程局有限公司")
	for _, a := range fullAliases {
		if a == "中建八局" {
			t.Fatalf("full legal entity name must not expand to short root 中建八局, got %v", fullAliases)
		}
	}
	shortAliases, _ := ExpandOrgFilterQuery("中建八局")
	if len(shortAliases) < 2 {
		t.Fatalf("short org alias 中建八局 should still expand upward, got %v", shortAliases)
	}
	dslTextExpand, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{
		Kind:            api.PublicNotice,
		Text:            `通用电气 NOT Mindray`,
		ExcludeKeywords: []string{"迈瑞医疗"},
	}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	rawTextExp := string(dslTextExpand)
	if !strings.Contains(rawTextExp, `"GE医疗"`) || !strings.Contains(rawTextExp, `"brands.raw":{"case_insensitive":true,"value":"GE"}`) {
		t.Fatalf("expected positive 通用电气 text query to expand GE医疗 + exact brands.raw GE, got %s", rawTextExp)
	}
	if strings.Contains(rawTextExp, `"query":"GE"`) {
		t.Fatalf("expected ambiguous short ASCII alias GE excluded from unfielded multi_match text expansion, got %s", rawTextExp)
	}
	var parsedTextExp map[string]any
	if err := json.Unmarshal(dslTextExpand, &parsedTextExp); err != nil {
		t.Fatal(err)
	}
	mustObj, _ := parsedTextExp["must"].(map[string]any)
	mustBool, _ := mustObj["bool"].(map[string]any)
	textMustNot, _ := mustBool["must_not"].([]any)
	topMustNot, _ := parsedTextExp["must_not"].([]any)
	if len(textMustNot) != 1 || len(topMustNot) != 2 {
		t.Fatalf("expected 1 NOT clause in must.bool.must_not and 2 clauses (is_content_dup + ExcludeKeywords) in top-level must_not, got (%d, %d): %s", len(textMustNot), len(topMustNot), rawTextExp)
	}
	notMindrayJSON, _ := json.Marshal(textMustNot[0])
	if strings.Contains(string(notMindrayJSON), `"迈瑞"`) || !strings.Contains(string(notMindrayJSON), `"Mindray"`) {
		t.Fatalf("expected NOT Mindray must_not clause to stay unexpanded, got %s", notMindrayJSON)
	}
	exclJSON, _ := json.Marshal(topMustNot)
	if !strings.Contains(string(exclJSON), `"is_content_dup":true`) || strings.Contains(string(exclJSON), `"Mindray"`) || strings.Contains(string(exclJSON), `"value":"迈瑞"`) || !strings.Contains(string(exclJSON), `"迈瑞医疗"`) {
		t.Fatalf("expected top must_not to contain is_content_dup and unexpanded ExcludeKeywords 迈瑞医疗, got %s", exclJSON)
	}
	// Extra isolated check: NOT Mindray alone must not contain any 迈瑞 token anywhere in the DSL.
	dslNotOnly, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{
		Kind: api.PublicNotice,
		Text: `通用电气 NOT Mindray`,
	}, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(dslNotOnly), `"迈瑞"`) {
		t.Fatalf("expected NOT Mindray never to expand 迈瑞 anywhere in DSL, got %s", dslNotOnly)
	}

	// Wave 15H: Tier-A brand filter uses exact keyword matching on brands.raw to block CJK bigram collisions (大金 vs 人大金仓, 富士 vs 富士施乐).
	for _, brand := range []string{"大金", "富士"} {
		dslExact, err := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Kind: api.PublicNotice, Brand: brand}, false, nil))
		if err != nil {
			t.Fatal(err)
		}
		rawExact := string(dslExact)
		wantTerm := `"brands.raw":{"case_insensitive":true,"value":"` + brand + `"}`
		if !strings.Contains(rawExact, wantTerm) {
			t.Fatalf("expected %s brand query to include %s, got %s", brand, wantTerm, rawExact)
		}
		if strings.Contains(rawExact, `"match":{"brands":`) || strings.Contains(rawExact, `"item_specs"`) {
			t.Fatalf("expected Tier-A brand query %s not to use analyzed brands or item_specs fallback, got %s", brand, rawExact)
		}
	}
}

func TestCommit3BGroupByNoneAndCollapsedProjectCountFacets(t *testing.T) {
	generation := randomPublicID()
	physical, alias := "mq-public-c3b-"+generation, "mq-public-c3b-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01TEST00000000000000000001", Version: "1"}
	var capturedBodies []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias"):
			_ = json.NewEncoder(w).Encode(map[string]any{physical: map[string]any{"aliases": map[string]any{alias: map[string]any{"filter": map[string]any{"match_all": map[string]any{"_name": activation}}}}}})
		case strings.Contains(r.URL.Path, "_search/point_in_time"):
			_ = json.NewEncoder(w).Encode(map[string]any{"pit_id": "pit-c3b-1", "_shards": map[string]any{"failed": 0}})
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			raw, _ := io.ReadAll(r.Body)
			capturedBodies = append(capturedBodies, string(raw))
			_ = json.NewEncoder(w).Encode(map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 1, "relation": "eq"},
					"hits": []any{
						map[string]any{"_source": map[string]any{"ref": ref1}, "sort": []any{1.0, publicKey(ref1)}},
					},
				},
				"aggregations": map[string]any{
					"project_groups": map[string]any{"value": 1},
					"regions": map[string]any{"buckets": []any{
						map[string]any{"key": "340100", "doc_count": 7, "project_count": map[string]any{"value": 2}},
					}},
				},
			})
		}
	}))
	defer srv.Close()
	idx, err := NewPublicOpenSearch(srv.URL, "c3b", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcher, err := NewPublicSearcher(idx, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	}), bytes.Repeat([]byte{4}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Principal: reqctx.Principal{ID: "u1", Kind: "user"}, Tenant: "t1", Cell: "c1", Purpose: "interactive"})

	// 1. Project collapse uses project_count cardinality for facet buckets.
	projPage, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		GroupBy:  api.PublicGroupByProject,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
	})
	if err != nil || projPage.Facets == nil || len(projPage.Facets.Regions) != 1 || projPage.Facets.Regions[0].Count != 2 {
		t.Fatalf("expected project_count=2 on collapsed facet, got %+v err=%v", projPage.Facets, err)
	}
	for _, want := range []string{
		`"notice_types":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":40000}}}`,
		`"procurement_categories":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":40000}}}`,
		`"project_stages":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":40000}}}`,
		`"categories":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":20000}}}`,
		`"regions":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":12000}}}`,
		`"semantic_tags":{"aggs":{"project_count":{"cardinality":{"field":"project_group_key","precision_threshold":6000}}}`,
		`"collect_mode":"breadth_first"`,
	} {
		if !strings.Contains(capturedBodies[0], want) {
			t.Fatalf("expected collapsed facet DSL %s in: %s", want, capturedBodies[0])
		}
	}

	// 2. Explicit group_by='none' uncollapsed search omits collapse and uses doc_count.
	nonePage, err := searcher.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		GroupBy:  api.PublicGroupByNone,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
	})
	if err != nil || nonePage.Facets == nil || nonePage.Facets.Regions[0].Count != 7 {
		t.Fatalf("expected raw doc_count=7 for group_by='none', got %+v err=%v", nonePage.Facets, err)
	}
	if strings.Contains(capturedBodies[1], `"collapse"`) {
		t.Fatalf("expected group_by='none' to omit collapse: %s", capturedBodies[1])
	}
}

func TestWave16DPITRefreshAndCursorSlide(t *testing.T) {
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u_w16d", Kind: "user"},
		Tenant:    "tenant-w16d",
		Cell:      "cell-1",
		Purpose:   "interactive",
	})
	docs := []publicDocument{
		{Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_1", Version: "1"}, ProjectGroupKey: "pp_1", Title: "P1"},
		{Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_2", Version: "1"}, ProjectGroupKey: "pp_2", Title: "P2"},
		{Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_3", Version: "1"}, ProjectGroupKey: "pp_3", Title: "P3"},
		{Ref: api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_4", Version: "1"}, ProjectGroupKey: "pp_4", Title: "P4"},
	}
	for i := range docs {
		docs[i].Key = publicKey(docs[i].Ref)
	}
	var pitSeq atomic.Int64
	var expireOldPIT atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "_alias"):
			_, _ = w.Write([]byte(`{"mq-public-t-0123456789abcdef0123456789abcdef":{"aliases":{"mq-public-t-current":{"filter":{"match_all":{"_name":"0123456789abcdef0123456789abcdef:1700000000000"}}}}}}`))
		case r.Method == http.MethodPost && strings.Contains(r.URL.Path, "_search/point_in_time"):
			n := pitSeq.Add(1)
			if n == 1 {
				_, _ = w.Write([]byte(`{"pit_id":"pit-old-1","_shards":{"failed":0}}`))
			} else {
				_, _ = w.Write([]byte(`{"pit_id":"pit-fresh-2","_shards":{"failed":0}}`))
			}
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			var req struct {
				From int `json:"from"`
				PIT  struct {
					ID string `json:"id"`
				} `json:"pit"`
				Aggs map[string]any `json:"aggs"`
			}
			_ = json.NewDecoder(r.Body).Decode(&req)
			if expireOldPIT.Load() && req.PIT.ID == "pit-old-1" {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			hits := make([]map[string]any, 0)
			for i := req.From; i < len(docs); i++ {
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": docs[i].Ref},
					"sort":    []any{float64(10 - i), docs[i].Key},
				})
			}
			resp := map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 4, "relation": "eq"},
					"hits":  hits,
				},
			}
			if len(req.Aggs) > 0 {
				resp["aggregations"] = map[string]any{
					"project_groups": map[string]any{"value": 4},
				}
			}
			_ = json.NewEncoder(w).Encode(resp)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "t", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	searcherIface, err := NewPublicSearcher(idx, publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r, Title: r.ID})
		}
		return out, nil
	}), bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ps := searcherIface.(*publicSearcher)
	req1 := api.PublicSearchRequest{
		PageSize: 1,
		GroupBy:  api.PublicGroupByProject,
		Sort:     api.PublicSortRelevance,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
	}
	page1, err := searcherIface.Search(ctx, req1)
	if err != nil || page1.NextCursor == "" || page1.TotalHits == nil || *page1.TotalHits != 4 {
		t.Fatalf("page1 failed: %+v err=%v", page1, err)
	}
	tok1, err := ps.decode(page1.NextCursor)
	if err != nil || tok1.PIT != "" {
		t.Fatalf("expected empty PIT in cursorless page1 token (lazy PIT), got %+v err=%v", tok1, err)
	}

	time.Sleep(15 * time.Millisecond)
	req2 := req1
	req2.Cursor = page1.NextCursor
	page2, err := searcherIface.Search(ctx, req2)
	if err != nil || len(page2.Hits) != 1 || page2.Hits[0].Ref.ID != "ntc_2" || page2.NextCursor == "" {
		t.Fatalf("page2 lazy PIT open failed: %+v err=%v", page2, err)
	}
	tok2, err := ps.decode(page2.NextCursor)
	if err != nil || tok2.PIT != "pit-old-1" {
		t.Fatalf("expected pit-old-1 in page2 token, got %+v err=%v", tok2, err)
	}
	if !tok2.Expires.After(tok1.Expires) {
		t.Fatalf("expected sliding cursor expiry (%v > %v)", tok2.Expires, tok1.Expires)
	}

	time.Sleep(15 * time.Millisecond)
	expireOldPIT.Store(true)
	req3 := req1
	req3.Cursor = page2.NextCursor
	page3, err := searcherIface.Search(ctx, req3)
	if err != nil || len(page3.Hits) != 1 || page3.Hits[0].Ref.ID != "ntc_3" || page3.NextCursor == "" {
		t.Fatalf("page3 PIT transparent refresh failed: %+v err=%v", page3, err)
	}
	if page3.TotalHits == nil || *page3.TotalHits != 4 || page3.TotalRelation != "eq" {
		t.Fatalf("expected preserved page3 TotalHits=4 eq, got %v %q", page3.TotalHits, page3.TotalRelation)
	}
	tok3, err := ps.decode(page3.NextCursor)
	if err != nil || tok3.PIT != "pit-fresh-2" {
		t.Fatalf("expected refreshed pit-fresh-2 in page3 token, got %+v err=%v", tok3, err)
	}
	if !tok3.Expires.After(tok2.Expires) {
		t.Fatalf("expected sliding cursor expiry (%v > %v)", tok3.Expires, tok2.Expires)
	}
}

func TestWave17AExcludeMethodsDSLTrimAndValidation(t *testing.T) {
	q := trimPublicQuery(api.PublicQuery{
		Domain:         "INF-PROC",
		ExcludeMethods: []string{" e_mall ", "direct"},
	})
	if !slices.Equal(q.ExcludeMethods, []string{"e_mall", "direct"}) {
		t.Fatalf("expected trimmed ExcludeMethods, got %+v", q.ExcludeMethods)
	}
	dsl, err := json.Marshal(buildPublicBoolQuery(q, false, nil))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(dsl), `"terms":{"method":["e_mall","direct"]}`) ||
		!strings.Contains(string(dsl), `"ref.kind":"notice"`) {
		t.Fatalf("expected exclude_methods must_not terms clause and notice kind guard in DSL: %s", dsl)
	}
	if validPublicQueryFilters(api.PublicQuery{ExcludeMethods: []string{"   "}}) {
		t.Fatalf("expected empty item in ExcludeMethods to fail validPublicQueryFilters")
	}
}

type detailedAuthorityFunc func(context.Context, api.PublicQuery, []api.PublicRef) (api.PublicSearchAuthBatch, error)

func (f detailedAuthorityFunc) AuthorizePublicSearch(ctx context.Context, query api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
	b, err := f(ctx, query, refs)
	if err != nil {
		return nil, err
	}
	return b.Hits, nil
}

func (f detailedAuthorityFunc) AuthorizePublicSearchDetailed(ctx context.Context, query api.PublicQuery, refs []api.PublicRef) (api.PublicSearchAuthBatch, error) {
	return f(ctx, query, refs)
}

func TestWave18A6cTotalHitsPreservedOnFilterDriftAndWipedOnRightsDenial(t *testing.T) {
	ctx := reqctx.With(context.Background(), publicUser())
	generation := randomPublicID()
	physical, alias := "mq-public-w18c-"+generation, "mq-public-w18c-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_1", Version: "1"}
	ref2 := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_2", Version: "1"}
	pit := "pit-w18a"

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/"+alias+"/_alias/"+alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case r.Method == http.MethodPost && r.URL.Path == "/"+physical+"/_search/point_in_time":
			putPublicJSON(t, w, map[string]any{"pit_id": pit, "_shards": map[string]any{"failed": 0}})
		case r.Method == http.MethodPost && (r.URL.Path == "/_search" || strings.HasSuffix(r.URL.Path, "/_search")):
			putPublicJSON(t, w, map[string]any{
				"_shards": map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 42, "relation": "eq"},
					"hits": []map[string]any{
						{"_source": map[string]any{"ref": ref1}, "sort": []any{10.0, publicKey(ref1)}},
						{"_source": map[string]any{"ref": ref2}, "sort": []any{9.0, publicKey(ref2)}},
					},
				},
				"aggregations": map[string]any{
					"regions": map[string]any{
						"buckets": []map[string]any{{"key": "440100", "doc_count": 42}},
					},
				},
			})
		case r.Method == http.MethodDelete && strings.Contains(r.URL.Path, "point_in_time"):
			w.WriteHeader(http.StatusOK)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "w18c", srv.Client())
	if err != nil {
		t.Fatal(err)
	}

	// Case 1: Authorized candidate excluded by query filter drift (RightsDeniedOrStale=false) preserves TotalHits & Facets
	authDrift, err := NewPublicSearcher(idx, detailedAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) (api.PublicSearchAuthBatch, error) {
		return api.PublicSearchAuthBatch{
			Hits:                []api.PublicHit{{Ref: refs[0], Title: "Keep"}},
			RightsDeniedOrStale: false,
		}, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	pageDrift, err := authDrift.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		Sort:     api.PublicSortRelevance,
		GroupBy:  api.PublicGroupByNone,
		Query:    api.PublicQuery{Domain: "INF-PROC", ExcludeKeywords: []string{"维保"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if pageDrift.TotalHits == nil || *pageDrift.TotalHits != 42 || pageDrift.TotalRelation != "eq" || pageDrift.Facets == nil {
		t.Fatalf("expected non-null TotalHits=42 & Facets when RightsDeniedOrStale=false, got %+v", pageDrift)
	}

	// Case 2: Rights/withdrawn/stale denial (RightsDeniedOrStale=true) STILL strips TotalHits & Facets
	authDenied, err := NewPublicSearcher(idx, detailedAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) (api.PublicSearchAuthBatch, error) {
		return api.PublicSearchAuthBatch{
			Hits:                []api.PublicHit{{Ref: refs[0], Title: "Keep"}},
			RightsDeniedOrStale: true,
		}, nil
	}), bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}
	pageDenied, err := authDenied.Search(ctx, api.PublicSearchRequest{
		PageSize: 10,
		Sort:     api.PublicSortRelevance,
		GroupBy:  api.PublicGroupByNone,
		Query:    api.PublicQuery{Domain: "INF-PROC"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if pageDenied.TotalHits != nil || pageDenied.TotalRelation != "" || pageDenied.Facets != nil {
		t.Fatalf("expected nil TotalHits & Facets when RightsDeniedOrStale=true, got %+v", pageDenied)
	}
}

func TestMilestoneB2ConsortiumRoleQueryAndValidation(t *testing.T) {
	if !validPublicQueryFilters(api.PublicQuery{ConsortiumRole: "lead"}) ||
		!validPublicQueryFilters(api.PublicQuery{ConsortiumRole: "member"}) {
		t.Fatal("expected lead/member consortium_role to pass validation")
	}
	for _, bad := range []string{"boss", "solo", "leader"} {
		if validPublicQueryFilters(api.PublicQuery{ConsortiumRole: bad}) {
			t.Fatalf("expected invalid consortium_role %q to fail validation", bad)
		}
	}

	pairedDSL, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{
		Winner:         "中建三局",
		ConsortiumRole: "lead",
	}, false))
	sPaired := string(pairedDSL)
	for _, want := range []string{
		`"ref.kind":"notice"`,
		`"path":"winner_entries"`,
		`"winner_entries.consortium_role":"lead"`,
		`"winner_entries.winner_name"`,
		`中建三局`,
	} {
		if !strings.Contains(sPaired, want) {
			t.Fatalf("paired consortium query missing %s: %s", want, sPaired)
		}
	}
	if strings.Contains(sPaired, `"winners"`) {
		t.Fatalf("expected consortium_role + winner to use paired nested winner_entries filter rather than flat winners: %s", sPaired)
	}

	roleOnlyDSL, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{
		ConsortiumRole: "member",
	}, false))
	sOnly := string(roleOnlyDSL)
	if !strings.Contains(sOnly, `"path":"winner_entries"`) || !strings.Contains(sOnly, `"winner_entries.consortium_role":"member"`) {
		t.Fatalf("role-only consortium query missing nested winner_entries filter: %s", sOnly)
	}
}

func TestP2_8_OpenSearchDSLUmbrellaOrgPrefixExclude(t *testing.T) {
	ztDSL, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Winner: "中铁"}, false))
	sZT := string(ztDSL)
	if !strings.Contains(sZT, "中国中铁股份有限公司") || !strings.Contains(sZT, "中国铁建股份有限公司") {
		t.Fatalf("expected broad '中铁' DSL to include both CREC and CRCC: %s", sZT)
	}

	crecDSL, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Winner: "中国中铁"}, false))
	sCREC := string(crecDSL)
	if !strings.Contains(sCREC, "中铁建工") || strings.Contains(sCREC, "中铁十一局") || strings.Contains(sCREC, `"中国铁建"`) {
		t.Fatalf("expected '中国中铁' DSL to include CREC bureaus and exclude CRCC: %s", sCREC)
	}

	for _, crccQ := range []string{"中国铁建", "中铁建"} {
		crccDSL, _ := json.Marshal(buildPublicBoolQuery(api.PublicQuery{Winner: crccQ}, false))
		sCRCC := string(crccDSL)
		if !strings.Contains(sCRCC, "中铁十一局") || !strings.Contains(sCRCC, `"must_not":[{"match_phrase":{"winners":"中铁建工"}}]`) {
			t.Fatalf("expected %q DSL to guard 中铁建 branch with must_not 中铁建工: %s", crccQ, sCRCC)
		}
		if strings.Contains(sCRCC, `"中铁四局"`) {
			t.Fatalf("expected %q DSL not to include 中铁四局: %s", crccQ, sCRCC)
		}
	}
}

func TestFacetPrecisionThresholdBounds(t *testing.T) {
	cases := []struct {
		name string
		q    api.PublicQuery
		want map[string]int
	}{
		{
			name: "unfiltered",
			q:    api.PublicQuery{Kind: api.PublicNotice},
			want: map[string]int{
				"notice_type":          40000,
				"procurement_category": 40000,
				"project_stage":        40000,
				"categories":           20000,
				"region":               12000,
				"semantic_tags.raw":    6000,
			},
		},
		{
			name: "single_category",
			q:    api.PublicQuery{Kind: api.PublicNotice, Category: "medical_equipment"},
			want: map[string]int{
				"notice_type":          20000,
				"procurement_category": 20000,
				"project_stage":        20000,
				"categories":           20000,
				"region":               12000,
				"semantic_tags.raw":    6000,
			},
		},
		{
			name: "narrow_text",
			q:    api.PublicQuery{Kind: api.PublicNotice, Text: "服务器"},
			want: map[string]int{
				"notice_type":          12000,
				"procurement_category": 12000,
				"project_stage":        12000,
				"categories":           12000,
				"region":               12000,
				"semantic_tags.raw":    6000,
			},
		},
		{
			name: "narrow_region",
			q:    api.PublicQuery{Kind: api.PublicNotice, Region: "330000"},
			want: map[string]int{
				"notice_type":          12000,
				"procurement_category": 12000,
				"project_stage":        12000,
				"categories":           12000,
				"region":               12000,
				"semantic_tags.raw":    6000,
			},
		},
	}
	for _, tc := range cases {
		for field, expected := range tc.want {
			if got := facetPrecisionThreshold(tc.q, field); got != expected {
				t.Fatalf("%s field %s precision threshold = %d, want %d", tc.name, field, got, expected)
			}
		}
	}
}

func TestBatchF3MunicipalityFacetDedup(t *testing.T) {
	var capturedBody string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && strings.Contains(r.URL.Path, "_search"):
			raw, _ := io.ReadAll(r.Body)
			capturedBody = string(raw)
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{
					"hits":  []any{},
					"total": map[string]any{"value": 0, "relation": "eq"},
				},
				"aggregations": map[string]any{
					"regions": map[string]any{
						"buckets": []map[string]any{
							{"key": "310000", "doc_count": 50},
							{"key": "310100", "doc_count": 50},
							{"key": "310115", "doc_count": 20},
							{"key": "110100", "doc_count": 10},
							{"key": "120100", "doc_count": 8},
							{"key": "500100", "doc_count": 5},
						},
					},
				},
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "p1", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	res, err := idx.find(context.Background(), "", api.PublicQuery{Kind: api.PublicNotice}, api.PublicSortRelevance, api.PublicGroupByNone, time.Time{}, nil, 0, 10)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(capturedBody, syntheticMunicipalityCityExcludePattern) {
		t.Fatalf("expected municipality exclude pattern in regions agg DSL, got %s", capturedBody)
	}
	if res.Facets == nil {
		t.Fatal("expected non-nil Facets")
	}
	var gotKeys []string
	for _, b := range res.Facets.Regions {
		gotKeys = append(gotKeys, b.Value)
	}
	if !slices.Equal(gotKeys, []string{"310000", "310115"}) {
		t.Fatalf("expected synthetic municipality codes filtered out, got %v", gotKeys)
	}
}

func TestPublicSearcherClosesPITOnSinglePageAndError(t *testing.T) {
	generation := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	physical, alias := "mq-public-pit-"+generation, "mq-public-pit-current"
	activation := generation + ":1795068000000"
	ref1 := api.PublicRef{Kind: api.PublicNotice, Domain: "procurement", ID: "ntc_01TEST00000000000000000001", Version: "1"}
	ref2 := api.PublicRef{Kind: api.PublicNotice, Domain: "procurement", ID: "ntc_01TEST00000000000000000002", Version: "1"}
	var openCalls atomic.Int64
	var closeCalls atomic.Int64
	var failSearch atomic.Bool
	var returnTwo atomic.Bool

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/"+alias+"/_alias/"+alias:
			publicAliasFixture(t, w, physical, alias, activation)
		case r.Method == http.MethodPost && r.URL.Path == "/"+physical+"/_search/point_in_time":
			openCalls.Add(1)
			putPublicJSON(t, w, map[string]string{"pit_id": "pit-close-test"})
		case r.Method == http.MethodDelete && r.URL.Path == "/_search/point_in_time":
			closeCalls.Add(1)
			putPublicJSON(t, w, map[string]any{"succeeded": true, "num_freed": 1})
		case r.URL.Path == "/_search" || r.URL.Path == "/"+physical+"/_search":
			if failSearch.Load() {
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			hits := []map[string]any{
				{"_source": map[string]any{"ref": ref1}, "sort": []any{20261201, 2, 1795068000000, publicKey(ref1)}},
			}
			if returnTwo.Load() {
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": ref2}, "sort": []any{20261201, 2, 1795067000000, publicKey(ref2)},
				})
			}
			putPublicJSON(t, w, map[string]any{
				"hits": map[string]any{"hits": hits, "total": map[string]any{"value": len(hits), "relation": "eq"}},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "pit", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	auth := publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, r := range refs {
			out = append(out, api.PublicHit{Ref: r})
		}
		return out, nil
	})
	searcher, err := NewPublicSearcher(idx, auth, bytes.Repeat([]byte{9}, 32))
	if err != nil {
		t.Fatal(err)
	}

	ctx := reqctx.With(t.Context(), publicUser())
	// (a) Cursorless page-1 single-page result skips openPIT and closePIT completely.
	page1, err := searcher.Search(ctx, api.PublicSearchRequest{Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice}, PageSize: 10})
	if err != nil || page1.NextCursor != "" {
		t.Fatalf("expected single page with empty NextCursor, got err=%v cursor=%q", err, page1.NextCursor)
	}
	if openCalls.Load() != 0 || closeCalls.Load() != 0 {
		t.Fatalf("expected 0 openPIT/closePIT calls on cursorless page 1, got open=%d close=%d", openCalls.Load(), closeCalls.Load())
	}

	// (b) Multi-page cursorless page 1 still skips openPIT; page 2 lazily opens PIT.
	returnTwo.Store(true)
	pageMulti, err := searcher.Search(ctx, api.PublicSearchRequest{Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice}, PageSize: 1})
	if err != nil || pageMulti.NextCursor == "" {
		t.Fatalf("expected NextCursor on multi-page result, got err=%v cursor=%q", err, pageMulti.NextCursor)
	}
	if openCalls.Load() != 0 || closeCalls.Load() != 0 {
		t.Fatalf("expected 0 openPIT/closePIT calls on page 1 with NextCursor, got open=%d close=%d", openCalls.Load(), closeCalls.Load())
	}

	// (c) Error after lazy openPIT on cursor page 2 closes PIT.
	failSearch.Store(true)
	if _, err := searcher.Search(ctx, api.PublicSearchRequest{Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice}, PageSize: 1, Cursor: pageMulti.NextCursor}); err == nil {
		t.Fatal("expected error when _search fails on page 2")
	}
	if openCalls.Load() != 1 || closeCalls.Load() != 1 {
		t.Fatalf("expected 1 openPIT and 1 closePIT after page-2 error, got open=%d close=%d", openCalls.Load(), closeCalls.Load())
	}

	// (d) Terminal page 2 (NextCursor == "") closes the lazily opened PIT.
	failSearch.Store(false)
	returnTwo.Store(false)
	page2Final, err := searcher.Search(ctx, api.PublicSearchRequest{Sort: api.PublicSortPublishedDesc, Query: api.PublicQuery{Kind: api.PublicNotice}, PageSize: 1, Cursor: pageMulti.NextCursor})
	if err != nil || page2Final.NextCursor != "" {
		t.Fatalf("expected terminal page 2 with empty NextCursor, got err=%v cursor=%q", err, page2Final.NextCursor)
	}
	if openCalls.Load() != 2 || closeCalls.Load() != 2 {
		t.Fatalf("expected 2 openPIT and 2 closePIT on terminal page 2, got open=%d close=%d", openCalls.Load(), closeCalls.Load())
	}
}

func TestW5BrandExpansionAndFacetSort(t *testing.T) {
	// Query-side brand expansion unions medical + general context so "东软" matches "东软医疗".
	clause := buildBrandFilterClause("东软")
	raw, err := json.Marshal(clause)
	if err != nil {
		t.Fatal(err)
	}
	s := string(raw)
	if !strings.Contains(s, "东软医疗") || !strings.Contains(s, "东软") {
		t.Fatalf("expected buildBrandFilterClause(\"东软\") to union 东软医疗 and 东软, got %s", s)
	}
}

func TestPublicSearchRequestCacheQueryParam(t *testing.T) {
	var mu sync.Mutex
	var lastRC string
	var lastAllowPartial string
	const gen = "0123456789abcdef0123456789abcdef"
	const pitID = "pit-rc-test"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/_alias/mq-public-procurement-current":
			_ = json.NewEncoder(w).Encode(map[string]any{gen: map[string]any{}})
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/_search/point_in_time"):
			_ = json.NewEncoder(w).Encode(map[string]any{"pit_id": pitID, "_shards": map[string]any{"failed": 0}})
		case r.Method == http.MethodDelete && r.URL.Path == "/_search/point_in_time":
			_ = json.NewEncoder(w).Encode(map[string]any{"succeeded": true, "num_freed": 1})
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/_search"):
			mu.Lock()
			lastRC = r.URL.Query().Get("request_cache")
			lastAllowPartial = r.URL.Query().Get("allow_partial_search_results")
			mu.Unlock()
			_ = json.NewEncoder(w).Encode(map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 0, "relation": "eq"},
					"hits":  []any{},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()

	idx, err := NewPublicOpenSearch(server.URL, "procurement", server.Client())
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	for _, sortMode := range []api.PublicSort{
		api.PublicSortRelevance,
		api.PublicSortBudgetDesc,
		api.PublicSortHighValue,
		api.PublicSortPublishedDesc,
		api.PublicSortDeadlineAsc,
	} {
		mu.Lock()
		lastRC, lastAllowPartial = "", ""
		mu.Unlock()
		if _, err := idx.findInGeneration(ctx, gen, "", api.PublicQuery{Kind: api.PublicNotice}, sortMode, api.PublicGroupByProject, true, time.Now().UTC(), nil, 0, 10); err != nil {
			t.Fatalf("sort=%s cursorless failed: %v", sortMode, err)
		}
		if lastAllowPartial != "false" || lastRC != "true" {
			t.Fatalf("sort=%s cursorless: want allow_partial=false request_cache=true, got allow_partial=%q request_cache=%q", sortMode, lastAllowPartial, lastRC)
		}
	}
	// With PIT set (page 2 cursor), request_cache must be omitted.
	mu.Lock()
	lastRC, lastAllowPartial = "", ""
	mu.Unlock()
	if _, err := idx.findInGeneration(ctx, gen, pitID, api.PublicQuery{Kind: api.PublicNotice}, api.PublicSortBudgetDesc, api.PublicGroupByProject, true, time.Now().UTC(), nil, 10, 10); err != nil {
		t.Fatalf("PIT search failed: %v", err)
	}
	if lastAllowPartial != "false" || lastRC != "" {
		t.Fatalf("PIT search: want allow_partial=false request_cache omitted, got allow_partial=%q request_cache=%q", lastAllowPartial, lastRC)
	}
	// Anchored sorts embed per-second anchoredAt timestamps and must omit request_cache.
	for _, sortMode := range []api.PublicSort{
		api.PublicSortOpportunity,
		api.PublicSortResearch,
		api.PublicSortUrgent,
	} {
		mu.Lock()
		lastRC, lastAllowPartial = "", ""
		mu.Unlock()
		if _, err := idx.findInGeneration(ctx, gen, "", api.PublicQuery{Kind: api.PublicNotice}, sortMode, api.PublicGroupByProject, true, time.Now().UTC(), nil, 0, 10); err != nil {
			t.Fatalf("sort=%s anchored failed: %v", sortMode, err)
		}
		if lastAllowPartial != "false" || lastRC != "" {
			t.Fatalf("sort=%s anchored: want allow_partial=false request_cache omitted, got allow_partial=%q request_cache=%q", sortMode, lastAllowPartial, lastRC)
		}
	}
}

func TestStageF5BoundedCursorRefillAndOpportunityStageWeighting(t *testing.T) {
	// 1. Opportunity ranking query must boost open stages / has_open_lots and demote closed results.
	oppRaw, err := json.Marshal(wrapRankingQuery(map[string]any{}, api.PublicSortOpportunity, time.Date(2026, 12, 26, 0, 0, 0, 0, time.UTC)))
	if err != nil {
		t.Fatal(err)
	}
	oppStr := string(oppRaw)
	for _, want := range []string{`"has_open_lots":true`, `"weight":1.85`, `"weight":0.15`} {
		if !strings.Contains(oppStr, want) {
			t.Fatalf("opportunity ranking query missing %s: %s", want, oppStr)
		}
	}

	// 2. Bounded cursor refill loop: when batch 1 (from=0, 40 candidates) has 36 candidates withheld by
	// authority (only 4 < page_size=6 verified) and batch 2 (from=40, 10 candidates) has 5 verified,
	// Search() refills seamlessly to return a full 6-hit page plus a NextCursor for the remaining 3 hits.
	const gen = "abcdef0123456789abcdef0123456789"
	const pitID = "pit-refill-f5"
	physical, alias := "mq-public-procurement-"+gen, "mq-public-procurement-current"
	activation := gen + ":1795068000000"

	mkID := func(i int) string {
		s := strings.Repeat("0", 26)
		num := strconv.Itoa(i)
		return "ntc_" + s[:26-len(num)] + num
	}
	validIDs := map[string]bool{}
	for _, idx := range []int{2, 11, 23, 37, 41, 43, 45, 47, 49} {
		validIDs[mkID(idx)] = true
	}

	var searchCalls atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.Contains(r.URL.Path, "/_alias/"):
			publicAliasFixture(t, w, physical, alias, activation)
		case strings.HasSuffix(r.URL.Path, "/_search/point_in_time"):
			putPublicJSON(t, w, map[string]any{"pit_id": pitID, "_shards": map[string]any{"failed": 0}})
		case r.Method == http.MethodDelete && r.URL.Path == "/_search/point_in_time":
			putPublicJSON(t, w, map[string]any{"succeeded": true})
		case strings.HasSuffix(r.URL.Path, "/_search"):
			searchCalls.Add(1)
			var reqBody struct {
				From int `json:"from"`
				Size int `json:"size"`
			}
			_ = json.NewDecoder(r.Body).Decode(&reqBody)
			end := min(reqBody.From+reqBody.Size, 50)
			hits := make([]any, 0, max(0, end-reqBody.From))
			for i := reqBody.From; i < end; i++ {
				ref := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: mkID(i), Version: "1"}
				hits = append(hits, map[string]any{
					"_source": map[string]any{"ref": ref},
					"sort":    []any{1.0, publicKey(ref)},
					"inner_hits": map[string]any{
						"cluster_rep": map[string]any{
							"hits": map[string]any{
								"hits": []any{map[string]any{"_source": map[string]any{"ref": ref}}},
							},
						},
					},
				})
			}
			putPublicJSON(t, w, map[string]any{
				"timed_out": false,
				"_shards":   map[string]any{"failed": 0},
				"hits": map[string]any{
					"total": map[string]any{"value": 50, "relation": "eq"},
					"hits":  hits,
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "procurement", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	auth := publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		out := make([]api.PublicHit, 0, len(refs))
		for _, ref := range refs {
			if validIDs[ref.ID] {
				out = append(out, api.PublicHit{Ref: ref, Title: ref.ID})
			}
		}
		return out, nil
	})
	key := sha256.Sum256([]byte("stage-f5-cursor-refill-test-key"))
	searcher, err := NewPublicSearcher(idx, auth, key[:])
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), publicUser())
	page1, err := searcher.Search(ctx, api.PublicSearchRequest{
		Query:    api.PublicQuery{Kind: api.PublicNotice, Domain: "INF-PROC"},
		GroupBy:  api.PublicGroupByProject,
		PageSize: 6,
	})
	if err != nil {
		t.Fatalf("page1 search failed: %v", err)
	}
	if len(page1.Hits) != 6 {
		t.Fatalf("expected refilled page1 to return 6 hits, got %d", len(page1.Hits))
	}
	if page1.NextCursor == "" {
		t.Fatalf("expected non-empty NextCursor after refill when 9 total hits are authorized")
	}
	if searchCalls.Load() < 2 {
		t.Fatalf("expected >=2 OpenSearch batch calls for refill, got %d", searchCalls.Load())
	}
	page2, err := searcher.Search(ctx, api.PublicSearchRequest{
		Query:    api.PublicQuery{Kind: api.PublicNotice, Domain: "INF-PROC"},
		GroupBy:  api.PublicGroupByProject,
		PageSize: 6,
		Cursor:   page1.NextCursor,
	})
	if err != nil {
		t.Fatalf("page2 search failed: %v", err)
	}
	if len(page2.Hits) != 3 || page2.NextCursor != "" {
		t.Fatalf("expected page2 to return remaining 3 hits and empty NextCursor, got hits=%d next=%q", len(page2.Hits), page2.NextCursor)
	}
}


