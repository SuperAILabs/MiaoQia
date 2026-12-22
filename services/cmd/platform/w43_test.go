package main

import (
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/kernel/canon"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

func TestW43APISymmetryAndOrgGuard(t *testing.T) {
	// 1) "IT软件" query_alias normalizes cleanly to it_software
	q, conflict := normalizePublicQuery(searchapi.PublicQuery{
		Category: "IT软件",
		Brands:   []string{"迈瑞", "GE医疗", "迈瑞"},
		Buyers:   []string{" 上海市同仁医院 "},
		Winners:  []string{" 甲公司 "},
	})
	if conflict != "" {
		t.Fatalf("unexpected conflict: %s", conflict)
	}
	if q.Category != "it_software" {
		t.Fatalf("expected it_software, got %q", q.Category)
	}
	if len(q.Brands) != 2 || q.Brands[0] != "迈瑞" || q.Brands[1] != "GE" {
		t.Fatalf("unexpected normalized brands: %+v", q.Brands)
	}
	if len(q.Buyers) != 1 || q.Buyers[0] != "上海市同仁医院" {
		t.Fatalf("unexpected buyers: %+v", q.Buyers)
	}
	if len(q.Winners) != 1 || q.Winners[0] != "甲公司" {
		t.Fatalf("unexpected winners: %+v", q.Winners)
	}

	// 2) dedup_mode="none" aliases to "raw"
	ar, arConflict := normalizePublicAnalyticsRequest(searchapi.PublicAnalyticsRequest{
		DedupMode: searchapi.PublicDedupMode("none"),
	})
	if arConflict != "" || ar.DedupMode != searchapi.PublicDedupModeRaw {
		t.Fatalf("expected dedup_mode raw, got %q conflict=%q", ar.DedupMode, arConflict)
	}

	// 3) formatDecodeJSONError hints
	for field, want := range map[string]string{
		"dedup_mode": "group_by",
		"sort":       "rank_by",
		"rank_by":    "sort",
	} {
		msg := formatDecodeJSONError(errStr(`json: unknown field "` + field + `"`))
		if !strings.Contains(msg, want) {
			t.Fatalf("hint for %q missing %q: %s", field, want, msg)
		}
	}

	// 4) Sentence-fragment org guard parity in Go
	if !canon.IsJunkOrg("中国建筑第八工程局有限公司联合体投标") {
		t.Fatal("expected sentence fragment org with 联合体投标 to be rejected")
	}
	if canon.IsJunkOrg("中国建筑第八工程局有限公司") {
		t.Fatal("valid legal entity name must not be rejected")
	}
	if canon.SubjectCategoryCodeLabel("it_software") == "" {
		t.Fatal("expected non-empty label for it_software")
	}
}

type errStr string

func (e errStr) Error() string { return string(e) }
