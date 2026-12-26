package dataplane

import (
	"testing"

	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestStageF1ReadNoticeEnrichmentAndHonestSectionAvailability(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_f1")
	orgID := "org_01W17C20000000000000000001"
	f.orgEnabled = true
	f.versions = map[string][]map[string]any{
		ntc1: {
			{
				"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format("2006-01-02T15:04:05Z"),
				"notice_type": "award", "title": text("夹具两标段中标公告"), "rights_tags": []any{"corpus:x"},
				"lots": []any{
					map[string]any{
						"lot_key": "1",
						"requirements": []any{
							map[string]any{"type": "qualification", "text": text("本项目专门面向中小企业采购")},
						},
						"bid_results": []any{
							map[string]any{
								"stage": "award", "is_winner": true, "price_kind": "total",
								"bidder": map[string]any{"name_raw": "甲公司"},
								"price":  map[string]any{"value": "100000.50", "currency": "CNY"},
							},
						},
					},
					map[string]any{
						"lot_key": "2",
						"bid_results": []any{
							map[string]any{
								"stage": "award", "is_winner": true, "price_kind": "total",
								"bidder": map[string]any{"name_raw": "乙公司"},
								"price":  map[string]any{"value": "200000.25", "currency": "CNY"},
							},
						},
					},
				},
			},
		},
	}
	f.orgDossiers = map[string]func(body map[string]any) (int, any){
		orgID: func(body map[string]any) (int, any) {
			return 200, map[string]any{
				"basis":              body["basis"],
				"org_id":             orgID,
				"requested_org_id":   orgID,
				"name":               "夹具测试公司",
				"identity_basis":     "name_only",
				"registry_confirmed": false,
				"source_coverage":    "public_mentions",
				"rights_tags":        []string{"public:test"},
				"section_availability": map[string]string{
					"won_history":      "available",
					"procured_history": "empty",
					"supplied_brands":  "empty",
				},
			}
		},
	}

	nd, err := p.ReadNotice(ctx, ntc1, current)
	if err != nil {
		t.Fatalf("ReadNotice failed: %v", err)
	}
	if nd.Notice["sme_reserved"] != true {
		t.Fatalf("expected sme_reserved=true, got %+v", nd.Notice["sme_reserved"])
	}
	aw, _ := nd.Notice["award_amount"].(map[string]any)
	if aw == nil || aw["value"] != "300000.75" {
		t.Fatalf("expected summed multi-lot award_amount 300000.75, got %+v", nd.Notice["award_amount"])
	}
	lots, _ := nd.Notice["lots"].([]any)
	l0, _ := lots[0].(map[string]any)
	if wins, _ := l0["winners"].([]any); len(wins) != 1 {
		t.Fatalf("expected lot[0].winners len=1, got %+v", l0["winners"])
	}
	if elig, _ := nd.Notice["eligibility"].([]map[string]any); len(elig) == 0 {
		t.Fatalf("expected eligibility populated, got %+v", nd.Notice["eligibility"])
	}

	sec, err := p.Section(ctx, api.SectionRequest{
		Object: api.Object{ID: orgID, Type: "organization", InfoDomain: "INF-ENTREG"},
		Section: "summary", Basis: current, Limit: 20,
	})
	if err != nil || len(sec.Items) != 1 {
		t.Fatalf("Section summary failed: %+v err=%v", sec, err)
	}
	avail, _ := sec.Items[0]["section_availability"].(map[string]string)
	if avail["won_history"] != "available" || avail["procured_history"] != "empty" || avail["supplied_brands"] != "empty" {
		t.Fatalf("expected honest section_availability, got %+v", avail)
	}
}
