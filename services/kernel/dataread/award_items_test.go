package dataread

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/binding"
)

func TestSearchAwardItemsChecksWireContract(t *testing.T) {
	validBody := map[string]any{
		"total_quotes":           1,
		"comparable_quotes":      1,
		"distinct_project_count": 1,
		"matched_source_count":   1,
		"quote_source_breakdown": map[string]int64{"body_item": 1},
		"unit_distribution":      map[string]int64{"台": 1},
		"date_bounds": map[string]any{
			"earliest_published_at": "2026-10-01T00:00:00Z",
			"latest_published_at":   "2026-12-17T00:00:00Z",
		},
		"region_bounds": []string{"330000"},
		"price_groups": []map[string]any{
			{
				"brand_canonical":        "迈瑞",
				"model_norm":             "N15",
				"unit":                   "台",
				"comparable_count":       1,
				"distinct_project_count": 1,
				"min_unit_price_cny":     120000.0,
				"p25_unit_price_cny":     120000.0,
				"p50_unit_price_cny":     120000.0,
				"p75_unit_price_cny":     120000.0,
				"max_unit_price_cny":     120000.0,
				"tax_regime_mix":         map[string]int64{"tax_included": 1},
			},
		},
		"items": []map[string]any{
			{
				"quote_id":                 "aiq_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"notice_id":                "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"notice_type":              "award",
				"project_id":               "pp_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"lot_key_norm":             "1",
				"quote_source":             "body_item",
				"item_name":                "多参数监护仪",
				"brand_raw":                "迈瑞",
				"brand_canonical":          "迈瑞",
				"model_raw":                "N15",
				"model_norm":               "N15",
				"region_code":              "330100",
				"province_code":            "330000",
				"categories":               []string{"medical_equipment"},
				"observed_at":              "2026-12-17T08:00:00Z",
				"unit_price_cny":           120000.0,
				"quantity_unit_norm":       "台",
				"unit_price_unit_norm":     "台",
				"tax_regime":               "tax_included",
				"price_basis":              "explicit_unit_price",
				"is_comparable_unit_price": true,
				"comparability_reason":     "explicit_discrete_unit_price",
				"arithmetic_checked":       true,
				"arithmetic_consistent":    true,
				"evidence_refs": map[string]string{
					"item":       "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
					"unit_price": "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
				},
			},
		},
		"has_more": false,
	}

	var status int
	var payload string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/v1/data/search-award-items" {
			t.Fatalf("unexpected path: %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(payload))
	}))
	defer srv.Close()

	client, err := NewWithHTTPClient(srv.URL, &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatalf("NewWithHTTPClient: %v", err)
	}
	ctx := readContext()

	status = 200
	b, _ := json.Marshal(validBody)
	payload = string(b)
	req := dataapi.AwardItemSearchRequest{}
	req.Brand.SetTo("迈瑞")
	res, err := client.SearchAwardItems(ctx, req)
	if err != nil {
		t.Fatalf("happy path failed: %v", err)
	}
	if res.ComparableQuotes != 1 || len(res.PriceGroups) != 1 || len(res.Items) != 1 {
		t.Fatalf("unexpected result: %+v", res)
	}

	// Reject malformed quote_id violating ogen validation.
	bad := validBody
	badItems := []map[string]any{
		{
			"quote_id":                 "bad_id",
			"notice_id":                "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA",
			"notice_type":              "award",
			"lot_key_norm":             "1",
			"quote_source":             "body_item",
			"item_name":                "监护仪",
			"categories":               []string{"medical_equipment"},
			"observed_at":              "2026-12-17T08:00:00Z",
			"quantity_unit_norm":       "台",
			"unit_price_unit_norm":     "台",
			"tax_regime":               "tax_included",
			"price_basis":              "explicit_unit_price",
			"is_comparable_unit_price": false,
			"comparability_reason":     "no_unit_price",
			"arithmetic_checked":       false,
		},
	}
	bad["items"] = badItems
	bBad, _ := json.Marshal(bad)
	payload = string(bBad)
	if _, err := client.SearchAwardItems(ctx, req); err == nil {
		t.Fatal("expected contract validation error for malformed quote_id")
	}
}
