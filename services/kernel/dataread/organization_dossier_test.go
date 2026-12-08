package dataread

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/binding"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
)

const testDossierOrg = "org_01JAAAAAAAAAAAAAAAAAAAAAAA"

func validDossierJSON(overrides map[string]any) string {
	base := map[string]any{
		"basis":              map[string]any{"view": "current", "recorded_cutoff": nil},
		"org_id":             testDossierOrg,
		"requested_org_id":   testDossierOrg,
		"name":               "聚光科技(杭州)股份有限公司",
		"uscc":               "91000000000000000K",
		"identity_basis":     "uscc",
		"registry_confirmed": true,
		"source_coverage":    "public_procurement_notice",
		"rights_tags":        []string{"public:zhejiang-zfcg"},
	}
	for k, v := range overrides {
		if v == nil {
			delete(base, k)
		} else {
			base[k] = v
		}
	}
	b, _ := json.Marshal(base)
	return string(b)
}

func TestReadOrganizationDossierChecksWireContract(t *testing.T) {
	for _, tc := range []struct {
		name      string
		status    int
		response  string
		wantValue bool
		wantErr   bool
		wantCode  int
	}{
		{"happy confirmed", 200, validDossierJSON(map[string]any{
			"registration": map[string]any{
				"org_id":                  testDossierOrg,
				"version":                 1,
				"name":                    "聚光科技(杭州)股份有限公司",
				"uscc":                    "91000000000000000K",
				"name_evidence_ref":       "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"identifier_evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
				"source_id":               "registry-samr",
			},
		}), true, false, 0},
		{"unconfirmed procurement profile allows raw notice typo USCC", 200, validDossierJSON(map[string]any{
			"registry_confirmed": false,
			"uscc":               "91000000000000000A",
		}), true, false, 0},
		{"missing null", 200, `null`, false, false, 0},
		{"basis mismatch", 200, validDossierJSON(map[string]any{
			"basis": map[string]any{"view": "known_at", "recorded_cutoff": "2026-10-20T01:00:00Z"},
		}), false, true, 0},
		{"requested_org_id mismatch", 200, validDossierJSON(map[string]any{
			"requested_org_id": "org_01JAAAAAAAAAAAAAAAAAAAAAAB",
		}), false, true, 0},
		{"empty name fail closed", 200, validDossierJSON(map[string]any{
			"name": "   ",
		}), false, true, 0},
		{"confirmed invalid USCC checksum fail closed", 200, validDossierJSON(map[string]any{
			"registry_confirmed": true,
			"uscc":               "91000000000000000A",
		}), false, true, 0},
		{"registration bad USCC checksum fail closed", 200, validDossierJSON(map[string]any{
			"registry_confirmed": false,
			"uscc":               nil,
			"registration": map[string]any{
				"org_id":                  testDossierOrg,
				"version":                 1,
				"name":                    "企业",
				"uscc":                    "91000000000000000A",
				"name_evidence_ref":       "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"identifier_evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
				"source_id":               "registry-samr",
			},
		}), false, true, 0},
		{"forbidden 403", 403, `{"title":"request rejected","status":403}`, false, true, 403},
		{"not wired 404", 404, `{"title":"not found","status":404}`, false, true, 404},
		{"unavailable 503", 503, `{"title":"unavailable","status":503}`, false, true, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/internal/v1/data/get-organization-dossier" {
					t.Fatalf("unexpected route %s %s", r.Method, r.URL.Path)
				}
				if _, err := reqctx.Decode(r.Header.Get(reqctx.Header)); err != nil {
					t.Errorf("missing reqctx: %v", err)
				}
				ct := "application/json"
				if tc.status >= 400 {
					ct = "application/problem+json"
				}
				w.Header().Set("Content-Type", ct)
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.response)
			}))
			defer server.Close()
			client, err := NewWithHTTPClient(server.URL, &http.Client{Transport: binding.Transport{}})
			if err != nil {
				t.Fatal(err)
			}
			basis := dataapi.Basis{View: dataapi.BasisViewCurrent}
			basis.RecordedCutoff.SetToNull()
			req := dataapi.OrganizationDossierRequest{
				OrgID: testDossierOrg,
				Basis: basis,
			}
			got, err := client.ReadOrganizationDossier(readContext(), req)
			if (err != nil) != tc.wantErr || (got != nil) != tc.wantValue {
				t.Fatalf("got=%#v err=%v (wantValue=%v wantErr=%v)", got, err, tc.wantValue, tc.wantErr)
			}
			if tc.wantCode != 0 {
				var p *Error
				if !errors.As(err, &p) || p.Status != tc.wantCode {
					t.Fatalf("expected *dataread.Error status %d, got %v", tc.wantCode, err)
				}
			}
		})
	}
}

func TestLookupOrganizationsChecksWireContractAndValidation(t *testing.T) {
	clientErr, err := NewWithHTTPClient("http://localhost:1", &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := clientErr.LookupOrganizations(readContext(), dataapi.OrganizationLookupRequest{}); err == nil {
		t.Fatal("expected error when query, name, and uscc are all empty")
	}

	for _, tc := range []struct {
		name     string
		status   int
		response string
		wantLen  int
		wantErr  bool
		wantCode int
	}{
		{"happy mixed confirmed and unconfirmed", 200, `{
			"items":[
				{
					"org_id":"` + testDossierOrg + `",
					"name":"已确认企业",
					"uscc":"91000000000000000K",
					"identity_basis":"uscc",
					"registry_confirmed":true,
					"mention_count":5,
					"award_count":2,
					"buyer_count":0,
					"rights_tags":["public:ccgp"]
				},
				{
					"org_id":"org_01JAAAAAAAAAAAAAAAAAAAAAAB",
					"name":"未确认采购档案企业",
					"uscc":"91000000000000000A",
					"identity_basis":"uscc",
					"registry_confirmed":false,
					"mention_count":1,
					"award_count":1,
					"buyer_count":0,
					"rights_tags":["public:ccgp"]
				}
			]
		}`, 2, false, 0},
		{"confirmed bad checksum fails closed", 200, `{
			"items":[{
				"org_id":"` + testDossierOrg + `",
				"name":"校验失败确认企业",
				"uscc":"91000000000000000A",
				"identity_basis":"uscc",
				"registry_confirmed":true,
				"mention_count":1,
				"award_count":0,
				"buyer_count":1,
				"rights_tags":["public:ccgp"]
			}]
		}`, 0, true, 0},
		{"unwired 404", 404, `{"title":"not found","status":404}`, 0, true, 404},
		{"denied 403", 403, `{"title":"forbidden","status":403}`, 0, true, 403},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/internal/v1/data/lookup-organizations" {
					t.Fatalf("unexpected route %s %s", r.Method, r.URL.Path)
				}
				ct := "application/json"
				if tc.status >= 400 {
					ct = "application/problem+json"
				}
				w.Header().Set("Content-Type", ct)
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.response)
			}))
			defer server.Close()
			client, err := NewWithHTTPClient(server.URL, &http.Client{Transport: binding.Transport{}})
			if err != nil {
				t.Fatal(err)
			}
			var req dataapi.OrganizationLookupRequest
			req.Query.SetTo("企业")
			got, err := client.LookupOrganizations(readContext(), req)
			if (err != nil) != tc.wantErr {
				t.Fatalf("got=%#v err=%v (wantErr=%v)", got, err, tc.wantErr)
			}
			if !tc.wantErr && len(got.Items) != tc.wantLen {
				t.Fatalf("expected %d items, got %d", tc.wantLen, len(got.Items))
			}
			if tc.wantCode != 0 {
				var p *Error
				if !errors.As(err, &p) || p.Status != tc.wantCode {
					t.Fatalf("expected *dataread.Error status %d, got %v", tc.wantCode, err)
				}
			}
		})
	}
}
