package search

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func testMutation(id string, rev int64, title string) PublicMutation {
	published := time.Date(2026, 11, 25, 0, 0, 0, 0, time.UTC)
	return PublicMutation{
		Ref:         api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: id, Version: "1"},
		Revision:    rev,
		Withdrawn:   false,
		Title:       title,
		Identifiers: []string{id},
		Region:      "330100",
		NoticeType:  "tender",
		PublishedAt: &published,
	}
}

func TestPublicOpenSearchApplyBatchAndConflictResolution(t *testing.T) {
	const gen = "00000000000000000000000000000001"
	m1 := testMutation("ntc_01ARZ3NDEKTSV4RRFFQ69G5FA1", 1, "项目一\n含换行标题")
	m2 := testMutation("ntc_01ARZ3NDEKTSV4RRFFQ69G5FA2", 2, "项目二招标公告")
	d1, err := m1.document()
	if err != nil {
		t.Fatal(err)
	}
	d2, err := m2.document()
	if err != nil {
		t.Fatal(err)
	}

	var mu sync.Mutex
	var mode string
	var paths []string
	var contentTypes []string
	var storedVersion int64
	var storedDigest string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		curMode := mode
		sv, sd := storedVersion, storedDigest
		paths = append(paths, r.Method+" "+r.URL.RequestURI())
		contentTypes = append(contentTypes, r.Header.Get("Content-Type"))
		mu.Unlock()

		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPut && strings.Contains(r.URL.Path, "/_doc/") {
			_, _ = w.Write([]byte(`{"result":"created"}`))
			return
		}
		if r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/_bulk") {
			if r.URL.Query().Get("require_alias") != "true" {
				t.Errorf("missing require_alias=true on bulk request")
			}
			// Verify exact NDJSON action/doc pairs (including embedded newline escaping).
			sc := bufio.NewScanner(r.Body)
			var rawLines [][]byte
			for sc.Scan() {
				line := append([]byte(nil), sc.Bytes()...)
				if !json.Valid(line) {
					t.Errorf("invalid NDJSON line: %s", string(line))
				}
				rawLines = append(rawLines, line)
			}
			if len(rawLines) != 4 {
				t.Errorf("expected 4 NDJSON lines for 2 docs, got %d", len(rawLines))
			} else {
				wantKeys := []string{d1.Key, d2.Key}
				wantRevs := []int64{1, 2}
				for i := range 2 {
					var action struct {
						Index struct {
							ID          string `json:"_id"`
							Version     int64  `json:"version"`
							VersionType string `json:"version_type"`
						} `json:"index"`
					}
					if err := json.Unmarshal(rawLines[i*2], &action); err != nil ||
						action.Index.ID != wantKeys[i] || action.Index.Version != wantRevs[i] || action.Index.VersionType != "external" {
						t.Errorf("unexpected bulk action[%d]: %s (%v)", i, string(rawLines[i*2]), err)
					}
				}
			}
			switch curMode {
			case "ok":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": false,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{"index": map[string]any{"_id": d2.Key, "status": 200}},
					},
				})
			case "conflict":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": true,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{"index": map[string]any{"_id": d2.Key, "status": 409}},
					},
				})
			case "errors_without_conflict":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": true,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{"index": map[string]any{"_id": d2.Key, "status": 200}},
					},
				})
			case "malformed_nil_index":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": false,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{},
					},
				})
			case "wrong_id":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": false,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{"index": map[string]any{"_id": "wrong-id", "status": 201}},
					},
				})
			case "item_error":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": true,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
						map[string]any{"index": map[string]any{"_id": d2.Key, "status": 400}},
					},
				})
			case "short_response":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"errors": false,
					"items": []any{
						map[string]any{"index": map[string]any{"_id": d1.Key, "status": 201}},
					},
				})
			}
			return
		}
		if r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/_doc/"+d2.Key) {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"found":    sv > 0,
				"_version": sv,
				"_source":  map[string]any{"digest": sd},
			})
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "proc", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()

	// 1. Single mutation uses PUT /_doc/.
	if err := idx.applyBatch(ctx, gen, []PublicMutation{m1}); err != nil {
		t.Fatalf("single applyBatch failed: %v", err)
	}
	if !strings.HasPrefix(paths[0], "PUT /mq-public-proc-"+gen+"-write/_doc/"+d1.Key) {
		t.Fatalf("unexpected single path: %s", paths[0])
	}

	// 2. Multi-mutation uses POST /_bulk with application/x-ndjson.
	mu.Lock()
	mode = "ok"
	mu.Unlock()
	if err := idx.applyBatch(ctx, gen, []PublicMutation{m1, m2}); err != nil {
		t.Fatalf("bulk ok failed: %v", err)
	}
	if !strings.HasPrefix(paths[len(paths)-1], "POST /mq-public-proc-"+gen+"-write/_bulk?") ||
		contentTypes[len(contentTypes)-1] != "application/x-ndjson" {
		t.Fatalf("expected ndjson _bulk call, got %s (%s)", paths[len(paths)-1], contentTypes[len(contentTypes)-1])
	}

	// 3. Bulk 409 with equal version & matching digest succeeds idempotently.
	mu.Lock()
	mode, storedVersion, storedDigest = "conflict", 2, d2.Digest
	mu.Unlock()
	if err := idx.applyBatch(ctx, gen, []PublicMutation{m1, m2}); err != nil {
		t.Fatalf("idempotent 409 failed: %v", err)
	}

	// 4. Bulk 409 with higher stored version succeeds idempotently.
	mu.Lock()
	mode, storedVersion, storedDigest = "conflict", 3, "newer-digest"
	mu.Unlock()
	if err := idx.applyBatch(ctx, gen, []PublicMutation{m1, m2}); err != nil {
		t.Fatalf("stale-retry 409 failed: %v", err)
	}

	// 5. Bulk 409 with equal version & DIFFERENT digest fails closed.
	mu.Lock()
	mode, storedVersion, storedDigest = "conflict", 2, "tampered-digest"
	mu.Unlock()
	if err := idx.applyBatch(ctx, gen, []PublicMutation{m1, m2}); err == nil {
		t.Fatal("expected error on digest mismatch conflict")
	}

	// 6. Anomalous errors=true without conflict, malformed items, wrong _id, non-409 error, and short response all fail closed.
	for _, failMode := range []string{"errors_without_conflict", "malformed_nil_index", "wrong_id", "item_error", "short_response"} {
		mu.Lock()
		mode = failMode
		mu.Unlock()
		if err := idx.applyBatch(ctx, gen, []PublicMutation{m1, m2}); err == nil {
			t.Fatalf("expected error for bulk mode %s", failMode)
		}
	}
}

func TestRegionHierarchyAndRichMetadataDocument(t *testing.T) {
	if got := regionHierarchy("340104"); len(got) != 3 || got[0] != "340104" || got[1] != "340100" || got[2] != "340000" {
		t.Fatalf("unexpected district hierarchy: %v", got)
	}
	if got := regionHierarchy("340100"); len(got) != 2 || got[0] != "340100" || got[1] != "340000" {
		t.Fatalf("unexpected city hierarchy: %v", got)
	}
	if got := regionHierarchy("340000"); len(got) != 1 || got[0] != "340000" {
		t.Fatalf("unexpected province hierarchy: %v", got)
	}
	if got := regionHierarchy(""); got != nil {
		t.Fatalf("expected nil for empty region: %v", got)
	}

	budget := 1250000.5
	award := 1180000.0
	eff := 1250000.5
	ddl := time.Date(2026, 12, 15, 2, 0, 0, 0, time.UTC)
	obs := time.Date(2026, 11, 20, 4, 0, 0, 0, time.UTC)
	pub := time.Date(2026, 11, 18, 4, 0, 0, 0, time.UTC)
	docEnd := time.Date(2026, 12, 5, 9, 0, 0, 0, time.UTC)
	consortium := false
	authReq := true
	smeRes := true
	m := PublicMutation{
		Ref:                   api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01M89W00000000000000000001", Version: "2"},
		Revision:              2,
		Identifiers:           []string{"ntc_01M89W00000000000000000001", "APP-2026-01", "91340100MA2ABCDEFG"},
		Region:                "340104",
		NoticeType:            "tender",
		ProcurementCategory:   "services",
		Categories:            []string{"municipal_infrastructure", "security_weak_current"},
		Method:                "open_tender",
		TradingSystem:         "government_procurement",
		Buyer:                 "合肥市蜀山区测试医院",
		Agency:                "安徽测试招标代理有限公司",
		ProjectOwner:          "蜀山区建设中心",
		Winners:               []string{"中标科技股份有限公司"},
		Candidates:            []string{"中标科技股份有限公司", "第二候选股份有限公司"},
		SingleSourceSupplier:  "迈瑞医疗国际有限公司",
		FundingSource:         "财政资金",
		LotNames:              []string{"标包一"},
		ItemNames:             []string{"超声诊断仪"},
		ItemSpecs:             []string{"Resona R9"},
		Brands:                []string{"迈瑞"},
		Requirements:          []string{"具备医疗器械经营许可证"},
		Scopes:                []string{"全院设备供货与安装"},
		SMEPolicies:           []string{"专门面向中小企业采购"},
		EvaluationMethods:     []string{"comprehensive_scoring"},
		SemanticTags:          []string{"三甲医院", "智慧医疗"},
		SearchKeywords:        []string{"超声", "彩超", "迈瑞"},
		FlexibleAttributes:    []string{"质保期: 3年全保"},
		DecisionBrief:         "合肥市蜀山区测试医院采购超声诊断仪，预算125万元。",
		ConsortiumAllowed:     &consortium,
		AuthorizationRequired: &authReq,
		SMEReserved:           &smeRes,
		BudgetCNY:             &budget,
		AwardAmountCNY:        &award,
		EffectiveAmountCNY:    &eff,
		ObservedAt:            &obs,
		BidSubmissionAt:       &ddl,
		DocObtainEndAt:        &docEnd,
		Title:                 "智慧医疗系统采购公告",
	}
	doc, err := m.document()
	if err != nil {
		t.Fatal(err)
	}
	if len(doc.Region) != 3 || doc.Buyer != m.Buyer || doc.BudgetCNY == nil || *doc.BudgetCNY != budget ||
		len(doc.Brands) != 1 || doc.AuthorizationRequired == nil || !*doc.AuthorizationRequired ||
		doc.SMEReserved == nil || !*doc.SMEReserved ||
		len(doc.Candidates) != 2 || doc.ObservedAt == nil || !doc.ObservedAt.Equal(obs) ||
		doc.EffectivePublishedAt == nil || !doc.EffectivePublishedAt.Equal(obs) ||
		len(doc.SemanticTags) != 2 || len(doc.SearchKeywords) != 3 || len(doc.FlexibleAttributes) != 1 || doc.DecisionBrief == "" ||
		doc.EffectiveAmountCNY == nil || *doc.EffectiveAmountCNY != eff || doc.DocObtainEndAt == nil || doc.Digest == "" {
		t.Fatalf("rich metadata missing from document: %+v", doc)
	}
	m.PublishedAt = &pub
	docPub, err := m.document()
	if err != nil || docPub.EffectivePublishedAt == nil || !docPub.EffectivePublishedAt.Equal(pub) {
		t.Fatalf("published_at should take precedence for effective_published_at: %+v err=%v", docPub, err)
	}
	// Withdrawn tombstones must clear all metadata fields cleanly.
	m.Withdrawn = true
	tomb, err := m.document()
	if err != nil {
		t.Fatal(err)
	}
	if !tomb.Withdrawn || len(tomb.Region) != 0 || tomb.Buyer != "" || tomb.BudgetCNY != nil ||
		tomb.EffectiveAmountCNY != nil || tomb.BidSubmissionAt != nil || tomb.DocObtainEndAt != nil ||
		tomb.ObservedAt != nil || tomb.EffectivePublishedAt != nil ||
		len(tomb.Winners) != 0 || len(tomb.Candidates) != 0 || len(tomb.Brands) != 0 || len(tomb.Requirements) != 0 ||
		len(tomb.SemanticTags) != 0 || len(tomb.SearchKeywords) != 0 || len(tomb.FlexibleAttributes) != 0 || tomb.DecisionBrief != "" ||
		tomb.ConsortiumAllowed != nil || tomb.AuthorizationRequired != nil || tomb.SMEReserved != nil || tomb.Title != "" {
		t.Fatalf("withdrawn tombstone retained metadata: %+v", tomb)
	}
}

func TestPublicOpenSearchCreateMappingIncludesSearchKeywordsAndBrandsRaw(t *testing.T) {
	var createdBody string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut {
			http.Error(w, "unexpected method", http.StatusMethodNotAllowed)
			return
		}
		buf := new(strings.Builder)
		_, _ = bufio.NewReader(r.Body).WriteTo(buf)
		createdBody = buf.String()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"acknowledged":true}`))
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "mapping", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := idx.create(context.Background(), "0123456789abcdef0123456789abcdef"); err != nil {
		t.Fatalf("create() failed: %v", err)
	}
	for _, needle := range []string{
		`"brands":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"buyer":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"agency":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"winners":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"candidates":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"search_keywords":{"type":"text","analyzer":"cjk","fields":{"raw":{"type":"keyword"}}}`,
		`"project_id":{"type":"keyword"}`,
		`"cluster_id":{"type":"keyword"}`,
		`"is_content_dup":{"type":"boolean"}`,
		`"is_cluster_rep":{"type":"boolean"}`,
		`"dedup_roles":{"type":"keyword"}`,
		`"winner_entries":{"type":"nested"`,
		`"consortium_role":{"type":"keyword"}`,
		`"pro_rata_amount_cny":{"type":"scaled_float","scaling_factor":100}`,
		`"buyer_entities":{"type":"nested"`,
		`"is_project_active":{"type":"boolean"}`,
		`"is_stage_active":{"type":"boolean"}`,
		`"is_budget_active":{"type":"boolean"}`,
		`"project_group_key":{"type":"keyword"}`,
		`"project_stage":{"type":"keyword"}`,
		`"project_notice_count":{"type":"integer"}`,
		`"source_ids":{"type":"keyword"}`,
		`"observed_at":{"type":"date"}`,
		`"effective_published_at":{"type":"date"}`,
		`"dynamic":"strict"`,
	} {
		compact := strings.NewReplacer("\n", "", "\t", "", " ", "").Replace(createdBody)
		if !strings.Contains(compact, needle) {
			t.Fatalf("mapping missing %s in %s", needle, compact)
		}
	}

	cnt := int64(3)
	linkedDoc, err := (PublicMutation{
		Ref:                api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000099", Version: "1"},
		Revision:           1,
		ProjectID:          "pp_01JXYZ00000000000000000099",
		ProjectStage:       "awarded",
		ProjectNoticeCount: &cnt,
		Title:              "Project Linked Notice",
	}).document()
	if err != nil || linkedDoc.ProjectGroupKey != "pp_01JXYZ00000000000000000099" || linkedDoc.ProjectStage != "awarded" {
		t.Fatalf("unexpected linkedDoc: %+v err=%v", linkedDoc, err)
	}
	unlinkedDoc, err := (PublicMutation{
		Ref:       api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000100", Version: "1"},
		Revision:  1,
		SourceIDs: []string{"anhui-ggzy"},
		Title:     "Standalone Notice",
	}).document()
	if err != nil || unlinkedDoc.ProjectGroupKey != "ntc_01JXYZ00000000000000000100" ||
		len(unlinkedDoc.SourceIDs) != 1 || unlinkedDoc.SourceIDs[0] != "anhui-ggzy" {
		t.Fatalf("unexpected unlinkedDoc: %+v err=%v", unlinkedDoc, err)
	}

	// Commit 3B & Milestone B2: dedup field synthesis & preservation
	if unlinkedDoc.IsContentDup == nil || *unlinkedDoc.IsContentDup ||
		unlinkedDoc.IsClusterRep == nil || !*unlinkedDoc.IsClusterRep ||
		len(unlinkedDoc.DedupRoles) != 2 || unlinkedDoc.DedupRoles[0] != "cluster_rep" {
		t.Fatalf("expected legacy notice to auto-synthesize default dedup fields, got %+v", unlinkedDoc)
	}
	bgt := 500000.0
	standaloneBudgetDoc, err := (PublicMutation{
		Ref:       api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000109", Version: "1"},
		Revision:  1,
		SourceIDs: []string{"anhui-ggzy"},
		BudgetCNY: &bgt,
		Title:     "Standalone Budget Notice",
	}).document()
	if err != nil || len(standaloneBudgetDoc.DedupRoles) != 3 ||
		standaloneBudgetDoc.DedupRoles[0] != "cluster_rep" ||
		standaloneBudgetDoc.DedupRoles[1] != "stage_rep" ||
		standaloneBudgetDoc.DedupRoles[2] != "budget_active" {
		t.Fatalf("expected standalone budget notice to synthesize budget_active without legacy roles, got %+v err=%v", standaloneBudgetDoc, err)
	}
	boolTrue, boolFalse := true, false
	losingMirror, err := (PublicMutation{
		Ref:          api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000101", Version: "1"},
		Revision:     1,
		ClusterID:    "pcl_01JXYZ00000000000000000101",
		IsContentDup: &boolFalse,
		IsClusterRep: &boolFalse,
		DedupRoles:   []string{},
		Title:        "Losing Cross-Source Mirror",
	}).document()
	if err != nil || losingMirror.ClusterID != "pcl_01JXYZ00000000000000000101" ||
		losingMirror.IsClusterRep == nil || *losingMirror.IsClusterRep || len(losingMirror.DedupRoles) != 0 {
		t.Fatalf("expected losing cluster mirror to preserve empty dedup_roles without synthesis, got %+v err=%v", losingMirror, err)
	}
	contentDup, err := (PublicMutation{
		Ref:          api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01JXYZ00000000000000000102", Version: "1"},
		Revision:     1,
		ClusterID:    "pcl_01JXYZ00000000000000000101",
		IsContentDup: &boolTrue,
		IsClusterRep: &boolFalse,
		Title:        "Duplicate Notice",
	}).document()
	if err != nil || contentDup.IsContentDup == nil || !*contentDup.IsContentDup || len(contentDup.DedupRoles) != 0 {
		t.Fatalf("expected content dup to set is_content_dup=true and empty dedup_roles, got %+v err=%v", contentDup, err)
	}
	factDoc, err := (PublicMutation{
		Ref:      api.PublicRef{Kind: api.PublicFact, Domain: "INF-PROC", ID: "pp_01JXYZ00000000000000000103", Version: "1"},
		Revision: 1,
		Title:    "Project Fact",
	}).document()
	if err != nil || factDoc.ClusterID != "" || factDoc.IsContentDup != nil || factDoc.IsClusterRep != nil || len(factDoc.DedupRoles) != 0 {
		t.Fatalf("expected non-notice fact to omit cluster/dedup fields, got %+v err=%v", factDoc, err)
	}
}

func TestPublicOpenSearchWarmup(t *testing.T) {
	const ns = "public"
	const gen = "00000000000000000000000000000001"
	const aliasPath = "/mq-public-" + ns + "-current/_alias/mq-public-" + ns + "-current"
	const searchPath = "/mq-public-" + ns + "-current/_search"

	var hitsAlias, hitsSearch bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case aliasPath:
			hitsAlias = true
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"mq-public-" + ns + "-" + gen: map[string]any{
					"aliases": map[string]any{
						"mq-public-" + ns + "-current": map[string]any{
							"filter": map[string]any{
								"match_all": map[string]any{
									"_name": "0000000000000000000000000000000a:1700000000000",
								},
							},
						},
					},
				},
			})
		case searchPath:
			hitsSearch = true
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Fatal(err)
			}
			if body["size"] != float64(0) {
				t.Fatalf("expected size=0 warmup query, got %+v", body)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"hits":{"total":{"value":0},"hits":[]}}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, ns, srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := idx.Warmup(context.Background()); err != nil {
		t.Fatalf("Warmup failed: %v", err)
	}
	if !hitsAlias || !hitsSearch {
		t.Fatalf("expected Warmup to hit both alias and search endpoints: alias=%v search=%v", hitsAlias, hitsSearch)
	}

	// Unpublished index returns ErrPublicIndexUnpublished
	srvUnpub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srvUnpub.Close()
	idxUnpub, err := NewPublicOpenSearch(srvUnpub.URL, ns, srvUnpub.Client())
	if err != nil {
		t.Fatal(err)
	}
	if err := idxUnpub.Warmup(context.Background()); err != ErrPublicIndexUnpublished {
		t.Fatalf("expected ErrPublicIndexUnpublished, got %v", err)
	}
}

func TestWave17C1MultiBuyerDocumentJSONArrayAndSingleBuyerScalar(t *testing.T) {
	ref := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01W17C100000000000000001", Version: "1"}
	multi := PublicMutation{
		Ref:      ref,
		Revision: 1,
		Buyers:   []string{"成都天投健康产业投资有限公司", "成都天投地产开发有限公司"},
		Title:    "Joint Buyer Test",
	}
	docMulti, err := multi.document()
	if err != nil {
		t.Fatal(err)
	}
	if docMulti.Buyer != "成都天投健康产业投资有限公司" {
		t.Fatalf("expected scalar doc.Buyer first buyer, got %q", docMulti.Buyer)
	}
	rawMulti, err := json.Marshal(docMulti)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(rawMulti), `"buyer":["成都天投健康产业投资有限公司","成都天投地产开发有限公司"]`) {
		t.Fatalf("expected JSON array buyer in serialized doc, got %s", rawMulti)
	}

	gluedFallback := PublicMutation{
		Ref:      ref,
		Revision: 1,
		Buyer:    "甲人民医院、乙人民医院",
		Title:    "Fallback Split Test",
	}
	docSplit, err := gluedFallback.document()
	if err != nil {
		t.Fatal(err)
	}
	rawSplit, _ := json.Marshal(docSplit)
	if !strings.Contains(string(rawSplit), `"buyer":["甲人民医院","乙人民医院"]`) {
		t.Fatalf("expected fallback split JSON array buyer, got %s", rawSplit)
	}
}

func TestWave17C2BrandEntriesMappingAndSerialization(t *testing.T) {
	aw1 := 8000000.0
	aw2 := 2000000.0
	ref := api.PublicRef{Kind: api.PublicNotice, Domain: "INF-PROC", ID: "ntc_01W17C200000000000000001", Version: "1"}
	mut := PublicMutation{
		Ref:      ref,
		Revision: 1,
		Brands:   []string{"迈瑞", "GE"},
		BrandEntries: []api.PublicBrandEntry{
			{Brand: "迈瑞", AttributionBasis: "item", AwardAmountCNY: &aw1, EffectiveAmountCNY: &aw1},
			{Brand: "GE", AttributionBasis: "item", AwardAmountCNY: &aw2, EffectiveAmountCNY: &aw2},
		},
		Title: "Brand Entries Serialization Test",
	}
	doc, err := mut.document()
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"brand_entries":[{"brand":"迈瑞","attribution_basis":"item"`) {
		t.Fatalf("expected brand_entries in serialized OpenSearch doc, got %s", raw)
	}
}

func TestPublicOpenSearchCallRawRetriesTransientCircuitBreaker(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := attempts.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if n <= 2 {
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"type":"circuit_breaking_exception","reason":"Data too large"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"took":1,"timed_out":false,"_shards":{"total":1,"successful":1,"skipped":0,"failed":0},"hits":{"total":{"value":0},"hits":[]}}`))
	}))
	defer srv.Close()

	idx, err := NewPublicOpenSearch(srv.URL, "miaoqia-public", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	var out map[string]any
	status, err := idx.call(context.Background(), http.MethodPost, "/miaoqia-public-gen/_search", nil, map[string]any{"size": 1}, &out)
	if err != nil || status != http.StatusOK {
		t.Fatalf("expected retry to recover 200 OK, got status=%d err=%v", status, err)
	}
	if attempts.Load() != 3 {
		t.Fatalf("expected 3 attempts (2 retries), got %d", attempts.Load())
	}

	// Non-retryable 400 must fail immediately without retries.
	attempts.Store(0)
	srv400 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts.Add(1)
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"error":{"type":"parsing_exception"}}`))
	}))
	defer srv400.Close()
	idx400, err := NewPublicOpenSearch(srv400.URL, "miaoqia-public", srv400.Client())
	if err != nil {
		t.Fatal(err)
	}
	if st, err := idx400.call(context.Background(), http.MethodPost, "/miaoqia-public-gen/_search", nil, map[string]any{"size": 1}, &out); err == nil || st != http.StatusBadRequest {
		t.Fatalf("expected immediate 400 error, got status=%d err=%v", st, err)
	}
	if attempts.Load() != 1 {
		t.Fatalf("expected 1 attempt on 400, got %d", attempts.Load())
	}
}
