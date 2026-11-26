package dataread

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync/atomic"
	"testing"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/binding"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

func TestClientPostsClosedReadAndCarriesContext(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/internal/v1/data/get-fact" {
			t.Fatalf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		if r.Header.Get(reqctx.Header) == "" {
			t.Fatal("missing request context")
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if body["fact_id"] != "pp_abc" {
			t.Fatalf("unexpected body: %#v", body)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"basis":{"view":"current","recorded_cutoff":null},"fact":{"id":"pp_abc","version":1}}`))
	}))
	defer server.Close()
	client, err := NewWithHTTPClient(server.URL, &http.Client{Transport: transportWithContext{base: http.DefaultTransport}})
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_a", Kind: "user"}, Purpose: "interactive"})
	var out map[string]any
	if err := client.GetFact(ctx, "pp_abc", Basis{View: "current"}, nil, &out); err != nil {
		t.Fatal(err)
	}
	if out["fact"].(map[string]any)["id"] != "pp_abc" {
		t.Fatalf("unexpected response: %#v", out)
	}
}

type transportWithContext struct{ base http.RoundTripper }

func (t transportWithContext) RoundTrip(r *http.Request) (*http.Response, error) {
	r = r.Clone(r.Context())
	c, ok := reqctx.From(r.Context())
	if !ok {
		return nil, reqctx.ErrMissing
	}
	r.Header.Set(reqctx.Header, reqctx.Encode(c))
	return t.base.RoundTrip(r)
}

func TestClientMapsServerErrorsAndRejectsOversizedResponses(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/v1/data/get-fact" {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"title":"unavailable","status":503,"code":"source_unavailable"}`))
			return
		}
		_, _ = w.Write(make([]byte, maxResponseBytes+1))
	}))
	defer server.Close()
	client, err := NewWithHTTPClient(server.URL, http.DefaultClient)
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "usr_a", Kind: "user"}, Purpose: "interactive"})
	err = client.GetFact(ctx, "pp_abc", Basis{View: "current"}, nil, &map[string]any{})
	var dataErr *Error
	if !errors.As(err, &dataErr) || dataErr.Code != "source_unavailable" || dataErr.Status != 503 {
		t.Fatalf("unexpected error: %v", err)
	}

	oversize := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(make([]byte, maxResponseBytes+1))
	}))
	defer oversize.Close()
	oversizeClient, err := NewWithHTTPClient(oversize.URL, http.DefaultClient)
	if err != nil {
		t.Fatal(err)
	}
	if err := oversizeClient.GetFact(ctx, "pp_abc", Basis{View: "current"}, nil, &map[string]any{}); err == nil {
		t.Fatal("oversized response accepted")
	}
}

func TestGeneratedServerOverrideCannotForwardContext(t *testing.T) {
	var leaked atomic.Bool
	sink := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		leaked.Store(true)
	}))
	defer sink.Close()
	client, err := NewWithHTTPClient("http://localhost:1", &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	other, err := url.Parse(sink.URL)
	if err != nil {
		t.Fatal(err)
	}
	ctx := dataapi.WithServerURL(readContext(), other)
	if _, err := client.ReadFact(ctx, factRequest("ntc_fixture", Basis{View: "current"}, nil)); err == nil || leaked.Load() {
		t.Fatal("generated server override accepted")
	}
}

func TestReadFactsBatchValidatesCurrentBasisAndItems(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/v1/data/get-facts-batch" {
			t.Fatalf("unexpected path: %s", r.URL.Path)
		}
		var req dataapi.FactBatchRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.Items) != 2 {
			t.Fatalf("invalid batch request: %v %+v", err, req)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"basis":{"view":"current","recorded_cutoff":null},"items":[{"id":"ntc_1","version":1},{"id":"ntc_2","version":3}]}`))
	}))
	defer server.Close()
	client, err := NewWithHTTPClient(server.URL, &http.Client{Transport: transportWithContext{base: http.DefaultTransport}})
	if err != nil {
		t.Fatal(err)
	}
	basis := dataapi.Basis{View: dataapi.BasisViewCurrent}
	basis.RecordedCutoff.SetToNull()
	res, err := client.ReadFactsBatch(readContext(), dataapi.FactBatchRequest{
		Basis: basis,
		Items: []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}, {FactID: "ntc_2", Version: 3}},
	})
	if err != nil || res == nil || len(res.Items) != 2 {
		t.Fatalf("ReadFactsBatch failed: err=%v res=%+v", err, res)
	}
	if _, err := client.ReadFactsBatch(readContext(), dataapi.FactBatchRequest{
		Basis: dataapi.Basis{View: dataapi.BasisViewKnownAt},
		Items: []dataapi.FactBatchItem{{FactID: "ntc_1", Version: 1}},
	}); err == nil {
		t.Fatal("expected known_at batch request to fail")
	}
}
