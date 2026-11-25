package search

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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
