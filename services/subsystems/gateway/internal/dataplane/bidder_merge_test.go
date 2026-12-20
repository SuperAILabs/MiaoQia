package dataplane

import "testing"

func TestWS2AwardContractNoDoubleCountAndPositiveMoney(t *testing.T) {
	// 1) pp_01M98ETJQN3ZVDQGTNB6D348DD pattern: contract (137,100) + award (137,100) for same winner -> 137,100 (never 274,200).
	item := map[string]any{}
	members := []*fact{
		{
			raw: map[string]any{
				"notice_type": "award",
				"title":       map[string]any{"value": "某设备采购中标公告"},
				"lots": []any{
					map[string]any{
						"lot_key": "1",
						"bid_results": []any{
							map[string]any{
								"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAA701",
								"stage":      "award",
								"is_winner":  true,
								"price_kind": "total",
								"bidder":     map[string]any{"name_raw": "上海懿婵贸易有限公司"},
								"price":      map[string]any{"value": "137100", "currency": "CNY"},
							},
						},
					},
				},
			},
		},
		{
			raw: map[string]any{
				"notice_type": "contract",
				"title":       map[string]any{"value": "某设备采购合同公告"},
				"contract": map[string]any{
					"supplier": map[string]any{"name_raw": "上海懿婵贸易有限公司"},
					"amount":   map[string]any{"value": "137100", "currency": "CNY"},
				},
				"lots": []any{map[string]any{"lot_key": "1"}},
			},
		},
	}
	if err := enrichSummaryFromNoticeRefsWithLotContext(item, members, true, nil); err != nil {
		t.Fatalf("enrich failed: %v", err)
	}
	wins, _ := item["winners"].([]any)
	if len(wins) != 1 {
		t.Fatalf("expected 1 winner, got %d", len(wins))
	}
	wm := wins[0].(map[string]any)
	gotPrice, _ := wm["price"].(map[string]any)["value"].(string)
	if gotPrice != "137100" {
		t.Fatalf("expected winner price 137100 (no 2x contract+award sum), got %q", gotPrice)
	}

	// 2) Distinct explicit lots for same winner within award stage still sum cleanly.
	dst := []any{}
	idxByName := map[string]int{}
	seenIDs := map[string]bool{}
	stages := map[string]string{}
	dst = appendAggregatedWinnersWithStage(dst, idxByName, seenIDs, stages, []any{
		map[string]any{
			"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAA711",
			"stage":      "award",
			"is_winner":  true,
			"lot_key":    "seg:1",
			"price_kind": "total",
			"bidder":     map[string]any{"name_raw": "甲医疗器械有限公司"},
			"price":      map[string]any{"value": "100000", "currency": "CNY"},
		},
	}, "award", true)
	dst = appendAggregatedWinnersWithStage(dst, idxByName, seenIDs, stages, []any{
		map[string]any{
			"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAA712",
			"stage":      "award",
			"is_winner":  true,
			"lot_key":    "seg:2",
			"price_kind": "total",
			"bidder":     map[string]any{"name_raw": "甲医疗器械有限公司"},
			"price":      map[string]any{"value": "200000", "currency": "CNY"},
		},
	}, "award", true)
	if len(dst) != 1 {
		t.Fatalf("expected 1 merged multi-lot winner, got %d", len(dst))
	}
	if got := dst[0].(map[string]any)["price"].(map[string]any)["value"].(string); got != "300000" {
		t.Fatalf("expected distinct-lot sum 300000, got %q", got)
	}

	// 3) Cross-stage award vs contract with differing lot_key strings NEVER sum.
	dst2 := []any{}
	idx2 := map[string]int{}
	seen2 := map[string]bool{}
	st2 := map[string]string{}
	dst2 = appendAggregatedWinnersWithStage(dst2, idx2, seen2, st2, []any{
		map[string]any{
			"stage":      "award",
			"is_winner":  true,
			"lot_key":    "1",
			"price_kind": "total",
			"bidder":     map[string]any{"name_raw": "乙设备公司"},
			"price":      map[string]any{"value": "500000", "currency": "CNY"},
		},
	}, "contract", false)
	dst2 = appendAggregatedWinnersWithStage(dst2, idx2, seen2, st2, []any{
		map[string]any{
			"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAA721",
			"stage":      "award",
			"is_winner":  true,
			"lot_key":    "seg:1",
			"price_kind": "total",
			"bidder":     map[string]any{"name_raw": "乙设备公司"},
			"price":      map[string]any{"value": "500000", "currency": "CNY"},
		},
	}, "award", true)
	if got := dst2[0].(map[string]any)["price"].(map[string]any)["value"].(string); got != "500000" {
		t.Fatalf("expected cross-stage price 500000, got %q", got)
	}

	// 4) extractNoticeMoney rejects zero / negative values.
	for _, bad := range []string{"0", "0.00", "-100", "", "abc"} {
		if _, ok := extractNoticeMoney(map[string]any{"budget": map[string]any{"value": bad, "currency": "CNY"}}, "budget"); ok {
			t.Fatalf("expected extractNoticeMoney to reject %q", bad)
		}
	}
	if _, ok := extractNoticeMoney(map[string]any{"budget": map[string]any{"value": "1234.56", "currency": "CNY"}}, "budget"); !ok {
		t.Fatalf("expected extractNoticeMoney to accept positive money")
	}
}
