package dataplane

import (
	"context"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestCommit1BNoticeTemporalFallbackAndObservedAt(t *testing.T) {
	f, p := setup(t)
	ctx := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_1",
		Cell:      "cell-01",
		Purpose:   "interactive",
		Principal: reqctx.Principal{ID: "usr_1", Kind: "user"},
	})

	obsStr := "2026-12-03T08:00:00Z"
	// Case 1: missing published_at falls back to observed_at with observed_fallback + estimated=true.
	ntcMissing := "ntc_01JAAAAAAAAAAAAAAAAAAAAA11"
	docMissing := notice(ntcMissing, t1)
	delete(docMissing, "published_at")
	docMissing["observed_at"] = obsStr
	f.versions[ntcMissing] = []map[string]any{docMissing}

	gotMissing, err := p.ReadNotice(ctx, ntcMissing, current)
	if err != nil {
		t.Fatalf("ReadNotice missing published_at err: %v", err)
	}
	if gotMissing.Notice["observed_at"] != obsStr ||
		gotMissing.Notice["published_at_source"] != "observed_fallback" ||
		gotMissing.Notice["published_at_estimated"] != true {
		t.Fatalf("expected observed_fallback provenance and observed_at, got %+v", gotMissing.Notice)
	}
	pubMap, ok := gotMissing.Notice["published_at"].(map[string]any)
	if !ok || pubMap["value"] != obsStr {
		t.Fatalf("expected published_at fallback value=%s, got %+v", obsStr, gotMissing.Notice["published_at"])
	}

	// Case 2: implausible future published_at (> observed_at + 24h) is clamped to observed_at.
	ntcFuture := "ntc_01JAAAAAAAAAAAAAAAAAAAAA12"
	docFuture := notice(ntcFuture, t1)
	docFuture["observed_at"] = obsStr
	docFuture["published_at"] = map[string]any{"value": "2029-10-29T00:00:00Z"}
	f.versions[ntcFuture] = []map[string]any{docFuture}

	gotFuture, err := p.ReadNotice(ctx, ntcFuture, current)
	if err != nil {
		t.Fatal(err)
	}
	if gotFuture.Notice["published_at_source"] != "observed_fallback" ||
		gotFuture.Notice["published_at_estimated"] != true {
		t.Fatalf("expected future published_at fallback to observed_at, got %+v", gotFuture.Notice)
	}

	// Case 3: valid body published_at within +24h keeps notice_body provenance & estimated=false; also in timeline.
	ntcValid := "ntc_01JAAAAAAAAAAAAAAAAAAAAA13"
	docValid := notice(ntcValid, t1)
	docValid["observed_at"] = obsStr
	docValid["published_at"] = map[string]any{"value": "2026-12-03T12:00:00Z"}
	f.versions[ntcValid] = []map[string]any{docValid}

	ppDoc := project(1, t1, ntcMissing, ntcValid)
	f.versions[pp] = []map[string]any{ppDoc}

	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}
	sec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Limit: 10, Basis: current})
	if err != nil {
		t.Fatalf("timeline Section err: %v", err)
	}
	if len(sec.Items) != 2 {
		t.Fatalf("expected 2 timeline items, got %d", len(sec.Items))
	}
	if sec.Items[0]["published_at_source"] != "observed_fallback" || sec.Items[0]["published_at_estimated"] != true || sec.Items[0]["observed_at"] != obsStr {
		t.Fatalf("unexpected item[0] temporal fallback: %+v", sec.Items[0])
	}
	if sec.Items[1]["published_at_source"] != "notice_body" || sec.Items[1]["published_at_estimated"] != false || sec.Items[1]["observed_at"] != obsStr {
		t.Fatalf("unexpected item[1] temporal notice_body: %+v", sec.Items[1])
	}

	// Case 4: Tier 2 portal_list from data-api notice_temporal preserves portal_list + estimated=false across ReadNotice and timeline.
	ntcPortal := "ntc_01JAAAAAAAAAAAAAAAAAAAAA14"
	docPortal := notice(ntcPortal, t1)
	delete(docPortal, "published_at")
	docPortal["observed_at"] = "2026-12-05T08:00:00Z"
	f.versions[ntcPortal] = []map[string]any{docPortal}
	f.tamper = func(reqBody, resp map[string]any) {
		if reqBody["fact_id"] == ntcPortal {
			resp["notice_temporal"] = map[string]any{
				"published_at":           "2026-12-03T16:00:00Z",
				"published_at_source":    "portal_list",
				"published_at_estimated": false,
				"first_observed_at":      "2026-12-05T08:00:00Z",
			}
		}
	}
	gotPortal, err := p.ReadNotice(ctx, ntcPortal, current)
	if err != nil {
		t.Fatalf("ReadNotice portal_list err: %v", err)
	}
	if gotPortal.Notice["published_at_source"] != "portal_list" || gotPortal.Notice["published_at_estimated"] != false {
		t.Fatalf("expected Tier 2 portal_list parity in ReadNotice, got %+v", gotPortal.Notice)
	}
	pubPortal, ok := gotPortal.Notice["published_at"].(map[string]any)
	if !ok || pubPortal["value"] != "2026-12-03T16:00:00Z" {
		t.Fatalf("expected portal_list published_at=2026-12-03T16:00:00Z, got %+v", gotPortal.Notice["published_at"])
	}
	f.versions[pp] = []map[string]any{project(1, t1, ntcPortal)}
	secPortal, err := p.Section(ctx, api.SectionRequest{
		Object:  api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"},
		Section: "notice_timeline",
		Limit:   10,
		Basis:   current,
	})
	if err != nil || len(secPortal.Items) != 1 {
		t.Fatalf("timeline portal_list Section err=%v items=%d", err, len(secPortal.Items))
	}
	if secPortal.Items[0]["published_at_source"] != "portal_list" || secPortal.Items[0]["published_at_estimated"] != false {
		t.Fatalf("expected Tier 2 portal_list parity in timeline, got %+v", secPortal.Items[0])
	}

	// Case 5: v2 notice with earlier first_observed_at (v1) validates body published_at against observed_at, not first_observed_at.
	ntcV2 := "ntc_01JAAAAAAAAAAAAAAAAAAAAA15"
	docV2 := notice(ntcV2, t1)
	docV2["published_at"] = map[string]any{"value": "2026-12-05T00:00:00Z"}
	docV2["observed_at"] = "2026-12-05T08:00:00Z"
	f.versions[ntcV2] = []map[string]any{docV2}
	prevTamper := f.tamper
	f.tamper = func(reqBody, resp map[string]any) {
		if reqBody["fact_id"] == ntcV2 {
			resp["notice_temporal"] = map[string]any{
				"published_at":           "2026-12-05T00:00:00Z",
				"published_at_source":    "notice_body",
				"published_at_estimated": false,
				"first_observed_at":      "2026-12-01T08:00:00Z",
			}
			return
		}
		if prevTamper != nil {
			prevTamper(reqBody, resp)
		}
	}
	gotV2, err := p.ReadNotice(ctx, ntcV2, current)
	if err != nil {
		t.Fatalf("ReadNotice v2 err: %v", err)
	}
	if gotV2.Notice["published_at_source"] != "notice_body" || gotV2.Notice["published_at_estimated"] != false {
		t.Fatalf("expected v2 body published_at validated against observed_at, got %+v", gotV2.Notice)
	}
	pubV2, ok := gotV2.Notice["published_at"].(map[string]any)
	if !ok || pubV2["value"] != "2026-12-05T00:00:00Z" {
		t.Fatalf("expected v2 published_at=2026-12-05T00:00:00Z, got %+v", gotV2.Notice["published_at"])
	}
	_ = time.UTC
}
