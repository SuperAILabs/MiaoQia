// Package dataplane 是 gateway 对象页数据平面读取（api.PublicData）的生产适配器：经 data-api 内部读取接口（kernel/dataread）读取
// domain-intelligence 的领域事实（验收线 D-11 的采购项目部分）。
//
// 范围：
//   - 只解析采购项目（pp_）。项目（prj_）与组织（org_）依赖 entity-graph 的读取，data-api 尚未提供，返回 api.ErrNotWired（对象页 503）；
//   - 采购项目的分区：summary（事实字段的白名单）、lots（已确认标包，按“含我方品类”筛选标的品类）、notice_timeline（按聚合固定的
//     公告版本逐条读取）；parent_projects 依赖 entity-graph 的 part_of 归属边，返回 not_connected，不显示为“没有记录”。
//
// 口径：current 对应 data-api 的 current；signal_time 对应 known_at，记录截止时点为信号的 evaluated_at；视图快照固定了该对象的版本时按
// 固定版本读取。响应的对象、类型、信息领域与口径逐项核对，不一致时按读取失败处理（不展示），不以当前数据或更晚的版本代替。
//
// 授权：只以请求上下文中的用户主体调用（data-api 按该用户、租户与用途做来源权利准入与最终确认），没有用户上下文时不发起读取；不缓存
// 任何结果，每次读取都经 data-api 重新判断。
package dataplane

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

// Reader 是 data-api 读取客户端中本适配器使用的部分（*dataread.Client 实现）。
type Reader interface {
	GetFact(ctx context.Context, factID string, basis dataread.Basis, version *int, out any) error
}

// RelatedFactReader 是支持按 include_related=true 附带返回跨范围关联项目清单的可选扩展读取接口（*dataread.Client 实现）。
type RelatedFactReader interface {
	GetFactWithRelated(ctx context.Context, factID string, basis dataread.Basis, version *int, out any) error
}

// EvidenceReader 是 data-api 证据解析客户端端口（*dataread.Client 实现）。
type EvidenceReader interface {
	ReadEvidence(ctx context.Context, request dataapi.EvidenceRequest) (*dataapi.EvidenceRead, error)
}

// EvidenceAdapter 实现 api.EvidenceResolver，经 data-api 内部读取接口按当前用户身份解析证据。
type EvidenceAdapter struct {
	Data EvidenceReader
}

// Resolve 实现 api.EvidenceResolver。
func (a EvidenceAdapter) Resolve(ctx context.Context, id, _ string) (*api.Evidence, error) {
	if a.Data == nil {
		return nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, err
	}
	res, err := a.Data.ReadEvidence(ctx, dataapi.EvidenceRequest{EvidenceRef: id})
	if err != nil {
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotFound
	}
	ev := res.Evidence
	if ev.ID != id || res.Kind != dataapi.EvidenceReadKindDoc {
		return nil, errInvalid
	}
	out := &api.Evidence{
		ID:              ev.ID,
		Kind:            "document",
		DisplayLevel:    string(ev.DisplayLevel),
		InfoDomain:      procDomain,
		SnapshotSavedAt: ev.ObservedAt.UTC(),
		Source: api.EvidenceSource{
			Name:      ev.SourceID,
			Title:     truncateRunes(ev.SourceTitle.Or(""), 500),
			URL:       ev.SourceURL.Or(""),
			Reachable: true,
		},
		Snippet: truncateRunes(ev.Snippet.Or(""), 4000),
		Context: truncateRunes(ev.Context.Or(""), 20000),
	}
	if objID, ok := ev.ObjectID.Get(); ok && ppID.MatchString(objID) {
		out.ObjectID = objID
	}
	if reg, ok := ev.RegionCode.Get(); ok && region.MatchString(reg) {
		out.Region = reg
	}
	if out.Source.Title == "" {
		out.Source.Title = truncateRunes(ev.SourceKey, 500)
	}
	if loc, ok := ev.Locator.Get(); ok {
		locMap := map[string]int{"block": loc.Block}
		if v, ok := loc.BlockEnd.Get(); ok {
			locMap["block_end"] = v
		}
		if v, ok := loc.CharStart.Get(); ok {
			locMap["char_start"] = v
		}
		if v, ok := loc.CharEnd.Get(); ok {
			locMap["char_end"] = v
		}
		if v, ok := loc.Row.Get(); ok {
			locMap["row"] = v
		}
		if v, ok := loc.Col.Get(); ok {
			locMap["col"] = v
		}
		raw, err := json.Marshal(locMap)
		if err != nil {
			return nil, fmt.Errorf("%w：%v", errInvalid, err)
		}
		out.Locator = truncateRunes(string(raw), 200)
	}
	return out, nil
}

func truncateRunes(s string, maxRunes int) string {
	if maxRunes <= 0 || s == "" {
		return ""
	}
	count := 0
	for idx := range s {
		if count == maxRunes {
			return s[:idx]
		}
		count++
	}
	return s
}

type sectionFactCache struct {
	needRelated bool
	mu          sync.Mutex
	byKey       map[string]*fact
}

type sectionFactCacheKey struct{}

// PrepareSectionCache installs a per-request cache on ctx so GetSection avoids duplicate GetFact calls between Resolve and Section.
func (PublicData) PrepareSectionCache(ctx context.Context, section string) context.Context {
	return context.WithValue(ctx, sectionFactCacheKey{}, &sectionFactCache{
		needRelated: section == "parent_projects",
		byKey:       make(map[string]*fact, 1),
	})
}

func sectionCacheFrom(ctx context.Context) *sectionFactCache {
	c, _ := ctx.Value(sectionFactCacheKey{}).(*sectionFactCache)
	return c
}

func sectionCacheKey(id string, b api.Basis) string {
	cutoff := int64(0)
	if !b.RecordedCutoff.IsZero() {
		cutoff = b.RecordedCutoff.UTC().UnixNano()
	}
	var pinnedPart strings.Builder
	for _, p := range b.Pinned {
		pinnedPart.WriteByte(';')
		pinnedPart.WriteString(p.ID)
		pinnedPart.WriteByte('=')
		pinnedPart.WriteString(strconv.FormatInt(p.Version, 10))
	}
	return fmt.Sprintf("%s\x00%s\x00%d%s", id, b.View, cutoff, pinnedPart.String())
}

// PublicData 实现 api.PublicData。
type PublicData struct {
	Data Reader
}

var (
	ppID     = regexp.MustCompile(`^pp_[0-9A-HJKMNP-TV-Z]{26}$`)
	orgID    = regexp.MustCompile(`^org_[0-9A-HJKMNP-TV-Z]{26}$`)
	noticeID = regexp.MustCompile(`^ntc_[0-9A-HJKMNP-TV-Z]{26}$`)
	region   = regexp.MustCompile(`^[0-9]{6}$`)
)

// 采购项目概要的字段白名单（契约 procurement-project.schema.json）；版本元数据（权利标签、快照与修订引用、分级）不返回。
var summaryFields = []string{"title", "stage", "trading_system", "method", "procurement_category", "project_code", "approval_code",
	"investment_project_id", "buyer", "agency", "project_owner", "location", "budget", "award_amount", "first_published_at"}

// 公告时间线每条的字段白名单（契约 notice.schema.json）。
var noticeFields = []string{"notice_type", "title", "notice_code", "published_at", "observed_at",
	"procurement_category", "location", "budget", "max_price", "award_amount", "decision_brief", "amendment"}

// 单条公告详情页的字段白名单（严格剔除 rights_tags / snapshot_ref / revision_ref / classification）。
var publicNoticeDetailFields = []string{
	"notice_type", "title", "notice_code", "project_code", "approval_code", "investment_project_id",
	"trading_system", "method", "procurement_category", "buyer", "agency", "project_owner",
	"single_source_supplier", "location", "published_at", "observed_at", "budget", "max_price", "award_amount",
	"lots", "contract", "acceptance", "amendment", "decision_brief", "funding_source",
	"subject_categories", "semantic_tags", "search_keywords", "flexible_attributes",
	"result_details_pending", "quality",
}

var gatewayMinValidPublishedAt = time.Date(2010, 1, 1, 0, 0, 0, 0, time.UTC)

func parseGatewayInstant(v any) (time.Time, bool) {
	switch raw := v.(type) {
	case string:
		t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(raw))
		return t, err == nil && !t.IsZero()
	case map[string]any:
		s, _ := raw["value"].(string)
		t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(s))
		return t, err == nil && !t.IsZero()
	default:
		return time.Time{}, false
	}
}

func normalizeNoticeTemporalFields(raw, target map[string]any, temporal *wireNoticeTemporal) {
	obs, hasObs := parseGatewayInstant(raw["observed_at"])
	var firstObs time.Time
	hasFirstObs := false
	if temporal != nil && temporal.FirstObservedAt != "" {
		if fo, ok := parseGatewayInstant(temporal.FirstObservedAt); ok {
			firstObs = fo
			hasFirstObs = true
		}
	}
	// Tier 1 (notice_body) and Tier 2 (portal_list) validate upper-skew (+24h) against
	// the notice version's observed_at (falling back to first_observed_at only when missing).
	obsClamp := obs
	hasClamp := hasObs
	if !hasClamp && hasFirstObs {
		obsClamp = firstObs
		hasClamp = true
	}
	pub, hasPub := parseGatewayInstant(raw["published_at"])
	pubValid := hasPub && !pub.Before(gatewayMinValidPublishedAt) && (!hasClamp || !pub.After(obsClamp.Add(24*time.Hour)))
	if pubValid {
		src, _ := raw["published_at_source"].(string)
		if src != "portal_list" && temporal != nil && temporal.PublishedAtSource == "portal_list" {
			src = "portal_list"
		}
		if src != "portal_list" {
			src = "notice_body"
		}
		target["published_at_source"] = src
		target["published_at_estimated"] = false
		return
	}
	if temporal != nil && temporal.PublishedAt != "" {
		if ntPub, ok := parseGatewayInstant(temporal.PublishedAt); ok &&
			!ntPub.Before(gatewayMinValidPublishedAt) &&
			(!hasClamp || !ntPub.After(obsClamp.Add(24*time.Hour))) {
			src := temporal.PublishedAtSource
			if src != "notice_body" && src != "portal_list" && src != "observed_fallback" {
				src = "observed_fallback"
			}
			target["published_at"] = map[string]any{"value": ntPub.UTC().Format(time.RFC3339Nano)}
			target["published_at_source"] = src
			target["published_at_estimated"] = temporal.PublishedAtEstimated || src == "observed_fallback"
			return
		}
	}
	// Tier 3 fallback uses earliest first_observed_at (bounded by observed_at), else observed_at.
	fallbackAt := obs
	hasFallback := hasObs
	if hasFirstObs && (!hasObs || !firstObs.After(obs)) {
		fallbackAt = firstObs
		hasFallback = true
	}
	if hasFallback {
		target["published_at"] = map[string]any{"value": fallbackAt.UTC().Format(time.RFC3339Nano)}
		target["published_at_source"] = "observed_fallback"
		target["published_at_estimated"] = true
		return
	}
	delete(target, "published_at")
}

const (
	maxNotices = 200 // 聚合成员的上限：超过时按读取失败处理，不截断
	procDomain = "INF-PROC"
)

type wireBasis struct {
	View           string  `json:"view"`
	RecordedCutoff *string `json:"recorded_cutoff"`
}

type wireNoticeTemporal struct {
	PublishedAt          string `json:"published_at,omitempty"`
	PublishedAtSource    string `json:"published_at_source"`
	PublishedAtEstimated bool   `json:"published_at_estimated"`
	FirstObservedAt      string `json:"first_observed_at,omitempty"`
}

type wireProjectLink struct {
	ProjectID   string `json:"project_id"`
	Stage       string `json:"stage,omitempty"`
	NoticeCount int64  `json:"notice_count,omitempty"`
}

type wireRelatedProject struct {
	ProjectID        string   `json:"project_id"`
	RelationType     string   `json:"relation_type"`
	Scope            string   `json:"scope"`
	Title            string   `json:"title"`
	Stage            string   `json:"stage"`
	ProjectCode      string   `json:"project_code,omitempty"`
	BuyerName        string   `json:"buyer_name,omitempty"`
	BudgetCNY        *float64 `json:"budget_cny,omitempty"`
	AwardAmountCNY   *float64 `json:"award_amount_cny,omitempty"`
	FirstPublishedAt string   `json:"first_published_at,omitempty"`
	EvidenceRef      string   `json:"evidence_ref,omitempty"`
}

type factRead struct {
	Basis           wireBasis            `json:"basis"`
	Fact            json.RawMessage      `json:"fact"`
	ProjectLink     *wireProjectLink     `json:"project_link,omitempty"`
	NoticeTemporal  *wireNoticeTemporal  `json:"notice_temporal,omitempty"`
	RelatedProjects []wireRelatedProject `json:"related_projects,omitempty"`
}

type factMeta struct {
	ID         string `json:"id"`
	Version    int    `json:"version"`
	InfoDomain string `json:"info_domain"`
	RecordedAt string `json:"recorded_at"`
}

type noticeRef struct {
	ID      string `json:"id"`
	Version int    `json:"version"`
}

// fact 是一次读取得到的、已核对过对象与口径的事实。
type fact struct {
	meta        factMeta
	raw         map[string]any
	at          time.Time
	projectLink *wireProjectLink
	temporal    *wireNoticeTemporal
	related     []wireRelatedProject
}

// 读取失败（不是“不存在”）：调用方对象页 503、分区 unavailable。
var errInvalid = errors.New("dataplane：data-api 响应与请求不一致")

func requireUser(ctx context.Context) error {
	rc, ok := reqctx.From(ctx)
	if !ok || rc.Validate() != nil || rc.Principal.Kind != "user" || rc.Tenant == "" {
		return errors.New("dataplane：数据平面读取只以租户内的用户主体调用")
	}
	return nil
}

func toWire(b api.Basis) (dataread.Basis, error) {
	switch b.View {
	case api.ViewCurrent:
		return dataread.Basis{View: "current"}, nil
	case api.ViewSignalTime:
		if b.RecordedCutoff.IsZero() {
			return dataread.Basis{}, errors.New("dataplane：signal_time 缺少记录截止时点")
		}
		t := b.RecordedCutoff.UTC()
		return dataread.Basis{View: "known_at", RecordedCutoff: &t}, nil
	}
	return dataread.Basis{}, fmt.Errorf("dataplane：不支持的视角 %q", b.View)
}

func sameBasis(want dataread.Basis, got wireBasis) bool {
	if got.View != want.View {
		return false
	}
	if want.RecordedCutoff == nil {
		return got.RecordedCutoff == nil
	}
	if got.RecordedCutoff == nil {
		return false
	}
	t, err := time.Parse(time.RFC3339Nano, *got.RecordedCutoff)
	return err == nil && t.Equal(*want.RecordedCutoff)
}

// pinned 返回视图快照为该对象固定的版本（没有时为 nil）。
func pinned(b api.Basis, id string) (*int, error) {
	for _, p := range b.Pinned {
		if p.ID == id {
			if p.Version < 1 || p.Version > int64(^uint32(0)>>1) {
				return nil, fmt.Errorf("dataplane：固定版本无效 %d", p.Version)
			}
			v := int(p.Version)
			return &v, nil
		}
	}
	return nil, nil
}

// readFact 读取一个事实（可选附带关联项目）并核对：响应口径、事实标识、固定版本与记录截止时点。
func (p PublicData) readFact(ctx context.Context, id string, basis dataread.Basis, version *int, includeRelated bool) (*fact, error) {
	if p.Data == nil {
		return nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, err
	}
	var res *factRead
	var err error
	if includeRelated {
		if relReader, ok := p.Data.(RelatedFactReader); ok {
			err = relReader.GetFactWithRelated(ctx, id, basis, version, &res)
		} else {
			err = p.Data.GetFact(ctx, id, basis, version, &res)
		}
	} else {
		err = p.Data.GetFact(ctx, id, basis, version, &res)
	}
	if err != nil {
		return nil, err
	}
	if res == nil || len(res.Fact) == 0 || string(res.Fact) == "null" {
		return nil, api.ErrNotFound
	}
	if !sameBasis(basis, res.Basis) {
		return nil, fmt.Errorf("%w：口径", errInvalid)
	}
	var meta factMeta
	if err := json.Unmarshal(res.Fact, &meta); err != nil {
		return nil, fmt.Errorf("%w：%v", errInvalid, err)
	}
	var raw map[string]any
	if err := json.Unmarshal(res.Fact, &raw); err != nil {
		return nil, fmt.Errorf("%w：%v", errInvalid, err)
	}
	if meta.ID != id || meta.Version < 1 || (version != nil && meta.Version != *version) {
		return nil, fmt.Errorf("%w：事实标识或版本", errInvalid)
	}
	at, err := time.Parse(time.RFC3339Nano, meta.RecordedAt)
	if err != nil {
		return nil, fmt.Errorf("%w：记录时间", errInvalid)
	}
	if basis.RecordedCutoff != nil && at.After(*basis.RecordedCutoff) {
		return nil, fmt.Errorf("%w：记录时间晚于记录截止时点", errInvalid)
	}
	return &fact{meta: meta, raw: raw, at: at, projectLink: res.ProjectLink, temporal: res.NoticeTemporal, related: res.RelatedProjects}, nil
}

// read 读取一个事实并核对：响应口径与请求一致、事实标识与所问一致、版本与固定版本一致、记录时间不晚于记录截止时点。
// 不存在（或按口径不可见）时返回 api.ErrNotFound。
func (p PublicData) read(ctx context.Context, id string, basis dataread.Basis, version *int) (*fact, error) {
	return p.readFact(ctx, id, basis, version, false)
}

func (p PublicData) projectFact(ctx context.Context, id string, b api.Basis, includeRelated bool) (*fact, error) {
	if !ppID.MatchString(id) {
		if strings.HasPrefix(id, "prj_") {
			return nil, api.ErrNotWired // prj_ 投资项目实体图谱尚未接入
		}
		return nil, api.ErrNotFound
	}
	basis, err := toWire(b)
	if err != nil {
		return nil, err
	}
	version, err := pinned(b, id)
	if err != nil {
		return nil, err
	}
	f, err := p.readFact(ctx, id, basis, version, includeRelated)
	if err != nil {
		return nil, err
	}
	if f.meta.InfoDomain != procDomain {
		return nil, fmt.Errorf("%w：信息领域", errInvalid)
	}
	return f, nil
}

func (p PublicData) project(ctx context.Context, id string, b api.Basis) (*fact, error) {
	return p.projectFact(ctx, id, b, false)
}

func (p PublicData) projectWithRelated(ctx context.Context, id string, b api.Basis) (*fact, error) {
	return p.projectFact(ctx, id, b, true)
}

func (p PublicData) projectCached(ctx context.Context, id string, b api.Basis, includeRelated bool) (*fact, error) {
	if cache := sectionCacheFrom(ctx); cache != nil {
		key := sectionCacheKey(id, b)
		cache.mu.Lock()
		cached := cache.byKey[key]
		cache.mu.Unlock()
		if cached != nil && (!includeRelated || cache.needRelated) {
			return cached, nil
		}
		needRel := includeRelated || cache.needRelated
		f, err := p.projectFact(ctx, id, b, needRel)
		if err != nil {
			return nil, err
		}
		cache.mu.Lock()
		cache.byKey[key] = f
		cache.mu.Unlock()
		return f, nil
	}
	return p.projectFact(ctx, id, b, includeRelated)
}

func (p PublicData) readBatchNoticeFacts(ctx context.Context, refs []noticeRef, basis dataread.Basis) (map[string]*fact, error) {
	if len(refs) == 0 {
		return map[string]*fact{}, nil
	}
	batchReader, hasBatch := p.Data.(dataread.BatchFactReader)
	if !hasBatch || basis.View != "current" || len(refs) == 1 {
		out := make(map[string]*fact, len(refs))
		for _, r := range refs {
			if _, ok := out[r.ID]; ok {
				continue
			}
			n, err := p.read(ctx, r.ID, basis, &r.Version)
			if err != nil {
				if errors.Is(err, api.ErrNotFound) {
					return nil, fmt.Errorf("%w：公告 %s 版本 %d 读不到", errInvalid, r.ID, r.Version)
				}
				return nil, err
			}
			if n.meta.InfoDomain != procDomain {
				return nil, fmt.Errorf("%w：公告信息领域", errInvalid)
			}
			out[r.ID] = n
		}
		return out, nil
	}

	reqBasis := dataapi.Basis{View: dataapi.BasisViewCurrent}
	reqBasis.RecordedCutoff.SetToNull()
	out := make(map[string]*fact, len(refs))
	for start := 0; start < len(refs); start += 64 {
		end := min(start+64, len(refs))
		chunk := refs[start:end]
		items := make([]dataapi.FactBatchItem, 0, len(chunk))
		wantVer := make(map[string]int, len(chunk))
		for _, r := range chunk {
			if _, dup := wantVer[r.ID]; dup {
				continue
			}
			wantVer[r.ID] = r.Version
			items = append(items, dataapi.FactBatchItem{FactID: r.ID, Version: int64(r.Version)})
		}
		resp, err := batchReader.ReadFactsBatch(ctx, dataapi.FactBatchRequest{Basis: reqBasis, Items: items})
		if err != nil {
			return nil, err
		}
		if resp == nil {
			return nil, api.ErrNotFound
		}
		respLinks, _ := resp.ProjectLinks.Get()
		respTemps, _ := resp.NoticeTemporals.Get()
		for i := range resp.Items {
			rawBytes, err := resp.Items[i].MarshalJSON()
			if err != nil {
				return nil, fmt.Errorf("%w：%v", errInvalid, err)
			}
			var meta factMeta
			if err := json.Unmarshal(rawBytes, &meta); err != nil {
				return nil, fmt.Errorf("%w：%v", errInvalid, err)
			}
			var raw map[string]any
			if err := json.Unmarshal(rawBytes, &raw); err != nil {
				return nil, fmt.Errorf("%w：%v", errInvalid, err)
			}
			expectedVer, wanted := wantVer[meta.ID]
			if !wanted || meta.Version != expectedVer {
				return nil, fmt.Errorf("%w：事实标识或版本", errInvalid)
			}
			if meta.InfoDomain != procDomain {
				return nil, fmt.Errorf("%w：公告信息领域", errInvalid)
			}
			at, err := time.Parse(time.RFC3339Nano, meta.RecordedAt)
			if err != nil {
				return nil, fmt.Errorf("%w：记录时间", errInvalid)
			}
			var pl *wireProjectLink
			if link, ok := respLinks[meta.ID]; ok {
				pl = &wireProjectLink{
					ProjectID:   link.ProjectID,
					Stage:       link.Stage,
					NoticeCount: link.NoticeCount,
				}
			}
			var nt *wireNoticeTemporal
			if temp, ok := respTemps[meta.ID]; ok {
				wnt := &wireNoticeTemporal{
					PublishedAtSource:    string(temp.PublishedAtSource),
					PublishedAtEstimated: temp.PublishedAtEstimated,
				}
				if pub, ok := temp.PublishedAt.Get(); ok {
					wnt.PublishedAt = pub.UTC().Format(time.RFC3339Nano)
				}
				if obs, ok := temp.FirstObservedAt.Get(); ok {
					wnt.FirstObservedAt = obs.UTC().Format(time.RFC3339Nano)
				}
				nt = wnt
			}
			out[meta.ID] = &fact{meta: meta, raw: raw, at: at, projectLink: pl, temporal: nt}
		}
		for _, r := range chunk {
			if _, ok := out[r.ID]; !ok {
				return nil, fmt.Errorf("%w：公告 %s 版本 %d 读不到", errInvalid, r.ID, r.Version)
			}
		}
	}
	return out, nil
}

// Resolve 实现 api.PublicData。
func (p PublicData) Resolve(ctx context.Context, id string, b api.Basis) (*api.Object, error) {
	if strings.HasPrefix(id, "org_") {
		if !orgID.MatchString(id) {
			return nil, api.ErrNotFound
		}
		return p.resolveOrganization(ctx, id, b)
	}
	needRelated := false
	if cache := sectionCacheFrom(ctx); cache != nil {
		needRelated = cache.needRelated
	}
	f, err := p.projectCached(ctx, id, b, needRelated)
	if err != nil {
		return nil, err
	}
	title, _ := f.raw["title"].(map[string]any)
	name, _ := title["value"].(string)
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("%w：缺少项目名称", errInvalid)
	}
	obj := &api.Object{ID: id, RequestedID: id, Type: "procurement_project", Name: name, InfoDomain: procDomain}
	if loc, ok := f.raw["location"].(map[string]any); ok {
		if code, _ := loc["code"].(string); region.MatchString(code) {
			obj.Region = code // 缺少实施地时为空：覆盖判断只在“全部区域”时覆盖
		}
	}
	return obj, nil
}

// ReadNotice 实现 api.NoticeReader：经 data-api 权利准入读取单条公开公告并按白名单裁剪。
func (p PublicData) ReadNotice(ctx context.Context, id string, b api.Basis) (*api.NoticeData, error) {
	if !noticeID.MatchString(id) {
		return nil, api.ErrNotFound
	}
	basis, err := toWire(b)
	if err != nil {
		return nil, err
	}
	version, err := pinned(b, id)
	if err != nil {
		return nil, err
	}
	f, err := p.read(ctx, id, basis, version)
	if err != nil {
		return nil, err
	}
	if f.meta.InfoDomain != procDomain {
		return nil, fmt.Errorf("%w：信息领域", errInvalid)
	}
	notice := pick(f.raw, publicNoticeDetailFields)
	for _, k := range []string{"buyer", "agency", "project_owner"} {
		cleanOrgDisplayField(notice, k)
	}
	normalizeNoticeTemporalFields(f.raw, notice, f.temporal)
	if rawLots, ok := notice["lots"].([]any); ok {
		normLots := make([]any, 0, len(rawLots))
		for _, l := range rawLots {
			if lot, okLot := l.(map[string]any); okLot {
				normLots = append(normLots, normalizeLotBidders(lot))
			}
		}
		notice["lots"] = normLots
	}
	var projID string
	if f.projectLink != nil && ppID.MatchString(f.projectLink.ProjectID) {
		projID = f.projectLink.ProjectID
	} else if pid, _ := f.raw["project_id"].(string); ppID.MatchString(pid) {
		projID = pid
	} else if pl, ok := f.raw["project_link"].(map[string]any); ok {
		if pid, _ := pl["project_id"].(string); ppID.MatchString(pid) {
			projID = pid
		}
	}
	if nt, _ := notice["notice_type"].(string); (nt == "amendment" || nt == "clarification") && projID != "" {
		if resolved := resolveAmendsNoticeIDsFromProject(ctx, p, b, id, notice, projID); len(resolved) > 0 {
			notice["amendment"] = overlayAmendsNoticeIDs(notice["amendment"], resolved)
		}
	}
	var reg string
	if loc, ok := f.raw["location"].(map[string]any); ok {
		if code, _ := loc["code"].(string); region.MatchString(code) {
			reg = code
		}
	}
	return &api.NoticeData{
		ID:         f.meta.ID,
		Version:    f.meta.Version,
		ProjectID:  projID,
		Region:     reg,
		InfoDomain: f.meta.InfoDomain,
		AsOf:       f.at,
		Notice:     notice,
	}, nil
}

func pick(raw map[string]any, fields []string) map[string]any {
	out := map[string]any{}
	for _, k := range fields {
		if v, ok := raw[k]; ok {
			out[k] = v
		}
	}
	return out
}

func cleanOrgDisplayField(obj map[string]any, key string) {
	rawOrg, ok := obj[key].(map[string]any)
	if !ok {
		return
	}
	nameRaw, _ := rawOrg["name_raw"].(string)
	if strings.TrimSpace(nameRaw) == "" {
		return
	}
	cleaned := canon.CleanOrgName(nameRaw)
	if cleaned == "" || cleaned == nameRaw {
		return
	}
	cloned := make(map[string]any, len(rawOrg))
	for k, v := range rawOrg {
		cloned[k] = v
	}
	cloned["name_raw"] = cleaned
	obj[key] = cloned
}

// page 对固定的条目列表做偏移分页（游标为下一条的偏移）。
func page(items []map[string]any, cursor string, limit int) ([]map[string]any, string, error) {
	offset := 0
	if cursor != "" {
		n, err := strconv.Atoi(cursor)
		if err != nil || n < 0 || n > len(items) {
			return nil, "", fmt.Errorf("dataplane：分区游标无效")
		}
		offset = n
	}
	if limit < 1 {
		limit = 1
	}
	end := min(offset+limit, len(items))
	next := ""
	if end < len(items) {
		next = strconv.Itoa(end)
	}
	return items[offset:end], next, nil
}

func appendCategoryCodes(out []string, raw any) []string {
	cats, _ := raw.([]any)
	for _, c := range cats {
		cm, _ := c.(map[string]any)
		if code, _ := cm["code"].(string); code != "" {
			out = append(out, code)
		}
	}
	return out
}

func lotCategories(lot map[string]any) []string {
	var out []string
	items, _ := lot["items"].([]any)
	for _, it := range items {
		m, _ := it.(map[string]any)
		out = appendCategoryCodes(out, m["categories"])
	}
	winners, _ := lot["winners"].([]any)
	for _, w := range winners {
		wm, _ := w.(map[string]any)
		awardedItems, _ := wm["awarded_items"].([]any)
		for _, it := range awardedItems {
			m, _ := it.(map[string]any)
			out = appendCategoryCodes(out, m["categories"])
		}
	}
	return out
}

func categoryMatchesAny(code string, wanted []string) bool {
	for _, want := range wanted {
		if want != "" && (code == want || strings.HasPrefix(code, want+"-")) {
			return true
		}
	}
	return false
}

// Section 实现 api.PublicData。
func (p PublicData) Section(ctx context.Context, req api.SectionRequest) (*api.SectionData, error) {
	if req.Object.Type == "organization" {
		return p.organizationSection(ctx, req)
	}
	if req.Object.Type != "procurement_project" {
		return nil, api.ErrNotWired
	}
	out := &api.SectionData{Basis: req.Basis, TimeAxis: "recorded", Items: []map[string]any{}}
	if req.Section == "parent_projects" {
		f, err := p.projectCached(ctx, req.Object.ID, req.Basis, true)
		if err != nil {
			return nil, err
		}
		out.AsOf = f.at
		if len(f.related) == 0 {
			out.Status, out.ReasonCode = "empty", "no_related_projects"
			return out, nil
		}
		sortedRel := slices.Clone(f.related)
		relRank := func(rt string) int {
			switch rt {
			case "parent_main":
				return 0
			case "child_ancillary":
				return 1
			case "sibling_scope":
				return 2
			case "same_cluster":
				return 3
			case "same_approval_code":
				return 4
			default:
				return 5
			}
		}
		sort.SliceStable(sortedRel, func(i, j int) bool {
			ri, rj := relRank(sortedRel[i].RelationType), relRank(sortedRel[j].RelationType)
			if ri != rj {
				return ri < rj
			}
			return sortedRel[i].ProjectID < sortedRel[j].ProjectID
		})
		all := make([]map[string]any, 0, len(sortedRel))
		for _, r := range sortedRel {
			entry := map[string]any{
				"project_id":    r.ProjectID,
				"relation_type": r.RelationType,
				"scope":         r.Scope,
				"title":         r.Title,
				"stage":         r.Stage,
			}
			if r.ProjectCode != "" {
				entry["project_code"] = r.ProjectCode
			}
			if r.BuyerName != "" {
				entry["buyer_name"] = r.BuyerName
			}
			if r.BudgetCNY != nil {
				entry["budget_cny"] = *r.BudgetCNY
			}
			if r.AwardAmountCNY != nil {
				entry["award_amount_cny"] = *r.AwardAmountCNY
			}
			if r.FirstPublishedAt != "" {
				entry["first_published_at"] = r.FirstPublishedAt
			}
			if r.EvidenceRef != "" {
				entry["evidence_ref"] = r.EvidenceRef
			}
			all = append(all, entry)
		}
		items, next, err := page(all, req.Cursor, req.Limit)
		if err != nil {
			return nil, err
		}
		out.Status, out.Items, out.NextCursor = "ok", items, next
		return out, nil
	}
	f, err := p.projectCached(ctx, req.Object.ID, req.Basis, false)
	if err != nil {
		return nil, err
	}
	out.AsOf = f.at
	var all []map[string]any
	switch req.Section {
	case "summary":
		item := pick(f.raw, summaryFields)
		item["id"], item["version"] = f.meta.ID, f.meta.Version
		if st, ok := item["stage"].(string); ok && st != "" {
			item["project_stage"] = st
		}
		enrichSummaryFromLots(item, f.raw["lots"])
		members, memErr := p.readProjectMembersIfPresent(ctx, req.Basis, f)
		if memErr != nil {
			return nil, memErr
		}
		if shouldEnrichSummaryFromNoticeRefs(f.raw, item) {
			if err := enrichSummaryFromNoticeRefsWithMembers(item, members); err != nil {
				return nil, err
			}
		}
		if ncnt := summaryNoticeCount(f.raw, members); ncnt > 0 {
			item["notice_count"] = ncnt
		}
		if _, hasAW := item["award_amount"]; !hasAW {
			if candAmt, ok := deriveSummaryCandidateRank1CNY(item, f.raw, members); ok {
				item["candidate_rank1_amount_cny"] = candAmt
			}
		}
		if brief := extractDecisionBrief(f, members); len(brief) > 0 {
			item["decision_brief"] = brief
		}
		sched := extractBidSchedule(f, members)
		if len(sched) > 0 {
			item["bid_schedule"] = sched
		}
		if ddl, docEnd, ok := deriveSummaryDeadlines(item["stage"], sched); ok {
			if ddl != nil {
				item["deadline"] = ddl
			}
			if docEnd != nil {
				item["doc_obtain_end"] = docEnd
			}
		}
		if elig := extractEligibility(f, members); len(elig) > 0 {
			item["eligibility"] = elig
		}
		for _, k := range []string{"buyer", "agency", "project_owner"} {
			cleanOrgDisplayField(item, k)
		}
		all = []map[string]any{item}
	case "bid_schedule":
		members, memErr := p.readProjectMembersIfPresent(ctx, req.Basis, f)
		if memErr != nil {
			return nil, memErr
		}
		all = extractBidSchedule(f, members)
		if len(all) == 0 {
			out.Status, out.ReasonCode = "empty", "no_bid_schedule"
			return out, nil
		}
	case "eligibility":
		members, memErr := p.readProjectMembersIfPresent(ctx, req.Basis, f)
		if memErr != nil {
			return nil, memErr
		}
		all = extractEligibility(f, members)
		if len(all) == 0 {
			out.Status, out.ReasonCode = "empty", "no_eligibility_requirements"
			return out, nil
		}
	case "lots":
		lots, _ := f.raw["lots"].([]any)
		for _, l := range lots {
			lot, ok := l.(map[string]any)
			if !ok {
				return nil, fmt.Errorf("%w：标包", errInvalid)
			}
			if lk, _ := lot["lot_key"].(string); strings.TrimSpace(lk) != "" && isFootnoteLotKey(lk) {
				continue
			}
			if len(req.Categories) > 0 && !slices.ContainsFunc(lotCategories(lot), func(c string) bool { return categoryMatchesAny(c, req.Categories) }) {
				continue
			}
			all = append(all, normalizeLotBidders(lot))
		}
		var members []*fact
		membersLoaded := false
		if len(lots) == 0 {
			var memErr error
			members, memErr = p.readProjectMembersIfPresent(ctx, req.Basis, f)
			if memErr != nil {
				return nil, memErr
			}
			membersLoaded = true
			if synth := synthesizeUnpartitionedLotFromMembers(f.raw, members); synth != nil {
				if len(req.Categories) == 0 || slices.ContainsFunc(lotCategories(synth), func(c string) bool { return categoryMatchesAny(c, req.Categories) }) {
					all = append(all, normalizeLotBidders(synth))
				} else {
					out.Status, out.ReasonCode = "empty", "no_matching_categories"
					return out, nil
				}
			}
		}
		if len(all) == 1 {
			onlyLot := all[0]
			onlyWinners, _ := onlyLot["winners"].([]any)
			onlyCands, _ := onlyLot["candidates"].([]any)
			projStage, _ := f.raw["stage"].(string)
			needWinners := len(onlyWinners) == 0 && (projStage == "awarded" || projStage == "contracted")
			needCands := len(onlyWinners) == 0 && len(onlyCands) == 0 && (projStage == "candidate_published" || projStage == "awarded" || projStage == "contracted")
			needName := extractLotNameText(onlyLot["name"]) == ""
			if needWinners || needCands || needName {
				if !membersLoaded {
					var memErr error
					members, memErr = p.readProjectMembersIfPresent(ctx, req.Basis, f)
					if memErr != nil {
						return nil, memErr
					}
					membersLoaded = true
				}
				if synth := synthesizeUnpartitionedLotFromMembers(f.raw, members); synth != nil {
					normSynth := normalizeLotBidders(synth)
					if needWinners {
						if sw, _ := normSynth["winners"].([]any); len(sw) > 0 {
							all[0]["winners"] = sw
						}
						if sa, hasSA := normSynth["award_amount"]; hasSA {
							if _, hasA := all[0]["award_amount"]; !hasA {
								all[0]["award_amount"] = sa
							}
						}
					}
					if needCands {
						if sc, _ := normSynth["candidates"].([]any); len(sc) > 0 {
							all[0]["candidates"] = sc
						}
					}
					if needName {
						if sn, ok := normSynth["name"]; ok && extractLotNameText(sn) != "" {
							all[0]["name"] = sn
						}
					}
					for _, fillKey := range []string{"items", "budget", "max_price", "deadlines"} {
						if _, hasKey := all[0][fillKey]; !hasKey {
							if fv, ok := normSynth[fillKey]; ok && fv != nil {
								all[0][fillKey] = fv
							}
						}
					}
				}
			}
		}
		isSingleLot := len(all) == 1
		for idx, lot := range all {
			all[idx] = attachLotBrands(lot, f.raw, members, isSingleLot)
		}
		if len(all) == 0 {
			out.Status, out.ReasonCode = "empty", "no_confirmed_lots"
			if len(lots) > 0 && len(req.Categories) > 0 {
				out.ReasonCode = "no_matching_categories"
			}
			return out, nil
		}
	case "notice_timeline":
		return p.timeline(ctx, req, f, out)
	default:
		return nil, fmt.Errorf("dataplane：采购项目没有分区 %q", req.Section)
	}
	items, next, err := page(all, req.Cursor, req.Limit)
	if err != nil {
		return nil, err
	}
	out.Status, out.Items, out.NextCursor = "ok", items, next
	return out, nil
}

func sumSameCurrencyMoney(items []map[string]any) (map[string]any, bool) {
	if len(items) == 0 {
		return nil, false
	}
	if len(items) == 1 {
		return items[0], true
	}
	sum := new(big.Rat)
	var currency string
	maxScale := 0
	for _, m := range items {
		cur, _ := m["currency"].(string)
		cur = strings.TrimSpace(cur)
		if cur == "" {
			return nil, false
		}
		if currency == "" {
			currency = cur
		} else if cur != currency {
			return nil, false
		}
		rawVal, _ := m["value"].(string)
		valStr := strings.TrimSpace(rawVal)
		if valStr == "" {
			return nil, false
		}
		r, ok := new(big.Rat).SetString(valStr)
		if !ok {
			return nil, false
		}
		if dot := strings.IndexByte(valStr, '.'); dot >= 0 {
			if sc := len(valStr) - dot - 1; sc > maxScale {
				maxScale = sc
			}
		}
		sum.Add(sum, r)
	}
	formatted := sum.FloatString(maxScale)
	if maxScale > 0 && strings.ContainsRune(formatted, '.') {
		formatted = strings.TrimRight(strings.TrimRight(formatted, "0"), ".")
	}
	return map[string]any{
		"value":    formatted,
		"currency": currency,
	}, true
}

var (
	dpSMENegatedMarkers = []string{
		"非专门面向", "不属于专门面向", "不专门面向", "不是专门面向", "未专门面向",
		"非面向中小企业", "不面向中小企业", "不适用", "不宜专门面向", "不适宜专门面向",
		"是否专门面向中小企业：否", "是否专门面向中小企业:否", "专门面向中小企业：否", "专门面向中小企业:否",
		"是否专门面向中小企业采购：否", "是否专门面向中小企业采购:否", "专门面向中小企业采购：否", "专门面向中小企业采购:否",
		"是否专门面向中小企业采购项目：否", "是否专门面向中小企业采购项目:否",
	}
	dpJunkLotNamePrefixRe   = regexp.MustCompile(`^[□■☑✓√¨£￡]`)
	dpJunkLotNameClauseRe   = regexp.MustCompile(`^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)`)
	dpSMENonReservedMarkers = []string{
		"预留采购份额或价格折扣", "或价格折扣", "价格评审优惠", "评审价格扣除", "享受价格扣除",
	}
	dpSMEHasCheckedRe      = regexp.MustCompile(`[■☑✓√þ]|(?:^|[\s：:，,])R(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利)`)
	dpSMEHasUncheckedRe    = regexp.MustCompile(`[□¨£￡]`)
	dpSMEUncheckedClauseRe = regexp.MustCompile(`[□¨£￡]\s*[^■☑✓√þ□¨£￡。；;，,\n]+`)
	dpSMEStandaloneRRe     = regexp.MustCompile(`(^|[\s：:，,])R((?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))`)
	dpSMESpaceRe           = regexp.MustCompile(`\s+`)
	dpSMETitleSuffixRe     = regexp.MustCompile(`(?:项目|公告|公示)[。；，,！!]*$`)
	dpSMEPolicyCueRe       = regexp.MustCompile(`专门面向|预留|价格扣除|价格评审|评审优惠|监狱企业|残疾人福利|政策|扶持|中小企业声明函`)
	dpSMEReservedPosRe     = regexp.MustCompile(`专门面向|预留|仅限.{0,6}(?:中小|小微|小型|微型)|仅面向.{0,6}(?:中小|小微|小型|微型)`)
	dpOEMAuthReqPosRe      = regexp.MustCompile(`(?:原厂|制造商|生产厂家|生产厂商|生产企业|品牌|产品|代理商|经销|总代理|厂商)\s*(?:项目)?(?:专项)?(?:授权|售后服务承诺)|授权书|授权函|售后服务承诺函`)
	dpOEMAuthReqNegRe      = regexp.MustCompile(`无需提供|不要求提供|不得要求提供|不须提供|无需原厂授权`)
	eligConsortiumRuleCueRe = regexp.MustCompile(`不得|须|应当|要求|不超过|协议|具备|资质|接受联合体|不接受|联合体投标`)
	eligOrgRosterRe         = regexp.MustCompile(`(?:牵头人|联合体成员|成员单位|中标人|中标单位|中标供应商)[：:]|(?:有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|事务所)`)
	dpRebidTitleRe          = regexp.MustCompile(`二次|三次|第[二三四五2-9]次|重新招标|重招|再次`)
	emptyEligibilityStubRe  = regexp.MustCompile(`^(?:[（(]\s*\d+\s*[）)]\s*)?[^：:\n]{1,24}[：:]\s*[/／;；。、,，\-—_无暂无略详见附件\s]*$`)
	emptyEligibilityPuncRe  = regexp.MustCompile(`^[/／;；。、,，\-—_无暂无略\s]*$`)
	dpMedicalCategorySet = map[string]bool{
		"medical_equipment":   true,
		"medical_consumables": true,
	}
	dpBranchOrgSuffixRe = regexp.MustCompile(`(公司|集团|院|所)(?:[（(]?[\p{Han}A-Za-z0-9]{1,10}[）)]?)?(?:分公司|办事处|营业部|代表处)$`)
	tlTitleStripRe      = regexp.MustCompile(`[\s\p{P}\p{S}]+`)
	footnoteLotPrefixRe = regexp.MustCompile(`^(?:(?:注|备注|附注|说明|特别说明|温馨提示|提示|友情提示|注\s*[一二三四五六七八九十\d])\s*[：:、.．,，]|[*※★●▲]\s*(?:注|说明|备注|上述|以上|本表))`)
	footnoteLotBodyRe   = regexp.MustCompile(`上述.{0,24}预估量|仅供参考|以实际.{0,12}为准`)
	footnoteLotPunctRe  = regexp.MustCompile(`[，,。；;]`)
)

func isFootnoteLotKey(raw string) bool {
	s := strings.Join(strings.Fields(raw), " ")
	if s == "" {
		return true
	}
	if footnoteLotPrefixRe.MatchString(s) || footnoteLotBodyRe.MatchString(s) {
		return true
	}
	return len([]rune(s)) > 40 && footnoteLotPunctRe.MatchString(s)
}

func isDisqualificationReasonText(raw string) bool {
	return canon.IsDisqualificationReasonText(raw)
}

func ownerBrandsExactOrBranchFromMap(org map[string]any, allowBranchStrip bool) []string {
	if org == nil {
		return nil
	}
	raw, _ := org["name_raw"].(string)
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil
	}
	cands := []string{raw}
	if cleaned := strings.TrimSpace(canon.CleanOrgName(raw)); cleaned != "" && !slices.Contains(cands, cleaned) {
		cands = append(cands, cleaned)
	}
	if allowBranchStrip {
		for _, base := range append([]string(nil), cands...) {
			stripped := strings.TrimSpace(dpBranchOrgSuffixRe.ReplaceAllString(base, "${1}"))
			if stripped != "" && !slices.Contains(cands, stripped) {
				cands = append(cands, stripped)
			}
		}
	}
	var out []string
	for _, c := range cands {
		for _, ob := range canon.OwnerBrandsForOrg(c) {
			if ob != "" && !slices.Contains(out, ob) {
				out = append(out, ob)
			}
		}
	}
	return out
}

func timelineNoticeDay(raw map[string]any, field string) string {
	obj, _ := raw[field].(map[string]any)
	val, _ := obj["value"].(string)
	val = strings.TrimSpace(val)
	if len(val) < 10 {
		return ""
	}
	day := val[:10]
	if _, err := time.Parse("2006-01-02", day); err != nil {
		return ""
	}
	return day
}

func timelineExplicitLotSig(raw map[string]any) string {
	lots, _ := raw["lots"].([]any)
	if len(lots) == 0 {
		return ""
	}
	var keys []string
	seen := map[string]bool{}
	for _, lr := range lots {
		lm, _ := lr.(map[string]any)
		if lm == nil {
			continue
		}
		lk := stripLotKeyPrefix(fmt.Sprint(lm["lot_key"]))
		if lk == "" || lk == "<nil>" || lk == "1" || lk == "default" || lk == "unpartitioned" {
			if len(lots) < 2 {
				continue
			}
			if lk == "" || lk == "<nil>" {
				lk = "1"
			}
		}
		if !seen[lk] {
			seen[lk] = true
			keys = append(keys, lk)
		}
	}
	if len(keys) == 0 {
		return ""
	}
	sort.Strings(keys)
	return strings.Join(keys, ",")
}

func factPublicSourceID(n *fact) string {
	if n == nil || n.raw == nil {
		return ""
	}
	if src, _ := n.raw["source_id"].(string); strings.TrimSpace(src) != "" {
		return strings.TrimSpace(src)
	}
	switch tags := n.raw["rights_tags"].(type) {
	case []any:
		for _, t := range tags {
			if s, ok := t.(string); ok && strings.HasPrefix(s, "public:") {
				return strings.TrimPrefix(s, "public:")
			}
		}
	case []string:
		for _, s := range tags {
			if strings.HasPrefix(s, "public:") {
				return strings.TrimPrefix(s, "public:")
			}
		}
	}
	return ""
}

func timelineDedupKey(n *fact) (string, bool) {
	if n == nil || n.raw == nil {
		return "", false
	}
	nt, _ := n.raw["notice_type"].(string)
	nt = strings.TrimSpace(nt)
	if nt == "" {
		return "", false
	}
	titleObj, _ := n.raw["title"].(map[string]any)
	titleVal, _ := titleObj["value"].(string)
	normTitle := strings.ToLower(tlTitleStripRe.ReplaceAllString(canon.ToHalfwidthASCII(strings.TrimSpace(titleVal)), ""))
	if len([]rune(normTitle)) < 6 {
		return "", false
	}
	lotSig := timelineExplicitLotSig(n.raw)
	if pubDay := timelineNoticeDay(n.raw, "published_at"); pubDay != "" {
		return nt + "|" + normTitle + "|" + pubDay + "|" + lotSig, true
	}
	src := factPublicSourceID(n)
	if obsDay := timelineNoticeDay(n.raw, "observed_at"); src != "" && obsDay != "" {
		return nt + "|src:" + src + "|" + normTitle + "|" + obsDay + "|" + lotSig, true
	}
	return "", false
}

func mapLotItemsToAwardedItems(rawItems any) []any {
	items, _ := rawItems.([]any)
	if len(items) == 0 {
		return nil
	}
	var out []any
	for _, itRaw := range items {
		it, ok := itRaw.(map[string]any)
		if !ok {
			continue
		}
		nameObj, okN := it["name"].(map[string]any)
		if !okN {
			continue
		}
		ai := map[string]any{"name": nameObj}
		if sp, ok := it["spec"].(map[string]any); ok {
			ai["spec"] = sp
		}
		if br, ok := it["brand"].(map[string]any); ok {
			ai["brand"] = br
		} else if brReq, ok := it["brand_required"].(map[string]any); ok {
			ai["brand"] = brReq
		}
		if md, ok := it["model"].(map[string]any); ok {
			ai["model"] = md
		} else if mdReq, ok := it["model_required"].(map[string]any); ok {
			ai["model"] = mdReq
		}
		if q, ok := it["quantity"].(map[string]any); ok {
			ai["quantity"] = q
		}
		if up, okUP := it["unit_price"].(map[string]any); okUP {
			if upu, okUPU := it["unit_price_unit"].(map[string]any); okUPU {
				ai["unit_price"] = up
				ai["unit_price_unit"] = upu
			}
		}
		out = append(out, ai)
	}
	return out
}

func isTenderStageNoticeType(nt string) bool {
	switch nt {
	case "tender", "prequalification", "inquiry", "consultation", "negotiation", "single_source", "framework", "price_limit":
		return true
	default:
		return false
	}
}

func isActiveReopenNoticeType(nt string) bool {
	if isTenderStageNoticeType(nt) {
		return true
	}
	switch nt {
	case "amendment", "clarification", "candidate":
		return true
	default:
		return false
	}
}

func isEmptyEligibilityStub(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || len([]rune(trimmed)) <= 1 {
		return true
	}
	return emptyEligibilityPuncRe.MatchString(trimmed) || emptyEligibilityStubRe.MatchString(trimmed)
}

func extractLotNameText(v any) string {
	switch tv := v.(type) {
	case map[string]any:
		s, _ := tv["value"].(string)
		return strings.TrimSpace(s)
	case string:
		return strings.TrimSpace(tv)
	default:
		return ""
	}
}

func stripLotKeyPrefix(k string) string {
	trimmed := strings.ToLower(strings.TrimSpace(k))
	for _, pref := range []string{"seg:", "lot:", "phase:"} {
		trimmed = strings.TrimPrefix(trimmed, pref)
	}
	if trimmed != "" {
		allDigits := true
		for _, r := range trimmed {
			if r < '0' || r > '9' {
				allDigits = false
				break
			}
		}
		if allDigits {
			if n, err := strconv.Atoi(trimmed); err == nil {
				return strconv.Itoa(n)
			}
		}
	}
	return trimmed
}

func canonicalLotKeyForProject(rawKey string, ppLots []any) string {
	trimmed := strings.TrimSpace(rawKey)
	if trimmed != "" && isFootnoteLotKey(trimmed) {
		return ""
	}
	if len(ppLots) == 1 {
		if onlyLot, ok := ppLots[0].(map[string]any); ok {
			soleKey, _ := onlyLot["lot_key"].(string)
			soleKey = strings.TrimSpace(soleKey)
			if soleKey != "" {
				low := strings.ToLower(trimmed)
				if trimmed == "" || low == "1" || low == "01" || low == "default" || low == "unpartitioned" || trimmed == "默认" {
					return soleKey
				}
				if stripLotKeyPrefix(trimmed) == stripLotKeyPrefix(soleKey) {
					return soleKey
				}
			}
		}
	}
	if len(ppLots) >= 2 && trimmed != "" {
		stripped := stripLotKeyPrefix(trimmed)
		matchedKey := ""
		matchedCount := 0
		for _, lr := range ppLots {
			lm, ok := lr.(map[string]any)
			if !ok {
				continue
			}
			lk, _ := lm["lot_key"].(string)
			lk = strings.TrimSpace(lk)
			if lk == "" {
				continue
			}
			if lk == trimmed {
				return lk
			}
			if stripped != "" && stripLotKeyPrefix(lk) == stripped {
				matchedKey = lk
				matchedCount++
			}
		}
		if matchedCount == 1 {
			return matchedKey
		}
	}
	return trimmed
}

func effectiveMemberTime(m *fact) (time.Time, bool) {
	if m == nil {
		return time.Time{}, false
	}
	obs, hasObs := parseGatewayInstant(m.raw["observed_at"])
	if !hasObs && !m.at.IsZero() {
		obs, hasObs = m.at, true
	}
	pub, hasPub := parseGatewayInstant(m.raw["published_at"])
	if hasPub && !pub.Before(gatewayMinValidPublishedAt) {
		if !hasObs || !pub.After(obs.Add(24*time.Hour)) {
			return pub.UTC(), true
		}
	}
	if hasObs {
		return obs.UTC(), true
	}
	return time.Time{}, false
}

func splitMembersIntoRounds(members []*fact) [][]*fact {
	var valid []*fact
	for _, m := range members {
		if m != nil {
			valid = append(valid, m)
		}
	}
	if len(valid) == 0 {
		return nil
	}
	if len(valid) == 1 {
		return [][]*fact{valid}
	}
	chron := slices.Clone(valid)
	sort.SliceStable(chron, func(i, j int) bool {
		ti, oki := effectiveMemberTime(chron[i])
		tj, okj := effectiveMemberTime(chron[j])
		if oki != okj {
			return oki
		}
		if oki && !ti.Equal(tj) {
			return ti.Before(tj)
		}
		return chron[i].meta.ID < chron[j].meta.ID
	})
	var rounds [][]*fact
	roundStart := 0
	lastTermIdx := -1
	var lastTermDt time.Time
	hasLastTermDt := false
	var lastTermObs time.Time
	hasLastTermObs := false
	var lastTenderDt time.Time
	hasLastTenderDt := false
	lastTenderTitle := ""
	lastTenderIsRebid := false
	for idx, m := range chron {
		nt, _ := m.raw["notice_type"].(string)
		mdt, hasMdt := effectiveMemberTime(m)
		title := extractLotNameText(m.raw["title"])
		isRebid := dpRebidTitleRe.MatchString(title)
		if (nt == "termination" || nt == "failure") && hasMdt {
			lastTermIdx = idx
			lastTermDt = mdt
			hasLastTermDt = true
			lastTermObs, hasLastTermObs = parseGatewayInstant(m.raw["observed_at"])
			continue
		}
		if lastTermIdx >= 0 && hasLastTermDt && isActiveReopenNoticeType(nt) && hasMdt {
			mObs, hasMObs := parseGatewayInstant(m.raw["observed_at"])
			sameDayRebid := isRebid && mdt.Format("2006-01-02") == lastTermDt.Format("2006-01-02") &&
				!(mdt.Equal(lastTermDt) && hasMObs && hasLastTermObs && mObs.Before(lastTermObs))
			if mdt.After(lastTermDt) || sameDayRebid {
				if lastTermIdx+1 > roundStart {
					rounds = append(rounds, chron[roundStart:lastTermIdx+1])
				}
				roundStart = lastTermIdx + 1
				lastTermIdx = -1
				hasLastTermDt = false
				hasLastTermObs = false
				hasLastTenderDt = false
				lastTenderTitle = ""
				lastTenderIsRebid = false
				if isTenderStageNoticeType(nt) {
					lastTenderDt = mdt
					hasLastTenderDt = true
					lastTenderTitle = title
					lastTenderIsRebid = isRebid
				}
				continue
			}
		}
		if isTenderStageNoticeType(nt) && hasMdt {
			if hasLastTenderDt && isRebid && mdt.After(lastTenderDt) && (!lastTenderIsRebid || title != lastTenderTitle) {
				if idx > roundStart {
					rounds = append(rounds, chron[roundStart:idx])
				}
				roundStart = idx
				lastTermIdx = -1
				hasLastTermDt = false
				hasLastTermObs = false
			}
			lastTenderDt = mdt
			hasLastTenderDt = true
			lastTenderTitle = title
			lastTenderIsRebid = isRebid
		}
	}
	if roundStart < len(chron) {
		rounds = append(rounds, chron[roundStart:])
	}
	return rounds
}

func activeRoundMembers(members []*fact) []*fact {
	rounds := splitMembersIntoRounds(members)
	if len(rounds) == 0 {
		return nil
	}
	return rounds[len(rounds)-1]
}

func noticeRoundMembers(targetID string, members []*fact) []*fact {
	rounds := splitMembersIntoRounds(members)
	if len(rounds) == 0 {
		return nil
	}
	for _, r := range rounds {
		for _, m := range r {
			if m != nil && m.meta.ID == targetID {
				return r
			}
		}
	}
	return rounds[len(rounds)-1]
}

func resolveAmendsNoticeIDs(targetID string, targetRaw map[string]any, roundMembers []*fact, fallbackPriorIDs []string) []string {
	nt, _ := targetRaw["notice_type"].(string)
	if nt != "amendment" && nt != "clarification" {
		return nil
	}
	if am, ok := targetRaw["amendment"].(map[string]any); ok {
		if existing, okE := am["amends_notice_ids"].([]any); okE && len(existing) > 0 {
			return nil
		}
	}
	var tenderIDs []string
	var amendIDs []string
	for _, m := range roundMembers {
		if m == nil {
			continue
		}
		if m.meta.ID == targetID {
			break
		}
		mnt, _ := m.raw["notice_type"].(string)
		if isTenderStageNoticeType(mnt) {
			tenderIDs = append(tenderIDs, m.meta.ID)
		} else if mnt == "amendment" || mnt == "clarification" {
			amendIDs = append(amendIDs, m.meta.ID)
		}
	}
	if len(tenderIDs) > 0 {
		return tenderIDs
	}
	if len(amendIDs) > 0 {
		return amendIDs
	}
	if len(fallbackPriorIDs) > 0 {
		return slices.Clone(fallbackPriorIDs)
	}
	return nil
}

func overlayAmendsNoticeIDs(rawAmd any, resolved []string) map[string]any {
	out := map[string]any{}
	if existing, ok := rawAmd.(map[string]any); ok {
		for k, v := range existing {
			out[k] = v
		}
	}
	ids := make([]any, 0, len(resolved))
	for _, id := range resolved {
		if strings.TrimSpace(id) != "" {
			ids = append(ids, id)
		}
	}
	out["amends_notice_ids"] = ids
	return out
}

func resolveAmendsNoticeIDsFromProject(ctx context.Context, p PublicData, b api.Basis, noticeID string, notice map[string]any, projID string) []string {
	if am, ok := notice["amendment"].(map[string]any); ok {
		if existing, okE := am["amends_notice_ids"].([]any); okE && len(existing) > 0 {
			return nil
		}
	}
	pf, err := p.project(ctx, projID, b)
	if err != nil {
		return nil
	}
	members, err := p.readProjectMembersIfPresent(ctx, b, pf)
	if err != nil || len(members) == 0 {
		return nil
	}
	round := noticeRoundMembers(noticeID, members)
	return resolveAmendsNoticeIDs(noticeID, notice, round, nil)
}

func deriveSummaryDeadlines(stageAny any, sched []map[string]any) (any, any, bool) {
	if len(sched) == 0 {
		return nil, nil, false
	}
	st, _ := stageAny.(string)
	switch st {
	case "awarded", "contracted", "accepted", "acceptance_failed", "partially_accepted", "terminated", "failed", "candidate_published":
		return nil, nil, false
	}
	var bidSub, docEnd any
	for _, row := range sched {
		typ, _ := row["type"].(string)
		if typ == "bid_submission" && bidSub == nil {
			bidSub = row["at"]
		} else if typ == "doc_obtain_end" && docEnd == nil {
			docEnd = row["at"]
		}
		if bidSub != nil && docEnd != nil {
			break
		}
	}
	return bidSub, docEnd, bidSub != nil || docEnd != nil
}

func isMedicalContext(lot map[string]any, ppRaw map[string]any, lotName, projTitle string) bool {
	for _, src := range []any{lot["subject_categories"], ppRaw["subject_categories"]} {
		cats, _ := src.([]any)
		for _, c := range cats {
			cm, _ := c.(map[string]any)
			catObj, _ := cm["category"].(map[string]any)
			code, _ := catObj["code"].(string)
			if dpMedicalCategorySet[code] {
				return true
			}
		}
	}
	return strings.Contains(lotName, "医") || strings.Contains(lotName, "彩超") || strings.Contains(lotName, "CT") ||
		strings.Contains(projTitle, "医院") || strings.Contains(projTitle, "医疗") || strings.Contains(projTitle, "卫健")
}

func attachLotBrands(lot map[string]any, ppRaw map[string]any, members []*fact, isSingleLot bool) map[string]any {
	if existing, ok := lot["brands"].([]any); ok && len(existing) > 0 {
		return lot
	}
	if existingStr, ok := lot["brands"].([]string); ok && len(existingStr) > 0 {
		return lot
	}
	lotName := extractLotNameText(lot["name"])
	projTitle := extractLotNameText(ppRaw["title"])
	isMedical := isMedicalContext(lot, ppRaw, lotName, projTitle)
	seen := map[string]bool{}
	var brands []string
	addBrand := func(raw string, strongOnly bool) {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			return
		}
		if !strongOnly {
			if norm := canon.NormalizeBrandWithContext(trimmed, isMedical); norm != "" && !canon.IsJunkBrand(norm, isMedical) {
				if !seen[norm] {
					seen[norm] = true
					brands = append(brands, norm)
				}
			}
		}
		for _, extracted := range canon.ExtractBrandsFromText(trimmed, strongOnly, isMedical) {
			if extracted != "" && !seen[extracted] {
				seen[extracted] = true
				brands = append(brands, extracted)
			}
		}
	}
	if items, ok := lot["items"].([]any); ok {
		for _, itRaw := range items {
			it, okIt := itRaw.(map[string]any)
			if !okIt {
				continue
			}
			if br := extractLotNameText(it["brand_required"]); br != "" {
				addBrand(br, false)
			}
			if nm := extractLotNameText(it["name"]); nm != "" {
				addBrand(nm, true)
			}
			if sp := extractLotNameText(it["spec"]); sp != "" {
				addBrand(sp, true)
			}
		}
	}
	for _, listKey := range []string{"winners", "candidates"} {
		rows, _ := lot[listKey].([]any)
		for _, rowRaw := range rows {
			rm, okR := rowRaw.(map[string]any)
			if !okR {
				continue
			}
			ai, _ := rm["awarded_items"].([]any)
			for _, itRaw := range ai {
				it, okIt := itRaw.(map[string]any)
				if !okIt {
					continue
				}
				if b := extractLotNameText(it["brand"]); b != "" {
					addBrand(b, false)
				}
				if nm := extractLotNameText(it["name"]); nm != "" {
					addBrand(nm, true)
				}
				if md := extractLotNameText(it["model"]); md != "" {
					addBrand(md, true)
				}
			}
			if listKey == "winners" {
				if bidder, _ := rm["bidder"].(map[string]any); bidder != nil {
					for _, ob := range ownerBrandsExactOrBranchFromMap(bidder, false) {
						if !seen[ob] {
							seen[ob] = true
							brands = append(brands, ob)
						}
					}
				}
			}
		}
	}
	if sss, _ := ppRaw["single_source_supplier"].(map[string]any); sss != nil {
		for _, ob := range ownerBrandsExactOrBranchFromMap(sss, true) {
			if !seen[ob] {
				seen[ob] = true
				brands = append(brands, ob)
			}
		}
	}
	if lotName != "" {
		addBrand(lotName, true)
	}
	if isSingleLot {
		if projTitle != "" {
			addBrand(projTitle, true)
		}
		for _, m := range activeRoundMembers(members) {
			if m != nil {
				addBrand(extractLotNameText(m.raw["title"]), true)
				if sss, _ := m.raw["single_source_supplier"].(map[string]any); sss != nil {
					for _, ob := range ownerBrandsExactOrBranchFromMap(sss, true) {
						if !seen[ob] {
							seen[ob] = true
							brands = append(brands, ob)
						}
					}
				}
				if ctr, _ := m.raw["contract"].(map[string]any); ctr != nil {
					if sup, _ := ctr["supplier"].(map[string]any); sup != nil {
						for _, ob := range ownerBrandsExactOrBranchFromMap(sup, false) {
							if !seen[ob] {
								seen[ob] = true
								brands = append(brands, ob)
							}
						}
					}
				}
				if mlots, _ := m.raw["lots"].([]any); len(mlots) <= 1 {
					for _, mlr := range mlots {
						mlm, _ := mlr.(map[string]any)
						if mlm == nil {
							continue
						}
						if brs, _ := mlm["bid_results"].([]any); len(brs) > 0 {
							for _, brRaw := range brs {
								br, _ := brRaw.(map[string]any)
								if br == nil {
									continue
								}
								stage, _ := br["stage"].(string)
								isW, hasW := br["is_winner"].(bool)
								if stage == "award" && (!hasW || isW) {
									if bidder, _ := br["bidder"].(map[string]any); bidder != nil {
										for _, ob := range ownerBrandsExactOrBranchFromMap(bidder, false) {
											if !seen[ob] {
												seen[ob] = true
												brands = append(brands, ob)
											}
										}
									}
								}
							}
						}
					}
				}
			}
		}
	}
	if len(brands) == 0 {
		return lot
	}
	out := make(map[string]any, len(lot)+1)
	for k, v := range lot {
		out[k] = v
	}
	out["brands"] = brands
	return out
}

func isWinningConsortiumRoster(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	return eligOrgRosterRe.MatchString(trimmed) && !eligConsortiumRuleCueRe.MatchString(trimmed)
}

func isForwardScheduleDeadline(dtype string) bool {
	switch dtype {
	case "bid_submission", "bid_opening", "doc_obtain_end", "doc_obtain_start",
		"registration_end", "clarification_end", "bid_bond_end", "doc_sale_end", "doc_sale_start":
		return true
	default:
		return false
	}
}

func scrubAwardedItemJunkBrands(raw any) ([]any, bool) {
	items, ok := raw.([]any)
	if !ok || len(items) == 0 {
		return nil, false
	}
	changed := false
	out := make([]any, 0, len(items))
	for _, itRaw := range items {
		it, ok := itRaw.(map[string]any)
		if !ok {
			out = append(out, itRaw)
			continue
		}
		bObj := it["brand"]
		var bVal string
		switch bv := bObj.(type) {
		case map[string]any:
			bVal, _ = bv["value"].(string)
		case string:
			bVal = bv
		}
		if bObj != nil && canon.IsJunkBrand(bVal, false) {
			cloned := make(map[string]any, len(it))
			for k, v := range it {
				if k != "brand" {
					cloned[k] = v
				}
			}
			out = append(out, cloned)
			changed = true
		} else {
			out = append(out, it)
		}
	}
	return out, changed
}

func splitConsortiumOrgNames(raw string) []string {
	return canon.SplitConsortiumOrgs(raw)
}

func cloneBidderWithCleanedName(src map[string]any, cleanName string, stripOrgID bool) map[string]any {
	cloned := make(map[string]any, len(src)+1)
	for k, v := range src {
		if stripOrgID && k == "org_id" {
			continue
		}
		cloned[k] = v
	}
	cloned["name_raw"] = cleanName
	return cloned
}

// normalizeBidRow normalizes a bid_result into a single consortium row so lead price/rank is never duplicated across members.
func normalizeBidRow(entry map[string]any) (string, map[string]any, bool) {
	bidder, _ := entry["bidder"].(map[string]any)
	nameRaw, _ := bidder["name_raw"].(string)
	trimmed := strings.TrimSpace(nameRaw)

	rawMembers, _ := entry["consortium_members"].([]any)
	var memberItems []map[string]any
	var firstMemberName string
	for _, rm := range rawMembers {
		mm, ok := rm.(map[string]any)
		if !ok {
			continue
		}
		mn, _ := mm["name_raw"].(string)
		if strings.TrimSpace(mn) == "" {
			continue
		}
		splitNames := splitConsortiumOrgNames(mn)
		if len(splitNames) == 0 {
			if c := canon.CleanOrgName(mn); c != "" {
				splitNames = []string{c}
			}
		}
		multi := len(splitNames) > 1
		for _, sn := range splitNames {
			if sn == "" {
				continue
			}
			if firstMemberName == "" {
				firstMemberName = sn
			}
			memberItems = append(memberItems, cloneBidderWithCleanedName(mm, sn, multi))
		}
	}

	var leadName string
	var leadBidder map[string]any
	var extraMembers []map[string]any
	if trimmed != "" {
		names := splitConsortiumOrgNames(trimmed)
		if len(names) == 0 {
			if c := canon.CleanOrgName(trimmed); c != "" {
				names = []string{c}
			}
		}
		useMemberLead := false
		if len(names) == 1 && len(memberItems) > 0 {
			cand := names[0]
			if cand == "" || (cand == trimmed && (strings.Contains(trimmed, "联合体") || (firstMemberName != "" && trimmed != firstMemberName && strings.Contains(trimmed, firstMemberName)))) {
				useMemberLead = true
			}
		}
		if useMemberLead {
			leadName = firstMemberName
			leadBidder = memberItems[0]
			memberItems = memberItems[1:]
		} else {
			leadName = names[0]
			multi := len(names) > 1
			leadBidder = cloneBidderWithCleanedName(bidder, leadName, multi)
			for _, extra := range names[1:] {
				if extra != "" {
					extraMembers = append(extraMembers, cloneBidderWithCleanedName(bidder, extra, true))
				}
			}
		}
	} else if len(memberItems) > 0 {
		leadName = firstMemberName
		leadBidder = memberItems[0]
		memberItems = memberItems[1:]
	}

	if leadName == "" {
		return "", entry, false
	}

	seenMembers := map[string]bool{leadName: true}
	var cleanMembers []any
	for _, mm := range append(extraMembers, memberItems...) {
		mn, _ := mm["name_raw"].(string)
		if mn == "" || seenMembers[mn] {
			continue
		}
		seenMembers[mn] = true
		cleanMembers = append(cleanMembers, mm)
	}

	cloned := make(map[string]any, len(entry)+1)
	for k, v := range entry {
		cloned[k] = v
	}
	cloned["bidder"] = leadBidder
	if len(cleanMembers) > 0 {
		cloned["consortium_members"] = cleanMembers
	} else {
		delete(cloned, "consortium_members")
	}
	if cleanedItems, changed := scrubAwardedItemJunkBrands(entry["awarded_items"]); changed {
		if len(cleanedItems) > 0 {
			cloned["awarded_items"] = cleanedItems
		} else {
			delete(cloned, "awarded_items")
		}
	}
	return leadName, cloned, true
}

func candidateDedupSuffix(entry map[string]any) string {
	var rankStr string
	switch r := entry["rank"].(type) {
	case float64:
		rankStr = strconv.FormatInt(int64(r), 10)
	case int:
		rankStr = strconv.Itoa(r)
	case int64:
		rankStr = strconv.FormatInt(r, 10)
	case json.Number:
		rankStr = r.String()
	}
	var priceVal string
	if pr, ok := entry["price"].(map[string]any); ok {
		if v, ok := pr["value"].(string); ok {
			priceVal = strings.TrimSpace(v)
		}
	}
	return rankStr + "\x00" + priceVal
}

func usableTotalPrice(entry map[string]any) (map[string]any, bool) {
	pk, _ := entry["price_kind"].(string)
	if pk != "" && pk != "total" {
		return nil, false
	}
	pr, ok := entry["price"].(map[string]any)
	if !ok {
		return nil, false
	}
	val, _ := pr["value"].(string)
	if strings.TrimSpace(val) == "" {
		return nil, false
	}
	return pr, true
}

func expandNonConsortiumMultiWinners(entry map[string]any) ([]map[string]any, bool) {
	bidder, _ := entry["bidder"].(map[string]any)
	nameRaw, _ := bidder["name_raw"].(string)
	trimmed := strings.TrimSpace(nameRaw)
	rawMembers, _ := entry["consortium_members"].([]any)
	if len(rawMembers) > 0 || trimmed == "" || canon.HasExplicitConsortiumCue(trimmed) {
		return nil, false
	}
	names := splitConsortiumOrgNames(trimmed)
	if len(names) <= 1 {
		return nil, false
	}
	var out []map[string]any
	for _, name := range names {
		if name == "" {
			continue
		}
		cloned := make(map[string]any, len(entry))
		for k, v := range entry {
			if k == "consortium_members" || k == "price" || k == "price_kind" || k == "price_kind_prov" {
				continue
			}
			cloned[k] = v
		}
		cloned["bidder"] = cloneBidderWithCleanedName(bidder, name, true)
		out = append(out, cloned)
	}
	return out, len(out) > 0
}

func mergeBidRowMissingFields(prev, normalized map[string]any, leadName string, sumTotalPrices bool) (map[string]any, bool) {
	cloned := make(map[string]any, len(prev))
	for k, v := range prev {
		cloned[k] = v
	}
	changed := false
	if newPrice, okNew := usableTotalPrice(normalized); okNew {
		if oldPrice, okOld := usableTotalPrice(prev); okOld {
			if sumTotalPrices {
				if summed, okSum := sumSameCurrencyMoney([]map[string]any{oldPrice, newPrice}); okSum {
					cloned["price"] = summed
					changed = true
				}
			}
		} else if _, hasAny := prev["price"]; !hasAny {
			cloned["price"] = newPrice
			if pk, okPK := normalized["price_kind"].(string); okPK && pk != "" {
				if pkp, hasPKP := normalized["price_kind_prov"].(map[string]any); hasPKP {
					cloned["price_kind"] = pk
					cloned["price_kind_prov"] = pkp
				}
			}
			changed = true
		}
	}
	if prevAI, _ := prev["awarded_items"].([]any); len(prevAI) == 0 {
		if newAI, ok := normalized["awarded_items"].([]any); ok && len(newAI) > 0 {
			cloned["awarded_items"] = newAI
			changed = true
		}
	}
	if mergedMembers, added := mergeNormalizedConsortiumMembers(leadName, prev["consortium_members"], normalized["consortium_members"]); added {
		cloned["consortium_members"] = mergedMembers
		changed = true
	}
	return cloned, changed
}

func appendExpandedBidders(dst []any, seen map[string]bool, rawEntries []any, keyByRankPrice bool) []any {
	idxByKey := map[string]int{}
	for idx, existingRaw := range dst {
		if ex, ok := existingRaw.(map[string]any); ok {
			if ln, normEx, hasN := normalizeBidRow(ex); hasN {
				k := ln
				if keyByRankPrice {
					k += "\x00" + candidateDedupSuffix(normEx)
				}
				if _, exists := idxByKey[k]; !exists {
					idxByKey[k] = idx
				}
			}
		}
	}
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if !keyByRankPrice {
			if expanded, okExp := expandNonConsortiumMultiWinners(entry); okExp {
				for _, cloned := range expanded {
					leadName, _, hasNamed := normalizeBidRow(cloned)
					if !hasNamed || seen[leadName] {
						continue
					}
					seen[leadName] = true
					idxByKey[leadName] = len(dst)
					dst = append(dst, cloned)
				}
				continue
			}
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			dst = append(dst, entry)
			continue
		}
		key := leadName
		if keyByRankPrice {
			key += "\x00" + candidateDedupSuffix(normalized)
		}
		if seen[key] {
			if !keyByRankPrice {
				if prevIdx, exists := idxByKey[key]; exists {
					if prev, okP := dst[prevIdx].(map[string]any); okP {
						if merged, changed := mergeBidRowMissingFields(prev, normalized, leadName, false); changed {
							dst[prevIdx] = merged
						}
					}
				}
			}
			continue
		}
		seen[key] = true
		idxByKey[key] = len(dst)
		dst = append(dst, normalized)
	}
	return dst
}

func mergeNormalizedConsortiumMembers(leadName string, existingRaw any, incomingRaw any) ([]any, bool) {
	seen := map[string]bool{leadName: true}
	var merged []any
	addSlice := func(raw any) {
		items, _ := raw.([]any)
		for _, item := range items {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			mn, _ := m["name_raw"].(string)
			if mn == "" || seen[mn] {
				continue
			}
			seen[mn] = true
			merged = append(merged, m)
		}
	}
	addSlice(existingRaw)
	before := len(merged)
	addSlice(incomingRaw)
	return merged, len(merged) > before
}

func dedupeSingleLotWinners(rawEntries []any) []any {
	var out []any
	idxByName := map[string]int{}
	seenIDs := map[string]bool{}
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if idStr, _ := entry["id"].(string); idStr != "" {
			if seenIDs[idStr] {
				continue
			}
			seenIDs[idStr] = true
		}
		if expanded, okExp := expandNonConsortiumMultiWinners(entry); okExp {
			for _, cloned := range expanded {
				ln, _, hasN := normalizeBidRow(cloned)
				if !hasN {
					continue
				}
				if _, exists := idxByName[ln]; exists {
					continue
				}
				idxByName[ln] = len(out)
				out = append(out, cloned)
			}
			continue
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			out = append(out, entry)
			continue
		}
		if prevIdx, exists := idxByName[leadName]; exists {
			prev, _ := out[prevIdx].(map[string]any)
			if prev == nil {
				continue
			}
			if merged, changed := mergeBidRowMissingFields(prev, normalized, leadName, false); changed {
				out[prevIdx] = merged
			}
			continue
		}
		idxByName[leadName] = len(out)
		out = append(out, normalized)
	}
	return out
}

func appendAggregatedWinners(dst []any, idxByName map[string]int, seenIDs map[string]bool, rawEntries []any) []any {
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if idStr, _ := entry["id"].(string); idStr != "" {
			if seenIDs[idStr] {
				continue
			}
			seenIDs[idStr] = true
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			dst = append(dst, entry)
			continue
		}
		if prevIdx, exists := idxByName[leadName]; exists {
			prev, _ := dst[prevIdx].(map[string]any)
			if prev == nil {
				continue
			}
			if merged, changed := mergeBidRowMissingFields(prev, normalized, leadName, true); changed {
				dst[prevIdx] = merged
			}
			continue
		}
		idxByName[leadName] = len(dst)
		dst = append(dst, normalized)
	}
	return dst
}

func dpCleanSMEPolicy(s string) string {
	cleaned := strings.TrimSpace(s)
	if cleaned == "" {
		return ""
	}
	if (strings.ContainsRune(cleaned, '□') || strings.ContainsRune(cleaned, '\uf06f')) && !dpSMEHasCheckedRe.MatchString(cleaned) && !strings.ContainsRune(cleaned, '￡') {
		return ""
	}
	if dpSMEHasCheckedRe.MatchString(cleaned) && dpSMEHasUncheckedRe.MatchString(cleaned) {
		cleaned = dpSMEUncheckedClauseRe.ReplaceAllString(cleaned, " ")
	}
	cleaned = strings.Map(func(r rune) rune {
		if strings.ContainsRune("￡£■□☑√✓●◆▪·þ¨▇", r) {
			return ' '
		}
		return r
	}, cleaned)
	cleaned = dpSMEStandaloneRRe.ReplaceAllString(cleaned, "${1} ${2}")
	cleaned = strings.TrimLeft(cleaned, "R ")
	cleaned = dpSMESpaceRe.ReplaceAllString(cleaned, " ")
	cleaned = strings.ReplaceAll(cleaned, " ：", "：")
	cleaned = strings.ReplaceAll(cleaned, "： ", "：")
	cleaned = strings.ReplaceAll(cleaned, " 。", "。")
	return strings.TrimSpace(cleaned)
}

func dpClassifySMEReserved(raw string) (bool, bool) {
	cleaned := dpCleanSMEPolicy(raw)
	if cleaned == "" {
		return false, false
	}
	compact := strings.Join(strings.Fields(cleaned), "")
	if dpSMETitleSuffixRe.MatchString(compact) && !dpSMEPolicyCueRe.MatchString(compact) {
		return false, false
	}
	for _, marker := range dpSMENegatedMarkers {
		if strings.Contains(compact, marker) {
			return false, true
		}
	}
	if !strings.Contains(compact, "专门面向") {
		for _, marker := range dpSMENonReservedMarkers {
			if strings.Contains(compact, marker) {
				return false, true
			}
		}
	}
	if dpSMEReservedPosRe.MatchString(compact) {
		return true, true
	}
	return false, false
}

func dpLotAuthRequired(lot map[string]any) (bool, bool) {
	reqs, _ := lot["requirements"].([]any)
	for _, rr := range reqs {
		req, ok := rr.(map[string]any)
		if !ok {
			continue
		}
		if kind, _ := req["kind"].(string); kind == "authorization" {
			if txt, ok := req["text"].(map[string]any); ok {
				if val, _ := txt["value"].(string); strings.TrimSpace(val) != "" {
					if dpOEMAuthReqPosRe.MatchString(val) && !dpOEMAuthReqNegRe.MatchString(val) {
						return true, true
					}
				}
			}
		}
	}
	return false, false
}

func foldSameRankCandidateConsortiums(cands []any) []any {
	if len(cands) < 2 {
		return cands
	}
	byRank := map[int][]int{}
	for idx, raw := range cands {
		m, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		st, _ := m["stage"].(string)
		if st != "" && st != "candidate" {
			continue
		}
		r := dpIntValue(m["rank"])
		if r >= 1 {
			byRank[r] = append(byRank[r], idx)
		}
	}
	foldedLead := map[int]map[string]any{}
	skipIdx := map[int]bool{}
	for _, idxs := range byRank {
		if len(idxs) < 2 {
			continue
		}
		allNoPrice := true
		hasConsortiumCue := false
		prices := map[string]bool{}
		for _, idx := range idxs {
			m := cands[idx].(map[string]any)
			if m["price"] != nil {
				allNoPrice = false
				if pr, ok := m["price"].(map[string]any); ok {
					if val := strings.TrimSpace(fmt.Sprint(pr["value"])); val != "" && val != "<nil>" {
						if r, okRat := new(big.Rat).SetString(val); okRat {
							s := r.FloatString(6)
							s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
							prices[s] = true
						} else {
							prices[val] = true
						}
					}
				}
			}
			if cms, _ := m["consortium_members"].([]any); len(cms) > 0 {
				hasConsortiumCue = true
			}
		}
		if (!allNoPrice && !hasConsortiumCue) || len(prices) > 1 {
			continue
		}
		leadIdx := idxs[0]
		src := cands[leadIdx].(map[string]any)
		lead := make(map[string]any, len(src)+1)
		for k, v := range src {
			lead[k] = v
		}
		leadName := ""
		if bd, ok := lead["bidder"].(map[string]any); ok {
			leadName, _ = bd["name_raw"].(string)
		}
		members, _ := lead["consortium_members"].([]any)
		merged := append([]any(nil), members...)
		for _, extraIdx := range idxs[1:] {
			skipIdx[extraIdx] = true
			em := cands[extraIdx].(map[string]any)
			if eb, ok := em["bidder"].(map[string]any); ok {
				merged, _ = mergeNormalizedConsortiumMembers(leadName, merged, []any{eb})
			}
			if ecm, ok := em["consortium_members"].([]any); ok && len(ecm) > 0 {
				merged, _ = mergeNormalizedConsortiumMembers(leadName, merged, ecm)
			}
			if lead["price"] == nil && em["price"] != nil {
				lead["price"] = em["price"]
				if pk, ok := em["price_kind"]; ok {
					lead["price_kind"] = pk
				}
				if pkp, ok := em["price_kind_prov"]; ok {
					lead["price_kind_prov"] = pkp
				}
			}
		}
		if len(merged) > 0 {
			lead["consortium_members"] = merged
		}
		foldedLead[leadIdx] = lead
	}
	if len(skipIdx) == 0 {
		return cands
	}
	out := make([]any, 0, len(cands)-len(skipIdx))
	for idx, raw := range cands {
		if skipIdx[idx] {
			continue
		}
		if rep, ok := foldedLead[idx]; ok {
			out = append(out, rep)
		} else {
			out = append(out, raw)
		}
	}
	return out
}

func dpIntValue(v any) int {
	switch x := v.(type) {
	case int:
		return x
	case int64:
		return int(x)
	case float64:
		return int(x)
	case json.Number:
		n, _ := x.Int64()
		return int(n)
	default:
		return 0
	}
}

func dpTextVal(v any) string {
	if tx, ok := v.(map[string]any); ok {
		if s, _ := tx["value"].(string); s != "" {
			return s
		}
	} else if ts, ok := v.(string); ok {
		return ts
	}
	return ""
}

func dpFilterLotRequirements(lot map[string]any) ([]any, bool) {
	reqs, hasReqs := lot["requirements"].([]any)
	if !hasReqs || len(reqs) == 0 {
		return reqs, false
	}
	filtered := make([]any, 0, len(reqs))
	changed := false
	for _, rr := range reqs {
		req, ok := rr.(map[string]any)
		if !ok {
			filtered = append(filtered, rr)
			continue
		}
		if tv := strings.TrimSpace(dpTextVal(req["text"])); tv != "" && isDisqualificationReasonText(tv) {
			changed = true
			continue
		}
		filtered = append(filtered, rr)
	}
	if !changed {
		return reqs, false
	}
	return filtered, true
}

func dpIsJunkLotName(name string) bool {
	s := strings.TrimSpace(name)
	return s != "" && (dpJunkLotNamePrefixRe.MatchString(s) || dpJunkLotNameClauseRe.MatchString(s))
}

func normalizeLotBidders(lot map[string]any) map[string]any {
	rawW, hasW := lot["winners"].([]any)
	rawC, hasC := lot["candidates"].([]any)
	filteredReqs, reqsChanged := dpFilterLotRequirements(lot)
	dropLotName := dpIsJunkLotName(dpTextVal(lot["name"]))
	_, hasSME := lot["sme_reserved"]
	var smeVal bool
	var deriveSME bool
	if !hasSME {
		if cond, ok := lot["conditions"].(map[string]any); ok {
			if pol, ok := cond["sme_policy"].(map[string]any); ok {
				if rawPol, _ := pol["value"].(string); rawPol != "" {
					smeVal, deriveSME = dpClassifySMEReserved(rawPol)
				}
			}
		}
	}
	rawAuth, hasAuth := lot["authorization_required"].(bool)
	var authVal, deriveAuth bool
	if !hasAuth || !rawAuth {
		if reqAuth, ok := dpLotAuthRequired(lot); ok && reqAuth {
			authVal, deriveAuth = true, true
		}
	}
	if !hasW && !hasC && !deriveSME && !deriveAuth && !reqsChanged && !dropLotName {
		return lot
	}
	copied := make(map[string]any, len(lot)+2)
	for k, v := range lot {
		copied[k] = v
	}
	if dropLotName {
		delete(copied, "name")
	}
	if reqsChanged {
		copied["requirements"] = filteredReqs
	}
	if hasW {
		if expanded := appendExpandedBidders(nil, map[string]bool{}, rawW, false); len(expanded) > 0 {
			copied["winners"] = expanded
		}
	}
	if hasC {
		if expanded := foldSameRankCandidateConsortiums(appendExpandedBidders(nil, map[string]bool{}, rawC, true)); len(expanded) > 0 {
			copied["candidates"] = expanded
		}
	}
	if deriveSME {
		copied["sme_reserved"] = smeVal
	}
	if deriveAuth {
		copied["authorization_required"] = authVal
	}
	return copied
}

func multiWinnerTableSignature(winners []any) (string, bool) {
	if len(winners) < 2 {
		return "", false
	}
	pairs := make([]string, 0, len(winners))
	seen := make(map[string]bool, len(winners))
	for _, entryRaw := range winners {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		leadName, _, hasNamed := normalizeBidRow(entry)
		priceMap, okPrice := usableTotalPrice(entry)
		valStr, _ := priceMap["value"].(string)
		valStr = strings.TrimSpace(valStr)
		if !hasNamed || !okPrice || valStr == "" {
			continue
		}
		pair := leadName + "\x00" + valStr
		if !seen[pair] {
			seen[pair] = true
			pairs = append(pairs, pair)
		}
	}
	if len(pairs) < 2 {
		return "", false
	}
	sort.Strings(pairs)
	return strings.Join(pairs, "\x01"), true
}

func enrichSummaryFromLots(item map[string]any, rawLots any) {
	lots, _ := rawLots.([]any)
	if len(lots) == 0 {
		return
	}
	var winners []any
	winnerIdxByName := map[string]int{}
	seenWinIDs := map[string]bool{}
	seenMultiWinnerSigs := map[string]bool{}
	var candidates []any
	seenCandidates := map[string]bool{}
	var lotAwards []map[string]any
	var lotMaxPrices []map[string]any
	allLotsHaveMaxPrice := true
	for _, l := range lots {
		lot, ok := l.(map[string]any)
		if !ok {
			allLotsHaveMaxPrice = false
			continue
		}
		dupMultiWinnerLot := false
		if lotWinners, ok := lot["winners"].([]any); ok {
			dedupedLotWinners := dedupeSingleLotWinners(lotWinners)
			if sig, isMulti := multiWinnerTableSignature(dedupedLotWinners); isMulti {
				if seenMultiWinnerSigs[sig] {
					dupMultiWinnerLot = true
				} else {
					seenMultiWinnerSigs[sig] = true
				}
			}
			if !dupMultiWinnerLot {
				winners = appendAggregatedWinners(winners, winnerIdxByName, seenWinIDs, dedupedLotWinners)
			}
		}
		if lotCandidates, ok := lot["candidates"].([]any); ok {
			candidates = appendExpandedBidders(candidates, seenCandidates, lotCandidates, true)
		}
		if !dupMultiWinnerLot {
			if aw, ok := lot["award_amount"].(map[string]any); ok {
				if val, ok := aw["value"].(string); ok && strings.TrimSpace(val) != "" {
					lotAwards = append(lotAwards, aw)
				}
			}
		}
		if mp, ok := lot["max_price"].(map[string]any); ok {
			if val, ok := mp["value"].(string); ok && strings.TrimSpace(val) != "" {
				lotMaxPrices = append(lotMaxPrices, mp)
			} else {
				allLotsHaveMaxPrice = false
			}
		} else {
			allLotsHaveMaxPrice = false
		}
	}
	if len(winners) > 0 {
		item["winners"] = winners
	} else if len(candidates) > 0 {
		item["candidates"] = candidates
	}
	if _, exists := item["award_amount"]; !exists && len(lotAwards) > 0 {
		if summed, ok := sumSameCurrencyMoney(lotAwards); ok {
			item["award_amount"] = summed
		}
	}
	if _, exists := item["max_price"]; !exists && allLotsHaveMaxPrice && len(lotMaxPrices) > 0 {
		if summed, ok := sumSameCurrencyMoney(lotMaxPrices); ok {
			item["max_price"] = summed
		}
	}
}

func shouldEnrichSummaryFromNoticeRefs(raw map[string]any, item map[string]any) bool {
	stage, _ := raw["stage"].(string)
	switch stage {
	case "candidate_published":
		_, hasWinners := item["winners"]
		_, hasCandidates := item["candidates"]
		return !hasWinners && !hasCandidates
	case "awarded", "contracted", "accepted", "partially_accepted", "acceptance_failed":
		_, hasWinners := item["winners"]
		_, hasAward := item["award_amount"]
		return !hasWinners || !hasAward
	default:
		return false
	}
}

func (p PublicData) readProjectMembersIfPresent(ctx context.Context, b api.Basis, f *fact) ([]*fact, error) {
	if f == nil {
		return nil, nil
	}
	rawRefs, hasRefs := f.raw["notice_refs"]
	if !hasRefs || rawRefs == nil {
		return nil, nil
	}
	refs, err := refsOf(f)
	if err != nil {
		return nil, err
	}
	basis, err := toWire(b)
	if err != nil {
		return nil, err
	}
	byID, err := p.readBatchNoticeFacts(ctx, refs, basis)
	if err != nil {
		return nil, err
	}
	members := make([]*fact, 0, len(refs))
	for _, r := range refs {
		members = append(members, byID[r.ID])
	}
	return members, nil
}

func (p PublicData) enrichSummaryFromNoticeRefs(ctx context.Context, b api.Basis, f *fact, item map[string]any) error {
	members, err := p.readProjectMembersIfPresent(ctx, b, f)
	if err != nil {
		return err
	}
	return enrichSummaryFromNoticeRefsWithMembers(item, members)
}

func enrichSummaryFromNoticeRefsWithMembers(item map[string]any, members []*fact) error {
	var winners []any
	winnerIdxByName := map[string]int{}
	seenWinIDs := map[string]bool{}
	var candidates []any
	seenCandidates := map[string]bool{}
	var awardPrices []map[string]any
	var awardTopAmounts []map[string]any
	var contractAmounts []map[string]any
	seenContractAmts := map[string]bool{}
	seenAwardTopAmts := map[string]bool{}
	seenWinnerPriceKeys := map[string]bool{}
	normMoneyKey := func(pr map[string]any) string {
		cur, _ := pr["currency"].(string)
		val, _ := pr["value"].(string)
		trimmedVal := strings.TrimSpace(val)
		if r, okRat := new(big.Rat).SetString(trimmedVal); okRat {
			s := r.FloatString(6)
			s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
			if s == "" {
				s = "0"
			}
			trimmedVal = s
		}
		return strings.TrimSpace(cur) + "|" + trimmedVal
	}

	for i := len(members) - 1; i >= 0; i-- {
		n := members[i]
		if _, hasMP := item["max_price"]; !hasMP {
			if mp, ok := n.raw["max_price"].(map[string]any); ok {
				item["max_price"] = mp
			} else if rawLots, _ := n.raw["lots"].([]any); len(rawLots) == 1 {
				if lot0, ok := rawLots[0].(map[string]any); ok {
					if mp, ok := lot0["max_price"].(map[string]any); ok {
						item["max_price"] = mp
					}
				}
			}
		}
		nt, _ := n.raw["notice_type"].(string)
		appendFoldedLotCands := func(rawLotCands []any) {
			folded := foldSameRankCandidateConsortiums(rawLotCands)
			for _, fc := range folded {
				fm, ok := fc.(map[string]any)
				if !ok {
					candidates = append(candidates, fc)
					continue
				}
				leadName, normFC, hasNamed := normalizeBidRow(fm)
				if !hasNamed {
					candidates = append(candidates, fc)
					continue
				}
				k := leadName + "\x00" + candidateDedupSuffix(normFC)
				if seenCandidates[k] {
					continue
				}
				seenCandidates[k] = true
				candidates = append(candidates, fc)
			}
		}
		switch nt {
		case "candidate":
			rawLots, _ := n.raw["lots"].([]any)
			for _, l := range rawLots {
				lot, ok := l.(map[string]any)
				if !ok {
					continue
				}
				var lotCands []any
				lotSeen := map[string]bool{}
				brs, _ := lot["bid_results"].([]any)
				for _, brRaw := range brs {
					br, ok := brRaw.(map[string]any)
					if !ok {
						continue
					}
					if brStage, _ := br["stage"].(string); brStage == "candidate" {
						lotCands = appendExpandedBidders(lotCands, lotSeen, []any{br}, true)
					}
				}
				appendFoldedLotCands(lotCands)
			}
		case "award":
			noticePriceCountBefore := len(awardPrices)
			rawLots, _ := n.raw["lots"].([]any)
			for _, l := range rawLots {
				lot, ok := l.(map[string]any)
				if !ok {
					continue
				}
				var lotCands []any
				lotSeen := map[string]bool{}
				brs, _ := lot["bid_results"].([]any)
				for _, brRaw := range brs {
					br, ok := brRaw.(map[string]any)
					if !ok {
						continue
					}
					brStage, _ := br["stage"].(string)
					if brStage == "candidate" {
						lotCands = appendExpandedBidders(lotCands, lotSeen, []any{br}, true)
						continue
					}
					rk, _ := br["result_kind"].(string)
					if rk == "framework_shortlist" {
						continue
					}
					isWin, hasWin := br["is_winner"].(bool)
					if brStage != "award" && !(hasWin && isWin) {
						continue
					}
					if hasWin && !isWin {
						continue
					}
					winEntry := br
					if pr, ok := br["price"].(map[string]any); ok {
						if pk, _ := br["price_kind"].(string); pk == "total" || pk == "" {
							lead, _, hasLead := normalizeBidRow(br)
							if val, ok := pr["value"].(string); ok && strings.TrimSpace(val) != "" {
								wKey := lead + "|" + normMoneyKey(pr)
								if hasLead && seenWinnerPriceKeys[wKey] {
									cloned := make(map[string]any, len(br))
									for k, v := range br {
										if k != "price" {
											cloned[k] = v
										}
									}
									winEntry = cloned
								} else {
									if hasLead {
										seenWinnerPriceKeys[wKey] = true
									}
									awardPrices = append(awardPrices, pr)
								}
							}
						}
					}
					winners = appendAggregatedWinners(winners, winnerIdxByName, seenWinIDs, []any{winEntry})
				}
				appendFoldedLotCands(lotCands)
			}
			if len(awardPrices) == noticePriceCountBefore {
				if aw, ok := n.raw["award_amount"].(map[string]any); ok {
					if val, ok := aw["value"].(string); ok && strings.TrimSpace(val) != "" {
						aKey := normMoneyKey(aw)
						if !seenAwardTopAmts[aKey] {
							seenAwardTopAmts[aKey] = true
							awardTopAmounts = append(awardTopAmounts, aw)
						}
					}
				}
			}
		case "contract":
			ctr, _ := n.raw["contract"].(map[string]any)
			if ctr == nil {
				continue
			}
			ak, _ := ctr["amount_kind"].(string)
			var ctrPrice map[string]any
			if ak != "ceiling" && ak != "estimated" {
				if amt, ok := ctr["amount"].(map[string]any); ok {
					ctrPrice = amt
				}
			}
			var ctrItems []any
			if rawCI, ok := ctr["items"].([]any); ok && len(rawCI) > 0 {
				ctrItems = rawCI
			} else if lots, _ := n.raw["lots"].([]any); len(lots) == 1 {
				if lm, ok := lots[0].(map[string]any); ok {
					ctrItems = mapLotItemsToAwardedItems(lm["items"])
				}
			}
			if sup, ok := ctr["supplier"].(map[string]any); ok {
				if nameRaw, _ := sup["name_raw"].(string); strings.TrimSpace(nameRaw) != "" {
					synWin := map[string]any{"stage": "award", "is_winner": true, "bidder": sup}
					if ctrPrice != nil {
						synWin["price"] = ctrPrice
						if ak != "" {
							if _, hasAKP := ctr["amount_kind_prov"].(map[string]any); hasAKP {
								synWin["price_kind"] = ak
								synWin["price_kind_prov"] = ctr["amount_kind_prov"]
							}
						}
					}
					if len(ctrItems) > 0 {
						synWin["awarded_items"] = ctrItems
					}
					winners = appendAggregatedWinners(winners, winnerIdxByName, seenWinIDs, []any{synWin})
				}
			}
			if ak != "ceiling" && ak != "estimated" {
				if amt, ok := ctr["amount"].(map[string]any); ok {
					cur, _ := amt["currency"].(string)
					if val, ok := amt["value"].(string); ok && strings.TrimSpace(val) != "" {
						key := strings.TrimSpace(cur) + "|" + strings.TrimSpace(val)
						if r, okRat := new(big.Rat).SetString(strings.TrimSpace(val)); okRat {
							s := r.FloatString(6)
							s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
							key = strings.TrimSpace(cur) + "|" + s
						}
						if !seenContractAmts[key] {
							seenContractAmts[key] = true
							contractAmounts = append(contractAmounts, amt)
						}
					}
				}
			}
		}
	}

	if _, hasW := item["winners"]; !hasW && len(winners) > 0 {
		item["winners"] = winners
	}
	if _, hasW := item["winners"]; !hasW {
		if _, hasC := item["candidates"]; !hasC && len(candidates) > 0 {
			item["candidates"] = candidates
		}
	}
	if _, hasAW := item["award_amount"]; !hasAW {
		for _, cand := range [][]map[string]any{awardPrices, awardTopAmounts, contractAmounts} {
			if summed, ok := sumSameCurrencyMoney(cand); ok {
				item["award_amount"] = summed
				break
			}
		}
	}
	return nil
}

func summaryNoticeCount(ppRaw map[string]any, members []*fact) int {
	if len(members) > 0 {
		seenKeys := map[string]bool{}
		count := 0
		for _, m := range members {
			if m == nil {
				continue
			}
			if k, ok := timelineDedupKey(m); ok {
				if seenKeys[k] {
					continue
				}
				seenKeys[k] = true
			}
			count++
		}
		return count
	}
	if refs, ok := ppRaw["notice_refs"].([]any); ok && len(refs) > 0 {
		return len(refs)
	}
	if nids, ok := ppRaw["notice_ids"].([]any); ok && len(nids) > 0 {
		return len(nids)
	}
	return 0
}

func parseCNYFloat(moneyRaw any) (float64, bool) {
	m, ok := moneyRaw.(map[string]any)
	if !ok {
		return 0, false
	}
	cur := strings.ToUpper(strings.TrimSpace(fmt.Sprint(m["currency"])))
	if m["currency"] == nil {
		cur = "CNY"
	}
	if cur != "" && cur != "CNY" && cur != "RMB" && cur != "人民币" {
		return 0, false
	}
	valStr, _ := m["value"].(string)
	r, okRat := new(big.Rat).SetString(strings.TrimSpace(valStr))
	if !okRat {
		return 0, false
	}
	f, _ := r.Float64()
	if f <= 0 || math.IsNaN(f) || math.IsInf(f, 0) || f > 1e14 {
		return 0, false
	}
	return f, true
}

func deriveSummaryCandidateRank1CNY(item map[string]any, ppRaw map[string]any, members []*fact) (float64, bool) {
	refBudget, hasRefBudget := parseCNYFloat(item["budget"])
	if !hasRefBudget {
		refBudget, hasRefBudget = parseCNYFloat(item["max_price"])
	}
	isTinyMismatch := func(v float64) bool {
		return hasRefBudget && refBudget >= 100000 && v < 1000 && v*500 < refBudget
	}
	deriveFromLots := func(rawLotsAny any) (float64, bool) {
		rawLots, _ := rawLotsAny.([]any)
		if len(rawLots) == 0 {
			return 0, false
		}
		total := 0.0
		count := 0
		for _, l := range rawLots {
			lot, ok := l.(map[string]any)
			if !ok {
				continue
			}
			brs, _ := lot["bid_results"].([]any)
			if len(brs) == 0 {
				continue
			}
			minRank := 0
			var rank1Val float64
			hasRank1Val := false
			for idx, brRaw := range brs {
				br, ok := brRaw.(map[string]any)
				if !ok {
					continue
				}
				if st, _ := br["stage"].(string); st != "candidate" {
					continue
				}
				effRank := dpIntValue(br["rank"])
				if effRank <= 0 {
					effRank = idx + 1
				}
				if minRank == 0 || effRank < minRank {
					minRank = effRank
				}
				if effRank == 1 && !hasRank1Val {
					if pr, okP := usableTotalPrice(br); okP {
						if fv, okF := parseCNYFloat(pr); okF && !isTinyMismatch(fv) {
							rank1Val = fv
							hasRank1Val = true
						}
					}
				}
			}
			if minRank == 1 {
				if !hasRank1Val {
					return 0, false
				}
				total += rank1Val
				count++
			}
		}
		if count == 0 || total <= 0 || total > 1e14 || isTinyMismatch(total) {
			return 0, false
		}
		return math.Round(total*100) / 100, true
	}

	for i := len(members) - 1; i >= 0; i-- {
		n := members[i]
		if nt, _ := n.raw["notice_type"].(string); nt != "candidate" {
			continue
		}
		if pend, _ := n.raw["result_details_pending"].(bool); pend {
			continue
		}
		if v, ok := deriveFromLots(n.raw["lots"]); ok {
			return v, true
		}
	}
	return deriveFromLots(ppRaw["lots"])
}

// synthesizeUnpartitionedLotFromMembers merges member notice lot[0] details into a single unpartitioned lot view when pp.lots is intentionally empty.
func synthesizeUnpartitionedLotFromMembers(ppRaw map[string]any, members []*fact) map[string]any {
	if len(members) == 0 {
		return nil
	}
	active := activeRoundMembers(members)
	if len(active) == 0 {
		active = members
	}
	synth := map[string]any{
		"lot_key":       "1",
		"unpartitioned": true,
	}
	substantive := false
	seenSliceElems := map[string]map[string]bool{}
	mergeUniqueSlice := func(key string, items []any) {
		seen := seenSliceElems[key]
		if seen == nil {
			seen = make(map[string]bool, len(items))
			seenSliceElems[key] = seen
		}
		existing, _ := synth[key].([]any)
		for _, item := range items {
			if item == nil {
				continue
			}
			var dedupKey string
			if m, ok := item.(map[string]any); ok {
				if id, _ := m["id"].(string); id != "" {
					dedupKey = "id:" + id
				}
			}
			if dedupKey == "" {
				if raw, err := json.Marshal(item); err == nil {
					dedupKey = string(raw)
				} else {
					dedupKey = fmt.Sprintf("%v", item)
				}
			}
			if seen[dedupKey] {
				continue
			}
			seen[dedupKey] = true
			existing = append(existing, item)
		}
		if len(existing) > 0 {
			synth[key] = existing
			substantive = true
		}
	}
	for _, m := range active {
		if m == nil {
			continue
		}
		rawLots, _ := m.raw["lots"].([]any)
		for _, l := range rawLots {
			lot, ok := l.(map[string]any)
			if !ok {
				continue
			}
			for _, scalarKey := range []string{"name", "budget", "max_price", "award_amount", "ending"} {
				if v, ok := lot[scalarKey]; ok && v != nil {
					if s, isStr := v.(string); isStr && strings.TrimSpace(s) == "" {
						continue
					}
					synth[scalarKey] = v
					if scalarKey != "name" {
						substantive = true
					}
				}
			}
			for _, mergeKey := range []string{"conditions", "requirements", "deadlines"} {
				switch sub := lot[mergeKey].(type) {
				case map[string]any:
					if len(sub) > 0 {
						merged, _ := synth[mergeKey].(map[string]any)
						if merged == nil {
							merged = make(map[string]any, len(sub))
						}
						for k, v := range sub {
							if v != nil {
								merged[k] = v
							}
						}
						if len(merged) > 0 {
							synth[mergeKey] = merged
							substantive = true
						}
					}
				case []any:
					if len(sub) > 0 {
						mergeUniqueSlice(mergeKey, sub)
					}
				}
			}
			if sc, ok := lot["subject_categories"].([]any); ok && len(sc) > 0 {
				mergeUniqueSlice("subject_categories", sc)
			}
			if items, ok := lot["items"].([]any); ok && len(items) > 0 {
				synth["items"] = items
				substantive = true
			}
			if brs, ok := lot["bid_results"].([]any); ok && len(brs) > 0 {
				substantive = true
			}
		}
	}
	if !substantive {
		return nil
	}
	if extractLotNameText(synth["name"]) == "" {
		if titleObj, ok := ppRaw["title"].(map[string]any); ok && extractLotNameText(titleObj) != "" {
			synth["name"] = titleObj
		}
	}
	if _, hasSC := synth["subject_categories"]; !hasSC {
		if sc, ok := ppRaw["subject_categories"].([]any); ok && len(sc) > 0 {
			synth["subject_categories"] = sc
		}
	}
	if err := enrichSummaryFromNoticeRefsWithMembers(synth, active); err != nil {
		return nil
	}
	for _, copyKey := range []string{"budget", "max_price"} {
		if _, has := synth[copyKey]; !has {
			if v, ok := ppRaw[copyKey]; ok && v != nil {
				synth[copyKey] = v
			}
		}
	}
	return synth
}

func extractDecisionBrief(f *fact, members []*fact) map[string]any {
	out := map[string]any{}
	pickBrief := func(raw map[string]any, noticeID string) bool {
		db, ok := raw["decision_brief"].(map[string]any)
		if !ok {
			return false
		}
		sum, _ := db["summary"].(string)
		if strings.TrimSpace(sum) == "" {
			return false
		}
		out["summary"] = strings.TrimSpace(sum)
		if prov, ok := db["prov"]; ok && prov != nil {
			out["prov"] = prov
		}
		if noticeID != "" {
			out["source_notice_id"] = noticeID
		}
		return true
	}
	if !pickBrief(f.raw, "") {
		// Prefer latest amendment/tender decision_brief, then any member notice.
		for _, wantType := range []string{"amendment", "tender", ""} {
			matched := false
			for i := len(members) - 1; i >= 0; i-- {
				m := members[i]
				if m == nil {
					continue
				}
				nt, _ := m.raw["notice_type"].(string)
				if wantType != "" && nt != wantType {
					continue
				}
				if pickBrief(m.raw, m.meta.ID) {
					matched = true
					break
				}
			}
			if matched {
				break
			}
		}
	}
	if fs, ok := f.raw["funding_source"].(map[string]any); ok {
		out["funding_source"] = fs
	} else {
		for i := len(members) - 1; i >= 0; i-- {
			if members[i] == nil {
				continue
			}
			if fs, ok := members[i].raw["funding_source"].(map[string]any); ok {
				out["funding_source"] = fs
				break
			}
		}
	}
	if am, ok := f.raw["amendment"].(map[string]any); ok {
		out["amendment"] = am
	} else {
		for i := len(members) - 1; i >= 0; i-- {
			m := members[i]
			if m == nil {
				continue
			}
			if am, ok := m.raw["amendment"].(map[string]any); ok {
				round := noticeRoundMembers(m.meta.ID, members)
				if resolved := resolveAmendsNoticeIDs(m.meta.ID, m.raw, round, nil); len(resolved) > 0 {
					out["amendment"] = overlayAmendsNoticeIDs(am, resolved)
				} else {
					out["amendment"] = am
				}
				break
			}
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func extractBidSchedule(f *fact, members []*fact) []map[string]any {
	type schedRow struct {
		item   map[string]any
		atTime time.Time
		hasAt  bool
		key    string
	}
	ppLots, _ := f.raw["lots"].([]any)
	rows := map[string]schedRow{}
	slotKeys := map[string][]string{}
	addDeadline := func(ddlMap map[string]any, lotKey, lotName, noticeID, noticeType string, conds map[string]any, bodyPubAt time.Time, hasBodyPub, isFromProject bool, clearedThisMember map[string]bool) {
		dtype, _ := ddlMap["type"].(string)
		dtype = strings.TrimSpace(dtype)
		if dtype == "" {
			return
		}
		if strings.TrimSpace(lotKey) != "" && isFootnoteLotKey(lotKey) {
			return
		}
		canonLK := canonicalLotKeyForProject(lotKey, ppLots)
		slotKey := dtype + "|" + canonLK
		if isFromProject && len(slotKeys[slotKey]) > 0 {
			return
		}
		atObj := ddlMap["at"]
		if atObj == nil {
			return
		}
		atTime, okTime := parseGatewayInstant(atObj)
		if !okTime {
			if str, ok := atObj.(string); ok {
				if parsed, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(str)); err == nil {
					atTime, okTime = parsed.UTC(), true
				}
			}
		}
		if okTime && hasBodyPub && isForwardScheduleDeadline(dtype) && atTime.Before(bodyPubAt.Add(-24*time.Hour)) {
			return
		}
		atKey := fmt.Sprint(atObj)
		if mAt, ok := atObj.(map[string]any); ok {
			if v, ok := mAt["value"].(string); ok {
				atKey = strings.TrimSpace(v)
			}
		} else if sAt, ok := atObj.(string); ok {
			atKey = strings.TrimSpace(sAt)
		}
		if (noticeType == "amendment" || noticeType == "clarification") && !clearedThisMember[slotKey] {
			clearedThisMember[slotKey] = true
			for _, oldKey := range slotKeys[slotKey] {
				delete(rows, oldKey)
			}
			delete(slotKeys, slotKey)
			if canonLK == "" && len(ppLots) <= 1 {
				prefix := dtype + "|"
				for sk, keys := range slotKeys {
					if strings.HasPrefix(sk, prefix) {
						for _, okKey := range keys {
							delete(rows, okKey)
						}
						delete(slotKeys, sk)
					}
				}
			} else if canonLK != "" && len(ppLots) <= 1 {
				topSlot := dtype + "|"
				for _, okKey := range slotKeys[topSlot] {
					delete(rows, okKey)
				}
				delete(slotKeys, topSlot)
			}
		}
		dedupeKey := dtype + "|" + atKey + "|" + canonLK
		item := map[string]any{
			"type": dtype,
			"at":   atObj,
		}
		if canonLK != "" {
			item["lot_key"] = canonLK
		}
		if lotName != "" {
			item["lot_name"] = lotName
		}
		if noticeID != "" {
			item["notice_id"] = noticeID
		}
		if noticeType != "" {
			item["notice_type"] = noticeType
		}
		if conds != nil {
			switch dtype {
			case "doc_obtain_start", "doc_obtain_end", "doc_sale_start", "doc_sale_end":
				if da, ok := conds["document_access"].(map[string]any); ok {
					item["document_access"] = da
				}
			case "bid_submission":
				if sp, ok := conds["submission_place"].(map[string]any); ok {
					item["submission_place"] = sp
				}
			case "bid_opening":
				if op, ok := conds["opening_place"].(map[string]any); ok {
					item["opening_place"] = op
				}
			}
		}
		if existing, exists := rows[dedupeKey]; exists {
			if _, hasNID := existing.item["notice_id"]; !hasNID && noticeID != "" {
				existing.item["notice_id"] = noticeID
			}
			if _, hasNT := existing.item["notice_type"]; !hasNT && noticeType != "" {
				existing.item["notice_type"] = noticeType
			}
			if _, hasLN := existing.item["lot_name"]; !hasLN && lotName != "" {
				existing.item["lot_name"] = lotName
			}
			for _, k := range []string{"document_access", "submission_place", "opening_place"} {
				if _, ok := existing.item[k]; !ok {
					if v, ok2 := item[k]; ok2 {
						existing.item[k] = v
					}
				}
			}
			return
		}
		rows[dedupeKey] = schedRow{item: item, atTime: atTime, hasAt: okTime, key: dedupeKey}
		slotKeys[slotKey] = append(slotKeys[slotKey], dedupeKey)
	}
	collectFromRaw := func(raw map[string]any, noticeID, noticeType string, isFromProject bool) {
		if raw == nil {
			return
		}
		clearedThisMember := map[string]bool{}
		bodyPubAt, hasBodyPub := parseGatewayInstant(raw["published_at"])
		topConds, _ := raw["conditions"].(map[string]any)
		if topDDLs, ok := raw["deadlines"].([]any); ok {
			for _, dr := range topDDLs {
				if dm, ok := dr.(map[string]any); ok {
					addDeadline(dm, "", "", noticeID, noticeType, topConds, bodyPubAt, hasBodyPub, isFromProject, clearedThisMember)
				}
			}
		}
		lots, _ := raw["lots"].([]any)
		for _, lr := range lots {
			lot, ok := lr.(map[string]any)
			if !ok {
				continue
			}
			lk, _ := lot["lot_key"].(string)
			if strings.TrimSpace(lk) != "" && isFootnoteLotKey(lk) {
				continue
			}
			ln := ""
			if nm, ok := lot["name"].(map[string]any); ok {
				ln, _ = nm["value"].(string)
			}
			lConds, _ := lot["conditions"].(map[string]any)
			if lConds == nil {
				lConds = topConds
			}
			ddls, _ := lot["deadlines"].([]any)
			for _, dr := range ddls {
				if dm, ok := dr.(map[string]any); ok {
					addDeadline(dm, lk, strings.TrimSpace(ln), noticeID, noticeType, lConds, bodyPubAt, hasBodyPub, isFromProject, clearedThisMember)
				}
			}
		}
	}
	active := activeRoundMembers(members)
	for _, m := range active {
		if m == nil {
			continue
		}
		nt, _ := m.raw["notice_type"].(string)
		collectFromRaw(m.raw, m.meta.ID, nt, false)
	}
	collectFromRaw(f.raw, "", "", len(active) > 0)
	if len(rows) == 0 {
		return nil
	}
	list := make([]schedRow, 0, len(rows))
	for _, r := range rows {
		list = append(list, r)
	}
	sort.SliceStable(list, func(i, j int) bool {
		if list[i].hasAt != list[j].hasAt {
			return list[i].hasAt
		}
		if list[i].hasAt && !list[i].atTime.Equal(list[j].atTime) {
			return list[i].atTime.Before(list[j].atTime)
		}
		return list[i].key < list[j].key
	})
	out := make([]map[string]any, 0, len(list))
	for _, r := range list {
		out = append(out, r.item)
	}
	return out
}

func extractEligibility(f *fact, members []*fact) []map[string]any {
	ppLots, _ := f.raw["lots"].([]any)
	byLot := map[string]map[string]any{}
	lotOrder := []string{}
	ensureLot := func(lotKey, lotName string) map[string]any {
		key := canonicalLotKeyForProject(lotKey, ppLots)
		if key == "" {
			key = "1"
		}
		entry, ok := byLot[key]
		if !ok {
			entry = map[string]any{"lot_key": key}
			byLot[key] = entry
			lotOrder = append(lotOrder, key)
		}
		if lotName != "" {
			if _, hasName := entry["lot_name"]; !hasName {
				entry["lot_name"] = lotName
			}
		}
		return entry
	}
	absorbLot := func(lot map[string]any) {
		lk, _ := lot["lot_key"].(string)
		ln := ""
		if nm, ok := lot["name"].(map[string]any); ok {
			ln, _ = nm["value"].(string)
		}
		rawReqs, _ := lot["requirements"].([]any)
		var cleanReqs []any
		for _, rr := range rawReqs {
			rm, ok := rr.(map[string]any)
			if !ok {
				continue
			}
			tv := ""
			if tx, ok := rm["text"].(map[string]any); ok {
				tv, _ = tx["value"].(string)
			} else if ts, ok := rm["text"].(string); ok {
				tv = ts
			}
			if isEmptyEligibilityStub(tv) || isDisqualificationReasonText(tv) {
				continue
			}
			cleanReqs = append(cleanReqs, rm)
		}
		hasSignal := len(cleanReqs) > 0
		if _, ok := lot["consortium_allowed"].(bool); ok {
			hasSignal = true
		}
		if _, ok := lot["authorization_required"].(bool); ok {
			hasSignal = true
		}
		if _, ok := lot["bid_bond"].(map[string]any); ok {
			hasSignal = true
		}
		if _, ok := lot["document_fee"].(map[string]any); ok {
			hasSignal = true
		}
		if _, ok := lot["bond_guarantee_accepted"].(bool); ok {
			hasSignal = true
		}
		if _, ok := lot["evaluation_method"]; ok {
			hasSignal = true
		}
		conds, _ := lot["conditions"].(map[string]any)
		if conds != nil {
			ct := conds["consortium_terms"]
			var ctVal string
			switch ctv := ct.(type) {
			case map[string]any:
				ctVal, _ = ctv["value"].(string)
			case string:
				ctVal = ctv
			}
			for _, ck := range []string{"sme_policy", "consortium_terms", "imported_products", "agent_participation"} {
				if _, ok := conds[ck]; ok {
					if ck == "consortium_terms" && isWinningConsortiumRoster(ctVal) {
						continue
					}
					hasSignal = true
					break
				}
			}
		}
		if !hasSignal {
			return
		}
		entry := ensureLot(lk, strings.TrimSpace(ln))
		if len(cleanReqs) > 0 {
			existingReqs, _ := entry["requirements"].([]any)
			seenText := map[string]bool{}
			for _, er := range existingReqs {
				if rm, ok := er.(map[string]any); ok {
					if tx, ok := rm["text"].(map[string]any); ok {
						if tv, _ := tx["value"].(string); tv != "" {
							seenText[tv] = true
						}
					}
				}
			}
			for _, rr := range cleanReqs {
				if rm, ok := rr.(map[string]any); ok {
					tv := ""
					if tx, ok := rm["text"].(map[string]any); ok {
						tv, _ = tx["value"].(string)
					}
					if tv != "" && seenText[tv] {
						continue
					}
					if tv != "" {
						seenText[tv] = true
					}
					existingReqs = append(existingReqs, rm)
				}
			}
			if len(existingReqs) > 0 {
				entry["requirements"] = existingReqs
			}
		}
		if v, ok := lot["consortium_allowed"].(bool); ok {
			if _, exists := entry["consortium_allowed"]; !exists {
				entry["consortium_allowed"] = v
			}
		}
		if v, ok := lot["authorization_required"].(bool); ok {
			if v {
				entry["authorization_required"] = true
			} else if _, exists := entry["authorization_required"]; !exists {
				if authReq, okReq := dpLotAuthRequired(lot); okReq && authReq {
					entry["authorization_required"] = true
				} else {
					entry["authorization_required"] = false
				}
			}
		} else if authReq, ok := dpLotAuthRequired(lot); ok {
			if authReq {
				entry["authorization_required"] = true
			} else if _, exists := entry["authorization_required"]; !exists {
				entry["authorization_required"] = false
			}
		}
		if v, ok := lot["bid_bond"].(map[string]any); ok {
			if _, exists := entry["bid_bond"]; !exists {
				entry["bid_bond"] = v
			}
		}
		if v, ok := lot["document_fee"].(map[string]any); ok {
			if _, exists := entry["document_fee"]; !exists {
				entry["document_fee"] = v
			}
		}
		if v, ok := lot["bond_guarantee_accepted"].(bool); ok {
			if _, exists := entry["bond_guarantee_accepted"]; !exists {
				entry["bond_guarantee_accepted"] = v
			}
		}
		if v, ok := lot["evaluation_method"]; ok && v != nil {
			if _, exists := entry["evaluation_method"]; !exists {
				entry["evaluation_method"] = v
			}
		}
		if conds != nil {
			if pol, ok := conds["sme_policy"].(map[string]any); ok {
				if rawPol, _ := pol["value"].(string); strings.TrimSpace(rawPol) != "" {
					if cleaned := dpCleanSMEPolicy(rawPol); cleaned != "" {
						if _, exists := entry["sme_policy"]; !exists {
							entry["sme_policy"] = cleaned
						}
					}
					if smeRes, ok := dpClassifySMEReserved(rawPol); ok {
						if _, exists := entry["sme_reserved"]; !exists {
							entry["sme_reserved"] = smeRes
						}
					}
				}
			}
			for _, ck := range []string{"consortium_terms", "imported_products", "agent_participation"} {
				if v, ok := conds[ck]; ok && v != nil {
					if ck == "consortium_terms" {
						var ctVal string
						switch ctv := v.(type) {
						case map[string]any:
							ctVal, _ = ctv["value"].(string)
						case string:
							ctVal = ctv
						}
						if isWinningConsortiumRoster(ctVal) {
							continue
						}
					}
					if _, exists := entry[ck]; !exists {
						entry[ck] = v
					}
				}
			}
		}
	}
	if lots, ok := f.raw["lots"].([]any); ok {
		for _, lr := range lots {
			if lm, ok := lr.(map[string]any); ok {
				absorbLot(lm)
			}
		}
	}
	active := activeRoundMembers(members)
	for i := len(active) - 1; i >= 0; i-- {
		if active[i] == nil {
			continue
		}
		nt, _ := active[i].raw["notice_type"].(string)
		switch nt {
		case "award", "candidate", "contract", "acceptance", "termination", "failure":
			continue
		}
		if lots, ok := active[i].raw["lots"].([]any); ok {
			for _, lr := range lots {
				if lm, ok := lr.(map[string]any); ok {
					absorbLot(lm)
				}
			}
		}
	}
	if len(lotOrder) == 0 {
		return nil
	}
	sort.Strings(lotOrder)
	out := make([]map[string]any, 0, len(lotOrder))
	for _, k := range lotOrder {
		out = append(out, byLot[k])
	}
	return out
}

func refsOf(f *fact) ([]noticeRef, error) {
	raw, ok := f.raw["notice_refs"]
	if !ok {
		return nil, fmt.Errorf("%w：聚合缺少固定的公告版本", errInvalid)
	}
	b, _ := json.Marshal(raw)
	var refs []noticeRef
	if err := json.Unmarshal(b, &refs); err != nil || len(refs) == 0 || len(refs) > maxNotices {
		return nil, fmt.Errorf("%w：公告版本列表", errInvalid)
	}
	seen := map[string]bool{}
	for _, r := range refs {
		if !noticeID.MatchString(r.ID) || r.Version < 1 || seen[r.ID] {
			return nil, fmt.Errorf("%w：公告版本列表", errInvalid)
		}
		seen[r.ID] = true
	}
	return refs, nil
}

// timeline 按聚合固定的公告版本逐条读取本页的公告（每条都经 data-api 的权利准入）；任一条读不到时整个分区不可用，不跳过。
// signal_time 下，later_count 为当前口径的聚合中、记录截止时点之后才加入的公告数；当前口径读不到时不给出。
func projectHasAggregator(f *fact) bool {
	if f == nil || f.raw == nil {
		return false
	}
	switch tags := f.raw["rights_tags"].(type) {
	case []any:
		for _, t := range tags {
			if s, ok := t.(string); ok && s == "public:national-public-resources" {
				return true
			}
		}
	case []string:
		for _, s := range tags {
			if s == "public:national-public-resources" {
				return true
			}
		}
	}
	return false
}

func (p PublicData) timeline(ctx context.Context, req api.SectionRequest, f *fact, out *api.SectionData) (*api.SectionData, error) {
	refs, err := refsOf(f)
	if err != nil {
		return nil, err
	}
	basis, err := toWire(req.Basis)
	if err != nil {
		return nil, err
	}
	offset := 0
	if req.Cursor != "" {
		n, err := strconv.Atoi(req.Cursor)
		if err != nil || n < 0 || n > len(refs) {
			return nil, fmt.Errorf("dataplane：分区游标无效")
		}
		offset = n
	}
	limit := req.Limit
	if limit < 1 {
		limit = 1
	}

	buildTimelineItem := func(id string, version int, n *fact, loadedSoFar []*fact) map[string]any {
		item := map[string]any{"notice_id": id, "version": version}
		for k, v := range pick(n.raw, noticeFields) {
			item[k] = v
		}
		normalizeNoticeTemporalFields(n.raw, item, n.temporal)
		if nt, _ := n.raw["notice_type"].(string); nt == "amendment" || nt == "clarification" {
			round := noticeRoundMembers(id, loadedSoFar)
			if resolved := resolveAmendsNoticeIDs(id, n.raw, round, nil); len(resolved) > 0 {
				item["amendment"] = overlayAmendsNoticeIDs(item["amendment"], resolved)
			}
		}
		return item
	}

	collapsed := make([]map[string]any, 0, min(len(refs), limit))
	keyToIdx := map[string]int{}
	primarySourceByIdx := map[int]string{}
	loadedFacts := make([]*fact, 0, len(refs))
	lazyFirstPage := offset == 0 && !projectHasAggregator(f)
	stoppedEarly := false

	prefetched := map[string]*fact{}
	batchOffset := 0
	for i, r := range refs {
		if i >= batchOffset {
			chunkEnd := len(refs)
			if lazyFirstPage {
				chunkEnd = min(len(refs), i+max(limit+12, 24))
			}
			batchMap, err := p.readBatchNoticeFacts(ctx, refs[i:chunkEnd], basis)
			if err != nil {
				return nil, err
			}
			for k, v := range batchMap {
				prefetched[k] = v
			}
			batchOffset = chunkEnd
		}
		n := prefetched[r.ID]
		loadedFacts = append(loadedFacts, n)
		curSrc := factPublicSourceID(n)
		if dk, ok := timelineDedupKey(n); ok {
			if idx, seen := keyToIdx[dk]; seen {
				prim := collapsed[idx]
				primID, _ := prim["notice_id"].(string)
				dupIDs, _ := prim["duplicate_notice_ids"].([]string)
				if primarySourceByIdx[idx] == "national-public-resources" && curSrc != "" && curSrc != "national-public-resources" {
					upgraded := buildTimelineItem(r.ID, r.Version, n, loadedFacts)
					dupIDs = append(dupIDs, primID)
					upgraded["duplicate_notice_ids"] = dupIDs
					upgraded["duplicate_count"] = len(dupIDs)
					collapsed[idx] = upgraded
					primarySourceByIdx[idx] = curSrc
				} else {
					dupIDs = append(dupIDs, r.ID)
					prim["duplicate_notice_ids"] = dupIDs
					prim["duplicate_count"] = len(dupIDs)
				}
				continue
			}
			keyToIdx[dk] = len(collapsed)
		}
		primarySourceByIdx[len(collapsed)] = curSrc
		collapsed = append(collapsed, buildTimelineItem(r.ID, r.Version, n, loadedFacts))
		if lazyFirstPage && len(collapsed) >= limit {
			if i+1 < len(refs) {
				stoppedEarly = true
			}
			break
		}
	}

	var items []map[string]any
	next := ""
	if lazyFirstPage {
		items = collapsed
		if stoppedEarly {
			next = strconv.Itoa(len(collapsed))
		}
	} else {
		start := min(offset, len(collapsed))
		end := min(start+limit, len(collapsed))
		items = make([]map[string]any, end-start)
		copy(items, collapsed[start:end])
		if end < len(collapsed) {
			next = strconv.Itoa(end)
		}
	}
	out.Status, out.Items, out.NextCursor = "ok", items, next
	if req.Basis.View == api.ViewSignalTime {
		if cur, err := p.read(ctx, f.meta.ID, dataread.Basis{View: "current"}, nil); err == nil {
			if currentRefs, err := refsOf(cur); err == nil {
				later := 0
				for _, r := range currentRefs {
					if !slices.ContainsFunc(refs, func(o noticeRef) bool { return o.ID == r.ID }) {
						later++
					}
				}
				out.LaterCount = &later
			}
		}
	}
	return out, nil
}

const (
	orgDomain       = "INF-ORG"
	orgStatsVersion = "ent_public_org_v1"
)

func toDataAPIBasis(b api.Basis) (dataapi.Basis, error) {
	wire, err := toWire(b)
	if err != nil {
		return dataapi.Basis{}, err
	}
	out := dataapi.Basis{View: dataapi.BasisView(wire.View)}
	if wire.RecordedCutoff != nil {
		out.RecordedCutoff.SetTo(*wire.RecordedCutoff)
	} else {
		out.RecordedCutoff.SetToNull()
	}
	return out, nil
}

func isRouteNotWired(err error) bool {
	var de *dataread.Error
	return errors.As(err, &de) && de.Status == 404
}

func (p PublicData) resolveOrganization(ctx context.Context, id string, b api.Basis) (*api.Object, error) {
	if p.Data == nil {
		return nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, err
	}
	reader, ok := p.Data.(dataread.OrganizationDossierReader)
	if !ok {
		return nil, api.ErrNotWired
	}
	wireBasis, err := toDataAPIBasis(b)
	if err != nil {
		return nil, err
	}
	req := dataapi.OrganizationDossierRequest{
		OrgID: id,
		Basis: wireBasis,
	}
	req.Section.SetTo(dataapi.OrganizationDossierSectionSummary)
	res, err := reader.ReadOrganizationDossier(ctx, req)
	if err != nil {
		if isRouteNotWired(err) {
			return nil, api.ErrNotWired
		}
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotFound
	}
	return &api.Object{
		ID:          res.OrgID,
		RequestedID: id,
		Type:        "organization",
		Name:        res.Name,
		InfoDomain:  orgDomain,
	}, nil
}

func (p PublicData) LookupOrganizations(ctx context.Context, query, name, uscc string, limit int) ([]api.OrganizationLookupItem, error) {
	items, _, err := p.LookupOrganizationsDetailed(ctx, query, name, uscc, limit)
	return items, err
}

func (p PublicData) LookupOrganizationsDetailed(ctx context.Context, query, name, uscc string, limit int) ([]api.OrganizationLookupItem, []api.BrandLookupMatch, error) {
	if p.Data == nil {
		return nil, nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, nil, err
	}
	reader, ok := p.Data.(dataread.OrganizationDossierReader)
	if !ok {
		return nil, nil, api.ErrNotWired
	}
	req := dataapi.OrganizationLookupRequest{}
	if q := strings.TrimSpace(query); q != "" {
		req.Query.SetTo(q)
	}
	if n := strings.TrimSpace(name); n != "" {
		req.Name.SetTo(n)
	}
	if u := strings.TrimSpace(strings.ToUpper(uscc)); u != "" {
		req.Uscc.SetTo(u)
	}
	if limit > 0 {
		req.Limit.SetTo(limit)
	}
	res, err := reader.LookupOrganizations(ctx, req)
	if err != nil {
		if isRouteNotWired(err) {
			return nil, nil, api.ErrNotWired
		}
		return nil, nil, err
	}
	out := make([]api.OrganizationLookupItem, 0, len(res.Items))
	for _, it := range res.Items {
		entry := api.OrganizationLookupItem{
			OrgID:             it.OrgID,
			Name:              it.Name,
			USCC:              it.Uscc.Or(""),
			IdentityBasis:     string(it.IdentityBasis),
			RegistryConfirmed: it.RegistryConfirmed,
			MentionCount:      it.MentionCount,
			AwardCount:        it.AwardCount,
			BuyerCount:        it.BuyerCount,
		}
		if t, ok := it.LastSeenAt.Get(); ok {
			utc := t.UTC()
			entry.LastSeenAt = &utc
		}
		out = append(out, entry)
	}
	var brands []api.BrandLookupMatch
	if len(res.BrandMatches) > 0 {
		brands = make([]api.BrandLookupMatch, 0, len(res.BrandMatches))
		for _, bm := range res.BrandMatches {
			entry := api.BrandLookupMatch{
				Brand:       bm.Brand,
				NoticeCount: bm.NoticeCount,
			}
			if anc, ok := bm.AwardNoticeCount.Get(); ok {
				entry.AwardNoticeCount = anc
			}
			if ma, ok := bm.MatchedAlias.Get(); ok && strings.TrimSpace(ma) != "" {
				entry.MatchedAlias = strings.TrimSpace(ma)
			}
			if lat, ok := bm.LatestAt.Get(); ok {
				utc := lat.UTC()
				entry.LatestAt = &utc
			}
			if sid, ok := bm.SampleNoticeID.Get(); ok && strings.TrimSpace(sid) != "" {
				entry.SampleNoticeID = strings.TrimSpace(sid)
			}
			if len(bm.Categories) > 0 {
				entry.Categories = slices.Clone(bm.Categories)
			}
			brands = append(brands, entry)
		}
	}
	return out, brands, nil
}

func orgHistoryItemToMap(it dataapi.OrganizationHistoryItem) map[string]any {
	m := map[string]any{
		"notice_id":      it.NoticeID,
		"notice_version": it.NoticeVersion,
		"role":           string(it.Role),
		"title":          it.Title,
		"notice_type":    it.NoticeType,
		"evidence_ref":   it.EvidenceRef,
		"observed_at":    it.ObservedAt.UTC().Format(time.RFC3339),
	}
	if pp, ok := it.ProcurementProjectID.Get(); ok {
		m["procurement_project_id"] = pp
	}
	if pub, ok := it.PublishedAt.Get(); ok {
		m["published_at"] = pub.UTC().Format(time.RFC3339)
	}
	if reg, ok := it.Region.Get(); ok {
		m["region"] = reg
	}
	if v, ok := it.BudgetCny.Get(); ok {
		m["budget_cny"] = v
	}
	if v, ok := it.AwardAmountCny.Get(); ok {
		m["award_amount_cny"] = v
	}
	if v, ok := it.EffectiveAmountCny.Get(); ok {
		m["effective_amount_cny"] = v
	}
	if len(it.Categories) > 0 {
		m["categories"] = append([]string{}, it.Categories...)
	}
	if v, ok := it.IsConsortium.Get(); ok {
		m["is_consortium"] = v
	}
	if v, ok := it.ConsortiumRole.Get(); ok {
		m["consortium_role"] = string(v)
	}
	if v, ok := it.ConsortiumMemberCount.Get(); ok {
		m["consortium_member_count"] = v
	}
	if v, ok := it.BuyerName.Get(); ok && v != "" {
		m["buyer_name"] = v
	}
	if len(it.Winners) > 0 {
		m["winners"] = append([]string{}, it.Winners...)
	}
	if len(it.Brands) > 0 {
		m["brands"] = append([]string{}, it.Brands...)
	}
	if v, ok := it.ProjectStage.Get(); ok && v != "" {
		m["project_stage"] = v
	}
	if v, ok := it.LotCount.Get(); ok {
		m["lot_count"] = v
	}
	if v, ok := it.LotName.Get(); ok && v != "" {
		m["lot_name"] = v
	}
	if v, ok := it.ProRataAmountCny.Get(); ok {
		m["pro_rata_amount_cny"] = v
	}
	return m
}

func orgSuppliedBrandToMap(it dataapi.OrganizationSuppliedBrand) map[string]any {
	m := map[string]any{
		"brand":               it.Brand,
		"notice_count":        it.NoticeCount,
		"latest_at":           it.LatestAt.UTC().Format(time.RFC3339),
		"sample_notice_id":    it.SampleNoticeID,
		"sample_evidence_ref": it.SampleEvidenceRef,
	}
	if len(it.Categories) > 0 {
		m["categories"] = append([]string{}, it.Categories...)
	}
	if v, ok := it.AttributionMode.Get(); ok && string(v) != "" {
		m["attribution_mode"] = string(v)
	}
	if v, ok := it.DirectNoticeCount.Get(); ok {
		m["direct_notice_count"] = v
	}
	if v, ok := it.ChannelNoticeCount.Get(); ok {
		m["channel_notice_count"] = v
	}
	return m
}

func (p PublicData) organizationSection(ctx context.Context, req api.SectionRequest) (*api.SectionData, error) {
	if p.Data == nil {
		return nil, api.ErrNotWired
	}
	if err := requireUser(ctx); err != nil {
		return nil, err
	}
	if !orgID.MatchString(req.Object.ID) {
		return nil, api.ErrNotFound
	}
	reader, ok := p.Data.(dataread.OrganizationDossierReader)
	if !ok {
		return nil, api.ErrNotWired
	}
	out := &api.SectionData{Basis: req.Basis, Items: []map[string]any{}}
	if req.Basis.View == api.ViewSignalTime && req.Section == "statistics" {
		out.Status, out.ReasonCode = "history_unavailable", "history_not_supported"
		return out, nil
	}
	switch req.Section {
	case "people":
		out.Status, out.ReasonCode = "not_connected", "registry_people_not_connected"
		return out, nil
	case "credit":
		out.Status, out.ReasonCode = "not_connected", "credit_source_not_connected"
		return out, nil
	}
	var dataSec dataapi.OrganizationDossierSection
	switch req.Section {
	case "summary":
		dataSec = dataapi.OrganizationDossierSectionSummary
	case "registration":
		dataSec = dataapi.OrganizationDossierSectionRegistration
	case "won_history":
		dataSec = dataapi.OrganizationDossierSectionWonHistory
	case "procured_history":
		dataSec = dataapi.OrganizationDossierSectionProcuredHistory
	case "supplied_brands":
		dataSec = dataapi.OrganizationDossierSectionSuppliedBrands
	case "statistics":
		dataSec = dataapi.OrganizationDossierSectionStatistics
	default:
		return nil, fmt.Errorf("dataplane：组织没有分区 %q", req.Section)
	}
	wireBasis, err := toDataAPIBasis(req.Basis)
	if err != nil {
		return nil, err
	}
	dossierReq := dataapi.OrganizationDossierRequest{
		OrgID: req.Object.ID,
		Basis: wireBasis,
	}
	dossierReq.Section.SetTo(dataSec)
	if dataSec == dataapi.OrganizationDossierSectionWonHistory ||
		dataSec == dataapi.OrganizationDossierSectionProcuredHistory ||
		dataSec == dataapi.OrganizationDossierSectionSuppliedBrands {
		dossierReq.Limit.SetTo(200)
	}
	res, err := reader.ReadOrganizationDossier(ctx, dossierReq)
	if err != nil {
		if isRouteNotWired(err) {
			return nil, api.ErrNotWired
		}
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotFound
	}
	if t, ok := res.AsOf.Get(); ok {
		out.AsOf = t.UTC()
	}

	var all []map[string]any
	switch req.Section {
	case "summary":
		out.TimeAxis = "observed"
		regAvail := "not_connected"
		if res.RegistryConfirmed {
			regAvail = "available"
		}
		item := map[string]any{
			"org_id":             res.OrgID,
			"requested_org_id":   res.RequestedOrgID,
			"name":               res.Name,
			"identity_basis":     string(res.IdentityBasis),
			"registry_confirmed": res.RegistryConfirmed,
			"source_coverage":    res.SourceCoverage,
			"section_availability": map[string]string{
				"summary":          "available",
				"registration":     regAvail,
				"people":           "not_connected",
				"credit":           "not_connected",
				"won_history":      "available",
				"procured_history": "available",
				"supplied_brands":  "available",
				"statistics":       "available",
			},
		}
		if u, ok := res.Uscc.Get(); ok {
			item["uscc"] = u
		}
		if ev, ok := res.UsccEvidenceRef.Get(); ok && ev != "" {
			item["uscc_evidence_ref"] = ev
		}
		if len(res.Aliases) > 0 {
			item["aliases"] = append([]string{}, res.Aliases...)
		}
		all = []map[string]any{item}
	case "registration":
		out.TimeAxis = "recorded"
		if !res.RegistryConfirmed || !res.Registration.IsSet() {
			out.Status, out.ReasonCode = "not_connected", "registry_source_not_connected"
			return out, nil
		}
		reg := res.Registration.Value
		all = []map[string]any{{
			"org_id":                  reg.OrgID,
			"version":                 reg.Version,
			"name":                    reg.Name,
			"uscc":                    reg.Uscc,
			"name_evidence_ref":       reg.NameEvidenceRef,
			"identifier_evidence_ref": reg.IdentifierEvidenceRef,
		}}
	case "won_history", "procured_history":
		out.TimeAxis = "observed"
		for _, it := range res.HistoryItems {
			if len(req.Categories) > 0 && !slices.ContainsFunc(it.Categories, func(c string) bool { return categoryMatchesAny(c, req.Categories) }) {
				continue
			}
			all = append(all, orgHistoryItemToMap(it))
		}
		if len(all) == 0 {
			out.Status = "empty"
			if len(res.HistoryItems) > 0 && len(req.Categories) > 0 {
				out.ReasonCode = "no_matching_categories"
			} else if req.Section == "won_history" {
				out.ReasonCode = "no_won_history"
			} else {
				out.ReasonCode = "no_procured_history"
			}
			if req.Basis.View == api.ViewSignalTime {
				if lc, ok := res.LaterCount.Get(); ok {
					later := int(lc)
					out.LaterCount = &later
				}
			}
			return out, nil
		}
		if req.Basis.View == api.ViewSignalTime {
			if lc, ok := res.LaterCount.Get(); ok {
				later := int(lc)
				out.LaterCount = &later
			}
		}
	case "supplied_brands":
		out.TimeAxis = "observed"
		for _, it := range res.SuppliedBrands {
			if len(req.Categories) > 0 && !slices.ContainsFunc(it.Categories, func(c string) bool { return categoryMatchesAny(c, req.Categories) }) {
				continue
			}
			all = append(all, orgSuppliedBrandToMap(it))
		}
		if len(all) == 0 {
			out.Status = "empty"
			if len(res.SuppliedBrands) > 0 && len(req.Categories) > 0 {
				out.ReasonCode = "no_matching_categories"
			} else {
				out.ReasonCode = "no_supplied_brands"
			}
			return out, nil
		}
	case "statistics":
		out.TimeAxis = "observed"
		out.StatsVersion = orgStatsVersion
		if !res.Statistics.IsSet() {
			out.Status, out.ReasonCode = "empty", "no_statistics"
			return out, nil
		}
		st := res.Statistics.Value
		rolesMap := make(map[string]int64, len(st.RolesBreakdown))
		for k, v := range st.RolesBreakdown {
			rolesMap[k] = v
		}
		item := map[string]any{
			"org_id":                res.OrgID,
			"name":                  res.Name,
			"identity_basis":        string(res.IdentityBasis),
			"registry_confirmed":    res.RegistryConfirmed,
			"mention_count":         st.MentionCount,
			"distinct_notice_count": st.DistinctNoticeCount,
			"award_count":           st.AwardCount,
			"buyer_count":           st.BuyerCount,
			"agency_count":          st.AgencyCount,
			"candidate_count":       st.CandidateCount,
			"supplier_count":        st.SupplierCount,
			"total_award_cny":       st.TotalAwardCny,
			"total_budget_cny":      st.TotalBudgetCny,
			"roles_breakdown":       rolesMap,
			"top_regions":           append([]string{}, st.TopRegions...),
			"top_categories":        append([]string{}, st.TopCategories...),
		}
		if v, ok := st.SoloAwardCny.Get(); ok {
			item["solo_award_cny"] = v
		}
		if v, ok := st.ConsortiumAwardCny.Get(); ok {
			item["consortium_award_cny"] = v
		}
		if v, ok := st.ConsortiumAwardProRataCny.Get(); ok {
			item["consortium_award_pro_rata_cny"] = v
		}
		if v, ok := st.ConsortiumAttributionMode.Get(); ok && string(v) != "" {
			item["consortium_attribution_mode"] = string(v)
		}
		if u, ok := res.Uscc.Get(); ok {
			item["uscc"] = u
		}
		if ev, ok := res.UsccEvidenceRef.Get(); ok && ev != "" {
			item["uscc_evidence_ref"] = ev
		}
		regAvail := "not_connected"
		if res.RegistryConfirmed {
			regAvail = "available"
		}
		item["section_availability"] = map[string]string{
			"summary":          "available",
			"registration":     regAvail,
			"people":           "not_connected",
			"credit":           "not_connected",
			"won_history":      "available",
			"procured_history": "available",
			"supplied_brands":  "available",
			"statistics":       "available",
		}
		if len(res.Aliases) > 0 {
			item["aliases"] = append([]string{}, res.Aliases...)
		}
		if fs, ok := st.FirstSeenAt.Get(); ok {
			item["first_seen_at"] = fs.UTC().Format(time.RFC3339)
		}
		if ls, ok := st.LastSeenAt.Get(); ok {
			item["last_seen_at"] = ls.UTC().Format(time.RFC3339)
		}
		all = []map[string]any{item}
	}
	items, next, err := page(all, req.Cursor, req.Limit)
	if err != nil {
		return nil, err
	}
	out.Status, out.Items, out.NextCursor = "ok", items, next
	return out, nil
}
