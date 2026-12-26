package dataplane

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/binding"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

// 夹具（FIXTURE）：标识只借用登记前缀的格式，名称与地区为虚构。
const (
	pp   = "pp_01JAAAAAAAAAAAAAAAAAAAAAAA"
	ntc1 = "ntc_01JAAAAAAAAAAAAAAAAAAAAAAB"
	ntc2 = "ntc_01JAAAAAAAAAAAAAAAAAAAAAAC"
	ntc3 = "ntc_01JAAAAAAAAAAAAAAAAAAAAAAD"
)

var (
	t1 = time.Date(2026, 10, 20, 1, 0, 0, 0, time.UTC)
	t2 = time.Date(2026, 10, 22, 1, 0, 0, 0, time.UTC)
)

func text(v string) map[string]any {
	return map[string]any{"value": v, "prov": map[string]any{"evidence_ref": "ev_x"}}
}

func lot(key, cat string) map[string]any {
	return map[string]any{"id": "lot_" + strings.Repeat(key, 26), "lot_key": key,
		"items": []any{map[string]any{"id": "itm_x", "name": text("管材"), "categories": []any{map[string]any{"scheme": "s", "scheme_version": "1", "code": cat}}}}}
}

func project(version int, at time.Time, refs ...string) map[string]any {
	var nr []any
	for _, r := range refs {
		nr = append(nr, map[string]any{"id": r, "version": 1})
	}
	return map[string]any{"id": pp, "version": version, "info_domain": "INF-PROC", "recorded_at": at.Format(time.RFC3339),
		"rights_tags": []any{"corpus:x"}, "snapshot_ref": "snp_x", "revision_ref": "exr_x", "classification": "public",
		"stage": "awarded", "title": text(fmt.Sprintf("夹具供水管网项目 v%d", version)), "buyer": map[string]any{"name_raw": "夹具水务公司", "prov": map[string]any{}},
		"location": map[string]any{"code": "330881", "prov": map[string]any{}}, "notice_ids": refs, "notice_refs": nr,
		"lots": []any{lot("A", "CAT-PIPE-PE"), lot("B", "CAT-VALVE"), lot("C", "CAT-PIPE-PE")}}
}

func notice(id string, at time.Time) map[string]any {
	return map[string]any{"id": id, "version": 1, "info_domain": "INF-PROC", "recorded_at": at.Format(time.RFC3339),
		"notice_type": "tender", "title": text("夹具公告 " + id), "rights_tags": []any{"corpus:x"},
		"procurement_category": "works",
		"location":             map[string]any{"code": "420100", "name_raw": "武汉市"},
		"budget":               map[string]any{"value": "1500000", "currency": "CNY"},
		"decision_brief":       map[string]any{"summary": "市政管网施工总承包项目"}}
}

// fakeDataAPI 模拟 data-api 的 get-fact：按 current / known_at 与固定版本选版本；只接受租户内的交互式用户主体；
// deny 中的事实对该租户按来源权利拒绝（403）。tamper 篡改响应用于反例。
type fakeDataAPI struct {
	mu          sync.Mutex
	versions    map[string][]map[string]any
	deny        map[string]string // 事实 → 被拒绝的租户
	tamper      func(body map[string]any, resp map[string]any)
	calls       []map[string]any
	contexts    []reqctx.Context
	orgEnabled  bool
	orgDossiers map[string]func(body map[string]any) (int, any)
	orgLookup   func(body map[string]any) (int, any)
}

func (f *fakeDataAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if r.URL.Path == "/internal/v1/data/resolve-evidence" {
		rc, err := reqctx.Decode(r.Header.Get(reqctx.Header))
		if err != nil || rc.Principal.Kind != "user" || rc.Tenant == "" || rc.Purpose != "interactive" {
			w.WriteHeader(403)
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		ref, _ := body["evidence_ref"].(string)
		w.Header().Set("Content-Type", "application/json")
		if ref == "ev_MISSING" {
			_, _ = w.Write([]byte("null"))
			return
		}
		resp := map[string]any{
			"kind": "doc",
			"evidence": map[string]any{
				"id":            ref,
				"display_level": "excerpt",
				"snapshot_ref":  "snp_01JAAAAAAAAAAAAAAAAAAAAAAA",
				"source_id":     "synthetic-fixture",
				"source_key":    "https://example.invalid/notice/1",
				"observed_at":   t1.Format(time.RFC3339),
				"locator":       map[string]any{"block": 0, "char_start": 0, "char_end": 4},
				"snippet":       "报价上限 500 万元",
				"context":       nil,
				"derivation":    nil,
				"object_id":     pp,
				"notice_id":     ntc1,
				"region_code":   "420100",
				"source_title":  "市政给水工程招标公告",
				"source_url":    "https://example.invalid/notice/1",
			},
		}
		if ref == "ev_UNLINKED" {
			evMap := resp["evidence"].(map[string]any)
			evMap["object_id"] = nil
		}
		if ref == "ev_OVERSIZED" {
			evMap := resp["evidence"].(map[string]any)
			evMap["display_level"] = "full_text"
			evMap["source_title"] = strings.Repeat("标", 600)
			evMap["snippet"] = strings.Repeat("摘", 4500)
			evMap["context"] = strings.Repeat("文", 20500)
		}
		_ = json.NewEncoder(w).Encode(resp)
		return
	}
	if r.URL.Path == "/internal/v1/data/get-organization-dossier" || r.URL.Path == "/internal/v1/data/lookup-organizations" {
		rc, err := reqctx.Decode(r.Header.Get(reqctx.Header))
		if err != nil || rc.Principal.Kind != "user" || rc.Tenant == "" || rc.Purpose != "interactive" {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(403)
			_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
			return
		}
		if !f.orgEnabled {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(404)
			_, _ = w.Write([]byte(`{"title":"not found","status":404}`))
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.calls = append(f.calls, body)
		f.contexts = append(f.contexts, rc)
		if r.URL.Path == "/internal/v1/data/lookup-organizations" {
			if f.orgLookup == nil {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"items":[]}`))
				return
			}
			statusCode, payload := f.orgLookup(body)
			if statusCode >= 400 {
				w.Header().Set("Content-Type", "application/problem+json")
			} else {
				w.Header().Set("Content-Type", "application/json")
			}
			w.WriteHeader(statusCode)
			_ = json.NewEncoder(w).Encode(payload)
			return
		}
		orgID, _ := body["org_id"].(string)
		if f.deny[orgID] == rc.Tenant {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(403)
			_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
			return
		}
		fn := f.orgDossiers[orgID]
		if fn == nil {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte("null"))
			return
		}
		statusCode, payload := fn(body)
		if statusCode >= 400 {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(statusCode)
			_ = json.NewEncoder(w).Encode(payload)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(statusCode)
		if payload == nil {
			_, _ = w.Write([]byte("null"))
			return
		}
		_ = json.NewEncoder(w).Encode(payload)
		return
	}
	if r.URL.Path == "/internal/v1/data/get-facts-batch" {
		rc, err := reqctx.Decode(r.Header.Get(reqctx.Header))
		if err != nil || rc.Principal.Kind != "user" || rc.Tenant == "" || rc.Purpose != "interactive" {
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(403)
			_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
			return
		}
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.calls = append(f.calls, body)
		f.contexts = append(f.contexts, rc)
		basis := body["basis"].(map[string]any)
		rawItems, _ := body["items"].([]any)
		outItems := make([]any, 0, len(rawItems))
		projectLinks := map[string]any{}
		noticeTemporals := map[string]any{}
		for _, entry := range rawItems {
			m, _ := entry.(map[string]any)
			id, _ := m["fact_id"].(string)
			wantVer, _ := m["version"].(float64)
			if f.deny[id] == rc.Tenant {
				w.Header().Set("Content-Type", "application/problem+json")
				w.WriteHeader(403)
				_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
				return
			}
			var chosen map[string]any
			for _, v := range f.versions[id] {
				if int(wantVer) == v["version"].(int) {
					chosen = v
					break
				}
			}
			if chosen == nil {
				continue
			}
			if f.tamper != nil {
				single := deepCopy(map[string]any{"basis": basis, "fact": chosen})
				subReq := map[string]any{"basis": basis, "fact_id": id, "version": wantVer}
				f.tamper(subReq, single)
				if single == nil || single["fact"] == nil {
					continue
				}
				if tf, ok := single["fact"].(map[string]any); ok {
					chosen = tf
				}
				if pl, ok := single["project_link"].(map[string]any); ok {
					projectLinks[id] = pl
				}
				if nt, ok := single["notice_temporal"].(map[string]any); ok {
					noticeTemporals[id] = nt
				}
			}
			outItems = append(outItems, chosen)
		}
		resp := map[string]any{"basis": basis, "items": outItems}
		if len(projectLinks) > 0 {
			resp["project_links"] = projectLinks
		}
		if len(noticeTemporals) > 0 {
			resp["notice_temporals"] = noticeTemporals
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
		return
	}
	if r.URL.Path != "/internal/v1/data/get-fact" {
		http.Error(w, "unexpected", 500)
		return
	}
	rc, err := reqctx.Decode(r.Header.Get(reqctx.Header))
	if err != nil || rc.Principal.Kind != "user" || rc.Tenant == "" || rc.Purpose != "interactive" {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
		return
	}
	var body map[string]any
	_ = json.NewDecoder(r.Body).Decode(&body)
	f.calls = append(f.calls, body)
	f.contexts = append(f.contexts, rc)
	id := body["fact_id"].(string)
	if f.deny[id] == rc.Tenant {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
		return
	}
	basis := body["basis"].(map[string]any)
	var cutoff time.Time
	if c, ok := basis["recorded_cutoff"].(string); ok {
		cutoff, _ = time.Parse(time.RFC3339Nano, c)
	}
	var chosen map[string]any
	for _, v := range f.versions[id] {
		at, _ := time.Parse(time.RFC3339, v["recorded_at"].(string))
		if !cutoff.IsZero() && at.After(cutoff) {
			continue
		}
		if want, ok := body["version"].(float64); ok && int(want) != v["version"].(int) {
			continue
		}
		chosen = v
	}
	w.Header().Set("Content-Type", "application/json")
	if chosen == nil {
		_, _ = w.Write([]byte("null"))
		return
	}
	resp := map[string]any{"basis": basis, "fact": chosen}
	if f.tamper != nil {
		resp = deepCopy(resp)
		f.tamper(body, resp)
	}
	_ = json.NewEncoder(w).Encode(resp)
}

func deepCopy(v map[string]any) map[string]any {
	b, _ := json.Marshal(v)
	var out map[string]any
	_ = json.Unmarshal(b, &out)
	return out
}

func (f *fakeDataAPI) callCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.calls)
}

func (f *fakeDataAPI) lastCall() map[string]any {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls[len(f.calls)-1]
}

func batchCallHasItem(call map[string]any, factID string, version int) bool {
	items, _ := call["items"].([]any)
	for _, entry := range items {
		m, _ := entry.(map[string]any)
		fid, _ := m["fact_id"].(string)
		ver, _ := m["version"].(float64)
		if fid == factID && int(ver) == version {
			return true
		}
	}
	return false
}

func setup(t *testing.T) (*fakeDataAPI, PublicData) {
	t.Helper()
	f := &fakeDataAPI{versions: map[string][]map[string]any{
		pp:   {project(1, t1, ntc1, ntc2), project(2, t2, ntc1, ntc2, ntc3)},
		ntc1: {notice(ntc1, t1)}, ntc2: {notice(ntc2, t1)}, ntc3: {notice(ntc3, t2)},
	}, deny: map[string]string{}}
	srv := httptest.NewServer(f)
	t.Cleanup(srv.Close)
	client, err := dataread.NewWithHTTPClient(srv.URL, &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	return f, PublicData{Data: client}
}

func user(tenant string) context.Context {
	return reqctx.With(context.Background(), reqctx.Context{Tenant: tenant, Cell: "cell-01", Purpose: "interactive",
		Principal: reqctx.Principal{ID: "u-" + tenant, Kind: "user"}})
}

var (
	current = api.Basis{View: api.ViewCurrent}
	atT1    = api.Basis{View: api.ViewSignalTime, RecordedCutoff: t1.Add(time.Hour)}
)

func TestResolveProcurementProject(t *testing.T) {
	f, p := setup(t)
	obj, err := p.Resolve(user("tnt_a"), pp, current)
	if err != nil {
		t.Fatal(err)
	}
	if obj.ID != pp || obj.Type != "procurement_project" || obj.Name != "夹具供水管网项目 v2" || obj.Region != "330881" || obj.InfoDomain != "INF-PROC" {
		t.Fatalf("%+v", obj)
	}
	if b := f.lastCall()["basis"].(map[string]any); b["view"] != "current" || b["recorded_cutoff"] != nil || f.lastCall()["version"] != nil {
		t.Fatalf("current 口径应不带截止时点与版本：%v", f.lastCall())
	}
	if f.contexts[0].Tenant != "tnt_a" || f.contexts[0].Principal.ID != "u-tnt_a" {
		t.Fatalf("应以调用者本人的上下文读取：%+v", f.contexts[0])
	}
	// signal_time：当时已知口径取截止时点之前的版本
	obj, err = p.Resolve(user("tnt_a"), pp, atT1)
	if err != nil || obj.Name != "夹具供水管网项目 v1" {
		t.Fatalf("%+v %v", obj, err)
	}
	if b := f.lastCall()["basis"].(map[string]any); b["view"] != "known_at" || b["recorded_cutoff"] == nil {
		t.Fatalf("signal_time 应为 known_at：%v", f.lastCall())
	}
	// 视图快照固定的版本按固定版本读取
	pinnedBasis := api.Basis{View: api.ViewSignalTime, RecordedCutoff: t2.Add(time.Hour), Pinned: []api.Pinned{{Name: "pp", ID: pp, Version: 1}}}
	obj, err = p.Resolve(user("tnt_a"), pp, pinnedBasis)
	if err != nil || obj.Name != "夹具供水管网项目 v1" || f.lastCall()["version"] != float64(1) {
		t.Fatalf("%+v %v %v", obj, err, f.lastCall())
	}
}

func TestResolveOutsideScope(t *testing.T) {
	f, p := setup(t)
	for _, id := range []string{"prj_01JAAAAAAAAAAAAAAAAAAAAAAA", "org_01JAAAAAAAAAAAAAAAAAAAAAAA"} {
		if _, err := p.Resolve(user("tnt_a"), id, current); !errors.Is(err, api.ErrNotWired) {
			t.Fatalf("%s：项目与组织依赖 entity-graph，应为未接入：%v", id, err)
		}
	}
	for _, id := range []string{"pp_x", "ntc_01JAAAAAAAAAAAAAAAAAAAAAAB", "pp_01JAAAAAAAAAAAAAAAAAAAAAA'"} {
		if _, err := p.Resolve(user("tnt_a"), id, current); !errors.Is(err, api.ErrNotFound) {
			t.Fatalf("%s：应为不存在：%v", id, err)
		}
	}
	if f.callCount() != 0 {
		t.Fatal("范围外的标识不应调用 data-api")
	}
	if _, err := p.Resolve(user("tnt_a"), pp, api.Basis{View: api.ViewSignalTime, RecordedCutoff: t1.Add(-24 * time.Hour)}); !errors.Is(err, api.ErrNotFound) {
		t.Fatalf("截止时点之前不存在的对象应为不存在：%v", err)
	}
	if _, err := (PublicData{}).Resolve(user("tnt_a"), pp, current); !errors.Is(err, api.ErrNotWired) {
		t.Fatalf("没有客户端时应为未接入：%v", err)
	}
}

// 越权与反例：没有用户上下文不发起读取；来源权利拒绝不当作“不存在”；响应与请求不一致时不展示。
func TestFailClosed(t *testing.T) {
	f, p := setup(t)
	for name, ctx := range map[string]context.Context{
		"无请求上下文": context.Background(),
		"服务主体":   reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_a", Cell: "cell-01", Principal: reqctx.Principal{ID: "svc:gateway", Kind: "service"}}),
		"无租户用户":  reqctx.With(context.Background(), reqctx.Context{Principal: reqctx.Principal{ID: "u", Kind: "user"}}),
	} {
		if _, err := p.Resolve(ctx, pp, current); err == nil || errors.Is(err, api.ErrNotFound) {
			t.Fatalf("%s：应失败（且不是不存在）：%v", name, err)
		}
	}
	if f.callCount() != 0 {
		t.Fatal("没有租户内用户上下文时不应调用 data-api")
	}

	f.deny[pp] = "tnt_b"
	if _, err := p.Resolve(user("tnt_b"), pp, current); err == nil || errors.Is(err, api.ErrNotFound) {
		t.Fatalf("来源权利拒绝应为读取失败（503），不是不存在：%v", err)
	} else if de := (*dataread.Error)(nil); !errors.As(err, &de) || de.Status != 403 {
		t.Fatalf("应保留 data-api 的拒绝：%v", err)
	}
	if _, err := p.Resolve(user("tnt_a"), pp, current); err != nil {
		t.Fatalf("其他租户不受影响：%v", err)
	}
	delete(f.deny, pp)

	for name, tamper := range map[string]func(body, resp map[string]any){
		"返回别的对象":   func(_, r map[string]any) { r["fact"].(map[string]any)["id"] = "pp_01JBBBBBBBBBBBBBBBBBBBBBBB" },
		"口径不同":     func(_, r map[string]any) { r["basis"] = map[string]any{"view": "current", "recorded_cutoff": nil} },
		"截止时点不同":   func(_, r map[string]any) { r["basis"].(map[string]any)["recorded_cutoff"] = t2.Format(time.RFC3339) },
		"固定版本不符":   func(_, r map[string]any) { r["fact"].(map[string]any)["version"] = 2 },
		"记录时间晚于截止": func(_, r map[string]any) { r["fact"].(map[string]any)["recorded_at"] = t2.Format(time.RFC3339) },
		"信息领域不符":   func(_, r map[string]any) { r["fact"].(map[string]any)["info_domain"] = "INF-ORG" },
		"缺少名称":     func(_, r map[string]any) { delete(r["fact"].(map[string]any), "title") },
		"缺少记录时间":   func(_, r map[string]any) { delete(r["fact"].(map[string]any), "recorded_at") },
	} {
		f.tamper = tamper
		basis := api.Basis{View: api.ViewSignalTime, RecordedCutoff: t1.Add(time.Hour), Pinned: []api.Pinned{{ID: pp, Version: 1}}}
		if _, err := p.Resolve(user("tnt_a"), pp, basis); err == nil || errors.Is(err, api.ErrNotFound) || errors.Is(err, api.ErrNotWired) {
			t.Fatalf("%s：应为读取失败：%v", name, err)
		}
	}
	f.tamper = nil
	if _, err := p.Resolve(user("tnt_a"), pp, api.Basis{View: api.ViewSignalTime}); err == nil {
		t.Fatal("signal_time 缺少截止时点应拒绝")
	}
	if _, err := p.Resolve(user("tnt_a"), pp, api.Basis{View: api.ViewCurrent, Pinned: []api.Pinned{{ID: pp, Version: 0}}}); err == nil {
		t.Fatal("无效的固定版本应拒绝")
	}
}

func section(t *testing.T, p PublicData, ctx context.Context, name string, b api.Basis, cursor string, limit int, cats ...string) *api.SectionData {
	t.Helper()
	obj := api.Object{ID: pp, Type: "procurement_project", Name: "x", InfoDomain: "INF-PROC"}
	d, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: name, Basis: b, Cursor: cursor, Limit: limit, Categories: cats})
	if err != nil {
		t.Fatalf("%s：%v", name, err)
	}
	if !d.Basis.Same(b) {
		t.Fatalf("%s：响应应回带请求口径", name)
	}
	return d
}

func TestSections(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")

	s := section(t, p, ctx, "summary", current, "", 20)
	if s.Status != "ok" || len(s.Items) != 1 || s.AsOf != t2 {
		t.Fatalf("%+v", s)
	}
	item := s.Items[0]
	for _, k := range []string{"rights_tags", "snapshot_ref", "revision_ref", "classification", "lots", "notice_refs", "recorded_at"} {
		if _, ok := item[k]; ok {
			t.Fatalf("概要不应返回 %s：%v", k, item)
		}
	}
	if item["id"] != pp || item["version"] != 2 || item["stage"] != "awarded" || item["location"] == nil {
		t.Fatalf("%v", item)
	}

	l := section(t, p, ctx, "lots", current, "", 2)
	if l.Status != "ok" || len(l.Items) != 2 || l.NextCursor != "2" {
		t.Fatalf("%+v", l)
	}
	l = section(t, p, ctx, "lots", current, "2", 2)
	if len(l.Items) != 1 || l.NextCursor != "" || l.Items[0]["lot_key"] != "C" {
		t.Fatalf("%+v", l)
	}
	l = section(t, p, ctx, "lots", current, "", 20, "CAT-VALVE")
	if len(l.Items) != 1 || l.Items[0]["lot_key"] != "B" {
		t.Fatalf("含我方品类应只返回匹配的标包：%+v", l)
	}
	if l = section(t, p, ctx, "lots", current, "", 20, "CAT-NONE"); l.Status != "empty" || l.ReasonCode != "no_matching_categories" {
		t.Fatalf("%+v", l)
	}
	for _, bad := range []string{"x", "-1", "99"} {
		obj := api.Object{ID: pp, Type: "procurement_project"}
		if _, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Cursor: bad, Limit: 2}); err == nil {
			t.Fatalf("无效游标 %q 应拒绝", bad)
		}
	}

	n := section(t, p, ctx, "notice_timeline", current, "", 2)
	if n.Status != "ok" || len(n.Items) != 2 || n.NextCursor != "2" || n.Items[0]["notice_id"] != ntc1 || n.Items[0]["notice_type"] != "tender" || n.LaterCount != nil {
		t.Fatalf("%+v", n)
	}
	if _, ok := n.Items[0]["rights_tags"]; ok {
		t.Fatal("公告条目不应返回权利标签")
	}
	if n.Items[0]["procurement_category"] != "works" || n.Items[0]["budget"] == nil || n.Items[0]["location"] == nil || n.Items[0]["decision_brief"] == nil {
		t.Fatalf("notice_timeline 应透传丰富元字段：%+v", n.Items[0])
	}
	if c := f.lastCall(); !batchCallHasItem(c, ntc2, 1) {
		t.Fatalf("公告按聚合固定的版本读取：%v", c)
	}
	// signal_time：当时的聚合只有两条，之后加入一条
	n = section(t, p, ctx, "notice_timeline", atT1, "", 20)
	if len(n.Items) != 2 || n.LaterCount == nil || *n.LaterCount != 1 {
		t.Fatalf("%+v", n)
	}
	if pp := section(t, p, ctx, "parent_projects", current, "", 20); pp.Status != "empty" || pp.ReasonCode != "no_related_projects" || len(pp.Items) != 0 {
		t.Fatalf("无关联项目时应为 empty/no_related_projects：%+v", pp)
	}
	if bs := section(t, p, ctx, "bid_schedule", current, "", 20); bs.Status != "empty" || bs.ReasonCode != "no_bid_schedule" || len(bs.Items) != 0 {
		t.Fatalf("无日程节点时应为 empty/no_bid_schedule：%+v", bs)
	}
	if el := section(t, p, ctx, "eligibility", current, "", 20); el.Status != "empty" || el.ReasonCode != "no_eligibility_requirements" || len(el.Items) != 0 {
		t.Fatalf("无资格要求时应为 empty/no_eligibility_requirements：%+v", el)
	}

	// 任一条公告被来源权利拒绝时整个时间线不可用，不跳过
	f.deny[ntc2] = "tnt_a"
	obj := api.Object{ID: pp, Type: "procurement_project"}
	if _, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 20}); err == nil {
		t.Fatal("被拒绝的公告应使分区不可用")
	}
	if d, err := p.Section(user("tnt_b"), api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 20}); err != nil || len(d.Items) != 3 {
		t.Fatalf("拒绝只针对该租户：%+v %v", d, err)
	}
	if _, err := p.Section(ctx, api.SectionRequest{Object: api.Object{ID: "org_01JAAAAAAAAAAAAAAAAAAAAAAA", Type: "organization"}, Section: "registration", Basis: current}); !errors.Is(err, api.ErrNotWired) {
		t.Fatalf("组织分区应为未接入：%v", err)
	}
	if _, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "statistics", Basis: current}); err == nil {
		t.Fatal("采购项目没有的分区应拒绝")
	}
}

// 聚合的公告版本列表异常（重复、超出上限、标识无效）时不展示。
func TestTimelineRejectsMalformedRefs(t *testing.T) {
	f, p := setup(t)
	obj := api.Object{ID: pp, Type: "procurement_project"}
	for name, refs := range map[string][]any{
		"重复":   {map[string]any{"id": ntc1, "version": 1}, map[string]any{"id": ntc1, "version": 1}},
		"标识无效": {map[string]any{"id": "pp_01JAAAAAAAAAAAAAAAAAAAAAAA", "version": 1}},
		"版本无效": {map[string]any{"id": ntc1, "version": 0}},
		"为空":   {},
		"超出上限": slices.Repeat([]any{map[string]any{"id": ntc1, "version": 1}}, maxNotices+1),
	} {
		f.tamper = func(_, r map[string]any) { r["fact"].(map[string]any)["notice_refs"] = refs }
		if _, err := p.Section(user("tnt_a"), api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 20}); err == nil {
			t.Fatalf("%s：应拒绝", name)
		}
	}
}

func TestEvidenceAdapterResolvesLinkedUnlinkedAndNotFound(t *testing.T) {
	f := &fakeDataAPI{}
	srv := httptest.NewServer(f)
	t.Cleanup(srv.Close)
	client, err := dataread.NewWithHTTPClient(srv.URL, &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	adapter := EvidenceAdapter{Data: client}
	ctx := user("tnt_a")

	ev, err := adapter.Resolve(ctx, "ev_01JAAAAAAAAAAAAAAAAAAAAAAA", "object_page")
	if err != nil {
		t.Fatalf("Resolve linked failed: %v", err)
	}
	if ev.ObjectID != pp || ev.Region != "420100" || ev.InfoDomain != procDomain ||
		ev.Source.Title != "市政给水工程招标公告" || ev.Source.URL != "https://example.invalid/notice/1" ||
		ev.Snippet != "报价上限 500 万元" || !strings.Contains(ev.Locator, `"block":0`) {
		t.Fatalf("unexpected resolved evidence: %+v", ev)
	}

	evUnlinked, err := adapter.Resolve(ctx, "ev_UNLINKED", "object_page")
	if err != nil || evUnlinked.ObjectID != "" || evUnlinked.InfoDomain != procDomain || evUnlinked.Region != "420100" {
		t.Fatalf("unexpected unlinked evidence: %+v err=%v", evUnlinked, err)
	}

	if _, err := adapter.Resolve(ctx, "ev_MISSING", "object_page"); !errors.Is(err, api.ErrNotFound) {
		t.Fatalf("expected ErrNotFound for null evidence, got %v", err)
	}
}

func TestWave4CDataplaneLotsEmptyReasonAwardedCategoriesAndEvidenceTruncation(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj := api.Object{ID: pp, Type: "procurement_project", Name: "x", InfoDomain: "INF-PROC"}

	// 1. Empty underlying lots with ?mine=true (ReqCategories non-empty) must keep reason_code = no_confirmed_lots.
	f.tamper = func(_, r map[string]any) {
		r["fact"].(map[string]any)["lots"] = []any{}
	}
	emptyLots, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20, Categories: []string{"CAT-VALVE"}})
	if err != nil {
		t.Fatal(err)
	}
	if emptyLots.Status != "empty" || emptyLots.ReasonCode != "no_confirmed_lots" {
		t.Fatalf("empty lots with Categories must stay no_confirmed_lots, got %+v", emptyLots)
	}

	// 2. Non-empty lots where winners[].awarded_items[].categories matches via prefix keeps matching lot, else no_matching_categories.
	f.tamper = func(_, r map[string]any) {
		r["fact"].(map[string]any)["lots"] = []any{
			map[string]any{
				"id": "lot_01JAAAAAAAAAAAAAAAAAAAAAAW", "lot_key": "W1",
				"winners": []any{map[string]any{
					"awarded_items": []any{map[string]any{
						"categories": []any{map[string]any{"code": "CAT-VALVE-BALL"}},
					}},
				}},
			},
		}
	}
	matched, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20, Categories: []string{"CAT-VALVE"}})
	if err != nil || matched.Status != "ok" || len(matched.Items) != 1 || matched.Items[0]["lot_key"] != "W1" {
		t.Fatalf("expected prefix match on winners.awarded_items, got %+v err=%v", matched, err)
	}
	f.tamper = nil

	// 3. EvidenceAdapter truncates oversized SourceTitle / Snippet / Context safely by rune count.
	srv := httptest.NewServer(f)
	t.Cleanup(srv.Close)
	client, err := dataread.NewWithHTTPClient(srv.URL, &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	adapter := EvidenceAdapter{Data: client}
	evBig, err := adapter.Resolve(ctx, "ev_OVERSIZED", "object_page")
	if err != nil {
		t.Fatal(err)
	}
	if len([]rune(evBig.Source.Title)) != 500 || len([]rune(evBig.Snippet)) != 4000 || len([]rune(evBig.Context)) != 20000 {
		t.Fatalf("unexpected truncated rune lengths: title=%d snippet=%d context=%d",
			len([]rune(evBig.Source.Title)), len([]rune(evBig.Snippet)), len([]rune(evBig.Context)))
	}
}

func TestSummarySectionWinnersAndAwardAmount(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj := api.Object{ID: pp, Type: "procurement_project"}

	// 1. Single-lot award preserves winners and exact lot award_amount + prov
	singleProv := map[string]any{"confidence": 0.95, "evidence_ref": "ev_01AAAAAAAAAAAAAAAAAAAAAAA1"}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA1",
				"lot_key": "01",
				"winners": []any{
					map[string]any{"bidder": map[string]any{"name_raw": "东软医疗系统股份有限公司"}},
				},
				"award_amount": map[string]any{"value": "2880000", "currency": "CNY", "prov": singleProv},
			},
		}
	}
	s1, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s1.Items) != 1 {
		t.Fatalf("single-lot summary failed: %+v err=%v", s1, err)
	}
	w1, _ := s1.Items[0]["winners"].([]any)
	aw1, _ := s1.Items[0]["award_amount"].(map[string]any)
	if len(w1) != 1 || aw1 == nil || aw1["value"] != "2880000" || aw1["prov"] == nil {
		t.Fatalf("expected single-lot winners + award_amount with prov, got item=%+v", s1.Items[0])
	}

	// 2. Multi-lot award deduplicates repeated winner names and uses exact big.Rat decimal sum without prov
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA1",
				"lot_key": "01",
				"winners": []any{
					map[string]any{"bidder": map[string]any{"name_raw": " 中建三局集团有限公司 "}},
					map[string]any{"bidder": map[string]any{"name_raw": "中铁十一局"}},
				},
				"award_amount": map[string]any{"value": "1000000.10", "currency": "CNY", "prov": singleProv},
			},
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA2",
				"lot_key": "02",
				"winners": []any{
					map[string]any{"bidder": map[string]any{"name_raw": "中建三局集团有限公司"}},
				},
				"award_amount": map[string]any{"value": "2500000.25", "currency": "CNY", "prov": singleProv},
			},
		}
	}
	s2, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s2.Items) != 1 {
		t.Fatalf("multi-lot summary failed: %+v err=%v", s2, err)
	}
	w2, _ := s2.Items[0]["winners"].([]any)
	aw2, _ := s2.Items[0]["award_amount"].(map[string]any)
	if len(w2) != 2 || aw2 == nil || aw2["value"] != "3500000.35" || aw2["currency"] != "CNY" {
		t.Fatalf("expected 2 deduplicated winners and exact sum 3500000.35, got winners=%+v aw=%+v", w2, aw2)
	}
	if _, hasProv := aw2["prov"]; hasProv {
		t.Fatalf("synthetic multi-lot sum must not attach single-lot prov: %+v", aw2)
	}

	// 3. Tender-only project with no winners/award_amount omits both fields
	f.tamper = nil
	s3, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s3.Items) != 1 {
		t.Fatalf("tender-only summary failed: %+v err=%v", s3, err)
	}
	if _, ok := s3.Items[0]["winners"]; ok {
		t.Fatalf("did not expect winners on lot without winners: %+v", s3.Items[0])
	}
	if _, ok := s3.Items[0]["award_amount"]; ok {
		t.Fatalf("did not expect award_amount on lot without award_amount: %+v", s3.Items[0])
	}

	// 4. Wave 6 P1-A②: Unpartitioned single-lot awarded project with lots=[] falls back to rights-checked notice_refs
	//    to expose winners + award_amount in /sections/summary, and fails closed if award dependency is denied.
	awardNtc := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAA"
	tenderNtc := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA0"
	f.versions[tenderNtc] = []map[string]any{notice(tenderNtc, t1)}
	f.versions[awardNtc] = []map[string]any{{
		"id": awardNtc, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "award", "title": text("无分包名中标结果公告"), "rights_tags": []any{"corpus:x"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{map[string]any{
				"stage": "award", "is_winner": true, "price_kind": "total",
				"bidder": map[string]any{"name_raw": "成都华润燃气设计有限公司"},
				"price":  map[string]any{"value": "1490640", "currency": "CNY", "prov": singleProv},
			}},
		}},
	}}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{}
		fact["notice_refs"] = []any{
			map[string]any{"id": tenderNtc, "version": 1},
			map[string]any{"id": awardNtc, "version": 1},
		}
	}
	s4, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s4.Items) != 1 {
		t.Fatalf("unpartitioned summary fallback failed: %+v err=%v", s4, err)
	}
	w4, _ := s4.Items[0]["winners"].([]any)
	aw4, _ := s4.Items[0]["award_amount"].(map[string]any)
	if len(w4) != 1 || aw4 == nil || aw4["value"] != "1490640" || aw4["prov"] == nil {
		t.Fatalf("expected unpartitioned fallback winners + award_amount 1490640, got %+v", s4.Items[0])
	}
	f.deny[awardNtc] = "tnt_a"
	if _, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20}); err == nil {
		t.Fatalf("expected summary fallback to fail closed when award notice rights are denied")
	}
	delete(f.deny, awardNtc)

	// 5. Wave 7B: expose max_price summed across lots, sum same-winner multi-award notice_refs, and do not double-count award+contract.
	contractNtc := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA3"
	awardNtc2 := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA2"
	f.versions[awardNtc2] = []map[string]any{{
		"id": awardNtc2, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "award", "title": text("同中标人多包结果"), "rights_tags": []any{"corpus:x"},
		"max_price": map[string]any{"value": "3600000", "currency": "CNY"},
		"lots": []any{
			map[string]any{"lot_key": "1", "bid_results": []any{
				map[string]any{"stage": "award", "is_winner": true, "price_kind": "total", "bidder": map[string]any{"name_raw": "同中标人有限公司"}, "price": map[string]any{"value": "1000000.25", "currency": "CNY"}},
			}},
			map[string]any{"lot_key": "2", "bid_results": []any{
				map[string]any{"stage": "award", "is_winner": true, "price_kind": "total", "bidder": map[string]any{"name_raw": "同中标人有限公司"}, "price": map[string]any{"value": "2000000.50", "currency": "CNY"}},
			}},
		},
	}}
	f.versions[contractNtc] = []map[string]any{{
		"id": contractNtc, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "contract", "title": text("合同公告"), "rights_tags": []any{"corpus:x"},
		"contract": map[string]any{
			"amount_kind": "fixed",
			"amount":      map[string]any{"value": "3000000.75", "currency": "CNY"},
			"supplier":    map[string]any{"name_raw": "同中标人有限公司"},
		},
	}}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{}
		fact["notice_refs"] = []any{
			map[string]any{"id": tenderNtc, "version": 1},
			map[string]any{"id": awardNtc2, "version": 1},
			map[string]any{"id": contractNtc, "version": 1},
		}
	}
	s5, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s5.Items) != 1 {
		t.Fatalf("wave7b notice_refs summary failed: %+v err=%v", s5, err)
	}
	w5, _ := s5.Items[0]["winners"].([]any)
	aw5, _ := s5.Items[0]["award_amount"].(map[string]any)
	mp5, _ := s5.Items[0]["max_price"].(map[string]any)
	if len(w5) != 1 || aw5 == nil || aw5["value"] != "3000000.75" || mp5 == nil || mp5["value"] != "3600000" {
		t.Fatalf("expected summed same-winner award 3000000.75 (not double-counted with contract) + max_price 3600000, got %+v", s5.Items[0])
	}

	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{
			map[string]any{"id": "lot_01AAAAAAAAAAAAAAAAAAAAAAA1", "lot_key": "01", "max_price": map[string]any{"value": "1200000", "currency": "CNY"}},
			map[string]any{"id": "lot_01AAAAAAAAAAAAAAAAAAAAAAA2", "lot_key": "02", "max_price": map[string]any{"value": "1800000", "currency": "CNY"}},
		}
	}
	s6, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s6.Items) != 1 {
		t.Fatalf("wave7b lots max_price summary failed: %+v err=%v", s6, err)
	}
	mp6, _ := s6.Items[0]["max_price"].(map[string]any)
	if mp6 == nil || mp6["value"] != "3000000" {
		t.Fatalf("expected lots max_price sum 3000000, got %+v", s6.Items[0])
	}

	// 7. Wave 8A: split consortium strings on winners/candidates (summary & lots), surface candidates when winners absent, and deduplicate repeated contract notice amounts even when lots>0.
	cNtc1 := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA4"
	cNtc2 := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA5"
	cNtc3 := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA6"
	for _, cid := range []string{cNtc1, cNtc2, cNtc3} {
		f.versions[cid] = []map[string]any{{
			"id": cid, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
			"notice_type": "contract", "title": text("分段合同公告"), "rights_tags": []any{"corpus:x"},
			"contract": map[string]any{
				"amount_kind": "fixed",
				"amount":      map[string]any{"value": "28327598.32", "currency": "CNY"},
				"supplier":    map[string]any{"name_raw": "牵头人：甲设计研究院有限公司（乙建筑工程集团有限公司）"},
			},
		}}
	}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "contracted"
		fact["lots"] = []any{
			map[string]any{"id": "lot_01AAAAAAAAAAAAAAAAAAAAAAA1", "lot_key": "01"},
			map[string]any{"id": "lot_01AAAAAAAAAAAAAAAAAAAAAAA2", "lot_key": "02"},
		}
		fact["notice_refs"] = []any{
			map[string]any{"id": tenderNtc, "version": 1},
			map[string]any{"id": cNtc1, "version": 1},
			map[string]any{"id": cNtc2, "version": 1},
			map[string]any{"id": cNtc3, "version": 1},
		}
	}
	s7, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s7.Items) != 1 {
		t.Fatalf("wave8a contract dedup + consortium split failed: %+v err=%v", s7, err)
	}
	w7, _ := s7.Items[0]["winners"].([]any)
	aw7, _ := s7.Items[0]["award_amount"].(map[string]any)
	w7Row, _ := w7[0].(map[string]any)
	w7Lead, _ := w7Row["bidder"].(map[string]any)
	w7Members, _ := w7Row["consortium_members"].([]any)
	if len(w7) != 1 || w7Lead["name_raw"] != "甲设计研究院有限公司" || len(w7Members) != 1 || aw7 == nil || aw7["value"] != "28327598.32" {
		t.Fatalf("expected 1 normalized consortium winner + 1 member + deduplicated 28327598.32, got %+v", s7.Items[0])
	}

	// Candidates summary + consortium normalization on both summary and lots when winners are empty
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "candidate_published"
		fact["lots"] = []any{
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA1",
				"lot_key": "01",
				"candidates": []any{
					map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "联合体牵头人：丙建设集团有限公司；联合体成员：丁勘察设计院有限公司"}},
				},
			},
		}
	}
	s8, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s8.Items) != 1 {
		t.Fatalf("wave8a candidate summary failed: %+v err=%v", s8, err)
	}
	c8, _ := s8.Items[0]["candidates"].([]any)
	c8Row, _ := c8[0].(map[string]any)
	c8Members, _ := c8Row["consortium_members"].([]any)
	if len(c8) != 1 || c8Row["bidder"].(map[string]any)["name_raw"] != "丙建设集团有限公司" || len(c8Members) != 1 {
		t.Fatalf("expected 1 normalized consortium candidate on summary, got %+v", s8.Items[0])
	}
	l8, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || len(l8.Items) != 1 {
		t.Fatalf("wave8a lots consortium split failed: %+v err=%v", l8, err)
	}
	lc8, _ := l8.Items[0]["candidates"].([]any)
	lc8Row, _ := lc8[0].(map[string]any)
	lc8Members, _ := lc8Row["consortium_members"].([]any)
	if len(lc8) != 1 || lc8Row["bidder"].(map[string]any)["name_raw"] != "丙建设集团有限公司" || len(lc8Members) != 1 {
		t.Fatalf("expected 1 normalized consortium candidate on lots, got %+v", l8.Items[0])
	}

	// 8. Wave 9A/10A: accumulate repeat-winner same-currency price across lots (summary) while keeping consortium 1-row without duplicating price,
	//    and preserve distinct multi-table/multi-rank candidate quotes for the same bidder.
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "awarded"
		fact["lots"] = []any{
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA1",
				"lot_key": "01",
				"winners": []any{
					map[string]any{
						"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAAA01",
						"stage":      "award",
						"is_winner":  true,
						"price_kind": "total",
						"price":      map[string]any{"value": "347600", "currency": "CNY"},
						"bidder":     map[string]any{"name_raw": "北方实验室股份有限公司"},
						"consortium_members": []any{
							map[string]any{"name_raw": "协作设计院有限公司（联合体成员1）"},
						},
					},
				},
			},
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA2",
				"lot_key": "02",
				"winners": []any{
					map[string]any{
						"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAAA02",
						"stage":      "award",
						"is_winner":  true,
						"price_kind": "total",
						"price":      map[string]any{"value": "285000", "currency": "CNY"},
						"bidder":     map[string]any{"name_raw": "北方实验室股份有限公司"},
					},
				},
			},
		}
	}
	s9, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s9.Items) != 1 {
		t.Fatalf("wave9a repeat winner summary failed: %+v err=%v", s9, err)
	}
	w9, _ := s9.Items[0]["winners"].([]any)
	if len(w9) != 1 {
		t.Fatalf("expected 1 merged consortium winner row, got %+v", w9)
	}
	lead9, _ := w9[0].(map[string]any)
	leadPrice9, _ := lead9["price"].(map[string]any)
	leadMem9, _ := lead9["consortium_members"].([]any)
	if leadPrice9 == nil || leadPrice9["value"] != "632600" || len(leadMem9) != 1 || leadMem9[0].(map[string]any)["name_raw"] != "协作设计院有限公司" {
		t.Fatalf("expected repeat winner summed price 632600 + 1 cleaned consortium member, got %+v", lead9)
	}

	candNtc := "ntc_01JAAAAAAAAAAAAAAAAAAAAAA7"
	f.versions[candNtc] = []map[string]any{{
		"id": candNtc, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "candidate", "title": text("两段报价候选人公示"), "rights_tags": []any{"corpus:x"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{
				map[string]any{"id": "bdr_1", "stage": "candidate", "rank": 1, "price": map[string]any{"value": "100000", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "同企建设有限公司"}},
				map[string]any{"id": "bdr_2", "stage": "candidate", "rank": 2, "price": map[string]any{"value": "95000", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "同企建设有限公司"}},
				map[string]any{"id": "bdr_3", "stage": "candidate", "rank": 2, "price": map[string]any{"value": "95000", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "同企建设有限公司"}},
			},
		}},
	}}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "candidate_published"
		fact["lots"] = []any{}
		fact["notice_refs"] = []any{
			map[string]any{"id": candNtc, "version": 1},
		}
	}
	s10, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s10.Items) != 1 {
		t.Fatalf("wave9a candidate multi-quote fallback failed: %+v err=%v", s10, err)
	}
	c10, _ := s10.Items[0]["candidates"].([]any)
	if len(c10) != 2 {
		t.Fatalf("expected 2 distinct rank/price candidate quotes while deduplicating exact duplicate, got %+v", c10)
	}

	// Overlapping bidder.name_raw and consortium_members within ONE entry -> 1 row, lead stripped, duplicate member removed, lot sme_reserved & auth populated
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "awarded"
		fact["award_amount"] = map[string]any{"value": "844578117", "currency": "CNY"}
		fact["lots"] = []any{
			map[string]any{
				"id":         "lot_01AAAAAAAAAAAAAAAAAAAAAAA1",
				"lot_key":    "01",
				"conditions": map[string]any{"sme_policy": map[string]any{"value": "本项目专门面向中小企业采购"}},
				"requirements": []any{
					map[string]any{"kind": "authorization", "text": map[string]any{"value": "须提供原厂授权书"}},
				},
				"winners": []any{
					map[string]any{
						"id":         "bdr_01JAAAAAAAAAAAAAAAAAAAAA09",
						"stage":      "award",
						"is_winner":  true,
						"price_kind": "total",
						"price":      map[string]any{"value": "844578117", "currency": "CNY"},
						"bidder":     map[string]any{"name_raw": "甲设计院有限公司（联合体牵头人）"},
						"consortium_members": []any{
							map[string]any{"name_raw": "甲设计院有限公司（联合体牵头人）"},
							map[string]any{"name_raw": "乙建筑有限公司（联合体成员1）"},
							map[string]any{"name_raw": "丙勘察院有限公司（联合体成员2）"},
						},
					},
				},
				"candidates": []any{
					map[string]any{
						"stage":      "candidate",
						"rank":       1,
						"price_kind": "total",
						"price":      map[string]any{"value": "50534335.02", "currency": "CNY"},
						"bidder":     map[string]any{"name_raw": "丁建设有限公司"},
						"consortium_members": []any{
							map[string]any{"name_raw": "戊建设发展有限公司"},
						},
					},
				},
			},
		}
	}
	s11, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s11.Items) != 1 {
		t.Fatalf("wave10a consortium summary failed: %+v err=%v", s11, err)
	}
	w11, _ := s11.Items[0]["winners"].([]any)
	if len(w11) != 1 {
		t.Fatalf("expected 1 normalized consortium winner row, got %+v", w11)
	}
	w11Lead, _ := w11[0].(map[string]any)
	w11Members, _ := w11Lead["consortium_members"].([]any)
	if w11Lead["bidder"].(map[string]any)["name_raw"] != "甲设计院有限公司" ||
		w11Lead["price"].(map[string]any)["value"] != "844578117" ||
		len(w11Members) != 2 ||
		s11.Items[0]["award_amount"].(map[string]any)["value"] != "844578117" {
		t.Fatalf("unexpected normalized consortium summary: %+v", s11.Items[0])
	}
	l11, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || len(l11.Items) != 1 {
		t.Fatalf("wave10a lots section failed: %+v err=%v", l11, err)
	}
	if l11.Items[0]["sme_reserved"] != true || l11.Items[0]["authorization_required"] != true {
		t.Fatalf("expected lot sme_reserved=true & authorization_required=true, got %+v", l11.Items[0])
	}
	lc11, _ := l11.Items[0]["candidates"].([]any)
	if len(lc11) != 1 || lc11[0].(map[string]any)["price"].(map[string]any)["value"] != "50534335.02" {
		t.Fatalf("expected 1 consortium candidate row, got %+v", lc11)
	}

	// Negative lot checks: non-SME -> sme_reserved=false; negated OEM auth -> authorization_required omitted
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["lots"] = []any{
			map[string]any{
				"id":         "lot_01AAAAAAAAAAAAAAAAAAAAAAA2",
				"lot_key":    "02",
				"conditions": map[string]any{"sme_policy": map[string]any{"value": "本项目非专门面向中小企业采购"}},
				"requirements": []any{
					map[string]any{"kind": "authorization", "text": map[string]any{"value": "本项目无需提供原厂授权书"}},
				},
			},
		}
	}
	lNeg, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || len(lNeg.Items) != 1 {
		t.Fatalf("negative lot checks failed: %+v err=%v", lNeg, err)
	}
	if lNeg.Items[0]["sme_reserved"] != false {
		t.Fatalf("expected sme_reserved=false on negated SME policy, got %+v", lNeg.Items[0])
	}
	if _, hasAuth := lNeg.Items[0]["authorization_required"]; hasAuth {
		t.Fatalf("expected authorization_required omitted on negated OEM auth, got %+v", lNeg.Items[0])
	}

	// Wave 11A-2: 3 intra-lot repeat entries for the same company with distinct IDs MUST deduplicate to 1x price (never 2x!)
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "contracted"
		fact["award_amount"] = map[string]any{"value": "147691737.47", "currency": "CNY"}
		fact["lots"] = []any{
			map[string]any{
				"id":      "lot_01AAAAAAAAAAAAAAAAAAAAAAA9",
				"lot_key": "1",
				"winners": []any{
					map[string]any{"id": "bdr_1", "bidder": map[string]any{"name_raw": "常州二建建设有限公司"}},
					map[string]any{"id": "bdr_2", "stage": "award", "is_winner": true, "price_kind": "total", "price": map[string]any{"value": "147691737.47", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "常州二建建设有限公司"}},
					map[string]any{"id": "bdr_3", "stage": "award", "is_winner": true, "price_kind": "total", "price": map[string]any{"value": "147691737.47", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "常州二建建设有限公司"}},
				},
				"award_amount": map[string]any{"value": "147691737.47", "currency": "CNY"},
			},
		}
	}
	sDupLot, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(sDupLot.Items) != 1 {
		t.Fatalf("wave11a2 intra-lot dedup summary failed: %+v err=%v", sDupLot, err)
	}
	wDup, _ := sDupLot.Items[0]["winners"].([]any)
	if len(wDup) != 1 {
		t.Fatalf("expected 1 deduplicated winner row, got %+v", wDup)
	}
	if priceMap, _ := wDup[0].(map[string]any)["price"].(map[string]any); priceMap == nil || priceMap["value"] != "147691737.47" {
		t.Fatalf("expected non-doubled 1x winner price 147691737.47, got %+v", wDup[0])
	}

	// Wave 14B: 7 package lots carrying the same 5-winner project table must NOT inflate winners or award_amount 7x.
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp {
			return
		}
		fact["stage"] = "awarded"
		delete(fact, "award_amount")
		lots7 := make([]any, 0, 7)
		for i := 1; i <= 7; i++ {
			lots7 = append(lots7, map[string]any{
				"id":           fmt.Sprintf("lot_01AAAAAAAAAAAAAAAAAAAAAA%d", i),
				"lot_key":      fmt.Sprintf("%d", i),
				"award_amount": map[string]any{"value": "26784000", "currency": "CNY"},
				"winners": []any{
					map[string]any{"id": fmt.Sprintf("bdr_a_%d", i), "stage": "award", "is_winner": true, "price_kind": "total", "price": map[string]any{"value": "5780000", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "神州交通工程集团有限公司"}},
					map[string]any{"id": fmt.Sprintf("bdr_b_%d", i), "stage": "award", "is_winner": true, "price_kind": "total", "price": map[string]any{"value": "3700000", "currency": "CNY"}, "bidder": map[string]any{"name_raw": "扬州远通交通工程有限公司"}},
				},
			})
		}
		fact["lots"] = lots7
	}
	s7Lot, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s7Lot.Items) != 1 {
		t.Fatalf("wave14b 7-lot repeated winner summary failed: %+v err=%v", s7Lot, err)
	}
	if aw, _ := s7Lot.Items[0]["award_amount"].(map[string]any); aw == nil || aw["value"] != "26784000" {
		t.Fatalf("expected 1x award_amount=26784000, got %+v", s7Lot.Items[0]["award_amount"])
	}
	w7Lot, _ := s7Lot.Items[0]["winners"].([]any)
	if len(w7Lot) != 2 {
		t.Fatalf("expected 2 winners, got %+v", w7Lot)
	}
	if p0, _ := w7Lot[0].(map[string]any)["price"].(map[string]any); p0 == nil || p0["value"] != "5780000" {
		t.Fatalf("expected non-inflated 1x winner[0] price 5780000 (not 7x 40460000), got %+v", w7Lot[0])
	}
}

func TestReadNoticeWhitelistAndProjectID(t *testing.T) {
	f, p := setup(t)
	ctx := reqctx.With(context.Background(), reqctx.Context{Tenant: "tnt_1", Cell: "cell-01", Purpose: "interactive", Principal: reqctx.Principal{ID: "usr_1", Kind: "user"}})
	ntcID := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAT"
	nDoc := notice(ntcID, t1)
	nDoc["snapshot_ref"] = "snp_secret"
	nDoc["revision_ref"] = "rev_secret"
	nDoc["classification"] = "internal_only"
	nDoc["project_link"] = map[string]any{"project_id": pp}
	nDoc["lots"] = []any{
		map[string]any{
			"lot_key": "1",
			"winners": []any{
				map[string]any{"bidder": map[string]any{"name_raw": "常州二建建设有限公司（牵头方）"}},
				map[string]any{"bidder": map[string]any{"name_raw": "常州二建建设有限公司"}},
			},
			"conditions": map[string]any{
				"sme_policy": map[string]any{"value": "专门面向中小企业采购"},
			},
		},
	}
	f.versions[ntcID] = []map[string]any{nDoc}

	got, err := p.ReadNotice(ctx, ntcID, current)
	if err != nil {
		t.Fatalf("ReadNotice unexpected err: %v", err)
	}
	if got.ID != ntcID || got.ProjectID != pp || got.Region != "420100" || got.InfoDomain != "INF-PROC" {
		t.Fatalf("unexpected ReadNotice metadata: %+v", got)
	}
	for _, forbidden := range []string{"rights_tags", "snapshot_ref", "revision_ref", "classification"} {
		if _, exists := got.Notice[forbidden]; exists {
			t.Fatalf("expected internal field %q stripped from ReadNotice, got %+v", forbidden, got.Notice)
		}
	}
	if _, ok := got.Notice["title"]; !ok {
		t.Fatalf("expected whitelisted title in ReadNotice, got %+v", got.Notice)
	}
	if lots, _ := got.Notice["lots"].([]any); len(lots) != 1 || lots[0].(map[string]any)["sme_reserved"] != true {
		t.Fatalf("expected ReadNotice to normalize lot bidders & sme_reserved, got %+v", got.Notice["lots"])
	}
	if winners, _ := got.Notice["lots"].([]any)[0].(map[string]any)["winners"].([]any); len(winners) != 1 || winners[0].(map[string]any)["bidder"].(map[string]any)["name_raw"] != "常州二建建设有限公司" {
		t.Fatalf("expected normalized deduplicated winner, got %+v", got.Notice["lots"])
	}
	if _, err := p.ReadNotice(ctx, pp, current); !errors.Is(err, api.ErrNotFound) {
		t.Fatalf("expected ErrNotFound for non-ntc_ id, got %v", err)
	}

	// Unlinked notice succeeds with empty ProjectID; non-INF-PROC notice is rejected.
	unlinkedID := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAE"
	f.versions[unlinkedID] = []map[string]any{notice(unlinkedID, t1)}
	unlinked, err := p.ReadNotice(ctx, unlinkedID, current)
	if err != nil || unlinked.ProjectID != "" {
		t.Fatalf("expected unlinked notice with empty ProjectID, got %+v err=%v", unlinked, err)
	}
	wrongDomainID := "ntc_01JAAAAAAAAAAAAAAAAAAAAAAF"
	wrongDoc := notice(wrongDomainID, t1)
	wrongDoc["info_domain"] = "INF-ORG"
	f.versions[wrongDomainID] = []map[string]any{wrongDoc}
	if _, err := p.ReadNotice(ctx, wrongDomainID, current); !errors.Is(err, errInvalid) {
		t.Fatalf("expected errInvalid for non-INF-PROC notice, got %v", err)
	}
}

func TestCommit3BDedupAwardTopAmounts(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj, err := p.Resolve(ctx, pp, current)
	if err != nil {
		t.Fatal(err)
	}
	f.tamper = func(_ map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil {
			return
		}
		switch fact["id"] {
		case pp:
			delete(fact, "award_amount")
			delete(fact, "lots")
			fact["stage"] = "awarded"
		case ntc1:
			fact["notice_type"] = "award"
			fact["award_amount"] = map[string]any{"value": "500000.00", "currency": "CNY"}
			delete(fact, "lots")
		case ntc2:
			fact["notice_type"] = "award"
			fact["award_amount"] = map[string]any{"value": "500000", "currency": "CNY"}
			delete(fact, "lots")
		case ntc3:
			delete(fact, "award_amount")
			delete(fact, "lots")
		}
	}
	s, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(s.Items) != 1 {
		t.Fatalf("summary failed: %+v err=%v", s, err)
	}
	got, _ := s.Items[0]["award_amount"].(map[string]any)
	if got == nil || got["value"] != "500000" || got["currency"] != "CNY" {
		t.Fatalf("expected deduplicated award_amount 500000 CNY across ntc1/ntc2, got %+v (summary=%+v)", got, s.Items[0])
	}
}

func TestOrganizationDossierResolveSectionsAndLookup(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	orgConfirmed := "org_01JAAAAAAAAAAAAAAAAAAAAA11"
	orgUnconfirmed := "org_01JAAAAAAAAAAAAAAAAAAAAA12"

	// When LookupOrganizations encounters 404 problem from data-api, it maps to api.ErrNotWired.
	if _, err := p.LookupOrganizations(ctx, "华为", "", "", 10); !errors.Is(err, api.ErrNotWired) {
		t.Fatalf("expected ErrNotWired when org lookup disabled, got %v", err)
	}
	if _, err := p.LookupOrganizations(context.Background(), "华为", "", "", 10); err == nil {
		t.Fatal("expected missing user context error")
	}

	f.orgEnabled = true
	f.orgLookup = func(body map[string]any) (int, any) {
		if body["query"] == "empty" {
			return 200, map[string]any{"items": []any{}}
		}
		return 200, map[string]any{
			"items": []any{
				map[string]any{
					"org_id":             orgConfirmed,
					"name":               "聚光科技(杭州)股份有限公司",
					"uscc":               "91000000000000000K",
					"identity_basis":     "uscc",
					"registry_confirmed": true,
					"mention_count":      12,
					"award_count":        7,
					"buyer_count":        0,
					"last_seen_at":       t2.Format(time.RFC3339),
					"rights_tags":        []string{"public:zhejiang-zfcg"},
				},
			},
		}
	}
	f.orgDossiers = map[string]func(map[string]any) (int, any){
		orgConfirmed: func(body map[string]any) (int, any) {
			basis := body["basis"].(map[string]any)
			sec, _ := body["section"].(string)
			resp := map[string]any{
				"basis":              basis,
				"org_id":             orgConfirmed,
				"requested_org_id":   orgConfirmed,
				"name":               "聚光科技(杭州)股份有限公司",
				"uscc":               "91000000000000000K",
				"identity_basis":     "uscc",
				"registry_confirmed": true,
				"source_coverage":    "public_procurement_notice",
				"as_of":              t2.Format(time.RFC3339),
				"aliases":            []string{"聚光科技"},
				"rights_tags":        []string{"public:zhejiang-zfcg"},
			}
			switch sec {
			case "registration":
				resp["registration"] = map[string]any{
					"org_id":                  orgConfirmed,
					"version":                 2,
					"name":                    "聚光科技(杭州)股份有限公司",
					"uscc":                    "91000000000000000K",
					"name_evidence_ref":       "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
					"identifier_evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
					"source_id":               "registry-samr",
				}
			case "won_history":
				if basis["view"] == "known_at" {
					resp["later_count"] = 2
				}
				resp["history_items"] = []any{
					map[string]any{
						"notice_id":      ntc1,
						"notice_version": 1,
						"role":           "winner",
						"title":          "水质监测设备中标公告",
						"notice_type":    "award",
						"source_id":      "zhejiang-zfcg",
						"evidence_ref":   "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
						"observed_at":         t1.Format(time.RFC3339),
						"published_at":        t2.Format(time.RFC3339),
						"categories":          []string{"CAT-VALVE"},
						"buyer_name":          "杭州市水务局",
						"winners":             []string{"杭州某阀门供应商"},
						"brands":              []string{"FocusedPhotonics"},
						"project_stage":       "awarded",
						"lot_count":           2,
						"lot_name":            "标段一：水质监测设备",
						"pro_rata_amount_cny": 600000.0,
					},
					map[string]any{
						"notice_id":      ntc2,
						"notice_version": 1,
						"role":           "winner",
						"title":          "管材中标公告",
						"notice_type":    "award",
						"source_id":      "zhejiang-zfcg",
						"evidence_ref":   "ev_01JAAAAAAAAAAAAAAAAAAAAAAB",
						"observed_at":    t1.Format(time.RFC3339),
						"categories":     []string{"CAT-PIPE-PE"},
					},
				}
			case "procured_history":
				resp["history_items"] = []any{}
			case "supplied_brands":
				resp["supplied_brands"] = []any{
					map[string]any{
						"brand":               "FocusedPhotonics",
						"notice_count":        3,
						"latest_at":           t2.Format(time.RFC3339),
						"sample_notice_id":    ntc1,
						"sample_evidence_ref": "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
						"categories":          []string{"CAT-VALVE"},
					},
				}
			case "statistics":
				resp["statistics"] = map[string]any{
					"mention_count":         12,
					"distinct_notice_count": 9,
					"award_count":           7,
					"buyer_count":           0,
					"agency_count":          0,
					"candidate_count":       2,
					"supplier_count":        3,
					"total_award_cny":       5200000.0,
					"total_budget_cny":      0.0,
					"roles_breakdown":       map[string]any{"winner": 7, "supplier": 3},
					"top_regions":           []string{"330100"},
					"top_categories":        []string{"CAT-VALVE"},
					"first_seen_at":         t1.Format(time.RFC3339),
					"last_seen_at":          t2.Format(time.RFC3339),
				}
			}
			return 200, resp
		},
		orgUnconfirmed: func(body map[string]any) (int, any) {
			return 200, map[string]any{
				"basis":              body["basis"],
				"org_id":             orgUnconfirmed,
				"requested_org_id":   orgUnconfirmed,
				"name":               "某市水务局",
				"identity_basis":     "name_only",
				"registry_confirmed": false,
				"source_coverage":    "public_procurement_notice",
				"rights_tags":        []string{"public:zhejiang-zfcg"},
			}
		},
	}

	// 1. Resolve confirmed org -> INF-ORG
	obj, err := p.Resolve(ctx, orgConfirmed, current)
	if err != nil {
		t.Fatalf("Resolve org failed: %v", err)
	}
	if obj.ID != orgConfirmed || obj.Type != "organization" || obj.InfoDomain != "INF-ORG" || obj.Name != "聚光科技(杭州)股份有限公司" {
		t.Fatalf("unexpected org object: %+v", obj)
	}
	if _, err := p.Resolve(ctx, "org_01JAAAAAAAAAAAAAAAAAAAAA99", current); !errors.Is(err, api.ErrNotFound) {
		t.Fatalf("expected ErrNotFound for missing org, got %v", err)
	}
	if _, err := p.Resolve(ctx, "org_bad", current); !errors.Is(err, api.ErrNotFound) {
		t.Fatalf("expected ErrNotFound for malformed org id, got %v", err)
	}
	f.deny[orgConfirmed] = "tnt_denied"
	if _, err := p.Resolve(user("tnt_denied"), orgConfirmed, current); err == nil || errors.Is(err, api.ErrNotFound) {
		t.Fatalf("expected 403 read error for denied tenant, got %v", err)
	}

	// 2. All 7 organization sections
	regSec, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "registration", Basis: current, Limit: 20})
	if err != nil || regSec.Status != "ok" || len(regSec.Items) != 1 || regSec.Items[0]["name"] != "聚光科技(杭州)股份有限公司" {
		t.Fatalf("registration ok failed: %+v err=%v", regSec, err)
	}
	if _, leaked := regSec.Items[0]["source_id"]; leaked {
		t.Fatalf("registration section must not leak internal source_id, got %+v", regSec.Items[0])
	}
	unconfirmedObj := api.Object{ID: orgUnconfirmed, Type: "organization", InfoDomain: "INF-ORG"}
	regNotConn, err := p.Section(ctx, api.SectionRequest{Object: unconfirmedObj, Section: "registration", Basis: current, Limit: 20})
	if err != nil || regNotConn.Status != "not_connected" || regNotConn.ReasonCode != "registry_source_not_connected" {
		t.Fatalf("expected unconfirmed registration -> not_connected, got %+v err=%v", regNotConn, err)
	}

	for _, sName := range []string{"people", "credit"} {
		nc, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: sName, Basis: current, Limit: 20})
		if err != nil || nc.Status != "not_connected" {
			t.Fatalf("expected %s -> not_connected, got %+v err=%v", sName, nc, err)
		}
	}

	// won_history pagination + ?mine category filtering + signal_time later_count
	wonPage1, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "won_history", Basis: current, Limit: 1})
	if err != nil || wonPage1.Status != "ok" || len(wonPage1.Items) != 1 || wonPage1.NextCursor != "1" {
		t.Fatalf("won_history page 1 failed: %+v err=%v", wonPage1, err)
	}
	if _, leaked := wonPage1.Items[0]["source_id"]; leaked {
		t.Fatalf("won_history section must not leak internal source_id, got %+v", wonPage1.Items[0])
	}
	if wonPage1.Items[0]["buyer_name"] != "杭州市水务局" ||
		wonPage1.Items[0]["project_stage"] != "awarded" ||
		wonPage1.Items[0]["lot_count"] != 2 ||
		wonPage1.Items[0]["lot_name"] != "标段一：水质监测设备" ||
		wonPage1.Items[0]["pro_rata_amount_cny"] != 600000.0 {
		t.Fatalf("won_history section missing inline enriched fields, got %+v", wonPage1.Items[0])
	}
	winnersList, _ := wonPage1.Items[0]["winners"].([]string)
	brandsList, _ := wonPage1.Items[0]["brands"].([]string)
	if len(winnersList) != 1 || winnersList[0] != "杭州某阀门供应商" || len(brandsList) != 1 || brandsList[0] != "FocusedPhotonics" {
		t.Fatalf("won_history winners/brands mismatch: %+v", wonPage1.Items[0])
	}
	wonFiltered, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "won_history", Basis: current, Limit: 20, Categories: []string{"CAT-VALVE"}})
	if err != nil || wonFiltered.Status != "ok" || len(wonFiltered.Items) != 1 || wonFiltered.Items[0]["notice_id"] != ntc1 {
		t.Fatalf("won_history category filter failed: %+v err=%v", wonFiltered, err)
	}
	wonNoMatch, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "won_history", Basis: current, Limit: 20, Categories: []string{"CAT-NONE"}})
	if err != nil || wonNoMatch.Status != "empty" || wonNoMatch.ReasonCode != "no_matching_categories" {
		t.Fatalf("won_history no_matching_categories failed: %+v err=%v", wonNoMatch, err)
	}
	wonHistTime, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "won_history", Basis: atT1, Limit: 20})
	if err != nil || wonHistTime.LaterCount == nil || *wonHistTime.LaterCount != 2 {
		t.Fatalf("won_history signal_time later_count failed: %+v err=%v", wonHistTime, err)
	}

	procEmpty, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "procured_history", Basis: current, Limit: 20})
	if err != nil || procEmpty.Status != "empty" || procEmpty.ReasonCode != "no_procured_history" {
		t.Fatalf("procured_history empty failed: %+v err=%v", procEmpty, err)
	}

	brandsOk, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "supplied_brands", Basis: current, Limit: 20, Categories: []string{"CAT-VALVE"}})
	if err != nil || brandsOk.Status != "ok" || len(brandsOk.Items) != 1 || brandsOk.Items[0]["brand"] != "FocusedPhotonics" {
		t.Fatalf("supplied_brands failed: %+v err=%v", brandsOk, err)
	}

	statsOk, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "statistics", Basis: current, Limit: 20})
	if err != nil || statsOk.Status != "ok" || statsOk.StatsVersion != orgStatsVersion || len(statsOk.Items) != 1 || statsOk.Items[0]["award_count"] != int64(7) {
		t.Fatalf("statistics ok failed: %+v err=%v", statsOk, err)
	}
	statsHist, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "statistics", Basis: atT1, Limit: 20})
	if err != nil || statsHist.Status != "history_unavailable" || statsHist.ReasonCode != "history_not_supported" {
		t.Fatalf("statistics signal_time failed: %+v err=%v", statsHist, err)
	}

	// 3. LookupOrganizations happy path + empty
	items, err := p.LookupOrganizations(ctx, "聚光科技", "", "", 10)
	if err != nil || len(items) != 1 || items[0].OrgID != orgConfirmed || !items[0].RegistryConfirmed {
		t.Fatalf("lookup failed: %+v err=%v", items, err)
	}
	emptyItems, err := p.LookupOrganizations(ctx, "empty", "", "", 10)
	if err != nil || len(emptyItems) != 0 {
		t.Fatalf("empty lookup failed: %+v err=%v", emptyItems, err)
	}
}

func TestWave14CParentProjectsBidScheduleEligibilityAndSummarySinglePass(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}
	t10 := time.Date(2026, 11, 2, 9, 0, 0, 0, time.UTC)
	t11 := time.Date(2026, 11, 5, 9, 30, 0, 0, time.UTC)
	t12 := time.Date(2026, 11, 10, 14, 0, 0, 0, time.UTC)

	f.versions[ntc1] = []map[string]any{{
		"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"notice_type": "tender", "title": text("某三甲医院影像设备采购招标公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"funding_source": map[string]any{"value": "财政资金", "prov": map[string]any{"evidence_ref": "ev_x"}},
		"decision_brief": map[string]any{"summary": "财政资金采购高端CT，支持保函", "prov": map[string]any{"evidence_ref": "ev_x"}},
		"lots": []any{map[string]any{
			"lot_key":                 "1",
			"name":                    map[string]any{"value": "CT设备标包"},
			"consortium_allowed":      false,
			"bond_guarantee_accepted": true,
			"bid_bond":                map[string]any{"value": "100000", "currency": "CNY"},
			"evaluation_method":       "comprehensive_score",
			"conditions": map[string]any{
				"document_access":  map[string]any{"value": "四川省政府采购网线上获取"},
				"submission_place": map[string]any{"value": "成都市开标一室"},
				"opening_place":    map[string]any{"value": "成都市开标一室"},
				"sme_policy":       map[string]any{"value": "☑专门面向中小企业采购"},
				"imported_products": map[string]any{"value": "允许采购进口产品"},
			},
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "医疗器械经营许可证"}},
				map[string]any{"kind": "authorization", "text": map[string]any{"value": "需提供原厂专项授权函"}},
			},
			"deadlines": []any{
				map[string]any{"type": "bid_opening", "at": map[string]any{"value": t12.Format(time.RFC3339)}},
				map[string]any{"type": "doc_sale_start", "at": map[string]any{"value": t10.Format(time.RFC3339)}},
			},
		}},
	}}
	f.versions[ntc2] = []map[string]any{{
		"id": ntc2, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "amendment", "title": text("某三甲医院影像设备采购更正公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"amendment": map[string]any{"reason": "开标时间顺延"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"deadlines": []any{
				map[string]any{"type": "bid_submission", "at": map[string]any{"value": t11.Format(time.RFC3339)}},
			},
		}},
	}}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 2, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"rights_tags": []any{"public:sichuan-ggzy"}, "snapshot_ref": "snp_x", "revision_ref": "exr_x", "classification": "public",
		"stage": "announced", "title": text("某三甲医院影像设备采购"), "notice_refs": []any{
			map[string]any{"id": ntc1, "version": 1},
			map[string]any{"id": ntc2, "version": 1},
		},
		"lots": []any{},
	}}

	// 1. summary single-pass: each notice member fetched ONCE, plus brief/schedule/eligibility embedded.
	callsBefore := f.callCount()
	sum, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sum.Status != "ok" || len(sum.Items) != 1 {
		t.Fatalf("summary failed: %+v err=%v", sum, err)
	}
	if delta := f.callCount() - callsBefore; delta != 2 {
		t.Fatalf("expected 2 RPC calls (1 pp + 1 batched notices, single pass), got %d", delta)
	}
	sItem := sum.Items[0]
	if db, ok := sItem["decision_brief"].(map[string]any); !ok || db["summary"] == nil || db["funding_source"] == nil || db["amendment"] == nil {
		t.Fatalf("expected embedded decision_brief with funding_source & amendment, got %+v", sItem["decision_brief"])
	}
	if _, ok := sItem["bid_schedule"].([]map[string]any); !ok {
		t.Fatalf("expected embedded bid_schedule, got %+v", sItem["bid_schedule"])
	}
	if _, ok := sItem["eligibility"].([]map[string]any); !ok {
		t.Fatalf("expected embedded eligibility, got %+v", sItem["eligibility"])
	}

	// 2. bid_schedule section sorted chronologically with condition places attached.
	sched, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "bid_schedule", Basis: current, Limit: 20})
	if err != nil || sched.Status != "ok" || len(sched.Items) != 3 {
		t.Fatalf("bid_schedule failed: %+v err=%v", sched, err)
	}
	if sched.Items[0]["type"] != "doc_sale_start" || sched.Items[1]["type"] != "bid_submission" || sched.Items[2]["type"] != "bid_opening" {
		t.Fatalf("unexpected chronological order: %+v", sched.Items)
	}
	if sched.Items[0]["document_access"] == nil || sched.Items[2]["opening_place"] == nil {
		t.Fatalf("expected condition places on milestones: %+v", sched.Items)
	}

	// 3. eligibility section extracts qualifications, sme_reserved, authorization_required, imported_products.
	elig, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "eligibility", Basis: current, Limit: 20})
	if err != nil || elig.Status != "ok" || len(elig.Items) != 1 {
		t.Fatalf("eligibility failed: %+v err=%v", elig, err)
	}
	e0 := elig.Items[0]
	if e0["sme_reserved"] != true || e0["authorization_required"] != true || e0["consortium_allowed"] != false || e0["imported_products"] == nil {
		t.Fatalf("unexpected eligibility item: %+v", e0)
	}

	// 4. Fail-closed when a member notice is denied for bid_schedule / eligibility / summary.
	f.deny[ntc2] = "tnt_a"
	for _, sName := range []string{"summary", "bid_schedule", "eligibility"} {
		if _, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: sName, Basis: current, Limit: 20}); err == nil {
			t.Fatalf("expected %s to fail closed when member notice denied", sName)
		}
	}
	delete(f.deny, ntc2)

	// 5. parent_projects sends include_related=true, sorts deterministically, and omits rights_tags.
	f.tamper = func(body map[string]any, resp map[string]any) {
		fact, _ := resp["fact"].(map[string]any)
		if fact == nil || fact["id"] != pp || body["include_related"] != true {
			return
		}
		resp["related_projects"] = []any{
			map[string]any{
				"project_id": "pp_01JZZZZZZZZZZZZZZZZZZZZZZZ", "relation_type": "child_ancillary", "scope": "ancillary:supervision",
				"title": "监理项目", "stage": "announced", "rights_tags": []any{"public:sichuan-ggzy"},
			},
			map[string]any{
				"project_id": "pp_01JAAAAAAAAAAAAAAAAAAAAAA9", "relation_type": "parent_main", "scope": "main",
				"title": "主工程项目", "stage": "awarded", "project_code": "PRJ-01", "rights_tags": []any{"public:sichuan-ggzy"},
			},
		}
	}
	relSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "parent_projects", Basis: current, Limit: 20})
	if err != nil || relSec.Status != "ok" || len(relSec.Items) != 2 {
		t.Fatalf("parent_projects failed: %+v err=%v", relSec, err)
	}
	if relSec.Items[0]["relation_type"] != "parent_main" || relSec.Items[1]["relation_type"] != "child_ancillary" {
		t.Fatalf("unexpected parent_projects order: %+v", relSec.Items)
	}
	for _, it := range relSec.Items {
		if _, leaked := it["rights_tags"]; leaked {
			t.Fatalf("parent_projects leaked rights_tags: %+v", it)
		}
	}

	// 6. LookupOrganizationsDetailed returns brand_matches without leaking rights_tags.
	f.orgEnabled = true
	f.orgLookup = func(body map[string]any) (int, any) {
		return 200, map[string]any{
			"items": []any{},
			"brand_matches": []any{map[string]any{
				"brand":            "迈瑞",
				"matched_alias":    "迈瑞医疗",
				"notice_count":     int64(4),
				"sample_notice_id": ntc1,
				"categories":       []string{"CAT-MED"},
				"rights_tags":      []string{"public:sichuan-ggzy"},
			}},
		}
	}
	itemsOut, brandsOut, err := p.LookupOrganizationsDetailed(ctx, "迈瑞医疗", "", "", 10)
	if err != nil || len(itemsOut) != 0 || len(brandsOut) != 1 || brandsOut[0].Brand != "迈瑞" || brandsOut[0].MatchedAlias != "迈瑞医疗" || brandsOut[0].NoticeCount != 4 {
		t.Fatalf("LookupOrganizationsDetailed failed: items=%+v brands=%+v err=%v", itemsOut, brandsOut, err)
	}
}

func TestWave15AGatewayProjectLinkStageAndUnpartitionedLots(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}

	// 1. ReadNotice propagates top-level FactRead.project_link.
	f.versions[ntc1] = []map[string]any{{
		"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"notice_type": "tender", "title": text("某医院螺旋CT采购公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"name":    text("CT主机"),
			"budget":  map[string]any{"value": "3000000", "currency": "CNY"},
			"deadlines": []any{
				map[string]any{"id": "ddl_01", "type": "bid_submission", "at": map[string]any{"value": "2026-12-20T09:00:00Z"}},
			},
			"requirements": []any{
				map[string]any{"id": "req_01", "kind": "qualification", "text": text("医疗器械生产许可证")},
			},
			"items": []any{
				map[string]any{"name": text("CT"), "categories": []any{map[string]any{"code": "medical_equipment"}}},
			},
		}},
	}}
	f.tamper = func(body map[string]any, resp map[string]any) {
		if body["fact_id"] == ntc1 {
			resp["project_link"] = map[string]any{"project_id": pp, "stage": "announced", "notice_count": 1}
		}
	}
	ntcView, err := p.ReadNotice(ctx, ntc1, current)
	if err != nil || ntcView.ProjectID != pp {
		t.Fatalf("ReadNotice project_link failed: view=%+v err=%v", ntcView, err)
	}
	f.tamper = nil

	// 2. Section("summary") emits project_stage, and Section("lots") synthesizes unpartitioned lot[0] when pp.lots is empty.
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"stage": "announced", "title": text("某医院螺旋CT采购项目"),
		"buyer": map[string]any{"name_raw": "某市人民医院"}, "rights_tags": []any{"public:sichuan-ggzy"},
		"notice_ids": []any{ntc1}, "notice_refs": []any{map[string]any{"id": ntc1, "version": 1}},
	}}
	sum, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sum.Status != "ok" || sum.Items[0]["project_stage"] != "announced" {
		t.Fatalf("summary project_stage failed: %+v err=%v", sum, err)
	}
	lotsSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20, Categories: []string{"medical_equipment"}})
	if err != nil || lotsSec.Status != "ok" || len(lotsSec.Items) != 1 || lotsSec.Items[0]["unpartitioned"] != true {
		t.Fatalf("unpartitioned lots fallback failed: %+v err=%v", lotsSec, err)
	}
	ddls, _ := lotsSec.Items[0]["deadlines"].([]any)
	reqs, _ := lotsSec.Items[0]["requirements"].([]any)
	if len(ddls) != 1 || len(reqs) != 1 {
		t.Fatalf("expected slice deadlines & requirements merged on unpartitioned lot, got ddls=%+v reqs=%+v", ddls, reqs)
	}

	// 3. When member lots have no substantive content, Section("lots") preserves empty/no_confirmed_lots.
	f.versions[ntc1][0]["lots"] = []any{}
	emptyLots, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || emptyLots.Status != "empty" || emptyLots.ReasonCode != "no_confirmed_lots" {
		t.Fatalf("expected no_confirmed_lots when member lots empty, got %+v err=%v", emptyLots, err)
	}
}

func TestWave16BGatewayHygieneAndConsortiumGuards(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}

	// 1. normalizeBidRow scrubs junk awarded_items[].brand ("详见报价明细表") while retaining real OEMs ("迈瑞").
	_, normBid, normOK := normalizeBidRow(map[string]any{
		"stage":  "award",
		"bidder": map[string]any{"name_raw": "甲医疗器械有限公司"},
		"awarded_items": []any{
			map[string]any{"name": text("彩超"), "brand": text("迈瑞")},
			map[string]any{"name": text("配件"), "brand": text("详见报价明细表")},
		},
	})
	if !normOK {
		t.Fatalf("normalizeBidRow returned ok=false")
	}
	aitems, _ := normBid["awarded_items"].([]any)
	if len(aitems) != 2 {
		t.Fatalf("expected 2 awarded_items, got %+v", aitems)
	}
	if _, hasJunkBrand := aitems[1].(map[string]any)["brand"]; hasJunkBrand {
		t.Fatalf("expected junk brand '详见报价明细表' scrubbed, got %+v", aitems[1])
	}
	if aitems[0].(map[string]any)["brand"].(map[string]any)["value"] != "迈瑞" {
		t.Fatalf("expected valid brand '迈瑞' retained, got %+v", aitems[0])
	}

	// 2. normalizeLotBidders folds same-rank blank-price candidate consortium rows into lead + consortium_members.
	normLot := normalizeLotBidders(map[string]any{
		"lot_key": "1",
		"candidates": []any{
			map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "安徽省交通控股集团有限公司"}},
			map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "安徽交控建设工程集团有限公司"}},
			map[string]any{"stage": "candidate", "rank": 2, "bidder": map[string]any{"name_raw": "乙建设有限公司"}},
		},
	})
	cands, _ := normLot["candidates"].([]any)
	if len(cands) != 2 {
		t.Fatalf("expected 2 folded candidate rows, got %d (%+v)", len(cands), cands)
	}
	cm, _ := cands[0].(map[string]any)["consortium_members"].([]any)
	if len(cm) != 1 || cm[0].(map[string]any)["name_raw"] != "安徽交控建设工程集团有限公司" {
		t.Fatalf("expected rank-1 member folded into consortium_members, got %+v", cands[0])
	}

	// 3. bid_schedule supports doc_obtain_start/doc_obtain_end, rejects -24h body-published inverted deadlines,
	//    and does NOT trigger single-lot winner fallback; eligibility skips result notices & winning rosters.
	f.versions[ntc1] = []map[string]any{
		{
			"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
			"notice_type":  "tender",
			"published_at": map[string]any{"value": "2026-12-10T00:00:00Z"},
			"title":        text("某高速施工招标公告"),
			"rights_tags":  []any{"public:sichuan-ggzy"},
			"lots": []any{map[string]any{
				"lot_key": "1",
				"deadlines": []any{
					map[string]any{"id": "d_bad", "type": "bid_submission", "at": map[string]any{"value": "2026-12-01T00:00:00Z"}},
					map[string]any{"id": "d_s", "type": "doc_obtain_start", "at": map[string]any{"value": "2026-12-10T09:00:00Z"}},
					map[string]any{"id": "d_e", "type": "doc_obtain_end", "at": map[string]any{"value": "2026-12-16T09:00:00Z"}},
					map[string]any{"id": "d_sub", "type": "bid_submission", "at": map[string]any{"value": "2026-12-30T01:00:00Z"}},
				},
				"conditions": map[string]any{
					"consortium_terms": text("本次招标接受联合体投标"),
				},
			}},
		},
	}
	f.versions[ntc2] = []map[string]any{
		{
			"id": ntc2, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
			"notice_type": "award",
			"title":       text("某高速施工中标结果公告"),
			"rights_tags": []any{"public:sichuan-ggzy"},
			"lots": []any{map[string]any{
				"lot_key": "1",
				"conditions": map[string]any{
					"consortium_terms": text("牵头人：甲公司 联合体成员：乙公司"),
				},
				"bid_results": []any{
					map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "甲公司"}},
				},
			}},
		},
	}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"stage": "awarded", "title": text("某高速施工项目"),
		"buyer": map[string]any{"name_raw": "某交通局"}, "rights_tags": []any{"public:sichuan-ggzy"},
		"notice_ids":  []any{ntc1, ntc2},
		"notice_refs": []any{map[string]any{"id": ntc1, "version": 1}, map[string]any{"id": ntc2, "version": 1}},
	}}
	sched, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "bid_schedule", Basis: current, Limit: 20})
	if err != nil || sched.Status != "ok" || len(sched.Items) != 3 {
		t.Fatalf("bid_schedule failed: %+v err=%v", sched, err)
	}
	schedByType := map[string]map[string]any{}
	for _, it := range sched.Items {
		if _, hasW := it["winners"]; hasW {
			t.Fatalf("bid_schedule item must NOT receive lots winner fallback, got %+v", it)
		}
		typ, _ := it["type"].(string)
		schedByType[typ] = it
	}
	if schedByType["doc_obtain_start"] == nil || schedByType["doc_obtain_end"] == nil {
		t.Fatalf("expected doc_obtain_start and doc_obtain_end populated, got %+v", schedByType)
	}
	bs, _ := schedByType["bid_submission"]["at"].(map[string]any)
	if bs["value"] != "2026-12-30T01:00:00Z" {
		t.Fatalf("expected non-inverted 2026-12-30 bid_submission, got %+v", bs)
	}
	elig, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "eligibility", Basis: current, Limit: 20})
	if err != nil || elig.Status != "ok" || len(elig.Items) != 1 {
		t.Fatalf("eligibility failed: %+v err=%v", elig, err)
	}
	if ct, _ := elig.Items[0]["consortium_terms"].(map[string]any); ct == nil || ct["value"] != "本次招标接受联合体投标" {
		t.Fatalf("expected tender consortium_terms preserved and award roster skipped, got %+v", elig.Items[0])
	}
}

func TestWave16CSummaryParityAndConsortiumDossier(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_w16c")
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}

	// 1. Project summary emits notice_count and candidate_rank1_amount_cny when award_amount is absent.
	f.versions[ntc1] = []map[string]any{{
		"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"notice_type": "candidate",
		"title":       text("某医院CT设备中标候选人公示"),
		"rights_tags": []any{"public:sichuan-ggzy"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{
				map[string]any{
					"stage":  "candidate",
					"rank":   1,
					"bidder": map[string]any{"name_raw": "甲候选供应商有限公司"},
					"price":  map[string]any{"value": "2480000", "currency": "CNY"},
				},
			},
		}},
	}}
	f.versions[ntc2] = []map[string]any{{
		"id": ntc2, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "tender",
		"title":       text("某医院CT设备招标公告"),
		"rights_tags": []any{"public:sichuan-ggzy"},
	}}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"stage": "candidate_listed", "title": text("某医院CT设备采购项目"),
		"buyer":       map[string]any{"name_raw": "某市人民医院"},
		"rights_tags": []any{"public:sichuan-ggzy"},
		"notice_ids":  []any{ntc2, ntc1},
		"notice_refs": []any{map[string]any{"id": ntc2, "version": 1}, map[string]any{"id": ntc1, "version": 1}},
	}}
	sum, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sum.Status != "ok" || len(sum.Items) != 1 {
		t.Fatalf("summary failed: %+v err=%v", sum, err)
	}
	if sum.Items[0]["notice_count"] != 2 {
		t.Fatalf("expected summary notice_count=2, got %+v", sum.Items[0]["notice_count"])
	}
	if sum.Items[0]["candidate_rank1_amount_cny"] != 2480000.0 {
		t.Fatalf("expected candidate_rank1_amount_cny=2480000, got %+v", sum.Items[0]["candidate_rank1_amount_cny"])
	}

	// 2. Organization won_history and statistics propagate consortium attribution and solo/consortium breakdown.
	orgID := "org_01W16CCCCCCCCCCCCCCCCCCC99"
	f.orgEnabled = true
	f.orgDossiers = map[string]func(body map[string]any) (int, any){
		orgID: func(body map[string]any) (int, any) {
			sec, _ := body["section"].(string)
			resp := map[string]any{
				"basis":              body["basis"],
				"org_id":             orgID,
				"requested_org_id":   orgID,
				"name":               "联合中标测试工程股份有限公司",
				"identity_basis":     "uscc",
				"registry_confirmed": false,
				"source_coverage":    "public_procurement_notice",
				"rights_tags":        []string{"public:sichuan-ggzy"},
			}
			switch sec {
			case "won_history":
				resp["history_items"] = []any{
					map[string]any{
						"notice_id":               ntc1,
						"notice_version":          1,
						"role":                    "consortium_member",
						"title":                   "某机场弱电联合体中标公告",
						"notice_type":             "award",
						"source_id":               "sichuan-ggzy",
						"evidence_ref":            "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
						"observed_at":             t1.Format(time.RFC3339),
						"award_amount_cny":        600000.0,
						"is_consortium":           true,
						"consortium_role":         "member",
						"consortium_member_count": 2,
					},
				}
			case "statistics":
				resp["statistics"] = map[string]any{
					"mention_count":         3,
					"distinct_notice_count": 3,
					"award_count":           2,
					"buyer_count":           0,
					"agency_count":          0,
					"candidate_count":       0,
					"supplier_count":        0,
					"total_award_cny":       1000000.0,
					"solo_award_cny":        400000.0,
					"consortium_award_cny":  600000.0,
					"total_budget_cny":      0.0,
					"roles_breakdown":       map[string]any{"winner": 1, "consortium_member": 1},
					"top_regions":           []string{"510100"},
					"top_categories":        []string{},
				}
			}
			return 200, resp
		},
	}
	orgObj := api.Object{ID: orgID, Type: "organization", InfoDomain: "INF-ORG"}
	wonSec, err := p.Section(ctx, api.SectionRequest{Object: orgObj, Section: "won_history", Basis: current, Limit: 20})
	if err != nil || wonSec.Status != "ok" || len(wonSec.Items) != 1 {
		t.Fatalf("org won_history failed: %+v err=%v", wonSec, err)
	}
	if wonSec.Items[0]["is_consortium"] != true || wonSec.Items[0]["consortium_role"] != "member" || wonSec.Items[0]["consortium_member_count"] != 2 {
		t.Fatalf("expected consortium fields in won_history, got %+v", wonSec.Items[0])
	}
	statsSec, err := p.Section(ctx, api.SectionRequest{Object: orgObj, Section: "statistics", Basis: current, Limit: 20})
	if err != nil || statsSec.Status != "ok" || len(statsSec.Items) != 1 {
		t.Fatalf("org statistics failed: %+v err=%v", statsSec, err)
	}
	if statsSec.Items[0]["solo_award_cny"] != 400000.0 || statsSec.Items[0]["consortium_award_cny"] != 600000.0 || statsSec.Items[0]["total_award_cny"] != 1000000.0 {
		t.Fatalf("expected solo+consortium award breakdown, got %+v", statsSec.Items[0])
	}
}

func TestWave17B1NonConsortiumMultiWinnerPreservedAsIndependentWinners(t *testing.T) {
	norm := normalizeLotBidders(map[string]any{
		"lot_key": "1",
		"winners": []any{
			map[string]any{
				"stage":       "award",
				"result_kind": "contract_award",
				"is_winner":   true,
				"bidder":      map[string]any{"name_raw": "华为技术有限公司；联想（北京）有限公司"},
				"price":       map[string]any{"value": "20000000", "currency": "CNY"},
			},
			map[string]any{
				"stage":       "award",
				"result_kind": "contract_award",
				"is_winner":   true,
				"bidder":      map[string]any{"name_raw": "牵头人：甲建筑有限公司（成员：乙设计院有限公司）"},
				"price":       map[string]any{"value": "5000000", "currency": "CNY"},
			},
		},
	})
	wins, _ := norm["winners"].([]any)
	if len(wins) != 3 {
		t.Fatalf("expected 2 independent winners + 1 consortium lead = 3 rows, got %d (%+v)", len(wins), wins)
	}
	w0 := wins[0].(map[string]any)
	w1 := wins[1].(map[string]any)
	w2 := wins[2].(map[string]any)
	if w0["bidder"].(map[string]any)["name_raw"] != "华为技术有限公司" || w1["bidder"].(map[string]any)["name_raw"] != "联想(北京)有限公司" {
		t.Fatalf("unexpected split independent winners: %+v, %+v", w0, w1)
	}
	if _, hasCM := w0["consortium_members"]; hasCM {
		t.Fatalf("independent multi-winner must not get consortium_members: %+v", w0)
	}
	if _, hasPrice := w0["price"]; hasPrice {
		t.Fatalf("shared total price must not be duplicated across independent split winners: %+v", w0)
	}
	cm2, _ := w2["consortium_members"].([]any)
	if w2["bidder"].(map[string]any)["name_raw"] != "甲建筑有限公司" || len(cm2) != 1 || cm2[0].(map[string]any)["name_raw"] != "乙设计院有限公司" {
		t.Fatalf("expected explicit consortium preserved with consortium_members: %+v", w2)
	}
}

func TestWave17B2ProjectDossierSectionsAndAmendsIDs(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_w17b2")
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}
	nR1 := "ntc_01W17B20000000000000000001"
	nTerm := "ntc_01W17B20000000000000000002"
	nR2T := "ntc_01W17B20000000000000000003"
	nR2A := "ntc_01W17B20000000000000000004"
	nR2C := "ntc_01W17B20000000000000000005"

	f.versions[nR1] = []map[string]any{{
		"id": nR1, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-01T08:00:00Z",
		"notice_type": "tender", "published_at": map[string]any{"value": "2026-11-01T08:00:00Z"},
		"title": text("某三甲医院磁共振设备采购招标公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"deadlines": []any{
				map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-11-20T01:00:00Z"}},
			},
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "Round1旧资格要求"}},
			},
		}},
	}}
	f.versions[nTerm] = []map[string]any{{
		"id": nTerm, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-21T08:00:00Z",
		"notice_type": "termination", "published_at": map[string]any{"value": "2026-11-21T08:00:00Z"},
		"title": text("某三甲医院磁共振设备采购流标公告"), "rights_tags": []any{"public:sichuan-ggzy"},
	}}
	f.versions[nR2T] = []map[string]any{{
		"id": nR2T, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-01T08:00:00Z",
		"notice_type": "tender", "published_at": map[string]any{"value": "2026-12-01T08:00:00Z"},
		"title": text("某三甲医院磁共振设备采购（第二次）招标公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"items":   []any{map[string]any{"name": map[string]any{"value": "3.0T磁共振"}, "brand_required": map[string]any{"value": "西门子"}}},
			"deadlines": []any{
				map[string]any{"type": "doc_obtain_end", "at": map[string]any{"value": "2026-12-10T09:00:00Z"}},
				map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-12-22T01:00:00Z"}},
			},
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "（2）人员资格要求："}},
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "本项目的特定资格要求：/;"}},
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "具有医疗器械生产或经营许可证"}},
			},
		}},
	}}
	f.versions[nR2A] = []map[string]any{{
		"id": nR2A, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-05T08:00:00Z",
		"notice_type": "amendment", "published_at": map[string]any{"value": "2026-12-05T08:00:00Z"},
		"title": text("某三甲医院磁共振设备采购（第二次）更正公告"), "rights_tags": []any{"public:sichuan-ggzy"},
		"project_id": pp,
		"amendment":  map[string]any{"amends_notice_ids": []any{}, "reason": "投标截止顺延至12月28日"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"deadlines": []any{
				map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-12-28T01:00:00Z"}},
			},
		}},
	}}
	f.versions[nR2C] = []map[string]any{{
		"id": nR2C, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-29T08:00:00Z",
		"notice_type": "candidate", "published_at": map[string]any{"value": "2026-12-29T08:00:00Z"},
		"title": text("某三甲医院磁共振设备采购（第二次）中标候选人公示"), "rights_tags": []any{"public:sichuan-ggzy"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{
				map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "联影医疗科技股份有限公司"}, "price": map[string]any{"value": "19800000", "currency": "CNY"}},
			},
		}},
	}}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 3, "info_domain": "INF-PROC", "recorded_at": "2026-12-05T08:00:00Z",
		"rights_tags": []any{"public:sichuan-ggzy"}, "classification": "public",
		"stage": "amended", "title": text("某三甲医院磁共振设备采购"),
		"subject_categories": []any{map[string]any{"category": map[string]any{"code": "medical_equipment"}}},
		"notice_refs": []any{
			map[string]any{"id": nR1, "version": 1},
			map[string]any{"id": nTerm, "version": 1},
			map[string]any{"id": nR2T, "version": 1},
			map[string]any{"id": nR2A, "version": 1},
		},
		"lots": []any{map[string]any{
			"lot_key": "seg:1",
			"deadlines": []any{
				map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-12-22T01:00:00Z"}},
			},
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": map[string]any{"value": "具有医疗器械生产或经营许可证"}},
			},
		}},
	}}

	// 1. summary.deadline & doc_obtain_end + Round-2 active bid_schedule + amendment supersession + lot_key dedup + eligibility stub scrub + decision_brief.amendment.amends_notice_ids
	sum, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || len(sum.Items) != 1 {
		t.Fatalf("summary failed: %+v err=%v", sum, err)
	}
	s0 := sum.Items[0]
	if ddl, _ := s0["deadline"].(map[string]any); ddl == nil || ddl["value"] != "2026-12-28T01:00:00Z" {
		t.Fatalf("expected amended summary.deadline 2026-12-28T01:00:00Z, got %+v", s0["deadline"])
	}
	if docEnd, _ := s0["doc_obtain_end"].(map[string]any); docEnd == nil || docEnd["value"] != "2026-12-10T09:00:00Z" {
		t.Fatalf("expected summary.doc_obtain_end 2026-12-10T09:00:00Z, got %+v", s0["doc_obtain_end"])
	}
	if db, _ := s0["decision_brief"].(map[string]any); db == nil {
		t.Fatal("expected decision_brief")
	} else if amd, _ := db["amendment"].(map[string]any); amd == nil || !slices.Equal(anyToStrings(amd["amends_notice_ids"]), []string{nR2T}) {
		t.Fatalf("expected amends_notice_ids=[%s] on decision_brief.amendment, got %+v", nR2T, db["amendment"])
	}

	sched, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "bid_schedule", Basis: current, Limit: 20})
	if err != nil || len(sched.Items) != 2 {
		t.Fatalf("expected exactly 2 Round-2 deduplicated/superseded bid_schedule rows (doc_obtain_end + amended bid_submission), got %d: %+v err=%v", len(sched.Items), sched.Items, err)
	}
	if sched.Items[1]["lot_key"] != "seg:1" || sched.Items[1]["notice_id"] != nR2A || sched.Items[1]["at"].(map[string]any)["value"] != "2026-12-28T01:00:00Z" {
		t.Fatalf("expected amended seg:1 bid_submission row, got %+v", sched.Items[1])
	}

	elig, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "eligibility", Basis: current, Limit: 20})
	if err != nil || len(elig.Items) != 1 || elig.Items[0]["lot_key"] != "seg:1" {
		t.Fatalf("expected 1 canonical seg:1 eligibility lot without Round-1 or duplicate '1' row, got %+v err=%v", elig, err)
	}
	if reqs, _ := elig.Items[0]["requirements"].([]any); len(reqs) != 1 {
		t.Fatalf("expected empty heading stubs scrubbed leaving 1 requirement, got %+v", reqs)
	}

	tl, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 20})
	if err != nil || len(tl.Items) != 4 {
		t.Fatalf("timeline failed: %+v err=%v", tl, err)
	}
	if tlAmd, _ := tl.Items[3]["amendment"].(map[string]any); tlAmd == nil || !slices.Equal(anyToStrings(tlAmd["amends_notice_ids"]), []string{nR2T}) {
		t.Fatalf("expected Round-2 timeline amendment amends_notice_ids=[%s], got %+v", nR2T, tl.Items[3]["amendment"])
	}

	// ReadNotice on amendment resolves amends_notice_ids and fails open if pp_ denied
	nd, err := p.ReadNotice(ctx, nR2A, current)
	if err != nil {
		t.Fatalf("ReadNotice failed: %v", err)
	}
	if rAmd, _ := nd.Notice["amendment"].(map[string]any); rAmd == nil || !slices.Equal(anyToStrings(rAmd["amends_notice_ids"]), []string{nR2T}) {
		t.Fatalf("expected ReadNotice amends_notice_ids=[%s], got %+v", nR2T, nd.Notice["amendment"])
	}
	f.deny[pp] = "tnt_w17b2"
	ndOpen, err := p.ReadNotice(ctx, nR2A, current)
	if err != nil || ndOpen.ID != nR2A {
		t.Fatalf("ReadNotice must remain available if linked project is denied: %+v err=%v", ndOpen, err)
	}
	delete(f.deny, pp)

	// 2. Candidate-stage single-lot stub backfills candidates + fallback name + lots.brands in sections/lots
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 4, "info_domain": "INF-PROC", "recorded_at": "2026-12-29T08:00:00Z",
		"rights_tags": []any{"public:sichuan-ggzy"}, "classification": "public",
		"stage": "candidate_published", "title": text("某三甲医院3.0T磁共振设备采购（第二次）"),
		"subject_categories": []any{map[string]any{"category": map[string]any{"code": "medical_equipment"}}},
		"notice_refs": []any{
			map[string]any{"id": nR2T, "version": 1},
			map[string]any{"id": nR2C, "version": 1},
		},
		"lots": []any{map[string]any{"lot_key": "1", "status": "open"}},
	}}
	lotsSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || len(lotsSec.Items) != 1 {
		t.Fatalf("lots section failed: %+v err=%v", lotsSec, err)
	}
	l0 := lotsSec.Items[0]
	if extractLotNameText(l0["name"]) == "" {
		t.Fatalf("expected fallback lot name populated from project title, got %+v", l0)
	}
	if cands, _ := l0["candidates"].([]any); len(cands) != 1 {
		t.Fatalf("expected backfilled candidates on stub lot, got %+v", l0["candidates"])
	}
	if brands, _ := l0["brands"].([]string); !slices.Contains(brands, "西门子") {
		t.Fatalf("expected canonical lot brands to include 西门子, got %+v", l0["brands"])
	}
}

func TestWave17C1CleanOrgDisplayFieldsWithoutMutatingRawOrExtraRPCs(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_w17c1")
	nID := "ntc_01W17C10000000000000000001"
	pID := "pp_01W17C10000000000000000001"
	origBuyer := map[string]any{"name_raw": "浙江省中医院（电话"}
	f.versions[nID] = []map[string]any{{
		"id": nID, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-01T08:00:00Z",
		"notice_type": "award", "title": text("某医院医疗设备采购结果公告"),
		"buyer": origBuyer,
		"rights_tags": []any{"public:zhejiang-zcy"},
	}}
	nd, err := p.ReadNotice(ctx, nID, current)
	if err != nil {
		t.Fatalf("ReadNotice failed: %v", err)
	}
	if bMap, _ := nd.Notice["buyer"].(map[string]any); bMap == nil || bMap["name_raw"] != "浙江省中医院" {
		t.Fatalf("expected cleaned ReadNotice buyer=浙江省中医院, got %+v", nd.Notice["buyer"])
	}
	if origBuyer["name_raw"] != "浙江省中医院（电话" {
		t.Fatalf("origBuyer raw map mutated in place: %+v", origBuyer)
	}
	f.versions[pID] = []map[string]any{{
		"id": pID, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-01T08:00:00Z",
		"rights_tags": []any{"public:zhejiang-zcy"}, "classification": "public",
		"stage": "awarded", "title": text("某医院医疗设备采购项目"),
		"buyer": origBuyer,
	}}
	callsBefore := len(f.calls)
	sum, err := p.Section(ctx, api.SectionRequest{Object: api.Object{ID: pID, Type: "procurement_project", InfoDomain: "INF-PROC"}, Section: "summary", Basis: current, Limit: 20})
	if err != nil {
		t.Fatalf("summary failed: %v", err)
	}
	if bMap, _ := sum.Items[0]["buyer"].(map[string]any); bMap == nil || bMap["name_raw"] != "浙江省中医院" {
		t.Fatalf("expected cleaned summary buyer=浙江省中医院, got %+v", sum.Items[0]["buyer"])
	}
	if len(f.calls)-callsBefore != 1 {
		t.Fatalf("expected 1 RPC for summary without members, got %d", len(f.calls)-callsBefore)
	}
}

func TestWave17C2OrganizationDossierAttributionProRataUSCCEvAndSectionAvailability(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_w17c2")
	orgID := "org_01W17C20000000000000000001"
	f.orgEnabled = true
	f.orgDossiers = map[string]func(map[string]any) (int, any){
		orgID: func(body map[string]any) (int, any) {
			sec, _ := body["section"].(string)
			resp := map[string]any{
				"basis":              body["basis"],
				"org_id":             orgID,
				"requested_org_id":   orgID,
				"name":               "上海联影医疗科技股份有限公司",
				"uscc":               "913101145852509248",
				"uscc_evidence_ref":  "ev_01W17C20000000000000000002",
				"identity_basis":     "uscc",
				"registry_confirmed": false,
				"source_coverage":    "public_procurement_notice",
				"rights_tags":        []string{"public:shanghai-zfcg", "public:zhejiang-zcy"},
			}
			switch sec {
			case "supplied_brands":
				resp["supplied_brands"] = []any{
					map[string]any{
						"brand":                "联影",
						"notice_count":         5,
						"direct_notice_count":  2,
						"channel_notice_count": 3,
						"attribution_mode":     "direct_and_channel",
						"latest_at":            t2.Format(time.RFC3339),
						"sample_notice_id":     ntc1,
						"sample_evidence_ref":  "ev_01JAAAAAAAAAAAAAAAAAAAAAAA",
						"categories":           []string{"medical_equipment"},
					},
				}
			case "statistics":
				resp["statistics"] = map[string]any{
					"mention_count":                 4,
					"distinct_notice_count":         3,
					"award_count":                   2,
					"buyer_count":                   0,
					"agency_count":                  0,
					"candidate_count":               0,
					"supplier_count":                0,
					"total_award_cny":               57860000.0,
					"solo_award_cny":                47860000.0,
					"consortium_award_cny":          10000000.0,
					"consortium_award_pro_rata_cny": 5000000.0,
					"consortium_attribution_mode":   "full_contract_value",
					"total_budget_cny":              0.0,
					"roles_breakdown":               map[string]any{"winner": 2},
					"top_regions":                   []string{"310000"},
					"top_categories":                []string{"medical_equipment"},
				}
			}
			return 200, resp
		},
	}

	obj := api.Object{ID: orgID, Type: "organization", InfoDomain: "INF-ENTREG"}
	sumSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sumSec.Status != "ok" || len(sumSec.Items) != 1 {
		t.Fatalf("org summary failed: %+v err=%v", sumSec, err)
	}
	sumAvail, _ := sumSec.Items[0]["section_availability"].(map[string]string)
	if sumSec.Items[0]["name"] != "上海联影医疗科技股份有限公司" ||
		sumSec.Items[0]["uscc_evidence_ref"] != "ev_01W17C20000000000000000002" ||
		sumAvail["summary"] != "available" ||
		sumAvail["registration"] != "not_connected" {
		t.Fatalf("unexpected org summary item: %+v", sumSec.Items[0])
	}

	sbSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "supplied_brands", Basis: current, Limit: 20})
	if err != nil || len(sbSec.Items) != 1 {
		t.Fatalf("supplied_brands failed: %+v err=%v", sbSec, err)
	}
	if sbSec.Items[0]["attribution_mode"] != "direct_and_channel" ||
		sbSec.Items[0]["direct_notice_count"] != int64(2) ||
		sbSec.Items[0]["channel_notice_count"] != int64(3) {
		t.Fatalf("unexpected supplied_brands attribution fields: %+v", sbSec.Items[0])
	}

	stSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "statistics", Basis: current, Limit: 20})
	if err != nil || len(stSec.Items) != 1 {
		t.Fatalf("statistics failed: %+v err=%v", stSec, err)
	}
	stItem := stSec.Items[0]
	if stItem["consortium_award_pro_rata_cny"] != 5000000.0 ||
		stItem["consortium_attribution_mode"] != "full_contract_value" ||
		stItem["uscc_evidence_ref"] != "ev_01W17C20000000000000000002" {
		t.Fatalf("unexpected statistics Wave 17C-2 fields: %+v", stItem)
	}
	avail, _ := stItem["section_availability"].(map[string]string)
	if avail["registration"] != "not_connected" || avail["credit"] != "not_connected" || avail["supplied_brands"] != "available" {
		t.Fatalf("unexpected section_availability: %+v", avail)
	}

	// registration/people/credit stay honestly not_connected when registry_confirmed=false
	for _, secName := range []string{"registration", "people", "credit"} {
		r, rErr := p.Section(ctx, api.SectionRequest{Object: obj, Section: secName, Basis: current, Limit: 20})
		if rErr != nil || r.Status != "not_connected" {
			t.Fatalf("expected not_connected for %s, got %+v err=%v", secName, r, rErr)
		}
	}
}

func anyToStrings(raw any) []string {
	arr, _ := raw.([]any)
	out := make([]string, 0, len(arr))
	for _, x := range arr {
		if s, ok := x.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func TestWave18BTimelineDedupContractItemsBrandAndDisqualificationFilter(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_w18b")
	ppID := "pp_01W18B00000000000000000001"
	nOrig := "ntc_01W18B00000000000000000001"
	nAggDup := "ntc_01W18B00000000000000000002"
	nCtr := "ntc_01W18B00000000000000000003"
	nDisq := "ntc_01W18B00000000000000000004"

	f.versions[nAggDup] = []map[string]any{{
		"id": nAggDup, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-01T08:00:00Z",
		"rights_tags": []any{"public:national-public-resources"}, "classification": "public",
		"notice_type": "tender", "title": text("某医院全自动生化分析仪采购项目招标公告"),
		"published_at":           map[string]any{"value": "2026-11-01T08:00:00Z"},
		"single_source_supplier": map[string]any{"name_raw": "深圳迈瑞生物医疗电子股份有限公司北京分公司"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"name":    text("设备包"),
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": text("具备医疗器械经营许可证")},
				map[string]any{"kind": "qualification", "text": text("某投标人因不满足招标文件要求被否决")},
			},
		}},
	}}
	f.versions[nOrig] = []map[string]any{{
		"id": nOrig, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-01T09:00:00Z",
		"rights_tags": []any{"public:anhui-ggzy-construction"}, "classification": "public",
		"notice_type": "tender", "title": text("某医院全自动生化分析仪采购项目招标公告"),
		"published_at": map[string]any{"value": "2026-11-01T09:00:00Z"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"name":    text("设备包"),
		}},
	}}
	f.versions[nCtr] = []map[string]any{{
		"id": nCtr, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-15T08:00:00Z",
		"rights_tags": []any{"public:anhui-ggzy-construction"}, "classification": "public",
		"notice_type": "contract", "title": text("某医院全自动生化分析仪采购项目合同公告"),
		"published_at": map[string]any{"value": "2026-11-15T08:00:00Z"},
		"contract": map[string]any{
			"supplier": map[string]any{"name_raw": "深圳迈瑞生物医疗电子股份有限公司"},
			"amount":   map[string]any{"value": "680000", "currency": "CNY"},
			"items":    []any{map[string]any{"name": text("全自动生化分析仪"), "brand": text("迈瑞")}},
		},
	}}
	f.versions[nDisq] = []map[string]any{{
		"id": nDisq, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-16T08:00:00Z",
		"rights_tags": []any{"public:anhui-ggzy-construction"}, "classification": "public",
		"notice_type": "award", "title": text("某医院全自动生化分析仪采购项目中标公告"),
		"published_at": map[string]any{"value": "2026-11-16T08:00:00Z"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"requirements": []any{
				map[string]any{"kind": "qualification", "text": text("资格审查不通过")},
			},
		}},
	}}
	f.versions[ppID] = []map[string]any{{
		"id": ppID, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-11-16T09:00:00Z",
		"rights_tags":    []any{"public:national-public-resources", "public:anhui-ggzy-construction"},
		"classification": "public",
		"stage":          "contracted",
		"title":          text("某医院全自动生化分析仪采购项目"),
		"lots":           []any{map[string]any{"lot_key": "1", "name": text("设备包")}},
		"notice_refs": []any{
			map[string]any{"id": nAggDup, "version": 1},
			map[string]any{"id": nOrig, "version": 1},
			map[string]any{"id": nCtr, "version": 1},
			map[string]any{"id": nDisq, "version": 1},
		},
	}}

	obj := api.Object{ID: ppID, Type: "procurement_project", InfoDomain: "INF-PROC"}
	tl, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 20})
	if err != nil {
		t.Fatalf("timeline failed: %v", err)
	}
	if len(tl.Items) != 3 {
		t.Fatalf("expected 3 unique timeline items after collapsing republish dup, got %d: %+v", len(tl.Items), tl.Items)
	}
	if tl.Items[0]["notice_id"] != nOrig || tl.Items[0]["duplicate_count"] != 1 {
		t.Fatalf("expected provincial portal %s preferred over aggregator with duplicate_count=1, got %+v", nOrig, tl.Items[0])
	}

	// Cross-page Limit=1: nAggDup appears before nOrig on different raw pages; must collapse across all refs before slicing
	tlP1, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Limit: 1})
	if err != nil || len(tlP1.Items) != 1 || tlP1.Items[0]["notice_id"] != nOrig || tlP1.Items[0]["duplicate_count"] != 1 || tlP1.NextCursor != "1" {
		t.Fatalf("cross-page Limit=1 page 1 failed: %+v err=%v", tlP1, err)
	}
	tlP2, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Cursor: tlP1.NextCursor, Limit: 1})
	if err != nil || len(tlP2.Items) != 1 || tlP2.Items[0]["notice_id"] != nCtr || tlP2.NextCursor != "2" {
		t.Fatalf("cross-page Limit=1 page 2 must be nCtr (not dropped nOrig), got %+v err=%v", tlP2, err)
	}
	tlP3, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Cursor: tlP2.NextCursor, Limit: 1})
	if err != nil || len(tlP3.Items) != 1 || tlP3.Items[0]["notice_id"] != nDisq || tlP3.NextCursor != "" {
		t.Fatalf("cross-page Limit=1 page 3 failed: %+v err=%v", tlP3, err)
	}
	sum, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil {
		t.Fatalf("summary failed: %v", err)
	}
	if sum.Items[0]["notice_count"] != 3 {
		t.Fatalf("expected summary notice_count=3 matching collapsed timeline, got %+v", sum.Items[0]["notice_count"])
	}
	wins, _ := sum.Items[0]["winners"].([]any)
	if len(wins) != 1 {
		t.Fatalf("expected 1 contract-derived winner, got %+v", wins)
	}
	w0 := wins[0].(map[string]any)
	if w0["price"].(map[string]any)["value"] != "680000" || len(w0["awarded_items"].([]any)) != 1 {
		t.Fatalf("expected contract price=680000 and awarded_items on winner, got %+v", w0)
	}
	if _, hasBadPK := w0["price_kind"]; hasBadPK {
		t.Fatalf("must not synthesize price_kind without price_kind_prov: %+v", w0)
	}

	elig, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "eligibility", Basis: current, Limit: 20})
	if err != nil || len(elig.Items) != 1 {
		t.Fatalf("eligibility failed: %+v err=%v", elig, err)
	}
	if reqs, _ := elig.Items[0]["requirements"].([]any); len(reqs) != 1 {
		t.Fatalf("expected disqualification requirements filtered leaving 1 valid requirement, got %+v", reqs)
	}

	lotsSec, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "lots", Basis: current, Limit: 20})
	if err != nil || len(lotsSec.Items) != 1 {
		t.Fatalf("lots failed: %+v err=%v", lotsSec, err)
	}
	if b := anyToStringSlice(lotsSec.Items[0]["brands"]); !slices.Contains(b, "迈瑞") {
		t.Fatalf("expected OEM brand 迈瑞 harvested via Canon OwnerBrandsForOrg, got %+v", b)
	}
}

func TestE22DisqualificationVsArt22Precision(t *testing.T) {
	if isDisqualificationReasonText("在“信用中国”网站查询，无被列入失信被执行人及其他不符合《中华人民共和国政府采购法》第二十二条规定条件的信用记录") {
		t.Fatalf("Article 22 prospective credit requirement must NOT be filtered as disqualification")
	}
	if isDisqualificationReasonText("提供加盖业主公章的证明材料，未提供的不得分") {
		t.Fatalf("prospective scoring rule must NOT be filtered as disqualification")
	}
	for _, disq := range []string{
		"资格审查不合格",
		"未提供不分包声明", // ntc_01M99TNVH7YCGCMTNPYTKA2YC1
		"某投标人因不满足招标文件要求被否决",
	} {
		if !isDisqualificationReasonText(disq) {
			t.Fatalf("expected disqualification text filtered: %q", disq)
		}
	}
}

func anyToStringSlice(raw any) []string {
	if ss, ok := raw.([]string); ok {
		return ss
	}
	return anyToStrings(raw)
}

func TestW19NormalizeLotBiddersParities(t *testing.T) {
	lot := map[string]any{
		"lot_key":                "1",
		"name":                   map[string]any{"value": "□允许进口产品参与"},
		"authorization_required": false,
		"requirements": []any{
			map[string]any{"kind": "qualification", "text": map[string]any{"value": "具备医疗器械经营许可证"}},
			map[string]any{"kind": "qualification", "text": map[string]any{"value": "未提供不分包声明"}},
			map[string]any{"kind": "authorization", "text": map[string]any{"value": "须提供原厂专项授权书"}},
		},
		"conditions": map[string]any{
			"sme_policy": map[string]any{"value": "□专门面向中小企业"},
		},
	}
	norm := normalizeLotBidders(lot)
	if _, exists := norm["name"]; exists {
		t.Fatalf("expected junk checkbox lot name dropped, got %+v", norm["name"])
	}
	if auth, ok := norm["authorization_required"].(bool); !ok || !auth {
		t.Fatalf("expected authorization_required=true via authorization requirement, got %+v", norm["authorization_required"])
	}
	if _, hasSME := norm["sme_reserved"]; hasSME {
		t.Fatalf("unchecked checkbox SME policy must not set sme_reserved, got %+v", norm["sme_reserved"])
	}
	reqs, _ := norm["requirements"].([]any)
	if len(reqs) != 2 {
		t.Fatalf("expected disqualification requirement stripped leaving 2 reqs, got %+v", reqs)
	}
}

func TestWave20PerLotCandidateFoldDistinctPriceFootnoteLotsAndAwardNoticeCount(t *testing.T) {
	// 1. Distinct-price rank=1 candidates never fold into a single consortium.
	distinctCands := []any{
		map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "甲公司"}, "price": map[string]any{"value": "1000000", "currency": "CNY"}},
		map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "乙公司"}, "price": map[string]any{"value": "1200000", "currency": "CNY"}},
	}
	if got := foldSameRankCandidateConsortiums(distinctCands); len(got) != 2 {
		t.Fatalf("distinct-price rank=1 candidates must not fold, got %d: %+v", len(got), got)
	}

	// 2. Same-notice multi-lot rank=1 candidates fold per lot ONLY, never across lots.
	item := map[string]any{}
	candNotice := &fact{
		meta: factMeta{ID: ntc1, Version: 1},
		raw: map[string]any{
			"id": ntc1, "notice_type": "candidate", "published_at": map[string]any{"value": "2026-12-01T08:00:00Z"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"bid_results": []any{
						map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "联合体甲一"}},
						map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "联合体甲二"}},
					},
				},
				map[string]any{
					"lot_key": "2",
					"bid_results": []any{
						map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "标段二第一名"}},
					},
				},
			},
		},
	}
	enrichSummaryFromNoticeRefsWithMembers(item, []*fact{candNotice})
	candsOut, _ := item["candidates"].([]any)
	if len(candsOut) != 2 {
		t.Fatalf("expected 2 per-lot candidate entries (Lot1 folded + Lot2 separate), got %d: %+v", len(candsOut), candsOut)
	}

	// 3. Footnote lot filtering in canonicalLotKeyForProject & Section("lots").
	if !isFootnoteLotKey("注1：上述金额为预估量仅供参考") {
		t.Fatalf("expected footnote lot key filtered")
	}
	if got := canonicalLotKeyForProject("注1：上述金额为预估量仅供参考", nil); got != "" {
		t.Fatalf("expected canonicalLotKeyForProject to clear footnote key, got %q", got)
	}
	if got := canonicalLotKeyForProject("标段二", nil); got != "标段二" {
		t.Fatalf("expected real lot key preserved, got %q", got)
	}

	// 4. AwardNoticeCount mapped cleanly in LookupOrganizationsDetailed.
	f, p := setup(t)
	ctx := user("tnt_a")
	f.orgEnabled = true
	f.orgLookup = func(body map[string]any) (int, any) {
		return 200, map[string]any{
			"items": []any{},
			"brand_matches": []any{map[string]any{
				"brand":              "迈瑞",
				"notice_count":       int64(7),
				"award_notice_count": int64(3),
				"rights_tags":        []string{"public:sichuan-ggzy"},
			}},
		}
	}
	_, brandsOut, err := p.LookupOrganizationsDetailed(ctx, "迈瑞", "", "", 10)
	if err != nil || len(brandsOut) != 1 || brandsOut[0].AwardNoticeCount != 3 || brandsOut[0].NoticeCount != 7 {
		t.Fatalf("expected AwardNoticeCount=3 on BrandLookupMatch, got %+v err=%v", brandsOut, err)
	}
}

func TestBatchACandidateDedupMergesPricedAndUnpricedRows(t *testing.T) {
	// R24 Customer D provenance: pp_01M9650H012W0GQ9MVCZDFDFHP (ntc_01M9650GZMKB8A00FCHHZ7EV1X)
	// Rank 1 & Rank 3 candidates appeared twice (once priced, once unpriced) across duplicate tables/lots.
	candNotice := &fact{
		meta: factMeta{ID: "ntc_01M9650GZMKB8A00FCHHZ7EV1X", Version: 1},
		raw: map[string]any{
			"notice_type": "candidate",
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"bid_results": []any{
						map[string]any{
							"stage":      "candidate",
							"rank":       1,
							"bidder":     map[string]any{"name_raw": "中国电力工程顾问集团西北电力设计院有限公司"},
							"price":      map[string]any{"value": "5582000000", "currency": "CNY"},
							"price_kind": "total",
						},
						map[string]any{
							"stage":  "candidate",
							"rank":   1,
							"bidder": map[string]any{"name_raw": "中国电力工程顾问集团西北电力设计院有限公司"},
						},
						map[string]any{
							"stage":  "candidate",
							"rank":   3,
							"bidder": map[string]any{"name_raw": "中国能源建设集团广东省电力设计研究院有限公司"},
						},
						map[string]any{
							"stage":      "candidate",
							"bidder":     map[string]any{"name_raw": "中国能源建设集团广东省电力设计研究院有限公司"},
							"price":      map[string]any{"value": "5869990000", "currency": "CNY"},
							"price_kind": "total",
						},
					},
				},
			},
		},
	}
	lotNormalized := normalizeLotBidders(map[string]any{
		"lot_key":    "1",
		"candidates": candNotice.raw["lots"].([]any)[0].(map[string]any)["bid_results"],
	})
	lotCands, _ := lotNormalized["candidates"].([]any)
	if len(lotCands) != 2 {
		t.Fatalf("expected 2 deduplicated lot candidates, got %d: %+v", len(lotCands), lotCands)
	}
	r3, _ := lotCands[1].(map[string]any)
	pr3, _ := r3["price"].(map[string]any)
	if dpIntValue(r3["rank"]) != 3 || pr3["value"] != "5869990000" {
		t.Fatalf("expected Rank 3 candidate merged with total price 5869990000, got %+v", r3)
	}

	item := map[string]any{"stage": "candidate_published"}
	if err := enrichSummaryFromNoticeRefsWithMembers(item, []*fact{candNotice}); err != nil {
		t.Fatal(err)
	}
	sumCands, _ := item["candidates"].([]any)
	if len(sumCands) != 2 {
		t.Fatalf("expected 2 deduplicated summary candidates, got %d: %+v", len(sumCands), sumCands)
	}
}

func TestBatchAWinnerTotalPriceReplacesUnitPrice(t *testing.T) {
	// R24 Customer A provenance: pp_01M9TDRK51FY5BKB24W3WGJ78Q (ntc_01M97FQW2GB8E60XXYM1TCD5XM unit=24.7M + ntc_01M9MF1A6FMWXJ8DF18DGV3JZ9 total=98.8M)
	unitRow := map[string]any{
		"stage":      "award",
		"is_winner":  true,
		"bidder":     map[string]any{"name_raw": "上海联影医疗科技股份有限公司"},
		"price":      map[string]any{"value": "24700000", "currency": "CNY"},
		"price_kind": "unit",
	}
	totalRow := map[string]any{
		"stage":      "award",
		"is_winner":  true,
		"bidder":     map[string]any{"name_raw": "上海联影医疗科技股份有限公司"},
		"price":      map[string]any{"value": "98800000", "currency": "CNY"},
		"price_kind": "total",
	}

	// Ordering 1: unit row first, total row second
	out1 := dedupeSingleLotWinners([]any{unitRow, totalRow})
	if len(out1) != 1 {
		t.Fatalf("expected 1 winner, got %d", len(out1))
	}
	w1 := out1[0].(map[string]any)
	if pr, _ := w1["price"].(map[string]any); pr["value"] != "98800000" || w1["price_kind"] != "total" {
		t.Fatalf("expected total price 98800000 replacing unit price, got %+v", w1)
	}

	// Ordering 2: total row first, unit row second
	out2 := dedupeSingleLotWinners([]any{totalRow, unitRow})
	w2 := out2[0].(map[string]any)
	if pr, _ := w2["price"].(map[string]any); pr["value"] != "98800000" || w2["price_kind"] != "total" {
		t.Fatalf("expected total price 98800000 preserved when unit row arrives later, got %+v", w2)
	}
}

func TestM21AttachLotBrandsPhilipsDedupAndSoleOEMIsolation(t *testing.T) {
	// Case 1: "飞利浦(PHILIPS)" must normalize cleanly to single canonical "飞利浦" without raw duplicate.
	lot1 := map[string]any{
		"name": map[string]any{"value": "超声设备采购"},
		"items": []any{
			map[string]any{"brand_required": map[string]any{"value": "飞利浦(PHILIPS)"}},
		},
	}
	pp1 := map[string]any{"title": map[string]any{"value": "某医院彩超采购"}}
	got1 := attachLotBrands(lot1, pp1, nil, true)
	brands1, _ := got1["brands"].([]string)
	if !slices.Equal(brands1, []string{"飞利浦"}) {
		t.Fatalf("expected deduplicated [飞利浦], got %v", brands1)
	}

	// Case 2: Sole OEM winner isolates title competitor noise (GE/西门子/迈瑞/飞利浦 -> 飞利浦).
	lot2 := map[string]any{
		"name": map[string]any{"value": "CT维保采购"},
		"winners": []any{
			map[string]any{
				"stage":     "award",
				"is_winner": true,
				"bidder":    map[string]any{"name_raw": "飞利浦(中国)投资有限公司"},
			},
		},
	}
	pp2 := map[string]any{"title": map[string]any{"value": "某医院GE、西门子、飞利浦、迈瑞CT维保及配件采购中标公告"}}
	member := &fact{raw: map[string]any{
		"title": map[string]any{"value": "某医院GE、西门子、飞利浦、迈瑞CT维保及配件采购中标公告"},
		"lots":  []any{lot2},
	}}
	got2 := attachLotBrands(lot2, pp2, []*fact{member}, true)
	brands2, _ := got2["brands"].([]string)
	if !slices.Equal(brands2, []string{"飞利浦"}) {
		t.Fatalf("expected sole-OEM isolated [飞利浦], got %v", brands2)
	}
}

func TestM22FoldSingleLotAwardConsortiumsAndNoticeSummary(t *testing.T) {
	aw := map[string]any{"value": "2023346444.2", "currency": "CNY"}
	rawWinners := []any{
		map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "中铁二十三局集团有限公司"}},
		map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "中建港航局集团有限公司"}},
		map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "机械工业第六设计研究院有限公司"}},
	}

	// 1. foldSingleLotAwardConsortiums positive + negatives
	folded := foldSingleLotAwardConsortiums(
		rawWinners,
		"深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告",
		"works",
		1,
		aw,
		false,
	)
	if len(folded) != 1 {
		t.Fatalf("expected 1 folded EPC lead winner, got %d", len(folded))
	}
	lead := folded[0].(map[string]any)
	cms, _ := lead["consortium_members"].([]any)
	if len(cms) != 2 {
		t.Fatalf("expected 2 consortium members, got %+v", lead)
	}
	if pr, _ := lead["price"].(map[string]any); pr["value"] != "2023346444.2" {
		t.Fatalf("expected attached award price, got %+v", lead["price"])
	}
	if got := foldSingleLotAwardConsortiums(rawWinners, "某园区工程总承包框架入围公告", "works", 1, aw, false); len(got) != 3 {
		t.Fatalf("framework title must not fold, got %d", len(got))
	}
	if got := foldSingleLotAwardConsortiums(rawWinners, "某园区工程总承包中标结果公告", "works", 2, aw, false); len(got) != 3 {
		t.Fatalf("multi-lot must not fold, got %d", len(got))
	}
	if got := foldSingleLotAwardConsortiums(rawWinners, "某医疗设备采购中标结果公告", "goods", 1, aw, false); len(got) != 3 {
		t.Fatalf("goods without cue must not fold, got %d", len(got))
	}
	if got := foldSingleLotAwardConsortiums(rawWinners, "某道路施工中标公告", "works", 1, aw, true); len(got) != 3 {
		t.Fatalf("contract_pricing lot must not fold, got %d", len(got))
	}

	// 2. normalizeLotBiddersWithContext folds notice bid_results on single-lot EPC award
	lotNotice := map[string]any{"lot_key": "1", "bid_results": rawWinners}
	normNoticeLot := normalizeLotBiddersWithContext(
		lotNotice,
		"深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告",
		"works",
		1,
		aw,
	)
	if brOut, _ := normNoticeLot["bid_results"].([]any); len(brOut) != 1 {
		t.Fatalf("expected notice bid_results folded to 1 entry, got %d", len(brOut))
	}

	// 3. enrichSummaryFromNoticeRefsWithMembers folds Shenze 3-party EPC notice into 1 winner + 2 consortium_members
	epcNotice := &fact{
		meta: factMeta{ID: ntc1, Version: 6},
		raw: map[string]any{
			"id":                   ntc1,
			"notice_type":          "award",
			"procurement_category": "works",
			"title":                map[string]any{"value": "深泽县滹沱河沿岸绿色科创产业园区建设项目工程总承包（二次）中标结果公告"},
			"published_at":         map[string]any{"value": "2026-11-18T01:00:00Z"},
			"award_amount":         aw,
			"lots":                 []any{lotNotice},
		},
	}
	item := map[string]any{}
	if err := enrichSummaryFromNoticeRefsWithMembers(item, []*fact{epcNotice}); err != nil {
		t.Fatalf("enrichSummaryFromNoticeRefsWithMembers failed: %v", err)
	}
	winOut, _ := item["winners"].([]any)
	if len(winOut) != 1 {
		t.Fatalf("expected 1 folded winner in summary, got %d: %+v", len(winOut), winOut)
	}
	win0 := winOut[0].(map[string]any)
	if cm0, _ := win0["consortium_members"].([]any); len(cm0) != 2 {
		t.Fatalf("expected 2 consortium members in summary winner, got %+v", win0)
	}

	// 4. foldSameRankCandidateConsortiums folds shared same-price rank-1 partners
	sharedCands := []any{
		map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "甲建设有限公司"}, "price": map[string]any{"value": "5800000", "currency": "CNY"}},
		map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "乙勘察设计有限公司"}, "price": map[string]any{"value": "5800000.00", "currency": "CNY"}},
	}
	if gotCands := foldSameRankCandidateConsortiums(sharedCands); len(gotCands) != 1 {
		t.Fatalf("shared same-price rank=1 candidates must fold into 1, got %d: %+v", len(gotCands), gotCands)
	}
}

func TestM13DeterministicDecisionBriefFallback(t *testing.T) {
	// 1. Explicit verified decision_brief is preserved as-is.
	explicitNotice := &fact{
		raw: map[string]any{
			"decision_brief": map[string]any{"summary": "明确核验摘要内容", "prov": map[string]any{"evidence_ref": "ev_1"}},
			"buyer":          map[string]any{"name_raw": "某市人民医院"},
		},
	}
	gotExplicit := extractDecisionBrief(explicitNotice, nil)
	if gotExplicit["summary"] != "明确核验摘要内容" {
		t.Fatalf("expected explicit decision_brief preserved, got %+v", gotExplicit)
	}

	// 2. When no explicit model brief exists, synthesize deterministically from verified structured fields.
	structuredProj := &fact{
		raw: map[string]any{
			"title":        map[string]any{"value": "某园区市政管网工程总承包"},
			"buyer":        map[string]any{"name_raw": "某市城建集团"},
			"location":     map[string]any{"name_raw": "合肥市"},
			"award_amount": map[string]any{"value": "56000000", "currency": "CNY"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"winners": []any{
						map[string]any{
							"stage": "award", "is_winner": true,
							"bidder":             map[string]any{"name_raw": "甲建设集团有限公司"},
							"consortium_members": []any{map[string]any{"name_raw": "乙设计院有限公司"}},
						},
					},
				},
			},
		},
	}
	gotSynth := extractDecisionBrief(structuredProj, nil)
	sum, _ := gotSynth["summary"].(string)
	if !strings.Contains(sum, "某市城建集团") || !strings.Contains(sum, "甲建设集团有限公司等2家联合体") || !strings.Contains(sum, "5600万元") {
		t.Fatalf("expected deterministic brief from verified fields, got %+v", gotSynth)
	}
	if gotSynth["source"] != "deterministic_structured" {
		t.Fatalf("expected deterministic_structured source, got %+v", gotSynth)
	}

	// 3. Title-only sparse object with no substantive verified fields omits brief cleanly.
	titleOnly := &fact{raw: map[string]any{"title": map[string]any{"value": "空公告标题"}}}
	if gotEmpty := extractDecisionBrief(titleOnly, nil); gotEmpty != nil {
		t.Fatalf("expected nil brief for title-only fact, got %+v", gotEmpty)
	}
}

func TestBatchEDataplaneDocObtainEndCheckboxAndFallback(t *testing.T) {
	f := &fact{
		raw: map[string]any{
			"stage": "announced",
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"deadlines": []any{
						map[string]any{
							"type": "doc_obtain_end",
							"at":   map[string]any{"value": "2026-12-10T16:00:00Z", "precision": "day"},
						},
					},
					"conditions": map[string]any{
						"imported_products": map[string]any{"value": "□允许 ■不接受进口"},
					},
					"requirements": []any{
						map[string]any{"text": map[string]any{"value": "3.2"}},
						map[string]any{"text": map[string]any{"value": "本项目不接受联合体投标。"}},
						map[string]any{"text": map[string]any{"value": "本项目专门面向中小企业采购。"}},
					},
				},
			},
		},
	}
	sched := extractBidSchedule(f, nil)
	if len(sched) != 1 {
		t.Fatalf("expected 1 schedule entry, got %+v", sched)
	}
	if atMap, ok := sched[0]["at"].(map[string]any); !ok || atMap["value"] != "2026-12-11T15:59:59Z" {
		t.Fatalf("expected doc_obtain_end promoted to 2026-12-11T15:59:59Z, got %+v", sched[0]["at"])
	}
	elig := extractEligibility(f, nil)
	if len(elig) != 1 {
		t.Fatalf("expected 1 eligibility lot, got %+v", elig)
	}
	if imp, ok := elig[0]["imported_products"].(map[string]any); !ok || imp["value"] != "不接受进口" {
		t.Fatalf("expected cleaned imported_products='不接受进口', got %+v", elig[0]["imported_products"])
	}
	if elig[0]["consortium_allowed"] != false || elig[0]["sme_reserved"] != true {
		t.Fatalf("expected consortium_allowed=false and sme_reserved=true, got %+v", elig[0])
	}
	reqs, _ := elig[0]["requirements"].([]any)
	if len(reqs) != 2 {
		t.Fatalf("expected junk '3.2' filtered leaving 2 requirements, got %+v", reqs)
	}
}

func TestBatchETimelineNoticeDayUsesCST(t *testing.T) {
	// 2026-12-09T16:00:00Z is 2026-12-10 00:00:00+08:00 (CST), same CST day as 2026-12-10T01:30:00Z.
	fNight := &fact{raw: map[string]any{
		"notice_type":  "tender",
		"title":        map[string]any{"value": "某某医院超声设备采购招标公告"},
		"published_at": map[string]any{"value": "2026-12-09T16:00:00Z"},
	}}
	fMorning := &fact{raw: map[string]any{
		"notice_type":  "tender",
		"title":        map[string]any{"value": "某某医院超声设备采购招标公告"},
		"published_at": map[string]any{"value": "2026-12-10T01:30:00Z"},
	}}
	k1, ok1 := timelineDedupKey(fNight)
	k2, ok2 := timelineDedupKey(fMorning)
	if !ok1 || !ok2 || k1 != k2 {
		t.Fatalf("expected identical CST timelineDedupKey across UTC midnight boundary, got (%q, %v) vs (%q, %v)", k1, ok1, k2, ok2)
	}
}

func TestBatchEFixDataplaneDocObtainEndCausalClamp(t *testing.T) {
	f := &fact{
		raw: map[string]any{
			"stage": "announced",
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"deadlines": []any{
						map[string]any{
							"type": "doc_obtain_end",
							"at":   map[string]any{"value": "2026-12-10T16:00:00Z", "precision": "day"},
						},
						map[string]any{
							"type": "bid_submission",
							"at":   map[string]any{"value": "2026-12-11T01:00:00Z", "precision": "minute"},
						},
					},
				},
			},
		},
	}
	sched := extractBidSchedule(f, nil)
	if len(sched) != 2 {
		t.Fatalf("expected 2 schedule entries, got %+v", sched)
	}
	var docEndVal string
	for _, row := range sched {
		if row["type"] == "doc_obtain_end" {
			if atMap, ok := row["at"].(map[string]any); ok {
				docEndVal, _ = atMap["value"].(string)
			}
		}
	}
	if docEndVal != "2026-12-11T01:00:00Z" {
		t.Fatalf("expected promoted day doc_obtain_end clamped to 2026-12-11T01:00:00Z, got %q", docEndVal)
	}

	fPromoted := &fact{
		raw: map[string]any{
			"stage": "announced",
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"deadlines": []any{
						map[string]any{
							"type": "doc_obtain_end",
							"at":   map[string]any{"value": "2026-12-11T15:59:59Z", "precision": "day"},
						},
						map[string]any{
							"type": "bid_submission",
							"at":   map[string]any{"value": "2026-12-11T01:00:00Z", "precision": "minute"},
						},
					},
				},
			},
		},
	}
	schedPromoted := extractBidSchedule(fPromoted, nil)
	var docEndPromoted string
	for _, row := range schedPromoted {
		if row["type"] == "doc_obtain_end" {
			if atMap, ok := row["at"].(map[string]any); ok {
				docEndPromoted, _ = atMap["value"].(string)
			}
		}
	}
	if docEndPromoted != "2026-12-11T01:00:00Z" {
		t.Fatalf("expected already-promoted 23:59:59+08 day doc_obtain_end clamped to 2026-12-11T01:00:00Z, got %q", docEndPromoted)
	}

	// Minute-precision midnight CST doc_obtain_end matches public_search_authority (0s drift).
	fMinMidnight := &fact{
		raw: map[string]any{
			"stage": "announced",
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"deadlines": []any{
						map[string]any{
							"type": "doc_obtain_end",
							"at":   map[string]any{"value": "2026-12-10T16:00:00Z", "precision": "minute"},
						},
					},
				},
			},
		},
	}
	schedMin := extractBidSchedule(fMinMidnight, nil)
	if len(schedMin) != 1 || schedMin[0]["at"].(map[string]any)["value"] != "2026-12-11T15:59:59Z" {
		t.Fatalf("expected minute-precision midnight CST doc_obtain_end promoted to 2026-12-11T15:59:59Z, got %+v", schedMin)
	}

	// Summary candidates & winners preserve lot_key and keep unpriced repeat bidders separate across lots.
	sumItem := map[string]any{}
	enrichSummaryFromLots(sumItem, []any{
		map[string]any{
			"lot_key": "DCS-TJ-SG01",
			"name":    map[string]any{"value": "一标段"},
			"candidates": []any{
				map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "中铁某局集团有限公司"}},
			},
		},
		map[string]any{
			"lot_key": "DCS-TJ-SG02",
			"name":    map[string]any{"value": "二标段"},
			"candidates": []any{
				map[string]any{"stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "中铁某局集团有限公司"}},
			},
		},
	})
	sumCands, _ := sumItem["candidates"].([]any)
	if len(sumCands) != 2 || sumCands[0].(map[string]any)["lot_key"] != "DCS-TJ-SG01" || sumCands[1].(map[string]any)["lot_key"] != "DCS-TJ-SG02" {
		t.Fatalf("expected 2 lot-scoped summary candidates with distinct lot_key, got %+v", sumCands)
	}

	winItem := map[string]any{}
	enrichSummaryFromLots(winItem, []any{
		map[string]any{
			"lot_key": "1",
			"name":    map[string]any{"value": "标段一"},
			"winners": []any{
				map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "连赢建筑公司"}, "price": map[string]any{"value": "100", "currency": "CNY"}, "price_kind": "total"},
			},
		},
		map[string]any{
			"lot_key": "2",
			"name":    map[string]any{"value": "标段二"},
			"winners": []any{
				map[string]any{"stage": "award", "is_winner": true, "bidder": map[string]any{"name_raw": "连赢建筑公司"}, "price": map[string]any{"value": "200", "currency": "CNY"}, "price_kind": "total"},
			},
		},
	})
	winRows, _ := winItem["winners"].([]any)
	if len(winRows) != 1 {
		t.Fatalf("expected repeat winner merged across lots, got %+v", winRows)
	}
	w0 := winRows[0].(map[string]any)
	if w0["lot_key"] != "1" || len(w0["lot_keys"].([]string)) != 2 || w0["price"].(map[string]any)["value"] != "300" {
		t.Fatalf("expected merged repeat winner with lot_key=1, lot_keys=[1,2], summed price=300, got %+v", w0)
	}
}

func TestEnrichSummaryFromLotsAnnotatesExistingDerivedSumWithoutMutation(t *testing.T) {
	t.Parallel()

	origProv := map[string]any{"method": "rule", "evidence_ref": "ev_LOT1"}
	origAw := map[string]any{"value": "300.50", "currency": "CNY", "prov": origProv}
	item := map[string]any{"award_amount": origAw}
	lots := []any{
		map[string]any{
			"lot_key":      "1",
			"award_amount": map[string]any{"value": "100.25", "currency": "CNY", "prov": map[string]any{"method": "rule", "evidence_ref": "ev_LOT1"}},
		},
		map[string]any{
			"lot_key":      "2",
			"award_amount": map[string]any{"value": "200.25", "currency": "CNY", "prov": map[string]any{"method": "rule", "evidence_ref": "ev_LOT2"}},
		},
	}
	enrichSummaryFromLots(item, lots)

	got := item["award_amount"].(map[string]any)
	if got["derived_sum"] != true {
		t.Fatalf("expected derived_sum=true, got %+v", got)
	}
	if got["contributing_lot_count"] != 2 {
		t.Fatalf("expected contributing_lot_count=2, got %+v", got)
	}
	refs, _ := got["contributing_evidence_refs"].([]string)
	if len(refs) != 2 || refs[0] != "ev_LOT1" || refs[1] != "ev_LOT2" {
		t.Fatalf("expected contributing_evidence_refs=[ev_LOT1 ev_LOT2], got %+v", got["contributing_evidence_refs"])
	}
	if got["prov"].(map[string]any)["method"] != "derived" {
		t.Fatalf("expected prov.method=derived, got %+v", got["prov"])
	}
	if origAw["derived_sum"] != nil || origProv["method"] != "rule" {
		t.Fatalf("expected original award_amount/prov untouched, got origAw=%+v origProv=%+v", origAw, origProv)
	}

	// Non-matching existing award_amount must stay untouched.
	mismatchItem := map[string]any{
		"award_amount": map[string]any{"value": "500.00", "currency": "CNY", "prov": map[string]any{"method": "rule", "evidence_ref": "ev_X"}},
	}
	enrichSummaryFromLots(mismatchItem, lots)
	mAw := mismatchItem["award_amount"].(map[string]any)
	if mAw["derived_sum"] != nil || mAw["prov"].(map[string]any)["method"] != "rule" {
		t.Fatalf("expected non-matching award_amount untouched, got %+v", mAw)
	}

	// Single-lot existing award_amount must stay untouched.
	singleItem := map[string]any{
		"award_amount": map[string]any{"value": "100.25", "currency": "CNY", "prov": map[string]any{"method": "rule", "evidence_ref": "ev_LOT1"}},
	}
	enrichSummaryFromLots(singleItem, lots[:1])
	sAw := singleItem["award_amount"].(map[string]any)
	if sAw["derived_sum"] != nil || sAw["prov"].(map[string]any)["method"] != "rule" {
		t.Fatalf("expected single-lot award_amount untouched, got %+v", sAw)
	}

	// Absent top-level award_amount summed across >=2 lots sets derived_sum without attaching a synthetic prov map.
	absentItem := map[string]any{}
	enrichSummaryFromLots(absentItem, lots)
	aAw := absentItem["award_amount"].(map[string]any)
	if aAw["value"] != "300.5" || aAw["derived_sum"] != true || aAw["contributing_lot_count"] != 2 {
		t.Fatalf("expected summed absent award_amount with derived_sum, got %+v", aAw)
	}
	if _, hasProv := aAw["prov"]; hasProv {
		t.Fatalf("expected absent synthetic multi-lot sum not to attach prov, got %+v", aAw)
	}
}

func TestTimelineCollapseKeepsDistinctAwardsSeparate(t *testing.T) {
	t.Parallel()

	ts1 := time.Date(2026, 12, 21, 11, 7, 0, 0, time.UTC)
	ts2 := time.Date(2026, 12, 21, 11, 43, 0, 0, time.UTC)
	n1 := &fact{
		raw: map[string]any{
			"notice_type":  "award",
			"title":        map[string]any{"value": "深圳市司法局智慧法治软件开发服务项目（2026年）中标（成交）结果公告"},
			"published_at": map[string]any{"value": ts1.Format(time.RFC3339)},
			"award_amount": map[string]any{"value": "2600000", "currency": "CNY"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"bid_results": []any{
						map[string]any{"is_winner": true, "bidder": map[string]any{"name_raw": "中国联合网络通信有限公司深圳市分公司"}},
					},
				},
			},
		},
	}
	n2 := &fact{
		raw: map[string]any{
			"notice_type":  "award",
			"title":        map[string]any{"value": "深圳市司法局智慧法治软件开发服务项目（2026年）中标（成交）结果公告"},
			"published_at": map[string]any{"value": ts2.Format(time.RFC3339)},
			"award_amount": map[string]any{"value": "4686600", "currency": "CNY"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"bid_results": []any{
						map[string]any{"is_winner": true, "bidder": map[string]any{"name_raw": "广东亿迅科技有限公司"}},
					},
				},
			},
		},
	}
	tc := newTimelineCollapseIndex()
	if idx1, _, _ := tc.accept("ntc_1", n1); idx1 >= 0 {
		t.Fatalf("expected first award not collapsed, got %d", idx1)
	}
	if idx2, _, _ := tc.accept("ntc_2", n2); idx2 >= 0 {
		t.Fatalf("expected distinct-winner/amount award not collapsed into first, got %d", idx2)
	}
}

func TestM3GatewayMirrorWinnersContractSynthAndTimelineParity(t *testing.T) {
	t.Parallel()

	// 1) Junk section headers rejected by isFootnoteLotKey
	for _, hdr := range []string{"主要信息", "供货明细", "中标（成交）信息", "其他补充事宜"} {
		if !isFootnoteLotKey(hdr) {
			t.Fatalf("expected %q to be treated as junk/footnote lot key", hdr)
		}
	}

	// 2) Five mirror award notices carrying 5 distinct priced winners preserve ALL 5 winners and prices
	mirrorMembers := make([]*fact, 0, 5)
	for i := range 5 {
		fid := fmt.Sprintf("ntc_01M9TDRK51FY5BKB24W3WGJ78%d", i)
		amt := fmt.Sprintf("%d000000", 30+i*10)
		mirrorMembers = append(mirrorMembers, &fact{
			meta: factMeta{ID: fid, Version: 1, InfoDomain: procDomain},
			raw: map[string]any{
				"id":           fid,
				"notice_type":  "award",
				"published_at": "2026-12-01T08:00:00Z",
				"title":        map[string]any{"value": fmt.Sprintf("某大型框架招标项目中标结果公告（包%d）", i+1)},
				"lots": []any{
					map[string]any{
						"lot_key": fmt.Sprintf("包%d", i+1),
						"bid_results": []any{
							map[string]any{
								"stage":     "award",
								"is_winner": true,
								"bidder":    map[string]any{"name_raw": fmt.Sprintf("中标供应商%d有限公司", i+1)},
								"price":     map[string]any{"value": amt, "currency": "CNY"},
							},
						},
					},
				},
			},
		})
	}
	summaryItem := map[string]any{"stage": "awarded"}
	if err := enrichSummaryFromNoticeRefsWithLotContext(summaryItem, mirrorMembers, true, nil); err != nil {
		t.Fatalf("enrichSummaryFromNoticeRefsWithLotContext failed: %v", err)
	}
	mWins, _ := summaryItem["winners"].([]any)
	if len(mWins) != 5 {
		t.Fatalf("expected all 5 mirror winners preserved, got %d (%+v)", len(mWins), mWins)
	}
	for i, rw := range mWins {
		wm := rw.(map[string]any)
		if pr, _ := wm["price"].(map[string]any); pr == nil || fmt.Sprint(pr["value"]) == "" {
			t.Fatalf("expected winner %d price preserved, got %+v", i, wm)
		}
	}

	// 3) synthesizeUnpartitionedLotFromMembers recovers substantive contract/award_amount lot when pp.lots is empty
	ctrMember := &fact{
		meta: factMeta{ID: "ntc_01M9X0ZTNNTMT0ZGHQHA8F3MMR", Version: 1, InfoDomain: procDomain},
		raw: map[string]any{
			"id":           "ntc_01M9X0ZTNNTMT0ZGHQHA8F3MMR",
			"notice_type":  "contract",
			"award_amount": map[string]any{"value": "580000", "currency": "CNY"},
			"contract": map[string]any{
				"amount":   map[string]any{"value": "580000", "currency": "CNY"},
				"supplier": map[string]any{"name_raw": "深圳迈瑞医疗科技股份有限公司"},
			},
			"lots": []any{map[string]any{"lot_key": "1"}},
		},
	}
	ppRaw := map[string]any{
		"stage":        "contracted",
		"title":        map[string]any{"value": "某医院设备合同公告"},
		"award_amount": map[string]any{"value": "580000", "currency": "CNY"},
	}
	synth := synthesizeUnpartitionedLotFromMembers(ppRaw, []*fact{ctrMember})
	if synth == nil {
		t.Fatalf("expected substantive synthesized lot from contract member")
	}
	if aw, _ := synth["award_amount"].(map[string]any); aw == nil || aw["value"] != "580000" {
		t.Fatalf("expected synthesized lot award_amount=580000, got %+v", synth)
	}

	// 4) timelineCollapseIndex & summaryNoticeCount unify cluster.IsContentDup + <=72h near-dup collapse
	dupA := &fact{
		meta: factMeta{ID: "ntc_dupA", Version: 1},
		cluster: &wireNoticeCluster{
			ClusterID:    "pcl_dup",
			IsClusterRep: true,
			IsContentDup: false,
		},
		raw: map[string]any{
			"notice_type":  "tender",
			"source_id":    "national-public-resources",
			"published_at": "2026-12-01T08:00:00Z",
			"title":        map[string]any{"value": "某综合管廊工程施工招标公告"},
		},
	}
	dupB := &fact{
		meta: factMeta{ID: "ntc_dupB", Version: 1},
		cluster: &wireNoticeCluster{
			ClusterID:    "pcl_dup",
			IsClusterRep: false,
			IsContentDup: false,
		},
		raw: map[string]any{
			"notice_type":  "tender",
			"source_id":    "guangzhou-ggzy",
			"published_at": "2026-12-03T08:00:00Z", // 48h <= 72h near-dup + provincial upgrade
			"title":        map[string]any{"value": "某综合管廊工程施工招标公告【电子标】"},
		},
	}
	dupC := &fact{
		meta: factMeta{ID: "ntc_dupC", Version: 1},
		cluster: &wireNoticeCluster{
			ClusterID:    "pcl_dup",
			IsClusterRep: false,
			IsContentDup: true,
		},
		raw: map[string]any{
			"notice_type":  "tender",
			"source_id":    "mirror-site",
			"published_at": "2026-12-10T08:00:00Z", // > 72h but authoritative IsContentDup=true
			"title":        map[string]any{"value": "某综合管廊工程施工招标公告-某综合管廊工程施工"},
		},
	}
	if ncnt := summaryNoticeCount(ppRaw, []*fact{dupA, dupB, dupC}); ncnt != 1 {
		t.Fatalf("expected 3 content/window dups to collapse to notice_count=1, got %d", ncnt)
	}

	// 5) extractDecisionBrief caps at 6 unique winners prioritizing awarded_items and formats 等N家
	eightLots := make([]any, 0, 8)
	for i := range 8 {
		br := map[string]any{
			"stage":     "award",
			"is_winner": true,
			"bidder":    map[string]any{"name_raw": fmt.Sprintf("中标企业%d公司", i+1)},
		}
		if i == 7 {
			br["awarded_items"] = []any{map[string]any{"name": map[string]any{"value": "核心设备"}}}
		}
		eightLots = append(eightLots, map[string]any{"lot_key": fmt.Sprintf("%d", i+1), "winners": []any{br}})
	}
	brief := extractDecisionBrief(&fact{raw: map[string]any{"title": map[string]any{"value": "多标段设备招标"}, "lots": eightLots}}, nil)
	if !strings.Contains(fmt.Sprint(brief["summary"]), "等8家") || !strings.Contains(fmt.Sprint(brief["summary"]), "中标企业8公司") {
		t.Fatalf("expected decision brief to prioritize awarded_items holder and show 等8家, got %+v", brief)
	}
}

func TestM43MultiLotBidScheduleAndDecisionBriefGuards(t *testing.T) {
	t.Parallel()

	// 1. Single-lot member amendment deadline resolves onto its owning phase:1 lot instead of duplicating lot_key="1"
	pp := &fact{
		meta: factMeta{ID: "pp_01M9TESTMULTILOT000000001", Version: 1, InfoDomain: procDomain},
		raw: map[string]any{
			"title": map[string]any{"value": "某医院多期招标项目"},
			"lots": []any{
				map[string]any{
					"lot_key": "phase:1",
					"name":    map[string]any{"value": "一期工程"},
					"budget":  map[string]any{"value": "5000000", "currency": "CNY"},
				},
				map[string]any{
					"lot_key": "phase:2",
					"name":    map[string]any{"value": "二期工程"},
					"budget":  map[string]any{"value": "8000000", "currency": "CNY"},
				},
			},
		},
	}
	tenderM := &fact{
		meta: factMeta{ID: "ntc_01M9TENDERPHASE000000001", Version: 1, InfoDomain: procDomain},
		raw: map[string]any{
			"notice_type":  "tender",
			"published_at": "2026-12-01T08:00:00Z",
			"title":        map[string]any{"value": "某医院多期招标项目（一期工程）招标公告"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"name":    map[string]any{"value": "一期工程"},
					"deadlines": []any{
						map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-12-20T01:00:00Z"}},
					},
				},
			},
		},
	}
	amendM := &fact{
		meta: factMeta{ID: "ntc_01M9AMENDPHASE0000000001", Version: 1, InfoDomain: procDomain},
		raw: map[string]any{
			"notice_type":  "amendment",
			"published_at": "2026-12-10T08:00:00Z",
			"title":        map[string]any{"value": "某医院多期招标项目（一期工程）变更公告"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"name":    map[string]any{"value": "一期工程"},
					"deadlines": []any{
						map[string]any{"type": "bid_submission", "at": map[string]any{"value": "2026-12-28T01:00:00Z"}},
					},
				},
			},
		},
	}
	sched := extractBidSchedule(pp, []*fact{tenderM, amendM})
	if len(sched) != 1 || sched[0]["lot_key"] != "phase:1" {
		t.Fatalf("expected amended single-lot member deadline mapped cleanly to phase:1 without stale lot 1, got %+v", sched)
	}

	// 2. Multi-lot decision_brief skips partial-lot member notice brief and does not leak lots[0] budget
	partialMember := &fact{
		meta: factMeta{ID: "ntc_01M9PARTIALBRIEF00000001", Version: 1, InfoDomain: procDomain},
		raw: map[string]any{
			"notice_type": "tender",
			"decision_brief": map[string]any{
				"summary": "仅一包500万元的片面摘要",
			},
			"lots": []any{
				map[string]any{"lot_key": "1"},
			},
		},
	}
	db := extractDecisionBrief(pp, []*fact{partialMember})
	summaryStr := fmt.Sprint(db["summary"])
	if strings.Contains(summaryStr, "片面摘要") || !strings.Contains(summaryStr, "共2个标包") || strings.Contains(summaryStr, "500万元") {
		t.Fatalf("expected multi-lot brief to synthesize full summary without partial brief or lots[0] 500万元 leak, got %q", summaryStr)
	}
}

func TestR30NoticeTimelineOver100RefsConsistentPaginationSort(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_r30_tl")
	ppID := "pp_01R30T00000000000000000001"
	const total = 105
	refs := make([]any, 0, total)
	base := time.Date(2026, 12, 1, 1, 0, 0, 0, time.UTC)
	// Insert notices in reverse chronological order so lazy page 0 skipping sort would visibly invert page 0 vs page 1.
	for i := total - 1; i >= 0; i-- {
		nid := fmt.Sprintf("ntc_01R30T%020d", i)
		nt := "tender"
		ts := base.Add(time.Duration(i/2) * 24 * time.Hour)
		if i%2 == 1 {
			nt = "award"
			// Earlier clock time on the same CST day than tender -> stage_rank must still put tender before award!
			ts = ts.Add(-30 * time.Minute)
		}
		f.versions[nid] = []map[string]any{{
			"id": nid, "version": 1, "info_domain": "INF-PROC",
			"recorded_at":    ts.Format(time.RFC3339),
			"rights_tags":    []any{"public:anhui-ggzy-construction"},
			"classification": "public",
			"notice_type":    nt,
			"title":          text(fmt.Sprintf("项目公告-%03d", i)),
			"published_at":   map[string]any{"value": ts.Format(time.RFC3339)},
		}}
		refs = append(refs, map[string]any{"id": nid, "version": 1})
	}
	f.versions[ppID] = []map[string]any{{
		"id": ppID, "version": 1, "info_domain": "INF-PROC",
		"recorded_at":    base.Format(time.RFC3339),
		"rights_tags":    []any{"public:anhui-ggzy-construction"},
		"classification": "public",
		"stage":          "awarded",
		"title":          text("百条公告时间线测试项目"),
		"notice_refs":    refs,
	}}
	obj := api.Object{ID: ppID, Type: "procurement_project", InfoDomain: "INF-PROC"}
	seen := map[string]bool{}
	var allIDs []string
	cursor := ""
	for page := 0; page < 10; page++ {
		res, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "notice_timeline", Basis: current, Cursor: cursor, Limit: 20})
		if err != nil {
			t.Fatalf("page %d failed: %v", page, err)
		}
		for _, it := range res.Items {
			id := fmt.Sprint(it["notice_id"])
			if seen[id] {
				t.Fatalf("duplicate notice_id %s across timeline pagination (page %d)", id, page)
			}
			seen[id] = true
			allIDs = append(allIDs, id)
		}
		if res.NextCursor == "" {
			break
		}
		cursor = res.NextCursor
	}
	if len(allIDs) != total {
		t.Fatalf("expected %d unique items across pages, got %d", total, len(allIDs))
	}
	if allIDs[0] != fmt.Sprintf("ntc_01R30T%020d", 0) || allIDs[1] != fmt.Sprintf("ntc_01R30T%020d", 1) {
		t.Fatalf("expected page 0 sorted chronologically (tender before same-day award), got first=%s second=%s", allIDs[0], allIDs[1])
	}
}

func TestResolveAndReadNoticeEffectiveRegionFallback(t *testing.T) {
	f, p := setup(t)
	f.tamper = func(req map[string]any, resp map[string]any) {
		id, _ := req["fact_id"].(string)
		if id == pp || id == ntc1 {
			fact := resp["fact"].(map[string]any)
			delete(fact, "location")
			fact["rights_tags"] = []any{"public:zhejiang-government-procurement"}
		}
	}
	obj, err := p.Resolve(user("tnt_a"), pp, current)
	if err != nil {
		t.Fatalf("Resolve failed: %v", err)
	}
	if obj.Region != "330000" {
		t.Fatalf("expected derived region 330000 from portal hint on Resolve, got %q", obj.Region)
	}
	nd, err := p.ReadNotice(user("tnt_a"), ntc1, current)
	if err != nil {
		t.Fatalf("ReadNotice failed: %v", err)
	}
	if nd.Region != "330000" {
		t.Fatalf("expected derived region 330000 from portal hint on ReadNotice, got %q", nd.Region)
	}

	// Multi-portal rights_tags where national portal precedes regional portal must still derive 330000.
	f.tamper = func(req map[string]any, resp map[string]any) {
		id, _ := req["fact_id"].(string)
		if id == pp || id == ntc1 {
			fact := resp["fact"].(map[string]any)
			delete(fact, "location")
			fact["title"] = map[string]any{"value": "通用采购项目公告"}
			delete(fact, "buyer")
			fact["rights_tags"] = []any{"public:national-public-resources", "public:zhejiang-government-procurement"}
		}
	}
	objMulti, err := p.Resolve(user("tnt_a"), pp, current)
	if err != nil {
		t.Fatalf("Resolve multi-portal failed: %v", err)
	}
	if objMulti.Region != "330000" {
		t.Fatalf("expected derived region 330000 with national tag before zhejiang tag, got %q", objMulti.Region)
	}
}

func TestPrepareSectionCacheBatchesMemberReadsOnceAndOmitsMissingMember(t *testing.T) {
	f, p := setup(t)
	delete(f.versions, ntc2) // simulate 1 missing/omitted member in HTTP 200 batch response
	ctx := p.PrepareSectionCache(user("tnt_a"), "")
	obj, err := p.Resolve(ctx, pp, current)
	if err != nil {
		t.Fatalf("Resolve failed: %v", err)
	}
	if _, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "summary", Basis: current, Limit: 20}); err != nil {
		t.Fatalf("summary failed with 1 missing member: %v", err)
	}
	tl, err := p.Section(ctx, api.SectionRequest{Object: *obj, Section: "notice_timeline", Basis: current, Limit: 20})
	if err != nil {
		t.Fatalf("notice_timeline failed with 1 missing member: %v", err)
	}
	if len(tl.Items) != 2 {
		t.Fatalf("expected 2 surviving notices when 1 missing from 200 batch, got %d", len(tl.Items))
	}
	batchCalls := 0
	for _, c := range f.calls {
		if _, isBatch := c["items"]; isBatch {
			batchCalls++
		}
	}
	if batchCalls != 1 {
		t.Fatalf("expected 1 ReadFactsBatch call across summary+notice_timeline with PrepareSectionCache, got %d", batchCalls)
	}
}

func TestProjectSummaryEnrichesBudgetAndMaxPriceFromMembersWithoutStaleWinners(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_a")
	t1 := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	t2 := time.Date(2026, 12, 4, 9, 0, 0, 0, time.UTC)

	// Case 1: announced project lacking top-level budget/max_price inherits max_price from tender member.
	f.versions[ntc1] = []map[string]any{{
		"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"notice_type": "tender",
		"title":       text("某项目招标公告"),
		"rights_tags": []any{"public:sichuan-ggzy"},
		"max_price":   map[string]any{"value": "2560000", "currency": "CNY"},
	}}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"stage": "announced", "title": text("某项目"),
		"buyer":       map[string]any{"name_raw": "某市人民医院"},
		"rights_tags": []any{"public:sichuan-ggzy"},
		"notice_ids":  []any{ntc1},
		"notice_refs": []any{map[string]any{"id": ntc1, "version": 1}},
	}}
	obj := api.Object{ID: pp, Type: "procurement_project", InfoDomain: "INF-PROC"}
	sum1, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sum1.Status != "ok" || len(sum1.Items) != 1 {
		t.Fatalf("case 1 summary failed: %+v err=%v", sum1, err)
	}
	mp1, ok := sum1.Items[0]["max_price"].(map[string]any)
	if !ok || mp1["value"] != "2560000" {
		t.Fatalf("expected max_price.value=2560000, got %+v", sum1.Items[0]["max_price"])
	}

	// Case 2: reopened announced project inherits Round-2 budget without leaking Round-1 contract winners/award_amount.
	f.versions[ntc1] = []map[string]any{{
		"id": ntc1, "version": 1, "info_domain": "INF-PROC", "recorded_at": t1.Format(time.RFC3339),
		"notice_type": "contract",
		"title":       text("某项目合同公告"),
		"rights_tags": []any{"public:sichuan-ggzy"},
		"contract": map[string]any{
			"supplier": map[string]any{"name_raw": "旧中标供应商有限公司"},
			"amount":   map[string]any{"value": "999000", "currency": "CNY"},
		},
	}}
	f.versions[ntc2] = []map[string]any{{
		"id": ntc2, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"notice_type": "tender",
		"title":       text("某项目（二次）招标公告"),
		"rights_tags": []any{"public:sichuan-ggzy"},
		"budget":      map[string]any{"value": "1500000", "currency": "CNY"},
	}}
	f.versions[pp] = []map[string]any{{
		"id": pp, "version": 1, "info_domain": "INF-PROC", "recorded_at": t2.Format(time.RFC3339),
		"stage": "announced", "title": text("某项目"),
		"buyer":       map[string]any{"name_raw": "某市人民医院"},
		"rights_tags": []any{"public:sichuan-ggzy"},
		"notice_ids":  []any{ntc1, ntc2},
		"notice_refs": []any{map[string]any{"id": ntc1, "version": 1}, map[string]any{"id": ntc2, "version": 1}},
	}}
	sum2, err := p.Section(ctx, api.SectionRequest{Object: obj, Section: "summary", Basis: current, Limit: 20})
	if err != nil || sum2.Status != "ok" || len(sum2.Items) != 1 {
		t.Fatalf("case 2 summary failed: %+v err=%v", sum2, err)
	}
	bgt2, ok := sum2.Items[0]["budget"].(map[string]any)
	if !ok || bgt2["value"] != "1500000" {
		t.Fatalf("expected budget.value=1500000, got %+v", sum2.Items[0]["budget"])
	}
	if _, hasW := sum2.Items[0]["winners"]; hasW {
		t.Fatalf("reopened announced project must not leak stale Round-1 winners: %+v", sum2.Items[0]["winners"])
	}
	if _, hasA := sum2.Items[0]["award_amount"]; hasA {
		t.Fatalf("reopened announced project must not leak stale Round-1 award_amount: %+v", sum2.Items[0]["award_amount"])
	}
}

func TestSynthesizeUnpartitionedLotStripsStaleWinnersOnReopenedStages(t *testing.T) {
	awdMember := &fact{
		meta: factMeta{ID: ntc1, Version: 1},
		raw: map[string]any{
			"id":           ntc1,
			"notice_type":  "award",
			"published_at": map[string]any{"value": "2026-12-16T08:00:00Z"},
			"award_amount": map[string]any{"value": "527655", "currency": "CNY"},
			"lots": []any{
				map[string]any{
					"lot_key": "1",
					"bid_results": []any{
						map[string]any{
							"stage":     "award",
							"is_winner": true,
							"bidder":    map[string]any{"name_raw": "舟山市蓝森保洁服务有限公司"},
							"price":     map[string]any{"value": "527655", "currency": "CNY"},
						},
					},
				},
			},
		},
	}
	for _, stage := range []string{"announced", "amended", "intent", "terminated", "failed"} {
		got := synthesizeUnpartitionedLotFromMembers(map[string]any{"stage": stage}, []*fact{awdMember})
		if got == nil {
			continue
		}
		if _, hasW := got["winners"]; hasW {
			t.Fatalf("stage=%s must not leak winners in synthesizeUnpartitionedLotFromMembers: %+v", stage, got["winners"])
		}
		if _, hasA := got["award_amount"]; hasA {
			t.Fatalf("stage=%s must not leak award_amount in synthesizeUnpartitionedLotFromMembers: %+v", stage, got["award_amount"])
		}
	}
	for _, stage := range []string{"awarded", "contracted"} {
		got := synthesizeUnpartitionedLotFromMembers(map[string]any{"stage": stage}, []*fact{awdMember})
		if got == nil {
			t.Fatalf("stage=%s expected synthesized lot", stage)
		}
		if ws, _ := got["winners"].([]any); len(ws) != 1 {
			t.Fatalf("stage=%s expected winner preserved, got %+v", stage, got["winners"])
		}
		if aw, _ := got["award_amount"].(map[string]any); aw["value"] != "527655" {
			t.Fatalf("stage=%s expected award_amount preserved, got %+v", stage, got["award_amount"])
		}
	}
}

func TestIsPositiveMoneyMapRejectsImplausibleCNY(t *testing.T) {
	bad := map[string]any{"value": "700000800000320000300000500000", "currency": "CNY"}
	if isPositiveMoneyMap(bad) {
		t.Fatalf("expected implausible 7e29 CNY rejected")
	}
	if _, ok := extractNoticeMoney(map[string]any{"max_price": bad}, "max_price"); ok {
		t.Fatalf("expected extractNoticeMoney to reject 7e29 CNY")
	}
	item := map[string]any{}
	enrichSummaryBudgetAndMaxPriceFromMembers(item, []*fact{{raw: map[string]any{"max_price": bad, "budget": map[string]any{"value": "2068000", "currency": "CNY"}}}}, 1)
	if _, exists := item["max_price"]; exists {
		t.Fatalf("expected implausible max_price dropped, got %+v", item["max_price"])
	}
	if b, ok := item["budget"].(map[string]any); !ok || b["value"] != "2068000" {
		t.Fatalf("expected valid budget kept, got %+v", item["budget"])
	}
	if _, ok := sumSameCurrencyMoney([]map[string]any{
		{"value": "30000000000", "currency": "CNY"},
		{"value": "30000000000", "currency": "CNY"},
	}); ok {
		t.Fatalf("expected CNY sum > 50B rejected")
	}
	if !isPositiveMoneyMap(map[string]any{"value": "50000000000", "currency": "CNY"}) {
		t.Fatalf("expected boundary 50B CNY allowed")
	}
}

func TestCandidateAmendmentOverridesDisqualifiedAndReplacesRanks(t *testing.T) {
	ppRaw := map[string]any{
		"stage": "candidate_published",
		"title": map[string]any{"value": "广西凤糖鹿寨纸业有限公司连续蒸煮技改工程项目-土建施工中标候选人公示"},
		"lots":  []any{},
	}
	candMem := &fact{raw: map[string]any{
		"id":           "ntc_01M9MASWRBCY46G8JQN2M1NF13",
		"notice_type":  "candidate",
		"published_at": map[string]any{"value": "2026-12-09T08:18:00Z"},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{
				map[string]any{"id": "bdr_1", "stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "广西建港建设集团有限公司"}, "price": map[string]any{"value": "11226643.67", "currency": "CNY"}, "price_kind": "total"},
				map[string]any{"id": "bdr_2", "stage": "candidate", "rank": 2, "bidder": map[string]any{"name_raw": "广西柳地建设有限公司"}},
				map[string]any{"id": "bdr_3", "stage": "candidate", "rank": 3, "bidder": map[string]any{"name_raw": "广西瑞宏建设集团有限公司"}},
			},
		}},
	}}
	amendMem := &fact{raw: map[string]any{
		"id":           "ntc_01M9Z1YVNVVBF0PJ4FYPBAM06M",
		"notice_type":  "amendment",
		"published_at": map[string]any{"value": "2026-12-20T16:00:00Z"},
		"amendment": map[string]any{
			"changes": []any{
				map[string]any{
					"field_path": "/lots/0/bid_results",
					"before": map[string]any{
						"status": "disqualified",
						"bidder": map[string]any{"name_raw": "广西柳地建设有限公司"},
					},
				},
			},
		},
		"lots": []any{map[string]any{
			"lot_key": "1",
			"bid_results": []any{
				map[string]any{"id": "bdr_a1", "stage": "candidate", "rank": 1, "bidder": map[string]any{"name_raw": "广西建港建设集团有限公司"}},
				map[string]any{"id": "bdr_a2", "stage": "candidate", "rank": 2, "bidder": map[string]any{"name_raw": "广西瑞宏建设集团有限公司"}},
				map[string]any{"id": "bdr_a3", "stage": "candidate", "rank": 3, "bidder": map[string]any{"name_raw": "广西市政工程集团有限公司"}, "price": map[string]any{"value": "11199172.22", "currency": "CNY"}, "price_kind": "total"},
			},
		}},
	}}
	synth := synthesizeUnpartitionedLotFromMembers(ppRaw, []*fact{candMem, amendMem})
	if synth == nil {
		t.Fatal("expected synthesized lot")
	}
	rawCands, _ := synth["candidates"].([]any)
	if len(rawCands) != 3 {
		t.Fatalf("expected 3 replacement candidates, got %d: %+v", len(rawCands), rawCands)
	}
	byName := map[string]map[string]any{}
	for _, rc := range rawCands {
		m := rc.(map[string]any)
		nm := m["bidder"].(map[string]any)["name_raw"].(string)
		byName[nm] = m
	}
	if _, disqPresent := byName["广西柳地建设有限公司"]; disqPresent {
		t.Fatalf("disqualified bidder leaked: %+v", rawCands)
	}
	if dpIntValue(byName["广西建港建设集团有限公司"]["rank"]) != 1 || byName["广西建港建设集团有限公司"]["price"].(map[string]any)["value"] != "11226643.67" {
		t.Fatalf("rank-1 candidate price not preserved: %+v", byName["广西建港建设集团有限公司"])
	}
	if dpIntValue(byName["广西瑞宏建设集团有限公司"]["rank"]) != 2 {
		t.Fatalf("expected 广西瑞宏 rank=2, got %+v", byName["广西瑞宏建设集团有限公司"])
	}
	if dpIntValue(byName["广西市政工程集团有限公司"]["rank"]) != 3 || byName["广西市政工程集团有限公司"]["price"].(map[string]any)["value"] != "11199172.22" {
		t.Fatalf("expected 广西市政 rank=3 price=11199172.22, got %+v", byName["广西市政工程集团有限公司"])
	}
}

func TestEvidenceAdapterMaps403ToErrSourceRightsDenied(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"title":"request rejected","status":403}`))
	}))
	defer srv.Close()

	client, err := dataread.NewWithHTTPClient(srv.URL, &http.Client{Transport: binding.Transport{}})
	if err != nil {
		t.Fatal(err)
	}
	adapter := EvidenceAdapter{Data: client}
	ctx := reqctx.With(t.Context(), reqctx.Context{
		Tenant: "tnt_01JAAAAAAAAAAAAAAAAAAAAAAA", Cell: "cell-01", Purpose: "interactive",
		Principal: reqctx.Principal{ID: "usr_01JAAAAAAAAAAAAAAAAAAAAAAA", Kind: "user"},
	})
	_, err = adapter.Resolve(ctx, "ev_01JAAAAAAAAAAAAAAAAAAAAAAA", "excerpt")
	if !errors.Is(err, api.ErrSourceRightsDenied) {
		t.Fatalf("expected api.ErrSourceRightsDenied on 403, got %v", err)
	}
}

func TestEnrichSummaryDropsImplausibleContractWinnerPrice(t *testing.T) {
	item := map[string]any{"stage": "contracted"}
	members := []*fact{
		{
			raw: map[string]any{
				"notice_type": "contract",
				"title":       map[string]any{"value": "四川省南充市营山县2026年中央财政国土绿化项目二标段合同公告"},
				"contract": map[string]any{
					"supplier": map[string]any{"name_raw": "四川佳祥建筑工程有限公司"},
					"amount":   map[string]any{"value": "121871112900", "raw": "121871112900.00", "currency": "CNY"},
				},
			},
		},
	}
	if err := enrichSummaryFromNoticeRefsWithLotContext(item, members, false, nil); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if _, hasAW := item["award_amount"]; hasAW {
		t.Fatalf("expected award_amount omitted for >50B contract amount, got %+v", item["award_amount"])
	}
	wins, ok := item["winners"].([]any)
	if !ok || len(wins) != 1 {
		t.Fatalf("expected 1 synthesized winner, got %+v", item["winners"])
	}
	w0, _ := wins[0].(map[string]any)
	if _, hasPrice := w0["price"]; hasPrice {
		t.Fatalf("expected >50B contract amount stripped from winners[0].price, got %+v", w0["price"])
	}
}

func TestStageF3ReadNoticeNonAwardRejectionAndMultiLotSMEOr(t *testing.T) {
	f, p := setup(t)
	ctx := user("tnt_f3")
	nRej := "ntc_01F3REJ0000000000000000001"
	nRejNoLots := "ntc_01F3REJ0000000000000000003"
	nSME := "ntc_01F3SME0000000000000000002"

	f.versions[nRejNoLots] = []map[string]any{{
		"id": nRejNoLots, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-01T08:00:00Z",
		"rights_tags": []any{"public:sichuan-ggzy"}, "classification": "public",
		"notice_type":  "award",
		"title":        text("某医院检验试剂采购项目未入围公示"),
		"published_at": map[string]any{"value": "2026-12-01T08:00:00Z"},
		"award_amount": map[string]any{"value": "1950000", "currency": "CNY"},
	}}
	f.versions[nRej] = []map[string]any{{
		"id": nRej, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-01T08:00:00Z",
		"rights_tags": []any{"public:sichuan-ggzy"}, "classification": "public",
		"notice_type":  "award",
		"title":        text("某医院检验试剂采购项目未入围公示"),
		"published_at": map[string]any{"value": "2026-12-01T08:00:00Z"},
		"award_amount": map[string]any{"value": "1950000", "currency": "CNY"},
		"lots": []any{map[string]any{
			"lot_key":      "1",
			"award_amount": map[string]any{"value": "1950000", "currency": "CNY"},
			"bid_results": []any{
				map[string]any{
					"stage":     "award",
					"is_winner": true,
					"bidder":    map[string]any{"name_raw": "某落选供应商有限公司"},
					"price":     map[string]any{"value": "1950000", "currency": "CNY"},
				},
			},
		}},
	}}
	f.versions[nSME] = []map[string]any{{
		"id": nSME, "version": 1, "info_domain": "INF-PROC", "recorded_at": "2026-12-02T08:00:00Z",
		"rights_tags": []any{"public:sichuan-ggzy"}, "classification": "public",
		"notice_type":  "tender",
		"title":        text("某单位双包件采购公开招标公告"),
		"published_at": map[string]any{"value": "2026-12-02T08:00:00Z"},
		"lots": []any{
			map[string]any{"lot_key": "1", "sme_reserved": false},
			map[string]any{"lot_key": "2", "sme_reserved": true},
		},
	}}

	rejOut, err := p.ReadNotice(ctx, nRej, current)
	if err != nil {
		t.Fatalf("ReadNotice(nRej) failed: %v", err)
	}
	if _, hasAw := rejOut.Notice["award_amount"]; hasAw {
		t.Fatalf("expected top-level award_amount stripped on 未入围公示, got %+v", rejOut.Notice["award_amount"])
	}
	rejLots, _ := rejOut.Notice["lots"].([]any)
	if len(rejLots) != 1 {
		t.Fatalf("expected 1 lot, got %+v", rejOut.Notice["lots"])
	}
	rl0, _ := rejLots[0].(map[string]any)
	if _, hasW := rl0["winners"]; hasW {
		t.Fatalf("expected winners stripped on 未入围公示 lot, got %+v", rl0["winners"])
	}
	if _, hasLA := rl0["award_amount"]; hasLA {
		t.Fatalf("expected lot award_amount stripped on 未入围公示, got %+v", rl0["award_amount"])
	}
	if _, hasBR := rl0["bid_results"]; hasBR {
		t.Fatalf("expected lot bid_results stripped on 未入围公示, got %+v", rl0["bid_results"])
	}

	rejNoLotsOut, err := p.ReadNotice(ctx, nRejNoLots, current)
	if err != nil {
		t.Fatalf("ReadNotice(nRejNoLots) failed: %v", err)
	}
	if _, hasAw := rejNoLotsOut.Notice["award_amount"]; hasAw {
		t.Fatalf("expected top-level award_amount stripped on lot-less 未入围公示, got %+v", rejNoLotsOut.Notice["award_amount"])
	}

	smeOut, err := p.ReadNotice(ctx, nSME, current)
	if err != nil {
		t.Fatalf("ReadNotice(nSME) failed: %v", err)
	}
	if gotSME, ok := smeOut.Notice["sme_reserved"].(bool); !ok || !gotSME {
		t.Fatalf("expected multi-lot sme_reserved=(false || true)==true, got %+v", smeOut.Notice["sme_reserved"])
	}
}

func TestStageF45UnitRateAndMacroBudgetGuards(t *testing.T) {
	unitPr := map[string]any{"value": "115", "currency": "CNY", "raw": "投标单价（人民币）：115（元）"}
	if !isUnitRateOrTinyNonEmallMoney(unitPr, "温州市中医院内镜灭菌剂中标(成交)结果公告") {
		t.Fatalf("expected paren unit-rate money rejected: %+v", unitPr)
	}
	var awPrices []map[string]any
	seen := map[string]bool{}
	nRaw := map[string]any{"title": map[string]any{"value": "温州市中医院内镜灭菌剂中标(成交)结果公告"}}
	lot := map[string]any{"bid_results": []any{map[string]any{
		"stage": "award", "is_winner": true, "price_kind": "total",
		"bidder": map[string]any{"name_raw": "华东医药温州有限公司"},
		"price":  unitPr,
	}}}
	collectNoticeLotWinnersForSummary(nRaw, lot, 1, &awPrices, seen)
	if len(awPrices) != 0 {
		t.Fatalf("expected unit-rate price excluded from awardPrices, got %+v", awPrices)
	}

	item := map[string]any{"procurement_category": "works"}
	enrichSummaryBudgetAndMaxPriceFromMembers(item, []*fact{{raw: map[string]any{
		"budget":    map[string]any{"value": "2000000000", "currency": "CNY", "raw": "200000万元"},
		"max_price": map[string]any{"value": "646143657.6", "currency": "CNY", "raw": "646143657.60元"},
	}}}, 1)
	if _, exists := item["budget"]; exists {
		t.Fatalf("expected inflated 2B works budget suppressed beside 646M max_price, got %+v", item["budget"])
	}
	if mp, ok := item["max_price"].(map[string]any); !ok || mp["value"] != "646143657.6" {
		t.Fatalf("expected max_price preserved, got %+v", item["max_price"])
	}
}






