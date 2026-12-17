package dataplane

import (
	"fmt"
	"strings"
	"testing"
)

func TestPageStableUnderConcurrentInsertAndDelete(t *testing.T) {
	initial := make([]map[string]any, 0, 5)
	for i := 1; i <= 5; i++ {
		initial = append(initial, map[string]any{
			"notice_id":              fmt.Sprintf("ntc_%02d", i),
			"effective_published_at": fmt.Sprintf("2026-12-%02dT00:00:00Z", i),
		})
	}

	p1, off1, anch1, err := pageStable("notice_timeline", initial, "", "", 2)
	if err != nil {
		t.Fatalf("page 1 error: %v", err)
	}
	if len(p1) != 2 || off1 != "2" || !strings.HasPrefix(anch1, sectionCursorV2Prefix) {
		t.Fatalf("unexpected page 1 items=%d off=%q anch=%q", len(p1), off1, anch1)
	}

	// Simulate concurrent insertion BEFORE ntc_02 (which shifted ntc_02 from idx=1 to idx=2)
	withInsert := []map[string]any{
		initial[0],
		{"notice_id": "ntc_01b", "effective_published_at": "2026-12-01T12:00:00Z"},
		initial[1], // ntc_02 anchor is now at idx=2
		initial[2],
		initial[3],
		initial[4],
	}
	p2Insert, _, _, err := pageStable("notice_timeline", withInsert, off1, anch1, 2)
	if err != nil {
		t.Fatalf("page 2 with insert error: %v", err)
	}
	if len(p2Insert) != 2 || p2Insert[0]["notice_id"] != "ntc_03" || p2Insert[1]["notice_id"] != "ntc_04" {
		t.Fatalf("expected ntc_03, ntc_04 after anchor without duplicating ntc_02; got %#v", p2Insert)
	}

	// Simulate concurrent deletion of initial[0] AND anchor initial[1] (ntc_02 disappears)
	withAnchorDeleted := []map[string]any{
		initial[2], // 2026-12-03 > anchor key 2026-12-02
		initial[3],
		initial[4],
	}
	p2Delete, _, _, err := pageStable("notice_timeline", withAnchorDeleted, off1, anch1, 2)
	if err != nil {
		t.Fatalf("page 2 with anchor deleted error: %v", err)
	}
	if len(p2Delete) != 2 || p2Delete[0]["notice_id"] != "ntc_03" || p2Delete[1]["notice_id"] != "ntc_04" {
		t.Fatalf("expected ntc_03, ntc_04 by sortKey fallback when anchor deleted; got %#v", p2Delete)
	}
}

func TestPageStableHandlesDescendingOrgHistoryAnchorFallback(t *testing.T) {
	desc := []map[string]any{
		{"project_id": "pp_5", "published_at": "2026-12-05T00:00:00Z"},
		{"project_id": "pp_4", "published_at": "2026-12-04T00:00:00Z"},
		{"project_id": "pp_3", "published_at": "2026-12-03T00:00:00Z"},
		{"project_id": "pp_2", "published_at": "2026-12-02T00:00:00Z"},
	}
	_, off1, anch1, err := pageStable("won_history", desc, "", "", 2)
	if err != nil {
		t.Fatalf("page 1 error: %v", err)
	}
	// Anchor pp_4 deleted concurrently; pp_3 (2026-12-03 < 2026-12-04) must come next without skipping to pp_2
	mutated := []map[string]any{desc[0], desc[2], desc[3]}
	p2, off2, anch2, err := pageStable("won_history", mutated, off1, anch1, 2)
	if err != nil {
		t.Fatalf("page 2 error: %v", err)
	}
	if off2 != "" || anch2 != "" || len(p2) != 2 || p2[0]["project_id"] != "pp_3" || p2[1]["project_id"] != "pp_2" {
		t.Fatalf("unexpected desc fallback result: items=%#v off=%q anch=%q", p2, off2, anch2)
	}
}
