package bff

import (
	"context"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

func TestW3CEvidenceProjectHygiene(t *testing.T) {
	eDoc := &api.Evidence{
		ID:          "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Kind:        "document",
		RecordValue: "real-looking-value",
		Source: api.EvidenceSource{
			Name:      "sjtu-cg",
			Title:     "No HTTP URL",
			URL:       "urn:local:sjtu-cg:123",
			Reachable: true,
		},
	}
	var outDoc Evidence
	project(eDoc, api.FullText, &outDoc)
	if outDoc.Source.Reachable == nil || *outDoc.Source.Reachable {
		t.Fatalf("expected non-HTTP URL reachable=false, got %+v", outDoc.Source.Reachable)
	}
	if outDoc.RecordValue != "real-looking-value" {
		t.Fatalf("expected document kind FullText RecordValue preserved, got %q", outDoc.RecordValue)
	}

	var outExcerpt Evidence
	project(eDoc, api.Excerpt, &outExcerpt)
	if outExcerpt.RecordValue != "" {
		t.Fatalf("expected Excerpt RecordValue stripped, got %q", outExcerpt.RecordValue)
	}

	metaDoc := *eDoc
	metaDoc.MetadataOnly = true
	var outMeta Evidence
	project(&metaDoc, api.FullText, &outMeta)
	if outMeta.RecordValue != "" {
		t.Fatalf("expected MetadataOnly RecordValue stripped, got %q", outMeta.RecordValue)
	}

	for _, bad := range []string{"None", "<nil>", "null", "  null  "} {
		e := &api.Evidence{
			ID:          "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
			Kind:        "record",
			RecordValue: bad,
			Source: api.EvidenceSource{
				Name:      "ccgp",
				URL:       "https://example.com/notice/1",
				Reachable: true,
			},
		}
		var out Evidence
		project(e, api.FullText, &out)
		if out.Source.Reachable == nil || !*out.Source.Reachable {
			t.Fatalf("expected https URL reachable=true, got %+v", out.Source.Reachable)
		}
		if out.RecordValue != "" {
			t.Fatalf("expected sentinel RecordValue %q stripped, got %q", bad, out.RecordValue)
		}
	}
}

func TestW3CCapabilitiesOpenAPISelfDescription(t *testing.T) {
	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	svc := &Service{
		Authz: decider(func(authz.Request) (bool, error) { return true, nil }),
		Capabilities: &stubCapReader{
			fn: func(context.Context) (*api.CapabilitiesSnapshot, error) {
				return &api.CapabilitiesSnapshot{GeneratedAt: time.Now().UTC()}, nil
			},
		},
	}
	view, err := svc.GetCapabilities(user)
	if err != nil {
		t.Fatalf("GetCapabilities: %v", err)
	}
	if view.OpenAPIURL != "/v1/openapi.json" {
		t.Fatalf("expected openapi_url=/v1/openapi.json, got %q", view.OpenAPIURL)
	}
	if len(view.Endpoints) == 0 {
		t.Fatal("expected non-empty endpoints from embedded openapi spec")
	}
	foundCaps, foundBatch := false, false
	for _, ep := range view.Endpoints {
		if ep.Method == "GET" && ep.Path == "/v1/capabilities" {
			foundCaps = true
		}
		if ep.Method == "POST" && ep.Path == "/v1/objects/batch" {
			foundBatch = true
		}
	}
	if !foundCaps || !foundBatch {
		t.Fatalf("expected capabilities and objects/batch endpoints, foundCaps=%v foundBatch=%v", foundCaps, foundBatch)
	}
}

type stubBatchNoticePublic struct {
	stubStage1Public
	readFn func(context.Context, string, api.Basis) (*api.NoticeData, error)
}

func (s stubBatchNoticePublic) ReadNotice(ctx context.Context, id string, b api.Basis) (*api.NoticeData, error) {
	return s.readFn(ctx, id, b)
}

func TestW3CBatchObjectsNoticeRouting(t *testing.T) {
	ppOK := "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"
	ntcLinked := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA"
	ntcStandalone := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAB"
	ntcMissing := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAC"

	user := reqctx.With(context.Background(), reqctx.Context{
		Tenant:    "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA",
		Cell:      "cell-01",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	pub := stubBatchNoticePublic{
		stubStage1Public: stubStage1Public{
			resolveFn: func(_ context.Context, id string, _ api.Basis) (*api.Object, error) {
				if id == ppOK {
					return &api.Object{ID: ppOK, Type: "procurement_project", Name: "Linked Project", InfoDomain: "INF-PROC", Region: "330100"}, nil
				}
				return nil, api.ErrNotFound
			},
			sectionFn: func(_ context.Context, req api.SectionRequest) (*api.SectionData, error) {
				return &api.SectionData{Status: "ok", Basis: req.Basis, Items: []map[string]any{{"id": req.Object.ID}}}, nil
			},
		},
		readFn: func(_ context.Context, id string, _ api.Basis) (*api.NoticeData, error) {
			switch id {
			case ntcLinked:
				return &api.NoticeData{ID: id, ProjectID: ppOK, InfoDomain: "INF-PROC", Region: "330100"}, nil
			case ntcStandalone:
				return &api.NoticeData{ID: id, ProjectID: "", InfoDomain: "INF-PROC", Region: "330100"}, nil
			default:
				return nil, api.ErrNotFound
			}
		},
	}
	svc := &Service{
		Authz:        decider(func(authz.Request) (bool, error) { return true, nil }),
		Public:       pub,
		Entitlements: domainEntitlements(func(context.Context, api.Object) (bool, error) { return true, nil }),
		Meter:        newRecordingQuotaMeter(100, 0),
	}
	resp, err := svc.BatchObjects(user, BatchObjectsInput{
		ObjectIDs: []string{ntcLinked, ntcStandalone, ntcMissing},
		Sections:  []string{"summary"},
	}, "")
	if err != nil {
		t.Fatalf("BatchObjects: %v", err)
	}
	if len(resp.Items) != 3 {
		t.Fatalf("expected 3 items, got %d", len(resp.Items))
	}
	if resp.Items[0].Status != "ok" || resp.Items[0].ObjectID != ppOK {
		t.Fatalf("expected linked ntc_ resolved to %s ok, got %+v", ppOK, resp.Items[0])
	}
	if resp.Items[1].Status != "not_found" || resp.Items[1].ReasonCode != "notice_not_linked_to_project" {
		t.Fatalf("expected standalone ntc_ not_found, got %+v", resp.Items[1])
	}
	if resp.Items[2].Status != "not_found" || resp.Items[2].ReasonCode != "object_not_found" {
		t.Fatalf("expected missing ntc_ not_found, got %+v", resp.Items[2])
	}
}
