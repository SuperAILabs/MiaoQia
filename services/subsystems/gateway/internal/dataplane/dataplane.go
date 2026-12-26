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
	"unicode/utf8"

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
		var de *dataread.Error
		if errors.As(err, &de) && de.Status == 403 {
			return nil, fmt.Errorf("%w: %w", api.ErrSourceRightsDenied, err)
		}
		return nil, err
	}
	if res == nil {
		return nil, api.ErrNotFound
	}
	ev := res.Evidence
	if ev.ID != id || res.Kind != dataapi.EvidenceReadKindDoc {
		return nil, errInvalid
	}
	srcURL := ev.SourceURL.Or("")
	reachable := strings.HasPrefix(srcURL, "http://") || strings.HasPrefix(srcURL, "https://")
	out := &api.Evidence{
		ID:              ev.ID,
		Kind:            "document",
		DisplayLevel:    string(ev.DisplayLevel),
		InfoDomain:      procDomain,
		SnapshotSavedAt: ev.ObservedAt.UTC(),
		Source: api.EvidenceSource{
			Name:      ev.SourceID,
			Title:     truncateRunes(ev.SourceTitle.Or(""), 500),
			URL:       srcURL,
			Reachable: reachable,
		},
		Snippet:     truncateRunes(ev.Snippet.Or(""), 4000),
		Context:     truncateRunes(ev.Context.Or(""), 20000),
		RecordKey:   truncateRunes(ev.RecordKey.Or(""), 500),
		RecordValue: truncateRunes(ev.RecordValue.Or(""), 4000),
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
	needRelated  bool
	mu           sync.Mutex
	byKey        map[string]*fact
	noticesByKey map[string]*fact
	missingByKey map[string]bool
}

type sectionFactCacheKey struct{}

// PrepareSectionCache installs a per-request cache on ctx so GetSection avoids duplicate GetFact calls between Resolve and Section.
func (PublicData) PrepareSectionCache(ctx context.Context, section string) context.Context {
	return context.WithValue(ctx, sectionFactCacheKey{}, &sectionFactCache{
		needRelated:  section == "parent_projects",
		byKey:        make(map[string]*fact, 1),
		noticesByKey: make(map[string]*fact),
		missingByKey: make(map[string]bool),
	})
}

func noticeCacheKey(id string, version int, basis dataread.Basis) string {
	cutoff := ""
	if basis.RecordedCutoff != nil && !basis.RecordedCutoff.IsZero() {
		cutoff = basis.RecordedCutoff.UTC().Format(time.RFC3339Nano)
	}
	return fmt.Sprintf("%s\x00%d\x00%s\x00%s", id, version, basis.View, cutoff)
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
var summaryFields = []string{"title", "stage", "has_open_lots", "trading_system", "method", "procurement_category", "project_code", "approval_code",
	"investment_project_id", "buyer", "agency", "project_owner", "location", "budget", "max_price", "award_amount", "first_published_at"}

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
	SourceURL       string               `json:"source_url,omitempty"`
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

type wireNoticeCluster struct {
	ClusterID    string
	ClusterStage string
	MemberCount  int64
	IsContentDup bool
	IsClusterRep bool
}

// fact 是一次读取得到的、已核对过对象与口径的事实。
type fact struct {
	meta        factMeta
	raw         map[string]any
	at          time.Time
	projectLink *wireProjectLink
	temporal    *wireNoticeTemporal
	sourceURL   string
	cluster     *wireNoticeCluster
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
		var de *dataread.Error
		if errors.As(err, &de) && de.Status == 403 {
			return nil, fmt.Errorf("%w: %w", api.ErrSourceRightsDenied, err)
		}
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
	return &fact{meta: meta, raw: raw, at: at, projectLink: res.ProjectLink, temporal: res.NoticeTemporal, sourceURL: res.SourceURL, related: res.RelatedProjects}, nil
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
	cache := sectionCacheFrom(ctx)
	out := make(map[string]*fact, len(refs))
	missingRefs := make([]noticeRef, 0, len(refs))
	seenQueued := make(map[string]bool, len(refs))
	for _, r := range refs {
		if _, ok := out[r.ID]; ok {
			continue
		}
		if cache != nil {
			key := noticeCacheKey(r.ID, r.Version, basis)
			cache.mu.Lock()
			cachedFact, hit := cache.noticesByKey[key]
			knownMissing := cache.missingByKey[key]
			cache.mu.Unlock()
			if hit && cachedFact != nil {
				out[r.ID] = cachedFact
				continue
			}
			if knownMissing {
				continue
			}
		}
		if !seenQueued[r.ID] {
			seenQueued[r.ID] = true
			missingRefs = append(missingRefs, r)
		}
	}
	if len(missingRefs) == 0 {
		if len(out) == 0 {
			return nil, fmt.Errorf("%w：全部成员公告均不可读", errInvalid)
		}
		return out, nil
	}

	batchReader, hasBatch := p.Data.(dataread.BatchFactReader)
	if !hasBatch || basis.View != "current" || len(missingRefs) == 1 {
		for _, r := range missingRefs {
			n, err := p.read(ctx, r.ID, basis, &r.Version)
			if err != nil {
				if errors.Is(err, api.ErrNotFound) {
					if cache != nil {
						key := noticeCacheKey(r.ID, r.Version, basis)
						cache.mu.Lock()
						cache.missingByKey[key] = true
						cache.mu.Unlock()
					}
					continue
				}
				return nil, err
			}
			if n.meta.InfoDomain != procDomain {
				return nil, fmt.Errorf("%w：公告信息领域", errInvalid)
			}
			out[r.ID] = n
			if cache != nil {
				key := noticeCacheKey(r.ID, r.Version, basis)
				cache.mu.Lock()
				cache.noticesByKey[key] = n
				cache.mu.Unlock()
			}
		}
		if len(out) == 0 {
			return nil, fmt.Errorf("%w：全部成员公告均不可读", errInvalid)
		}
		return out, nil
	}

	reqBasis := dataapi.Basis{View: dataapi.BasisViewCurrent}
	reqBasis.RecordedCutoff.SetToNull()
	for start := 0; start < len(missingRefs); start += 64 {
		end := min(start+64, len(missingRefs))
		chunk := missingRefs[start:end]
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
		respClusters, _ := resp.NoticeClusters.Get()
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
			var nc *wireNoticeCluster
			if cl, ok := respClusters[meta.ID]; ok {
				nc = &wireNoticeCluster{
					ClusterID:    cl.ClusterID,
					ClusterStage: cl.ClusterStage,
					MemberCount:  cl.MemberCount,
					IsContentDup: cl.IsContentDup,
					IsClusterRep: cl.IsClusterRep,
				}
			}
			loaded := &fact{meta: meta, raw: raw, at: at, projectLink: pl, temporal: nt, cluster: nc}
			out[meta.ID] = loaded
			if cache != nil {
				key := noticeCacheKey(meta.ID, meta.Version, basis)
				cache.mu.Lock()
				cache.noticesByKey[key] = loaded
				cache.mu.Unlock()
			}
		}
		for _, r := range chunk {
			if _, ok := out[r.ID]; !ok && cache != nil {
				key := noticeCacheKey(r.ID, r.Version, basis)
				cache.mu.Lock()
				cache.missingByKey[key] = true
				cache.mu.Unlock()
			}
		}
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("%w：全部成员公告均不可读", errInvalid)
	}
	return out, nil
}

func dpOrgNameRaw(raw map[string]any, key string) string {
	obj, ok := raw[key].(map[string]any)
	if !ok {
		return ""
	}
	if s, ok := obj["name_raw"].(string); ok {
		return strings.TrimSpace(s)
	}
	return ""
}

func effectiveFactRegionCode(f *fact) string {
	if f == nil {
		return ""
	}
	var rawCode string
	if loc, ok := f.raw["location"].(map[string]any); ok {
		if code, _ := loc["code"].(string); region.MatchString(code) && code != "000000" && code != "100000" {
			return code
		} else if code != "000000" && code != "100000" {
			rawCode = strings.TrimSpace(code)
		}
	}
	var sourceIDs []string
	seenSID := map[string]bool{}
	addSID := func(s string) {
		if sid, ok := strings.CutPrefix(strings.TrimSpace(s), "public:"); ok {
			sid = strings.TrimSpace(sid)
			if sid != "" && !seenSID[sid] {
				seenSID[sid] = true
				sourceIDs = append(sourceIDs, sid)
			}
		}
	}
	switch rawTags := f.raw["rights_tags"].(type) {
	case []any:
		for _, rt := range rawTags {
			if s, ok := rt.(string); ok {
				addSID(s)
			}
		}
	case []string:
		for _, s := range rawTags {
			addSID(s)
		}
	}
	firstSID := ""
	if len(sourceIDs) > 0 {
		firstSID = sourceIDs[0]
	}
	hints := canon.RegionHints{
		Title:            dpTextVal(f.raw["title"]),
		BuyerName:        dpOrgNameRaw(f.raw, "buyer"),
		ProjectOwnerName: dpOrgNameRaw(f.raw, "project_owner"),
		ProjectCode:      dpTextVal(f.raw["project_code"]),
		ApprovalCode:     dpTextVal(f.raw["approval_code"]),
	}
	derived := canon.EffectiveRegionCodeWithHints(rawCode, firstSID, nil, hints)
	if region.MatchString(derived) && derived != "000000" && derived != "100000" {
		return derived
	}
	if len(sourceIDs) > 1 {
		unanimous := ""
		for _, sid := range sourceIDs {
			cand := canon.EffectiveRegionCodeWithHints("", sid, nil, canon.RegionHints{})
			if !region.MatchString(cand) || cand == "000000" || cand == "100000" {
				continue
			}
			if unanimous == "" {
				unanimous = cand
			} else if unanimous != cand {
				// Conflicting regional portals: refuse to fabricate a single region.
				if len(unanimous) == 6 && len(cand) == 6 && unanimous[:2] == cand[:2] {
					unanimous = unanimous[:2] + "0000"
				} else {
					return ""
				}
			}
		}
		if unanimous != "" {
			return unanimous
		}
	}
	return ""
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
	obj := &api.Object{ID: id, RequestedID: id, Type: "procurement_project", Name: name, InfoDomain: procDomain, Region: effectiveFactRegionCode(f)}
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
	title := dpTextVal(f.raw["title"])
	ntCur, _ := notice["notice_type"].(string)
	procCatCur, _ := f.raw["procurement_category"].(string)
	isRejNotice := (ntCur == "award" || ntCur == "contract") && canon.IsNonAwardRejectionTitle(title)
	if isRejNotice {
		delete(notice, "award_amount")
	} else if awMap, okAw := notice["award_amount"].(map[string]any); okAw && isImplausibleNoticeAwardMoney(awMap, title, procCatCur) {
		delete(notice, "award_amount")
	}
	if rawLots, ok := notice["lots"].([]any); ok {
		procCat, _ := f.raw["procurement_category"].(string)
		noticeAw, _ := f.raw["award_amount"].(map[string]any)
		var awardPrices []map[string]any
		seenWP := map[string]bool{}
		normLots := make([]any, 0, len(rawLots))
		var topSMEVal bool
		hasTopSME := false
		for _, l := range rawLots {
			if lot, okLot := l.(map[string]any); okLot {
				nl := normalizeLotBiddersWithContext(lot, title, procCat, len(rawLots), noticeAw)
				if isRejNotice {
					cloned := make(map[string]any, len(nl))
					for k, v := range nl {
						if k == "winners" || k == "award_amount" || k == "bid_results" {
							continue
						}
						cloned[k] = v
					}
					nl = cloned
				} else {
					lotWins, lotCands := collectNoticeLotWinnersForSummary(f.raw, nl, len(rawLots), &awardPrices, seenWP)
					needClone := false
					if _, hasW := nl["winners"]; !hasW && len(lotWins) > 0 {
						needClone = true
					}
					if _, hasC := nl["candidates"]; !hasC && len(lotCands) > 0 {
						needClone = true
					}
					if needClone {
						cloned := make(map[string]any, len(nl)+2)
						for k, v := range nl {
							cloned[k] = v
						}
						if _, hasW := cloned["winners"]; !hasW && len(lotWins) > 0 {
							cloned["winners"] = lotWins
						}
						if _, hasC := cloned["candidates"]; !hasC && len(lotCands) > 0 {
							cloned["candidates"] = lotCands
						}
						nl = cloned
					}
				}
				if sv, okS := nl["sme_reserved"].(bool); okS {
					hasTopSME = true
					if sv {
						topSMEVal = true
					}
				}
				normLots = append(normLots, nl)
			}
		}
		// Fallback: for contract notices lacking lot winners, surface contract.supplier.
		if nt, _ := notice["notice_type"].(string); nt == "contract" && !isRejNotice && len(normLots) > 0 {
			if ctr, okC := f.raw["contract"].(map[string]any); okC {
				if sup, okS := ctr["supplier"].(map[string]any); okS {
					if l0, okL := normLots[0].(map[string]any); okL {
						if _, hasW := l0["winners"]; !hasW {
							cloned := make(map[string]any, len(l0)+1)
							for k, v := range l0 {
								cloned[k] = v
							}
							cloned["winners"] = []any{map[string]any{"bidder": sup, "stage": "contract", "is_winner": true}}
							normLots[0] = cloned
						}
					}
				}
				if _, hasAw := notice["award_amount"]; !hasAw {
					if ak, _ := ctr["amount_kind"].(string); ak != "ceiling" && ak != "estimated" {
						if camt, okA := ctr["amount"].(map[string]any); okA && hasPositiveMoneyMap(camt) && !isImplausibleNoticeAwardMoney(camt, title, procCatCur) {
							notice["award_amount"] = camt
						}
					}
				}
			}
		}
		// Derive top-level award_amount from single/summed positive CNY award prices when missing.
		if _, hasAw := notice["award_amount"]; !hasAw && len(awardPrices) > 0 {
			if len(awardPrices) == 1 && hasPositiveMoneyMap(awardPrices[0]) {
				notice["award_amount"] = awardPrices[0]
			} else {
				sum := new(big.Rat)
				cnt := 0
				allCNY := true
				for _, pm := range awardPrices {
					if !hasPositiveMoneyMap(pm) {
						continue
					}
					cur, _ := pm["currency"].(string)
					if cur != "" && cur != "CNY" {
						allCNY = false
						break
					}
					valStr, _ := pm["value"].(string)
					if valStr == "" {
						continue
					}
					r, okR := new(big.Rat).SetString(strings.TrimSpace(valStr))
					if !okR || r.Sign() <= 0 {
						continue
					}
					sum.Add(sum, r)
					cnt++
				}
				if allCNY && cnt >= 1 && sum.Sign() > 0 {
					notice["award_amount"] = map[string]any{
						"value":    sum.FloatString(2),
						"currency": "CNY",
					}
				}
			}
		}
		// Hoist sme_reserved when derived from any lot.
		if _, hasTop := notice["sme_reserved"]; !hasTop && hasTopSME {
			notice["sme_reserved"] = topSMEVal
		}
		notice["lots"] = normLots
	}
	if _, hasElig := notice["eligibility"]; !hasElig {
		if elig := extractEligibility(f, nil); len(elig) > 0 {
			notice["eligibility"] = elig
		}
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
	reg := effectiveFactRegionCode(f)
	return &api.NoticeData{
		ID:         f.meta.ID,
		Version:    f.meta.Version,
		ProjectID:  projID,
		Region:     reg,
		InfoDomain: f.meta.InfoDomain,
		AsOf:       f.at,
		SourceURL:  f.sourceURL,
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
		items, next, anchorNext, err := pageStable(req.Section, all, req.Cursor, req.AnchorCursor, req.Limit)
		if err != nil {
			return nil, err
		}
		out.Status, out.Items, out.NextCursor, out.AnchorNext = "ok", items, next, anchorNext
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
		for _, k := range []string{"budget", "max_price", "award_amount"} {
			if m, ok := item[k].(map[string]any); ok && !isPositiveMoneyMap(m) {
				delete(item, k)
			}
		}
		item["id"], item["version"] = f.meta.ID, f.meta.Version
		if st, ok := item["stage"].(string); ok && st != "" {
			item["project_stage"] = st
		}
		enrichSummaryFromLots(item, f.raw["lots"])
		members, memErr := p.readProjectMembersIfPresent(ctx, req.Basis, f)
		if memErr != nil {
			return nil, memErr
		}
		ppLots, _ := f.raw["lots"].([]any)
		enrichSummaryBudgetAndMaxPriceFromMembers(item, members, len(ppLots))
		if shouldEnrichSummaryFromNoticeRefs(f.raw, item) {
			if err := enrichSummaryFromNoticeRefsWithLotContext(item, members, true, f.raw["lots"]); err != nil {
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
		projTitle := dpTextVal(f.raw["title"])
		projProcCat, _ := f.raw["procurement_category"].(string)
		projAw, _ := f.raw["award_amount"].(map[string]any)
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
			all = append(all, normalizeLotBiddersWithContext(lot, projTitle, projProcCat, len(lots), projAw))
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
					all = append(all, normalizeLotBiddersWithContext(synth, projTitle, projProcCat, 1, projAw))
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
					normSynth := normalizeLotBiddersWithContext(synth, projTitle, projProcCat, 1, projAw)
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
	items, next, anchorNext, err := pageStable(req.Section, all, req.Cursor, req.AnchorCursor, req.Limit)
	if err != nil {
		return nil, err
	}
	out.Status, out.Items, out.NextCursor, out.AnchorNext = "ok", items, next, anchorNext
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
		if !isPositiveMoneyMap(m) {
			return nil, false
		}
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
	if strings.EqualFold(currency, "CNY") && sum.Cmp(maxPlausibleCNY) > 0 {
		return nil, false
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
	eligConsortiumRuleCueRe = regexp.MustCompile(`不得|须|应当|要求|不超过|协议|具备|资质|接受联合体|不接受|联合体投标`)
	eligOrgRosterRe         = regexp.MustCompile(`(?:牵头人|联合体成员|成员单位|中标人|中标单位|中标供应商)[：:]|(?:有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|事务所)`)
	dpRebidTitleRe          = regexp.MustCompile(`二次|三次|第[二三四五2-9]次|重新招标|重招|再次`)
	emptyEligibilityStubRe  = regexp.MustCompile(`^(?:[（(]\s*\d+\s*[）)]\s*)?[^：:\n]{1,24}[：:]\s*[/／;；。、,，\-—_无暂无略详见附件\s]*$`)
	emptyEligibilityPuncRe  = regexp.MustCompile(`^[/／;；。、,，\-—_无暂无略\s]*$`)
	dpMedicalCategorySet    = map[string]bool{
		"medical_equipment":   true,
		"medical_consumables": true,
	}
	tlTitleStripRe      = regexp.MustCompile(`[\s\p{P}\p{S}]+`)
	tlBracketTagRe      = regexp.MustCompile(`(?:\s*(?:【[^】]*】|\[[^\]]*\]))+$`)
	tlEchoTailRe        = regexp.MustCompile(`(?:\s*(?:--+|[—–]+|-)\s*)([^\-—–]{8,})$`)
	tlNoticeSuffixRe    = regexp.MustCompile(`(?:公开|邀请|竞争性磋商|竞争性谈判|单一来源|资格预审)?(?:中标[（(]?成交[）)]?候选人|中标候选人|成交候选人|中标[（(]?成交[）)]?结果|中标结果|成交结果|招标|采购|中标|成交|变更|更正|澄清|答疑|终止|废标|流标|合同|验收)?(?:公告|公示|通知书|通知|信息)$`)
	footnoteLotPrefixRe = regexp.MustCompile(`^(?:(?:注|备注|附注|说明|特别说明|温馨提示|提示|友情提示|注\s*[一二三四五六七八九十\d])\s*[：:、.．,，]|[*※★●▲]\s*(?:注|说明|备注|上述|以上|本表))`)
	footnoteLotBodyRe   = regexp.MustCompile(`上述.{0,24}预估量|仅供参考|以实际.{0,12}为准`)
	footnoteLotPunctRe  = regexp.MustCompile(`[，,。；;]`)
	junkSectionLotKeys  = map[string]bool{
		"主要信息": true, "供货明细": true, "中标信息": true, "成交信息": true,
		"标的信息": true, "采购标的": true, "基本信息": true, "项目概况": true,
		"合同信息": true, "附件": true, "其他补充事宜": true,
		"中标（成交）信息": true, "中标(成交)信息": true,
	}
)

func isFootnoteLotKey(raw string) bool {
	s := strings.Join(strings.Fields(raw), " ")
	if s == "" || junkSectionLotKeys[s] {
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

var dataplaneChinaTZ = time.FixedZone("CST", 8*3600)

func timelineNoticeDay(raw map[string]any, field string) string {
	obj := raw[field]
	if ts, ok := parseGatewayInstant(obj); ok {
		return ts.In(dataplaneChinaTZ).Format("2006-01-02")
	}
	objMap, _ := obj.(map[string]any)
	val, _ := objMap["value"].(string)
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

func normalizeTimelineTitle(rawTitle string) string {
	t := strings.TrimSpace(canon.ToHalfwidthASCII(strings.TrimSpace(rawTitle)))
	t = tlBracketTagRe.ReplaceAllString(t, "")
	t = strings.TrimSpace(t)
	for range 2 {
		m := tlEchoTailRe.FindStringSubmatchIndex(t)
		if m == nil {
			break
		}
		tail := strings.TrimSpace(t[m[2]:m[3]])
		prefix := strings.TrimSpace(t[:m[0]])
		if utf8.RuneCountInString(tail) >= 8 && len(prefix) > len(tail) && strings.HasPrefix(prefix, tail) {
			t = prefix
			continue
		}
		break
	}
	if stripped := strings.TrimSpace(tlNoticeSuffixRe.ReplaceAllString(t, "")); utf8.RuneCountInString(stripped) >= 6 {
		t = stripped
	}
	return strings.ToLower(tlTitleStripRe.ReplaceAllString(t, ""))
}

func factEffectiveTime(n *fact) (time.Time, bool) {
	if n == nil {
		return time.Time{}, false
	}
	if n.raw != nil {
		if ts, ok := parseGatewayInstant(n.raw["published_at"]); ok {
			return ts, true
		}
	}
	if n.temporal != nil && n.temporal.PublishedAt != "" {
		if ts, ok := parseGatewayInstant(n.temporal.PublishedAt); ok {
			return ts, true
		}
	}
	if n.raw != nil {
		if ts, ok := parseGatewayInstant(n.raw["observed_at"]); ok {
			return ts, true
		}
	}
	if n.temporal != nil && n.temporal.FirstObservedAt != "" {
		if ts, ok := parseGatewayInstant(n.temporal.FirstObservedAt); ok {
			return ts, true
		}
	}
	return time.Time{}, false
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
	normTitle := normalizeTimelineTitle(titleVal)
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

type timelineGroupMeta struct {
	idx           int
	primaryID     string
	primarySource string
	noticeType    string
	normTitle     string
	lotSig        string
	clusterID     string
	effTime       time.Time
	hasEffTime    bool
	authDup       bool
	winnerKeys    map[string]bool
	awardAmt      *big.Rat
}

func extractTimelineWinnerKeys(raw map[string]any) map[string]bool {
	out := map[string]bool{}
	if raw == nil {
		return out
	}
	if lots, ok := raw["lots"].([]any); ok {
		for _, li := range lots {
			lot, ok := li.(map[string]any)
			if !ok {
				continue
			}
			brs, _ := lot["bid_results"].([]any)
			for _, bi := range brs {
				br, ok := bi.(map[string]any)
				if !ok {
					continue
				}
				if iw, okIW := br["is_winner"].(bool); okIW && !iw {
					continue
				}
				if b, okB := br["bidder"].(map[string]any); okB {
					if nm, _ := b["name_raw"].(string); strings.TrimSpace(nm) != "" {
						out[strings.TrimSpace(nm)] = true
					}
				}
			}
		}
	}
	if ctr, ok := raw["contract"].(map[string]any); ok {
		if s, okS := ctr["supplier"].(map[string]any); okS {
			if nm, _ := s["name_raw"].(string); strings.TrimSpace(nm) != "" {
				out[strings.TrimSpace(nm)] = true
			}
		}
	}
	return out
}

func timelineAwardNoticesConflict(g *timelineGroupMeta, nt string, curWinners map[string]bool, curAmt *big.Rat) bool {
	if nt != "award" && nt != "contract" {
		return false
	}
	if len(g.winnerKeys) > 0 && len(curWinners) > 0 {
		shared := false
		for k := range curWinners {
			if g.winnerKeys[k] {
				shared = true
				break
			}
		}
		if !shared {
			return true
		}
	}
	if g.awardAmt != nil && curAmt != nil && g.awardAmt.Sign() > 0 && curAmt.Sign() > 0 {
		diff := new(big.Rat).Sub(g.awardAmt, curAmt)
		if diff.Sign() < 0 {
			diff.Neg(diff)
		}
		maxVal := g.awardAmt
		if curAmt.Cmp(maxVal) > 0 {
			maxVal = curAmt
		}
		// Tol: max(1 CNY, 0.5%)
		tol := new(big.Rat).Mul(maxVal, big.NewRat(5, 1000))
		one := big.NewRat(1, 1)
		if tol.Cmp(one) < 0 {
			tol = one
		}
		if diff.Cmp(tol) > 0 {
			return true
		}
	}
	return false
}

type timelineCollapseIndex struct {
	keyToIdx map[string]int
	groups   []timelineGroupMeta
}

func newTimelineCollapseIndex() *timelineCollapseIndex {
	return &timelineCollapseIndex{keyToIdx: map[string]int{}}
}

// accept registers a member notice and returns (matchedIdx, upgraded, prevPrimaryID).
// matchedIdx >= 0 means the member collapsed into an existing timeline entry.
func (tc *timelineCollapseIndex) accept(noticeID string, n *fact) (int, bool, string) {
	curSrc := factPublicSourceID(n)
	isAuthDup := n != nil && n.cluster != nil && n.cluster.IsContentDup
	clusterID := ""
	if n != nil && n.cluster != nil {
		clusterID = strings.TrimSpace(n.cluster.ClusterID)
	}
	dk, hasDK := timelineDedupKey(n)
	nt := ""
	normTitle := ""
	lotSig := ""
	if n != nil && n.raw != nil {
		nt, _ = n.raw["notice_type"].(string)
		nt = strings.TrimSpace(nt)
		titleObj, _ := n.raw["title"].(map[string]any)
		tv, _ := titleObj["value"].(string)
		normTitle = normalizeTimelineTitle(tv)
		lotSig = timelineExplicitLotSig(n.raw)
	}
	ts, hasTs := factEffectiveTime(n)
	curWinners := extractTimelineWinnerKeys(n.raw)
	var curAwardAmt *big.Rat
	if nt == "award" || nt == "contract" {
		if awMap, ok := extractNoticeMoney(n.raw, "award_amount"); ok {
			if r, _, okR := moneyRatAndCurrency(awMap); okR {
				curAwardAmt = r
			}
		} else if ctr, ok := n.raw["contract"].(map[string]any); ok {
			if am, okA := ctr["amount"].(map[string]any); okA {
				if r, _, okR := moneyRatAndCurrency(am); okR {
					curAwardAmt = r
				}
			}
		}
	}

	matchedIdx := -1
	if hasDK {
		if idx, seen := tc.keyToIdx[dk]; seen {
			if !timelineAwardNoticesConflict(&tc.groups[idx], nt, curWinners, curAwardAmt) {
				matchedIdx = idx
			}
		}
	}
	if matchedIdx < 0 && nt != "" {
		for idx := range tc.groups {
			g := &tc.groups[idx]
			if g.noticeType != nt || g.lotSig != lotSig {
				continue
			}
			sameNormTitle := normTitle != "" && g.normTitle != "" && utf8.RuneCountInString(normTitle) >= 6 && g.normTitle == normTitle
			nearWindow := sameNormTitle && hasTs && g.hasEffTime && math.Abs(ts.Sub(g.effTime).Hours()) <= 72.0 && !timelineAwardNoticesConflict(g, nt, curWinners, curAwardAmt)
			authDupMatch := (isAuthDup || g.authDup) && (sameNormTitle || (clusterID != "" && g.clusterID == clusterID))
			if nearWindow || authDupMatch {
				matchedIdx = g.idx
				break
			}
		}
	}
	if matchedIdx >= 0 {
		g := &tc.groups[matchedIdx]
		if (!isAuthDup && g.authDup) || (!isAuthDup && g.primarySource == "national-public-resources" && curSrc != "" && curSrc != "national-public-resources") {
			prevID := g.primaryID
			g.primaryID = noticeID
			g.primarySource = curSrc
			g.authDup = false
			if hasTs {
				g.effTime = ts
				g.hasEffTime = true
			}
			return matchedIdx, true, prevID
		}
		return matchedIdx, false, ""
	}
	newIdx := len(tc.groups)
	if hasDK {
		tc.keyToIdx[dk] = newIdx
	}
	tc.groups = append(tc.groups, timelineGroupMeta{
		idx:           newIdx,
		primaryID:     noticeID,
		primarySource: curSrc,
		noticeType:    nt,
		normTitle:     normTitle,
		lotSig:        lotSig,
		clusterID:     clusterID,
		effTime:       ts,
		hasEffTime:    hasTs,
		authDup:       isAuthDup,
		winnerKeys:    curWinners,
		awardAmt:      curAwardAmt,
	})
	return -1, false, ""
}

func (tc *timelineCollapseIndex) count() int {
	return len(tc.groups)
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

func resolveMemberLotKeyForProject(rawKey, lotName, memberTitle string, memberLotCount int, ddlType, atKey, evRef string, ppLots []any) string {
	canonLK := canonicalLotKeyForProject(rawKey, ppLots)
	if len(ppLots) < 2 {
		return canonLK
	}
	for _, lr := range ppLots {
		if lm, ok := lr.(map[string]any); ok {
			if lk, _ := lm["lot_key"].(string); strings.TrimSpace(lk) == canonLK && canonLK != "" {
				return canonLK
			}
		}
	}
	low := strings.ToLower(strings.TrimSpace(rawKey))
	isDefaultKey := low == "" || low == "1" || low == "01" || low == "default" || low == "unpartitioned" || strings.TrimSpace(rawKey) == "默认"
	if !isDefaultKey || memberLotCount > 1 {
		return canonLK
	}
	if ddlType != "" && (evRef != "" || atKey != "") {
		matchKey := ""
		matchCount := 0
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
			ddls, _ := lm["deadlines"].([]any)
			lotMatched := false
			for _, dr := range ddls {
				dm, okD := dr.(map[string]any)
				if !okD {
					continue
				}
				dt, _ := dm["type"].(string)
				if strings.TrimSpace(dt) != ddlType {
					continue
				}
				atObj := dm["at"]
				if evRef != "" {
					if mAt, okM := atObj.(map[string]any); okM {
						if prov, okP := mAt["prov"].(map[string]any); okP {
							if er, _ := prov["evidence_ref"].(string); strings.TrimSpace(er) == evRef {
								lotMatched = true
								break
							}
						}
					}
				}
				if atKey != "" {
					lotAtKey := ""
					if t, okT := parseGatewayInstant(atObj); okT {
						if dt == "doc_obtain_end" {
							t = canon.NormalizeDayPrecisionDocObtainEnd(t, "")
						}
						lotAtKey = t.UTC().Format(time.RFC3339Nano)
					} else if mAt, okM := atObj.(map[string]any); okM {
						if v, okV := mAt["value"].(string); okV {
							lotAtKey = strings.TrimSpace(v)
						}
					} else if sAt, okS := atObj.(string); okS {
						lotAtKey = strings.TrimSpace(sAt)
					}
					if lotAtKey != "" && lotAtKey == atKey {
						lotMatched = true
						break
					}
				}
			}
			if lotMatched {
				matchKey = lk
				matchCount++
			}
		}
		if matchCount == 1 {
			return matchKey
		}
	}
	if ln := strings.TrimSpace(lotName); ln != "" {
		matchKey := ""
		matchCount := 0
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
			ppName := extractLotNameText(lm["name"])
			if ppName != "" && (ppName == ln || (utf8.RuneCountInString(ln) >= 4 && (strings.Contains(ppName, ln) || strings.Contains(ln, ppName)))) {
				matchKey = lk
				matchCount++
			}
		}
		if matchCount == 1 {
			return matchKey
		}
	}
	if mt := strings.TrimSpace(memberTitle); mt != "" {
		matchKey := ""
		matchCount := 0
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
			ppName := extractLotNameText(lm["name"])
			if ppName != "" && utf8.RuneCountInString(ppName) >= 4 && strings.Contains(mt, ppName) {
				matchKey = lk
				matchCount++
				continue
			}
			strippedLK := stripLotKeyPrefix(lk)
			if strippedLK != "" && !strings.HasPrefix(lk, "phase:") && !strings.HasPrefix(lk, "sub:") && utf8.RuneCountInString(strippedLK) >= 2 && strings.Contains(mt, strippedLK) {
				matchKey = lk
				matchCount++
			}
		}
		if matchCount == 1 {
			return matchKey
		}
	}
	return canonLK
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
			it = cloned
			changed = true
		} else if bm, ok := bObj.(map[string]any); ok && bVal != "" {
			if nb := canon.NormalizeBrand(bVal); nb != "" && nb != bVal {
				cloned := mapsCopyShallow(it)
				bmCopy := mapsCopyShallow(bm)
				bmCopy["value"] = nb
				cloned["brand"] = bmCopy
				it = cloned
				changed = true
			}
		}
		if mObj, ok := it["model"].(map[string]any); ok {
			if mVal, _ := mObj["value"].(string); mVal != "" {
				if cm := canon.CleanModelSurface(mVal); cm != "" && cm != mVal {
					cloned := mapsCopyShallow(it)
					mCopy := mapsCopyShallow(mObj)
					mCopy["value"] = cm
					cloned["model"] = mCopy
					it = cloned
					changed = true
				}
			}
		}
		out = append(out, it)
	}
	return out, changed
}

func mapsCopyShallow(src map[string]any) map[string]any {
	dst := make(map[string]any, len(src))
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func stampLotMetadataOnBidRows(rows []any, lotKey, lotName string) []any {
	lk := strings.TrimSpace(lotKey)
	ln := strings.TrimSpace(lotName)
	if len(rows) == 0 || (lk == "" && ln == "") {
		return rows
	}
	out := make([]any, 0, len(rows))
	for _, r := range rows {
		m, ok := r.(map[string]any)
		if !ok {
			out = append(out, r)
			continue
		}
		cloned := make(map[string]any, len(m)+2)
		for k, v := range m {
			cloned[k] = v
		}
		if lk != "" {
			if cur, _ := cloned["lot_key"].(string); strings.TrimSpace(cur) == "" {
				cloned["lot_key"] = lk
			}
		}
		if ln != "" {
			if cur, _ := cloned["lot_name"].(string); strings.TrimSpace(cur) == "" {
				cloned["lot_name"] = ln
			}
		}
		out = append(out, cloned)
	}
	return out
}

func collectLotAwardEvidenceRefs(lotAwards []map[string]any) []string {
	refs := make([]string, 0, len(lotAwards))
	seenRef := map[string]bool{}
	for _, la := range lotAwards {
		if pm, ok := la["prov"].(map[string]any); ok {
			if ev, _ := pm["evidence_ref"].(string); ev != "" && !seenRef[ev] {
				seenRef[ev] = true
				refs = append(refs, ev)
			}
		}
	}
	return refs
}

func cloneMoneyWithDerivedProv(m map[string]any) map[string]any {
	out := make(map[string]any, len(m)+4)
	for k, v := range m {
		out[k] = v
	}
	if pm, ok := m["prov"].(map[string]any); ok {
		provClone := make(map[string]any, len(pm))
		for pk, pv := range pm {
			provClone[pk] = pv
		}
		provClone["method"] = "derived"
		out["prov"] = provClone
	} else {
		out["prov"] = map[string]any{"method": "derived"}
	}
	return out
}

func moneyRatAndCurrency(m map[string]any) (*big.Rat, string, bool) {
	if !isPositiveMoneyMap(m) {
		return nil, "", false
	}
	rawVal, _ := m["value"].(string)
	r, ok := new(big.Rat).SetString(strings.TrimSpace(rawVal))
	if !ok {
		return nil, "", false
	}
	cur, _ := m["currency"].(string)
	return r, strings.TrimSpace(cur), true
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
	var lotAwardEvs []string
	seenAwardEv := map[string]bool{}
	addAwardEv := func(ev string) {
		if ev != "" && !seenAwardEv[ev] {
			seenAwardEv[ev] = true
			lotAwardEvs = append(lotAwardEvs, ev)
		}
	}
	var lotMaxPrices []map[string]any
	allLotsHaveMaxPrice := true
	for _, l := range lots {
		lot, ok := l.(map[string]any)
		if !ok {
			allLotsHaveMaxPrice = false
			continue
		}
		lkRaw, _ := lot["lot_key"].(string)
		lotKey := strings.TrimSpace(lkRaw)
		if isFootnoteLotKey(lotKey) {
			continue
		}
		lotName := extractLotNameText(lot["name"])
		dupMultiWinnerLot := false
		var dedupedLotWinners []any
		if lotWinners, ok := lot["winners"].([]any); ok {
			dedupedLotWinners = dedupeSingleLotWinners(lotWinners)
			if sig, isMulti := multiWinnerTableSignature(dedupedLotWinners); isMulti {
				if seenMultiWinnerSigs[sig] {
					dupMultiWinnerLot = true
				} else {
					seenMultiWinnerSigs[sig] = true
				}
			}
			if !dupMultiWinnerLot {
				stampedWins := stampLotMetadataOnBidRows(dedupedLotWinners, lotKey, lotName)
				winners = appendAggregatedWinners(winners, winnerIdxByName, seenWinIDs, stampedWins)
			}
		}
		if lotCandidates, ok := lot["candidates"].([]any); ok {
			stampedCands := stampLotMetadataOnBidRows(lotCandidates, lotKey, lotName)
			candidates = appendExpandedBidders(candidates, seenCandidates, stampedCands, true)
		}
		if !dupMultiWinnerLot {
			if aw, ok := lot["award_amount"].(map[string]any); ok && isPositiveMoneyMap(aw) {
				lotAwards = append(lotAwards, aw)
				beforeLen := len(lotAwardEvs)
				if pm, ok := aw["prov"].(map[string]any); ok {
					if ev, _ := pm["evidence_ref"].(string); ev != "" {
						addAwardEv(ev)
					}
				}
				if len(lotAwardEvs) == beforeLen {
					for _, wr := range dedupedLotWinners {
						wm, _ := wr.(map[string]any)
						if pr, ok := wm["price"].(map[string]any); ok {
							if pm, ok := pr["prov"].(map[string]any); ok {
								if ev, _ := pm["evidence_ref"].(string); ev != "" {
									addAwardEv(ev)
								}
							}
						}
					}
				}
			}
		}
		if mp, ok := lot["max_price"].(map[string]any); ok {
			if isPositiveMoneyMap(mp) {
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
			if len(lotAwards) >= 2 {
				summed["derived_sum"] = true
				summed["contributing_lot_count"] = len(lotAwards)
				if len(lotAwardEvs) > 0 {
					summed["contributing_evidence_refs"] = lotAwardEvs
				} else if refs := collectLotAwardEvidenceRefs(lotAwards); len(refs) > 0 {
					summed["contributing_evidence_refs"] = refs
				}
			}
			item["award_amount"] = summed
		}
	} else if existingAw, ok := item["award_amount"].(map[string]any); ok && len(lotAwards) >= 2 {
		if summed, okSum := sumSameCurrencyMoney(lotAwards); okSum {
			existRat, existCur, existOK := moneyRatAndCurrency(existingAw)
			sumRat, sumCur, sumOK := moneyRatAndCurrency(summed)
			if existOK && sumOK && existCur == sumCur && existRat.Cmp(sumRat) == 0 {
				exceedsAllLots := true
				for _, la := range lotAwards {
					lotRat, _, lotOK := moneyRatAndCurrency(la)
					if !lotOK || existRat.Cmp(lotRat) <= 0 {
						exceedsAllLots = false
						break
					}
				}
				if exceedsAllLots {
					refs := lotAwardEvs
					if len(refs) == 0 {
						refs = collectLotAwardEvidenceRefs(lotAwards)
					}
					if len(refs) > 0 {
						annotated := cloneMoneyWithDerivedProv(existingAw)
						annotated["derived_sum"] = true
						annotated["contributing_lot_count"] = len(lotAwards)
						annotated["contributing_evidence_refs"] = refs
						item["award_amount"] = annotated
					}
				}
			}
		}
	}
	if _, exists := item["max_price"]; !exists && allLotsHaveMaxPrice && len(lotMaxPrices) > 0 {
		if summed, ok := sumSameCurrencyMoney(lotMaxPrices); ok {
			item["max_price"] = summed
		}
	}
}

var maxPlausibleCNY = big.NewRat(50_000_000_000, 1)

func isPositiveMoneyMap(m map[string]any) bool {
	if m == nil {
		return false
	}
	val, ok := m["value"].(string)
	if !ok {
		return false
	}
	trimmed := strings.TrimSpace(val)
	if trimmed == "" {
		return false
	}
	r, okRat := new(big.Rat).SetString(trimmed)
	if !okRat || r.Sign() <= 0 {
		return false
	}
	cur, _ := m["currency"].(string)
	cur = strings.TrimSpace(cur)
	if cur == "" || strings.EqualFold(cur, "CNY") {
		if r.Cmp(maxPlausibleCNY) > 0 {
			return false
		}
	}
	return true
}

func extractNoticeMoney(raw map[string]any, key string) (map[string]any, bool) {
	if raw == nil {
		return nil, false
	}
	if m, ok := raw[key].(map[string]any); ok && isPositiveMoneyMap(m) {
		return m, true
	}
	rawLots, _ := raw["lots"].([]any)
	if len(rawLots) == 1 {
		if lot0, ok := rawLots[0].(map[string]any); ok {
			if m, ok := lot0[key].(map[string]any); ok && isPositiveMoneyMap(m) {
				return m, true
			}
		}
		return nil, false
	}
	if len(rawLots) > 1 {
		vals := make([]map[string]any, 0, len(rawLots))
		for _, l := range rawLots {
			lot, ok := l.(map[string]any)
			if !ok {
				return nil, false
			}
			m, ok := lot[key].(map[string]any)
			if !ok || !isPositiveMoneyMap(m) {
				return nil, false
			}
			vals = append(vals, m)
		}
		return sumSameCurrencyMoney(vals)
	}
	return nil, false
}

var (
	dpUnitRatePrefixRe        = regexp.MustCompile(`(?:(?:(?:年|综合|固定|控制)?单价(?:\s*(?:总价|合计|汇总|总计|小计))?(?:报价)?|费率|下浮率|折扣率|优惠率|让利率|报价率|取费率|收费率|得分|评标得分)(?:\s*[（(][^（()）]{1,12}[）)])?\s*[：:]|(?:单价|下浮|折扣|优惠)\s*[0-9])`)
	dpUnitRateCompoundTotalRe = regexp.MustCompile(`单价\s*(?:总价|合计|汇总|总计|小计|报价)`)
	dpExplicitTotalPriceRe    = regexp.MustCompile(`(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]`)
	dpUnitRateInlineRe        = regexp.MustCompile(`(?i)(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\p{Han}])`)
	dpMacroTotalInvestRe      = regexp.MustCompile(`项目总投资|工程总投资|计划总投资|批复总投资|概算总投资|总投资估算|估算总投资|投资总额|总投资|工程概算|项目概算|概算投资|投资估算`)
	dpLot1OrUnitRawRe         = regexp.MustCompile(`^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价`)
	dpEmallSmallOrderRe       = regexp.MustCompile(`网上超市|电子卖场|政采云超市|徽采商城|徽采云|商城直购|定点直购|竞价超市|电子商城|网上商城`)
	dpSmallFacilityOutlierRat = new(big.Rat).SetInt64(2_000_000_000)
	dpSmallFacilityTitleRe    = regexp.MustCompile(`学校|中学|小学|幼儿园|运动场|操场|村|社区|厕所|公厕|路灯|食堂|宿舍`)
	dpMajorInfraExemptRe      = regexp.MustCompile(`城中村|高速|铁路|地铁|轨道|机场|航道|港口|码头|跨海|水库|枢纽|大桥|特大桥|隧道|引水|调水|输水|核电|水电|电站|抽水蓄能|变电站|换流站|开发区|产业园|新区|片区|城市更新|EPC总承包|工程总承包`)
	dpWorksProjectTitleRe     = regexp.MustCompile(`建设项目|建设工程|改造工程|新建工程|扩建工程|改扩建|施工总承包|工程总承包|市政工程|道路工程|公路工程|水利工程`)
	dpSmallOrderExemptRe      = regexp.MustCompile(`网上超市|电子卖场|协议供货|商城直购|政采云超市|徽采商城|徽采云|竞价超市|定点直购|电子商城|网上商城|零星|维修|维保|保养|检测|测绘|评估|咨询|审计|监理|代理|印刷|耗材|配件`)
	dpTenThousandRat          = big.NewRat(10_000, 1)
	dpThousandRat             = big.NewRat(1_000, 1)
	dpRatio105                = big.NewRat(105, 100)
	dpRatio115                = big.NewRat(115, 100)
	dpRatio150                = big.NewRat(150, 100)
	dpRatio10                 = big.NewRat(10, 1)
)

func parsePositiveCNYRat(m map[string]any) (*big.Rat, bool) {
	if !isPositiveMoneyMap(m) {
		return nil, false
	}
	cur, _ := m["currency"].(string)
	cur = strings.TrimSpace(cur)
	if cur != "" && !strings.EqualFold(cur, "CNY") {
		return nil, false
	}
	val, _ := m["value"].(string)
	r, ok := new(big.Rat).SetString(strings.TrimSpace(val))
	if !ok || r.Sign() <= 0 {
		return nil, false
	}
	return r, true
}

func isUnitRateOrTinyNonEmallMoney(m map[string]any, title string) bool {
	if m == nil {
		return false
	}
	raw, _ := m["raw"].(string)
	if raw != "" {
		hasExplicitTotal := dpExplicitTotalPriceRe.MatchString(dpUnitRateCompoundTotalRe.ReplaceAllString(raw, ""))
		if (dpUnitRatePrefixRe.MatchString(raw) && !hasExplicitTotal) || (!hasExplicitTotal && dpUnitRateInlineRe.MatchString(raw)) {
			return true
		}
	}
	if r, ok := parsePositiveCNYRat(m); ok && r.Cmp(dpThousandRat) < 0 {
		if !dpEmallSmallOrderRe.MatchString(title) {
			return true
		}
	}
	return false
}

func isImplausibleNoticeAwardMoney(m map[string]any, title, procCat string) bool {
	if isUnitRateOrTinyNonEmallMoney(m, title) {
		return true
	}
	r, ok := parsePositiveCNYRat(m)
	if !ok {
		return false
	}
	if r.Cmp(dpSmallFacilityOutlierRat) >= 0 && dpSmallFacilityTitleRe.MatchString(title) && !dpMajorInfraExemptRe.MatchString(title) {
		return true
	}
	if r.Cmp(dpTenThousandRat) < 0 {
		raw, _ := m["raw"].(string)
		if !strings.Contains(raw, "万") && !strings.Contains(raw, "亿") {
			if (procCat == "works" || dpWorksProjectTitleRe.MatchString(title)) && !dpSmallOrderExemptRe.MatchString(title) {
				return true
			}
		}
	}
	return false
}

func isInflatedMacroBudgetVsMaxPrice(b, mp map[string]any, procCat string) bool {
	bRat, okB := parsePositiveCNYRat(b)
	mpRat, okMP := parsePositiveCNYRat(mp)
	if !okB || !okMP || mpRat.Cmp(dpTenThousandRat) < 0 {
		return false
	}
	mpRaw, _ := mp["raw"].(string)
	if mpRaw != "" && dpLot1OrUnitRawRe.MatchString(mpRaw) {
		return false
	}
	bRaw, _ := b["raw"].(string)
	budgetIsMacro := bRaw != "" && dpMacroTotalInvestRe.MatchString(bRaw)
	if bRat.Cmp(new(big.Rat).Mul(mpRat, dpRatio10)) > 0 && !budgetIsMacro {
		return false
	}
	if budgetIsMacro && bRat.Cmp(new(big.Rat).Mul(mpRat, dpRatio105)) > 0 {
		return true
	}
	if bRat.Cmp(new(big.Rat).Mul(mpRat, dpRatio150)) > 0 {
		return true
	}
	if procCat == "works" && bRat.Cmp(new(big.Rat).Mul(mpRat, dpRatio115)) > 0 {
		return true
	}
	return false
}

// enrichSummaryBudgetAndMaxPriceFromMembers fills missing project-level budget and max_price
// from linked member notices (latest-first) without touching winners/award_amount.
func enrichSummaryBudgetAndMaxPriceFromMembers(item map[string]any, members []*fact, ppLotCount int) {
	_, hasBudget := item["budget"]
	_, hasMaxPrice := item["max_price"]
	if hasBudget && hasMaxPrice {
		return
	}
	// On multi-lot projects (>=2 confirmed lots), never promote a single sub-package's
	// budget or max_price to project summary beside a multi-lot total award_amount.
	if ppLotCount >= 2 {
		return
	}
	procCat, _ := item["procurement_category"].(string)
	// Resolve max_price first so inflated macro parent-capex budgets are not re-injected beside it.
	if !hasMaxPrice {
		for i := len(members) - 1; i >= 0; i-- {
			n := members[i]
			if n == nil {
				continue
			}
			if mp, ok := extractNoticeMoney(n.raw, "max_price"); ok {
				item["max_price"] = mp
				hasMaxPrice = true
				break
			}
		}
	}
	mpMap, _ := item["max_price"].(map[string]any)
	if !hasBudget {
		for i := len(members) - 1; i >= 0; i-- {
			n := members[i]
			if n == nil {
				continue
			}
			if b, ok := extractNoticeMoney(n.raw, "budget"); ok {
				if hasMaxPrice && isInflatedMacroBudgetVsMaxPrice(b, mpMap, procCat) {
					continue
				}
				item["budget"] = b
				hasBudget = true
				break
			}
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
		if n := byID[r.ID]; n != nil {
			members = append(members, n)
		}
	}
	return members, nil
}

func enrichSummaryFromNoticeRefsWithMembers(item map[string]any, members []*fact) error {
	return enrichSummaryFromNoticeRefsWithLotContext(item, members, true, nil)
}

func enrichSummaryFromNoticeRefsWithLotContext(item map[string]any, members []*fact, attachLotMeta bool, rawPPLots any) error {
	ppLotsSlice, _ := rawPPLots.([]any)
	var winners []any
	winnerIdxByName := map[string]int{}
	winnerStages := map[string]string{}
	seenWinIDs := map[string]bool{}
	var candidates []any
	candIdxsByName := map[string][]int{}
	disqCandNames := map[string]bool{}
	hasReplCandList := false
	var awardPrices []map[string]any
	var awardTopAmounts []map[string]any
	var contractAmounts []map[string]any
	seenContractAmts := map[string]bool{}
	seenAwardTopAmts := map[string]bool{}
	seenWinnerPriceKeys := map[string]bool{}
	resolveNoticeLotMeta := func(nTitle string, nLotCount int, lot map[string]any) (string, string) {
		if !attachLotMeta || lot == nil {
			return "", ""
		}
		lk, _ := lot["lot_key"].(string)
		ln := extractLotNameText(lot["name"])
		canonLK := resolveMemberLotKeyForProject(lk, ln, nTitle, nLotCount, "", "", "", ppLotsSlice)
		return canonLK, ln
	}

	for i := len(members) - 1; i >= 0; i-- {
		n := members[i]
		nTitle := dpTextVal(n.raw["title"])
		if _, hasMP := item["max_price"]; !hasMP && len(ppLotsSlice) < 2 {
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
		appendFoldedLotCands := func(rawLotCands []any, fromReplAmend bool) {
			folded := foldSameRankCandidateConsortiums(rawLotCands)
			for _, fc := range folded {
				fm, ok := fc.(map[string]any)
				if !ok {
					if fromReplAmend || !hasReplCandList {
						candidates = append(candidates, fc)
					}
					continue
				}
				leadName, normFC, hasNamed := normalizeBidRow(fm)
				if !hasNamed {
					if fromReplAmend || !hasReplCandList {
						candidates = append(candidates, fc)
					}
					continue
				}
				if disqCandNames[leadName] {
					continue
				}
				if !fromReplAmend && hasReplCandList {
					if matchIdx, okMatch := findMatchingCandidateIdx(candidates, candIdxsByName[leadName], normFC); okMatch {
						if prev, okP := candidates[matchIdx].(map[string]any); okP {
							if merged, changed := mergeBidRowFields(prev, normFC, leadName, false, false); changed {
								candidates[matchIdx] = merged
							}
						}
					}
					continue
				}
				if matchIdx, okMatch := findMatchingCandidateIdx(candidates, candIdxsByName[leadName], normFC); okMatch {
					if prev, okP := candidates[matchIdx].(map[string]any); okP {
						if merged, changed := mergeBidRowFields(prev, normFC, leadName, false, true); changed {
							candidates[matchIdx] = merged
						}
					}
					continue
				}
				candIdxsByName[leadName] = append(candIdxsByName[leadName], len(candidates))
				candidates = append(candidates, normFC)
			}
		}
		switch nt {
		case "amendment":
			if amObj, ok := n.raw["amendment"].(map[string]any); ok {
				if chs, ok := amObj["changes"].([]any); ok {
					for _, chRaw := range chs {
						ch, ok := chRaw.(map[string]any)
						if !ok {
							continue
						}
						fp, _ := ch["field_path"].(string)
						if fp != "/lots/0/bid_results" {
							continue
						}
						bef, ok := ch["before"].(map[string]any)
						if !ok {
							continue
						}
						if st, _ := bef["status"].(string); st != "disqualified" {
							continue
						}
						if bObj, ok := bef["bidder"].(map[string]any); ok {
							if leadName, _, hasNamed := normalizeBidRow(map[string]any{"bidder": bObj}); hasNamed {
								disqCandNames[leadName] = true
							}
						}
					}
				}
			}
			rawLots, _ := n.raw["lots"].([]any)
			replCount := 0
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
						if leadName, _, hasNamed := normalizeBidRow(br); hasNamed && disqCandNames[leadName] {
							continue
						}
						lotCands = appendExpandedBidders(lotCands, lotSeen, []any{br}, true)
					}
				}
				if len(lotCands) > 0 {
					replCount += len(lotCands)
					lotLK, lotLN := resolveNoticeLotMeta(nTitle, len(rawLots), lot)
					appendFoldedLotCands(stampLotMetadataOnBidRows(lotCands, lotLK, lotLN), true)
				}
			}
			if replCount >= 2 {
				hasReplCandList = true
			}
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
				lotLK, lotLN := resolveNoticeLotMeta(nTitle, len(rawLots), lot)
				appendFoldedLotCands(stampLotMetadataOnBidRows(lotCands, lotLK, lotLN), false)
			}
		case "award":
			noticePriceCountBefore := len(awardPrices)
			rawLots, _ := n.raw["lots"].([]any)
			for _, l := range rawLots {
				lot, ok := l.(map[string]any)
				if !ok {
					continue
				}
				lotLK, lotLN := resolveNoticeLotMeta(nTitle, len(rawLots), lot)
				lotWins, lotCands := collectNoticeLotWinnersForSummary(n.raw, lot, len(rawLots), &awardPrices, seenWinnerPriceKeys)
				if len(lotWins) > 0 {
					winners = appendAggregatedWinnersWithStage(winners, winnerIdxByName, seenWinIDs, winnerStages, stampLotMetadataOnBidRows(lotWins, lotLK, lotLN), "award", true)
				}
				appendFoldedLotCands(stampLotMetadataOnBidRows(lotCands, lotLK, lotLN), false)
			}
			if len(awardPrices) == noticePriceCountBefore {
				if aw, ok := n.raw["award_amount"].(map[string]any); ok && isPositiveMoneyMap(aw) {
					aKey := normMoneyKey(aw)
					if !seenAwardTopAmts[aKey] {
						seenAwardTopAmts[aKey] = true
						awardTopAmounts = append(awardTopAmounts, aw)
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
				if amt, ok := ctr["amount"].(map[string]any); ok && isPositiveMoneyMap(amt) {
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
					if attachLotMeta {
						if lots, _ := n.raw["lots"].([]any); len(lots) >= 1 {
							if lm, ok := lots[0].(map[string]any); ok {
								clk, cln := resolveNoticeLotMeta(nTitle, len(lots), lm)
								if clk != "" {
									synWin["lot_key"] = clk
								}
								if cln != "" {
									synWin["lot_name"] = cln
								}
							}
						}
					}
					winners = appendAggregatedWinnersWithStage(winners, winnerIdxByName, seenWinIDs, winnerStages, []any{synWin}, "contract", false)
				}
			}
			if ak != "ceiling" && ak != "estimated" {
				if amt, ok := ctr["amount"].(map[string]any); ok && isPositiveMoneyMap(amt) {
					cur, _ := amt["currency"].(string)
					val, _ := amt["value"].(string)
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
		collapser := newTimelineCollapseIndex()
		for _, m := range members {
			if m == nil {
				continue
			}
			collapser.accept(m.meta.ID, m)
		}
		return collapser.count()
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
		if ctr, ok := m.raw["contract"].(map[string]any); ok && len(ctr) > 0 {
			if ctr["supplier"] != nil || ctr["amount"] != nil || ctr["items"] != nil {
				substantive = true
			}
		}
		if nt, _ := m.raw["notice_type"].(string); nt == "award" || nt == "contract" {
			if amtMap, ok := m.raw["award_amount"].(map[string]any); ok {
				if val, _ := amtMap["value"].(string); strings.TrimSpace(val) != "" {
					substantive = true
				}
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
	if err := enrichSummaryFromNoticeRefsWithLotContext(synth, active, false, nil); err != nil {
		return nil
	}
	for _, copyKey := range []string{"budget", "max_price", "award_amount"} {
		if _, has := synth[copyKey]; !has {
			if v, ok := ppRaw[copyKey]; ok && v != nil {
				synth[copyKey] = v
			}
		}
	}
	if st, _ := ppRaw["stage"].(string); st == "announced" || st == "amended" || st == "intent" || st == "terminated" || st == "failed" {
		delete(synth, "winners")
		delete(synth, "award_amount")
	}
	if _, hasStatus := synth["status"]; !hasStatus {
		switch st, _ := ppRaw["stage"].(string); st {
		case "awarded", "contracted", "shortlisted", "candidate_published", "terminated", "failed", "accepted", "partially_accepted", "acceptance_failed":
			synth["status"] = st
		case "announced", "amended", "intent", "planned":
			synth["status"] = "open"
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
	ppLots, _ := f.raw["lots"].([]any)
	if !pickBrief(f.raw, "") {
		// Prefer latest amendment/tender decision_brief, then any member notice; skip partial-lot briefs on multi-lot projects.
		for _, wantType := range []string{"amendment", "tender", ""} {
			matched := false
			for i := len(members) - 1; i >= 0; i-- {
				m := members[i]
				if m == nil {
					continue
				}
				if len(ppLots) > 1 {
					if mLots, _ := m.raw["lots"].([]any); len(mLots) < len(ppLots) {
						continue
					}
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
	if _, hasSummary := out["summary"]; !hasSummary {
		if synth := synthesizeDeterministicDecisionBrief(f, members); synth != "" {
			out["summary"] = synth
			out["source"] = "deterministic_structured"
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

func setInstantValue(atObj any, ts time.Time) any {
	valStr := ts.UTC().Format(time.RFC3339)
	if mAt, ok := atObj.(map[string]any); ok {
		copied := make(map[string]any, len(mAt))
		for k, v := range mAt {
			copied[k] = v
		}
		copied["value"] = valStr
		return copied
	}
	return valStr
}

func extractBidSchedule(f *fact, members []*fact) []map[string]any {
	type schedRow struct {
		item        map[string]any
		atTime      time.Time
		hasAt       bool
		key         string
		dtype       string
		canonLK     string
		promotedDay bool
	}
	ppLots, _ := f.raw["lots"].([]any)
	rows := map[string]schedRow{}
	slotKeys := map[string][]string{}
	addDeadline := func(ddlMap map[string]any, lotKey, lotName, memberTitle string, memberLotCount int, noticeID, noticeType string, conds map[string]any, bodyPubAt time.Time, hasBodyPub, isFromProject bool, clearedThisMember map[string]bool) {
		dtype, _ := ddlMap["type"].(string)
		dtype = strings.TrimSpace(dtype)
		if dtype == "" {
			return
		}
		if strings.TrimSpace(lotKey) != "" && isFootnoteLotKey(lotKey) {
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
		promotedDay := false
		if okTime && dtype == "doc_obtain_end" {
			prec := ""
			if mAt, ok := atObj.(map[string]any); ok {
				prec, _ = mAt["precision"].(string)
			}
			norm := canon.NormalizeDayPrecisionDocObtainEnd(atTime, "")
			locNorm := norm.In(time.FixedZone("CST", 8*3600))
			promotedDay = prec == "day" || !norm.Equal(atTime) || (locNorm.Hour() == 23 && locNorm.Minute() == 59 && locNorm.Second() == 59)
			if !norm.Equal(atTime) {
				atTime = norm
				atObj = setInstantValue(atObj, norm)
			}
		}
		if okTime && hasBodyPub && isForwardScheduleDeadline(dtype) && atTime.Before(bodyPubAt.Add(-24*time.Hour)) {
			return
		}
		atKey := fmt.Sprint(atObj)
		evRef := ""
		if okTime {
			atKey = atTime.UTC().Format(time.RFC3339Nano)
		} else if mAt, ok := atObj.(map[string]any); ok {
			if v, ok := mAt["value"].(string); ok {
				atKey = strings.TrimSpace(v)
			}
		} else if sAt, ok := atObj.(string); ok {
			atKey = strings.TrimSpace(sAt)
		}
		if mAt, ok := atObj.(map[string]any); ok {
			if prov, okP := mAt["prov"].(map[string]any); okP {
				evRef, _ = prov["evidence_ref"].(string)
				evRef = strings.TrimSpace(evRef)
			}
		}
		canonLK := lotKey
		if !isFromProject {
			canonLK = resolveMemberLotKeyForProject(lotKey, lotName, memberTitle, memberLotCount, dtype, atKey, evRef, ppLots)
		} else {
			canonLK = canonicalLotKeyForProject(lotKey, ppLots)
		}
		slotKey := dtype + "|" + canonLK
		if isFromProject && len(slotKeys[slotKey]) > 0 {
			return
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
		rows[dedupeKey] = schedRow{
			item:        item,
			atTime:      atTime,
			hasAt:       okTime,
			key:         dedupeKey,
			dtype:       dtype,
			canonLK:     canonLK,
			promotedDay: promotedDay,
		}
		slotKeys[slotKey] = append(slotKeys[slotKey], dedupeKey)
	}
	collectFromRaw := func(raw map[string]any, noticeID, noticeType string, isFromProject bool) {
		if raw == nil {
			return
		}
		clearedThisMember := map[string]bool{}
		bodyPubAt, hasBodyPub := parseGatewayInstant(raw["published_at"])
		mTitle := dpTextVal(raw["title"])
		lots, _ := raw["lots"].([]any)
		mLotCount := len(lots)
		topConds, _ := raw["conditions"].(map[string]any)
		if topDDLs, ok := raw["deadlines"].([]any); ok {
			for _, dr := range topDDLs {
				if dm, ok := dr.(map[string]any); ok {
					addDeadline(dm, "", "", mTitle, mLotCount, noticeID, noticeType, topConds, bodyPubAt, hasBodyPub, isFromProject, clearedThisMember)
				}
			}
		}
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
					addDeadline(dm, lk, strings.TrimSpace(ln), mTitle, mLotCount, noticeID, noticeType, lConds, bodyPubAt, hasBodyPub, isFromProject, clearedThisMember)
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
	bidSubByLot := map[string]time.Time{}
	var anyBidSub time.Time
	hasAnyBidSub := false
	for _, r := range rows {
		if r.dtype == "bid_submission" && r.hasAt {
			if prev, ok := bidSubByLot[r.canonLK]; !ok || r.atTime.After(prev) {
				bidSubByLot[r.canonLK] = r.atTime
			}
			if !hasAnyBidSub || r.atTime.After(anyBidSub) {
				anyBidSub = r.atTime
				hasAnyBidSub = true
			}
		}
	}
	for k, r := range rows {
		if !r.promotedDay || !r.hasAt {
			continue
		}
		bidAt, ok := bidSubByLot[r.canonLK]
		if !ok && len(ppLots) <= 1 && hasAnyBidSub {
			bidAt, ok = anyBidSub, true
		}
		if !ok || !r.atTime.After(bidAt) {
			continue
		}
		r.atTime = bidAt
		r.item["at"] = setInstantValue(r.item["at"], bidAt)
		rows[k] = r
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
	ensureLot := func(lotKey, lotName, mTitle string, mLotCount int) map[string]any {
		key := resolveMemberLotKeyForProject(lotKey, lotName, mTitle, mLotCount, "", "", "", ppLots)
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
	absorbLot := func(lot map[string]any, mTitle string, mLotCount int) {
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
			if isEmptyEligibilityStub(tv) || isDisqualificationReasonText(tv) || canon.IsJunkRequirementText(tv) || canon.IsNonEligibilitySlotText(tv) {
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
				if vCond, ok := conds[ck]; ok && vCond != nil {
					if ck == "consortium_terms" && isWinningConsortiumRoster(ctVal) {
						continue
					}
					if ck == "imported_products" {
						var impVal string
						switch iv := vCond.(type) {
						case map[string]any:
							impVal, _ = iv["value"].(string)
						case string:
							impVal = iv
						}
						if canon.CleanCheckboxPolicy(impVal) == "" {
							continue
						}
					}
					hasSignal = true
					break
				}
			}
		}
		if !hasSignal {
			return
		}
		entry := ensureLot(lk, strings.TrimSpace(ln), mTitle, mLotCount)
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
					if cleaned := canon.CleanSMEPolicy(rawPol); cleaned != "" {
						if _, exists := entry["sme_policy"]; !exists {
							entry["sme_policy"] = cleaned
						}
					}
					if smeRes, ok := canon.ClassifySMEReserved(rawPol); ok {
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
					} else if ck == "imported_products" {
						switch iv := v.(type) {
						case map[string]any:
							rawImp, _ := iv["value"].(string)
							cleaned := canon.CleanCheckboxPolicy(rawImp)
							if cleaned == "" {
								continue
							}
							if cleaned != strings.TrimSpace(rawImp) {
								copied := make(map[string]any, len(iv))
								for mk, mv := range iv {
									copied[mk] = mv
								}
								copied["value"] = cleaned
								v = copied
							}
						case string:
							cleaned := canon.CleanCheckboxPolicy(iv)
							if cleaned == "" {
								continue
							}
							v = cleaned
						default:
							continue
						}
					}
					if _, exists := entry[ck]; !exists {
						entry[ck] = v
					}
				}
			}
			if _, exists := entry["consortium_allowed"]; !exists {
				if ctRaw, ok := conds["consortium_terms"]; ok {
					ctVal := dpTextVal(ctRaw)
					if ctVal != "" && !isWinningConsortiumRoster(ctVal) {
						if ca, okCA := canon.DeriveConsortiumFromText(ctVal); okCA {
							entry["consortium_allowed"] = ca
						}
					}
				}
			}
		}
		if len(cleanReqs) > 0 {
			for _, rr := range cleanReqs {
				rm, ok := rr.(map[string]any)
				if !ok {
					continue
				}
				tv := strings.TrimSpace(dpTextVal(rm["text"]))
				if tv == "" {
					continue
				}
				if _, exists := entry["sme_reserved"]; !exists {
					if smeRes, okSME := canon.ClassifySMEReserved(tv); okSME {
						entry["sme_reserved"] = smeRes
						if _, hasPol := entry["sme_policy"]; !hasPol {
							if cleaned := canon.CleanSMEPolicy(tv); cleaned != "" {
								entry["sme_policy"] = cleaned
							}
						}
					}
				}
				if _, exists := entry["consortium_allowed"]; !exists {
					if ca, okCA := canon.DeriveConsortiumFromText(tv); okCA {
						entry["consortium_allowed"] = ca
					}
				}
			}
		}
	}
	if lots, ok := f.raw["lots"].([]any); ok {
		fTitle := dpTextVal(f.raw["title"])
		for _, lr := range lots {
			if lm, ok := lr.(map[string]any); ok {
				absorbLot(lm, fTitle, len(lots))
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
		mTitle := dpTextVal(active[i].raw["title"])
		if lots, ok := active[i].raw["lots"].([]any); ok {
			for _, lr := range lots {
				if lm, ok := lr.(map[string]any); ok {
					absorbLot(lm, mTitle, len(lots))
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

func populateTimelineNoticeAwardAmount(raw, target map[string]any) {
	title := dpTextVal(raw["title"])
	procCat, _ := raw["procurement_category"].(string)
	nt, _ := target["notice_type"].(string)
	if (nt == "award" || nt == "contract") && canon.IsNonAwardRejectionTitle(title) {
		delete(target, "award_amount")
		return
	}
	if awMap, okAw := target["award_amount"].(map[string]any); okAw {
		if isImplausibleNoticeAwardMoney(awMap, title, procCat) {
			delete(target, "award_amount")
		} else if hasPositiveMoneyMap(awMap) {
			return
		}
	}
	if nt == "contract" {
		if ctr, okC := raw["contract"].(map[string]any); okC {
			if ak, _ := ctr["amount_kind"].(string); ak != "ceiling" && ak != "estimated" {
				if camt, okA := ctr["amount"].(map[string]any); okA && hasPositiveMoneyMap(camt) && !isImplausibleNoticeAwardMoney(camt, title, procCat) {
					target["award_amount"] = camt
					return
				}
			}
		}
	}
	if nt != "award" && nt != "contract" {
		return
	}
	rawLots, ok := raw["lots"].([]any)
	if !ok || len(rawLots) == 0 {
		return
	}
	noticeAw, _ := raw["award_amount"].(map[string]any)
	var awardPrices []map[string]any
	seenWP := map[string]bool{}
	for _, l := range rawLots {
		if lot, okLot := l.(map[string]any); okLot {
			nl := normalizeLotBiddersWithContext(lot, title, procCat, len(rawLots), noticeAw)
			collectNoticeLotWinnersForSummary(raw, nl, len(rawLots), &awardPrices, seenWP)
		}
	}
	if len(awardPrices) == 1 && hasPositiveMoneyMap(awardPrices[0]) && !isImplausibleNoticeAwardMoney(awardPrices[0], title, procCat) {
		target["award_amount"] = awardPrices[0]
		return
	}
	if len(awardPrices) > 1 {
		sum := new(big.Rat)
		cnt := 0
		allCNY := true
		for _, pm := range awardPrices {
			if !hasPositiveMoneyMap(pm) {
				continue
			}
			cur, _ := pm["currency"].(string)
			if cur != "" && cur != "CNY" {
				allCNY = false
				break
			}
			valStr, _ := pm["value"].(string)
			r, okR := new(big.Rat).SetString(strings.TrimSpace(valStr))
			if !okR || r.Sign() <= 0 {
				continue
			}
			sum.Add(sum, r)
			cnt++
		}
		if allCNY && cnt >= 1 && sum.Sign() > 0 {
			target["award_amount"] = map[string]any{
				"value":    sum.FloatString(2),
				"currency": "CNY",
			}
		}
	}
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
	rawCur := req.AnchorCursor
	if rawCur == "" {
		rawCur = req.Cursor
	}
	offset, v2, curErr := decodeSectionPageCursor(rawCur)
	if curErr != nil || (v2 == nil && offset > len(refs)) {
		return nil, fmt.Errorf("dataplane：分区游标无效")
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
		populateTimelineNoticeAwardAmount(n.raw, item)
		if nt, _ := n.raw["notice_type"].(string); nt == "amendment" || nt == "clarification" {
			round := noticeRoundMembers(id, loadedSoFar)
			if resolved := resolveAmendsNoticeIDs(id, n.raw, round, nil); len(resolved) > 0 {
				item["amendment"] = overlayAmendsNoticeIDs(item["amendment"], resolved)
			}
		}
		return item
	}

	prefetched, err := p.readBatchNoticeFacts(ctx, refs, basis)
	if err != nil {
		return nil, err
	}
	collapsed := make([]map[string]any, 0, len(refs))
	collapser := newTimelineCollapseIndex()
	loadedFacts := make([]*fact, 0, len(refs))
	for _, r := range refs {
		n := prefetched[r.ID]
		if n == nil {
			continue
		}
		loadedFacts = append(loadedFacts, n)
		if idx, upgraded, prevID := collapser.accept(r.ID, n); idx >= 0 {
			prim := collapsed[idx]
			dupIDs, _ := prim["duplicate_notice_ids"].([]string)
			if upgraded {
				upgradedItem := buildTimelineItem(r.ID, r.Version, n, loadedFacts)
				dupIDs = append(dupIDs, prevID)
				upgradedItem["duplicate_notice_ids"] = dupIDs
				upgradedItem["duplicate_count"] = len(dupIDs)
				collapsed[idx] = upgradedItem
			} else {
				dupIDs = append(dupIDs, r.ID)
				prim["duplicate_notice_ids"] = dupIDs
				prim["duplicate_count"] = len(dupIDs)
			}
			continue
		}
		collapsed = append(collapsed, buildTimelineItem(r.ID, r.Version, n, loadedFacts))
	}

	// Sort collapsed timeline items chronologically after overlaying temporal published_at,
	// with CST day bucket + lifecycle stage rank tie-break so same-day notices never invert.
	sortTimelineItems(collapsed)

	items, next, anchorNext, err := pageStable(req.Section, collapsed, req.Cursor, req.AnchorCursor, limit)
	if err != nil {
		return nil, err
	}
	out.Status, out.Items, out.NextCursor, out.AnchorNext = "ok", items, next, anchorNext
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

func timelineStageRank(nt string) int {
	switch nt {
	case "intent", "plan", "supplier_enrollment":
		return 0
	case "prequalification", "tender", "inquiry", "consultation", "negotiation", "single_source", "framework", "price_limit":
		return 1
	case "amendment", "clarification":
		return 2
	case "candidate":
		return 3
	case "award":
		return 4
	case "contract":
		return 5
	case "acceptance":
		return 6
	case "failure", "termination":
		return 7
	default:
		return 4
	}
}

func timelineItemTime(it map[string]any) (time.Time, bool) {
	for _, k := range []string{"effective_published_at", "published_at", "observed_at"} {
		raw, ok := it[k]
		if !ok || raw == nil {
			continue
		}
		switch v := raw.(type) {
		case time.Time:
			if !v.IsZero() {
				return v.UTC(), true
			}
		case string:
			if ts, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(v)); err == nil {
				return ts.UTC(), true
			}
		case map[string]any:
			if s, ok := v["value"].(string); ok {
				if ts, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(s)); err == nil {
					return ts.UTC(), true
				}
			}
		}
	}
	return time.Time{}, false
}

func sortTimelineItems(collapsed []map[string]any) {
	if len(collapsed) <= 1 {
		return
	}
	cst := time.FixedZone("CST", 8*3600)
	sort.SliceStable(collapsed, func(i, j int) bool {
		ti, oki := timelineItemTime(collapsed[i])
		tj, okj := timelineItemTime(collapsed[j])
		if oki != okj {
			return oki
		}
		if oki && okj {
			di := ti.In(cst).Format("2006-01-02")
			dj := tj.In(cst).Format("2006-01-02")
			if di != dj {
				return di < dj
			}
			ri := timelineStageRank(stringField(collapsed[i], "notice_type"))
			rj := timelineStageRank(stringField(collapsed[j], "notice_type"))
			if ri != rj {
				return ri < rj
			}
			if !ti.Equal(tj) {
				return ti.Before(tj)
			}
		}
		return stringField(collapsed[i], "notice_id") < stringField(collapsed[j], "notice_id")
	})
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
		var de *dataread.Error
		if errors.As(err, &de) && de.Status == 403 {
			return nil, fmt.Errorf("%w: %w", api.ErrSourceRightsDenied, err)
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
		if len(it.Roles) > 0 {
			roles := make([]string, 0, len(it.Roles))
			for _, r := range it.Roles {
				roles = append(roles, string(r))
			}
			entry.Roles = roles
		}
		if mt, ok := it.MatchType.Get(); ok && string(mt) != "" {
			entry.MatchType = string(mt)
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
		secAvail := map[string]string{
			"summary":          "available",
			"registration":     regAvail,
			"people":           "not_connected",
			"credit":           "not_connected",
			"won_history":      "available",
			"procured_history": "available",
			"supplied_brands":  "available",
			"statistics":       "available",
		}
		if res.SectionAvailability.IsSet() {
			for k, v := range res.SectionAvailability.Value {
				if v != "" {
					secAvail[k] = string(v)
				}
			}
		}
		item := map[string]any{
			"org_id":               res.OrgID,
			"requested_org_id":     res.RequestedOrgID,
			"name":                 res.Name,
			"identity_basis":       string(res.IdentityBasis),
			"registry_confirmed":   res.RegistryConfirmed,
			"source_coverage":      res.SourceCoverage,
			"section_availability": secAvail,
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
		if v, ok := st.TotalProcuredAwardCny.Get(); ok {
			item["total_procured_award_cny"] = v
		}
		if v, ok := st.OemChannelNoticeCount.Get(); ok {
			item["oem_channel_notice_count"] = v
		}
		if v, ok := st.OemChannelAwardCny.Get(); ok {
			item["oem_channel_award_cny"] = v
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
		secAvail := map[string]string{
			"summary":          "available",
			"registration":     regAvail,
			"people":           "not_connected",
			"credit":           "not_connected",
			"won_history":      "available",
			"procured_history": "available",
			"supplied_brands":  "available",
			"statistics":       "available",
		}
		if res.SectionAvailability.IsSet() {
			for k, v := range res.SectionAvailability.Value {
				if v != "" {
					secAvail[k] = string(v)
				}
			}
		}
		item["section_availability"] = secAvail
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
	items, next, anchorNext, err := pageStable(req.Section, all, req.Cursor, req.AnchorCursor, req.Limit)
	if err != nil {
		return nil, err
	}
	out.Status, out.Items, out.NextCursor, out.AnchorNext = "ok", items, next, anchorNext
	return out, nil
}
