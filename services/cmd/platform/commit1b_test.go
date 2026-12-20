package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/contracts"
	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/contracts/publicspec"
	"github.com/superailabs/miaoqia/services/internal/testissuer"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestCommit1BUnauthenticatedOpenAPISpecRoute(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	issuer := testissuer.New(t)
	t.Setenv("MIAOQIA_GATEWAY_ISSUER", issuer.Server.URL)
	t.Setenv("MIAOQIA_GATEWAY_AUDIENCE", "miaoqia-api")
	pub, _, err := apiHandlers(ctx, nil, nil, false)
	if err != nil {
		t.Fatalf("apiHandlers failed: %v", err)
	}
	srv := httptest.NewServer(pub)
	defer srv.Close()

	// Unauthenticated GET /openapi.json returns 200 OK + valid OpenAPI 3.1.0 JSON.
	resp, err := srv.Client().Get(srv.URL + "/openapi.json")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 OK for GET /openapi.json, got %d: %s", resp.StatusCode, body)
	}
	if ct := resp.Header.Get("Content-Type"); !strings.Contains(ct, "application/json") {
		t.Fatalf("unexpected Content-Type: %q", ct)
	}
	if len(body) != len(publicspec.SpecJSON) {
		t.Fatalf("body length mismatch: got=%d want=%d", len(body), len(publicspec.SpecJSON))
	}
	var doc map[string]any
	if err := json.Unmarshal(body, &doc); err != nil {
		t.Fatalf("invalid OpenAPI JSON: %v", err)
	}
	if doc["openapi"] != "3.1.0" {
		t.Fatalf("expected openapi 3.1.0, got %v", doc["openapi"])
	}
	paths, _ := doc["paths"].(map[string]any)
	for _, wantPath := range []string{"/v1/search", "/v1/search/analytics", "/v1/search/watches"} {
		if _, ok := paths[wantPath]; !ok {
			t.Fatalf("expected %s in OpenAPI paths", wantPath)
		}
	}

	// Unauthenticated HEAD /openapi.json returns 200 OK with empty body.
	headReq, _ := http.NewRequest(http.MethodHead, srv.URL+"/openapi.json", nil)
	headResp, err := srv.Client().Do(headReq)
	if err != nil {
		t.Fatal(err)
	}
	defer headResp.Body.Close()
	headBody, _ := io.ReadAll(headResp.Body)
	if headResp.StatusCode != http.StatusOK || len(headBody) != 0 {
		t.Fatalf("expected HEAD /openapi.json 200 empty body, got status=%d len=%d", headResp.StatusCode, len(headBody))
	}
}

func TestCommit1BAuthorityBooleanParityConflictAndWildcardRegion(t *testing.T) {
	disc := map[string]bool{"public:ccgp": true}
	var ctFields, mriFields, exclFields, emptyRegionFields publicFactFields
	_ = json.Unmarshal([]byte(`{"info_domain":"INF-PROC","classification":"public","rights_tags":["public:ccgp"],"notice_type":"tender","title":{"value":"XX医院CT设备及软件 维护采购"},"location":{"code":"100000"}}`), &ctFields)
	_ = json.Unmarshal([]byte(`{"info_domain":"INF-PROC","classification":"public","rights_tags":["public:ccgp"],"notice_type":"tender","title":{"value":"XX医院MRI维保服务项目"}}`), &mriFields)
	_ = json.Unmarshal([]byte(`{"info_domain":"INF-PROC","classification":"public","rights_tags":["public:ccgp"],"notice_type":"tender","title":{"value":"XX医院CT软件 维护及运维服务"}}`), &exclFields)
	_ = json.Unmarshal([]byte(`{"info_domain":"INF-PROC","classification":"public","rights_tags":["public:ccgp"],"notice_type":"tender","title":{"value":"无区划全国集采项目"}}`), &emptyRegionFields)

	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}

	// Compound boolean query with fullwidth parens and unary -运维.
	exprQuery := searchapi.PublicQuery{Text: `（CT OR MRI） AND (维护 OR 维保) -运维`}
	if !ctFields.matches(exprQuery, ref, disc) || !mriFields.matches(exprQuery, ref, disc) {
		t.Fatal("expected compound boolean query to match CT+维护 and MRI+维保")
	}
	if exclFields.matches(exprQuery, ref, disc) {
		t.Fatal("expected -运维 to exclude notice containing 运维")
	}

	// Wildcard region ("全国" / "000000") normalizes to empty and matches even empty-region notices; "100000" matches central notices.
	normWild, wildConf := normalizePublicQuery(searchapi.PublicQuery{Region: "全国", Regions: []string{"000000"}})
	if wildConf != "" || normWild.Region != "" || normWild.Regions != nil {
		t.Fatalf("expected 全国/000000 normalized to match-all, got q=%+v conf=%q", normWild, wildConf)
	}
	if !emptyRegionFields.matches(normWild, ref, disc) {
		t.Fatal("expected normalized nationwide query to match empty-region notice")
	}
	normCentral, centralConf := normalizePublicQuery(searchapi.PublicQuery{Region: "央企"})
	if centralConf != "" || normCentral.Region != "100000" {
		t.Fatalf("expected 央企 -> 100000, got %+v conf=%q", normCentral, centralConf)
	}
	if !ctFields.matches(normCentral, ref, disc) || emptyRegionFields.matches(normCentral, ref, disc) {
		t.Fatal("expected 100000 query to match only central notice")
	}

	// Query syntax error & SME conflict return actionable 400 details.
	if d := validatePublicQueryDetail(searchapi.PublicQuery{Text: `(CT OR`}); !strings.Contains(d, "query.text 语法无效") {
		t.Fatalf("expected query.text syntax validation error, got %q", d)
	}
	smeTrue := true
	if _, conf := normalizePublicQuery(searchapi.PublicQuery{SMEReserved: &smeTrue, ExcludeSMEReserved: &smeTrue}); !strings.Contains(conf, "冲突") {
		t.Fatalf("expected sme_reserved + exclude_sme_reserved conflict, got %q", conf)
	}
	if _, conf := normalizePublicQuery(searchapi.PublicQuery{KeywordsAny: []string{"CT AND MRI"}}); conf == "" {
		t.Fatal("expected compound AND in keywords_any to fail normalization")
	}

	// ExcludeSMEReserved must block entity/chunk in hasProcurementMetaFilter consistently with SMEReserved.
	if !hasProcurementMetaFilter(searchapi.PublicQuery{ExcludeSMEReserved: &smeTrue}) {
		t.Fatal("expected hasProcurementMetaFilter to return true for exclude_sme_reserved=true")
	}
}

func TestCommit1BDecodePythonProjectionPayload(t *testing.T) {
	rawBatch := `{
		"next_after": "ntc_01JXYZ00000000000000000002",
		"mutations": [{
			"ref": {"kind": "notice", "domain": "INF-PROC", "id": "ntc_01JXYZ00000000000000000001", "version": "1"},
			"revision": 10,
			"withdrawn": false,
			"source_ids": ["ccgp"],
			"identifiers": ["XCXCG-2026-001"],
			"region": "100000",
			"notice_type": "candidate",
			"candidates": ["第一候选公司", "第二候选公司"],
			"rank1_candidates": ["第一候选公司"],
			"bid_entries": [
				{"rank": 1, "bidder_name": "第一候选公司", "price_cny": 1880000, "price_kind": "total"},
				{"rank": 2, "bidder_name": "第二候选公司", "price_kind": "unit"}
			],
			"candidate_rank1_amount_cny": 1880000,
			"published_at": "2026-12-03T16:00:00Z",
			"published_at_source": "portal_list",
			"published_at_estimated": false,
			"observed_at": "2026-12-04T08:00:00Z",
			"title": "某部委医疗设备中标候选人公示"
		}]
	}`
	page, err := decodePublicMutationPage(strings.NewReader(rawBatch), "")
	if err != nil {
		t.Fatalf("decodePublicMutationPage failed on realistic Python payload: %v", err)
	}
	if len(page.Mutations) != 1 {
		t.Fatalf("expected 1 decoded mutation, got %d", len(page.Mutations))
	}
	m := page.Mutations[0]
	if m.PublishedAtSource != "portal_list" || m.CandidateRank1AmountCNY == nil || *m.CandidateRank1AmountCNY != 1880000 {
		t.Fatalf("unexpected decoded temporal/candidate amount: %+v", m)
	}
	if len(m.BidEntries) != 2 || m.BidEntries[0].BidderName != "第一候选公司" || m.BidEntries[0].Rank != 1 || m.BidEntries[0].PriceKind != "total" || *m.BidEntries[0].PriceCNY != 1880000 {
		t.Fatalf("unexpected decoded BidEntries: %+v", m.BidEntries)
	}

	// Reject malformed bid_entries (empty bidder_name) and leaked published_at_estimated on withdrawn tombstones.
	badBid := `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01JXYZ00000000000000000001","version":"1"},"revision":1,"withdrawn":false,"source_ids":["ccgp"],"bid_entries":[{"rank":1,"bidder_name":""}]}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(badBid), ""); err == nil {
		t.Fatal("expected empty bidder_name in bid_entries to fail")
	}
	badWithdrawn := `{"next_after":"","mutations":[{"ref":{"kind":"notice","domain":"INF-PROC","id":"ntc_01JXYZ00000000000000000001","version":"1"},"revision":2,"withdrawn":true,"published_at_estimated":false}]}`
	if _, err := decodePublicMutationPage(strings.NewReader(badWithdrawn), ""); err == nil {
		t.Fatal("expected withdrawn tombstone with published_at_estimated to fail")
	}
}

func TestCommit1BAuthorityTier2PortalListTemporalParity(t *testing.T) {
	portalAt := time.Date(2026, 12, 3, 16, 0, 0, 0, time.UTC)
	obsAt := time.Date(2026, 12, 5, 8, 0, 0, 0, time.UTC)
	fromAt := time.Date(2026, 12, 3, 0, 0, 0, 0, time.UTC)
	beforeAt := time.Date(2026, 12, 4, 0, 0, 0, 0, time.UTC)

	var fact dataapi.Fact
	if err := json.Unmarshal([]byte(`{"id":"`+testPublicNotice+`","version":1,"info_domain":"INF-PROC","classification":"public","rights_tags":["public:ccgp"],"notice_type":"tender","title":{"value":"列表时间测试项目"},"observed_at":"2026-12-05T08:00:00Z"}`), &fact); err != nil {
		t.Fatal(err)
	}
	type stubAuthorityBatchReader struct {
		dataread.Reader
		stubBatchFactReader
	}
	reader := stubAuthorityBatchReader{
		stubBatchFactReader: stubBatchFactReader(func(_ context.Context, req dataapi.FactBatchRequest) (*dataapi.FactBatchRead, error) {
			var temporals dataapi.FactBatchReadNoticeTemporals = map[string]dataapi.FactNoticeTemporal{
				testPublicNotice: {
					PublishedAt:          dataapi.NewOptDateTime(portalAt),
					PublishedAtSource:    dataapi.FactNoticeTemporalPublishedAtSourcePortalList,
					PublishedAtEstimated: false,
					FirstObservedAt:      dataapi.NewOptDateTime(obsAt),
				},
			}
			return &dataapi.FactBatchRead{
				Basis:           req.Basis,
				Items:           []dataapi.Fact{fact},
				NoticeTemporals: dataapi.NewOptFactBatchReadNoticeTemporals(temporals),
			}, nil
		}),
	}
	auth := publicSearchAuthority{
		authorizer:  &waveADenyAuthorizer{allow: true},
		reader:    reader,
		discovery: map[string]bool{"public:ccgp": true},
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Principal: reqctx.Principal{ID: "u1", Kind: "user"},
		Tenant:    testPublicTenant,
		Cell:      "c1",
		Purpose:   "interactive",
	})
	ref := searchapi.PublicRef{Kind: searchapi.PublicNotice, Domain: "INF-PROC", ID: testPublicNotice, Version: "1"}
	hits, err := auth.AuthorizePublicSearch(ctx, searchapi.PublicQuery{From: &fromAt, Before: &beforeAt}, []searchapi.PublicRef{ref})
	if err != nil {
		t.Fatalf("AuthorizePublicSearch returned error: %v", err)
	}
	if len(hits) != 1 || hits[0].Summary == nil {
		t.Fatalf("expected 1 confirmed hit with portal_list temporal in date window, got %+v", hits)
	}
	s := hits[0].Summary
	if s.PublishedAt == nil || !s.PublishedAt.Equal(portalAt) || s.PublishedAtSource != "portal_list" ||
		s.PublishedAtEstimated == nil || *s.PublishedAtEstimated != false {
		t.Fatalf("expected Tier 2 portal_list summary provenance, got %+v", s)
	}

	// Verify v2 notice where first_observed_at (Dec 1) < published_at (Dec 5) <= observed_at (Dec 5).
	v2Pub := time.Date(2026, 12, 5, 0, 0, 0, 0, time.UTC)
	v2FirstObs := time.Date(2026, 12, 1, 8, 0, 0, 0, time.UTC)
	v2Obs := time.Date(2026, 12, 5, 8, 0, 0, 0, time.UTC)
	v2Fields := publicFactFields{
		PublishedAt: &contracts.Instant{Value: v2Pub},
		ObservedAt:  &v2Obs,
		NoticeTemporal: &dataapi.FactNoticeTemporal{
			PublishedAt:          dataapi.NewOptDateTime(v2Pub),
			PublishedAtSource:    dataapi.FactNoticeTemporalPublishedAtSourceNoticeBody,
			PublishedAtEstimated: false,
			FirstObservedAt:      dataapi.NewOptDateTime(v2FirstObs),
		},
	}
	eff, src, est, ok := v2Fields.effectivePublishedAtWithProvenance()
	if !ok || !eff.Equal(v2Pub) || src != "notice_body" || est {
		t.Fatalf("expected v2 notice_body against observed_at even when first_observed_at is earlier, got eff=%v src=%s est=%v ok=%v", eff, src, est, ok)
	}
}
