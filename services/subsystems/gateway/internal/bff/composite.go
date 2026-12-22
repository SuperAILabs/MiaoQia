package bff

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	commerce "github.com/superailabs/miaoqia/services/subsystems/commerce/api"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

const maxBatchObjects = 20

// CompositeSectionResult 是复合对象读取或批量对象摘要中的单个分区结果。
type CompositeSectionResult struct {
	Section       string           `json:"section"`
	Status        string           `json:"status"`
	ReasonCode    string           `json:"reason_code,omitempty"`
	AsOf          *time.Time       `json:"as_of,omitempty"`
	TimeAxis      string           `json:"time_axis,omitempty"`
	CoverageStart string           `json:"coverage_start,omitempty"`
	StatsVersion  string           `json:"stats_version,omitempty"`
	Items         []map[string]any `json:"items"`
	Truncated     bool             `json:"truncated"`
	NextCursor    string           `json:"next_cursor,omitempty"`
	Capped        bool             `json:"capped,omitempty"`
	LaterCount    *int             `json:"later_count,omitempty"`
}

// BatchObjectsInput 是 POST /v1/objects/batch 的归一化请求。
type BatchObjectsInput struct {
	ObjectIDs    []string `json:"object_ids"`
	View         string   `json:"view"`
	SignalID     string   `json:"signal_id"`
	Sections     []string `json:"sections"`
	SectionLimit int      `json:"section_limit"`
	Mine         bool     `json:"mine"`
}

// BatchObjectItem 是批量对象摘要中的单个对象条目。
type BatchObjectItem struct {
	ObjectID       string                             `json:"object_id"`
	Status         string                             `json:"status"`
	ReasonCode     string                             `json:"reason_code,omitempty"`
	Object         *ObjectRef                         `json:"object,omitempty"`
	ObjectName     *ObjectName                        `json:"object_name,omitempty"`
	Sections       []string                           `json:"sections,omitempty"`
	SectionResults map[string]*CompositeSectionResult `json:"section_results,omitempty"`
	Meter          *Meter                             `json:"meter,omitempty"`
	Used           *int64                             `json:"used,omitempty"`
	Limit          *int64                             `json:"limit,omitempty"`
	ResetsAt       *time.Time                         `json:"resets_at,omitempty"`
}

// BatchObjectsResponse 是 POST /v1/objects/batch 的响应。
type BatchObjectsResponse struct {
	Basis              Basis             `json:"basis"`
	SignalContext      *SignalContext    `json:"signal_context,omitempty"`
	ContextUnavailable bool              `json:"signal_context_unavailable,omitempty"`
	Watermark          Watermark         `json:"watermark"`
	Items              []BatchObjectItem `json:"items"`
}

func isKnownSectionName(name string) bool {
	for _, list := range sections {
		if slices.Contains(list, name) {
			return true
		}
	}
	return false
}

func allAllowedSectionsHint(objType string) string {
	if allowed, ok := sections[objType]; ok {
		return strings.Join(allowed, ", ")
	}
	seen := make([]string, 0, 16)
	for _, list := range sections {
		for _, s := range list {
			if !slices.Contains(seen, s) {
				seen = append(seen, s)
			}
		}
	}
	return strings.Join(seen, ", ")
}

func parseCompositeSectionsCSV(csv string) ([]string, error) {
	parts := strings.Split(csv, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		s := strings.TrimSpace(p)
		if s == "" {
			return nil, &Error{Status: 400, Code: "invalid_request", Detail: "sections 参数不得包含空分区名"}
		}
		if !slices.Contains(out, s) {
			out = append(out, s)
		}
	}
	if len(out) == 0 {
		return nil, &Error{Status: 400, Code: "invalid_request", Detail: "sections 参数不能为空"}
	}
	return out, nil
}

func toCompositeSectionResult(sec *Section) *CompositeSectionResult {
	items := sec.Items
	if items == nil {
		items = []map[string]any{}
	}
	return &CompositeSectionResult{
		Section:       sec.Section,
		Status:        sec.Status,
		ReasonCode:    sec.ReasonCode,
		AsOf:          sec.AsOf,
		TimeAxis:      sec.TimeAxis,
		CoverageStart: sec.CoverageStart,
		StatsVersion:  sec.StatsVersion,
		Items:         items,
		Truncated:     sec.NextCursor != "" || sec.Capped,
		NextCursor:    sec.NextCursor,
		Capped:        sec.Capped,
		LaterCount:    sec.LaterCount,
	}
}

// PageComposite 返回对象页页头；当 sectionsCSV 非空时，在同一 Basis 与单次计量内同步加载指定分区到 section_results。
func (s *Service) PageComposite(ctx context.Context, objectID, viewName, signalID, key, sectionsCSV string, sectionLimit int, mine bool) (*Page, error) {
	if strings.TrimSpace(sectionsCSV) == "" {
		return s.Page(ctx, objectID, viewName, signalID, key)
	}
	reqSections, err := parseCompositeSectionsCSV(sectionsCSV)
	if err != nil {
		return nil, err
	}
	v, err := s.begin(ctx, viewName, signalID)
	if err != nil {
		return nil, err
	}
	if preparer, ok := s.Public.(interface {
		PrepareSectionCache(context.Context, string) context.Context
	}); ok {
		cacheSec := ""
		if slices.Contains(reqSections, "parent_projects") {
			cacheSec = "parent_projects"
		}
		ctx = preparer.PrepareSectionCache(ctx, cacheSec)
	}
	obj, err := s.resolve(ctx, objectID, v.basis)
	if err != nil {
		return nil, err
	}
	allowed := sections[obj.Type]
	for _, sec := range reqSections {
		if !slices.Contains(allowed, sec) {
			return nil, &Error{
				Status: 400,
				Code:   "invalid_request",
				Detail: fmt.Sprintf("对象类型 %s 不支持分区 %q；可用分区：%s", obj.Type, sec, allAllowedSectionsHint(obj.Type)),
			}
		}
	}
	if sectionLimit <= 0 || sectionLimit > pageLimit {
		sectionLimit = pageLimit
	}
	results := make(map[string]*CompositeSectionResult, len(reqSections))
	for _, sec := range reqSections {
		loaded, err := s.loadSectionData(ctx, v, obj, sec, mine, sectionLimit, "")
		if err != nil {
			return nil, err
		}
		results[sec] = toCompositeSectionResult(loaded)
	}
	m, err := s.meter(ctx, v.rc, commerce.ObjectView, obj.ID, requestKey(key))
	if err != nil {
		return nil, err
	}
	return &Page{
		Object:             objectOut(obj),
		Basis:              basisOut(v.basis),
		SignalContext:      v.signal,
		ContextUnavailable: v.unavailable,
		Sections:           sections[obj.Type],
		SectionResults:     results,
		Meter:              *m,
		Watermark:          Watermark{TenantID: v.rc.Tenant, Member: v.rc.Principal.ID, IssuedAt: s.now()},
	}, nil
}

// BatchObjects 有界批量解析最多 20 个同口径对象与轻量分区摘要，严格执行逐对象权限与父请求指纹幂等键协议。
func (s *Service) BatchObjects(ctx context.Context, input BatchObjectsInput, rawKey string) (*BatchObjectsResponse, error) {
	v, err := s.begin(ctx, input.View, input.SignalID)
	if err != nil {
		return nil, err
	}
	parentKey, explicitKey, err := validateBatchIdempotencyKey(rawKey)
	if err != nil {
		return nil, err
	}
	if len(input.ObjectIDs) == 0 || len(input.ObjectIDs) > maxBatchObjects {
		return nil, &Error{Status: 400, Code: "invalid_request", Detail: fmt.Sprintf("object_ids 数量须在 1 到 %d 之间", maxBatchObjects)}
	}
	reqSections := slices.Clone(input.Sections)
	if len(reqSections) == 0 {
		reqSections = []string{"summary"}
	} else {
		dedup := make([]string, 0, len(reqSections))
		for _, sec := range reqSections {
			if !isKnownSectionName(sec) {
				return nil, &Error{Status: 400, Code: "invalid_request", Detail: fmt.Sprintf("未知分区 %q；可用分区：%s", sec, allAllowedSectionsHint(""))}
			}
			if !slices.Contains(dedup, sec) {
				dedup = append(dedup, sec)
			}
		}
		reqSections = dedup
	}
	sectionLimit := input.SectionLimit
	if sectionLimit <= 0 {
		sectionLimit = 5
	} else if sectionLimit > pageLimit {
		sectionLimit = pageLimit
	}

	if explicitKey {
		canonicalReq := map[string]any{
			"object_ids":    input.ObjectIDs,
			"view":          v.basis.View,
			"signal_id":     input.SignalID,
			"sections":      reqSections,
			"section_limit": sectionLimit,
			"mine":          input.Mine,
		}
		if err := s.checkBatchParentAttempt(ctx, v.rc, "objects_batch", parentKey, canonicalReq); err != nil {
			return nil, err
		}
	}
	if preparer, ok := s.Public.(interface {
		PrepareSectionCache(context.Context, string) context.Context
	}); ok {
		cacheSec := ""
		if slices.Contains(reqSections, "parent_projects") {
			cacheSec = "parent_projects"
		}
		ctx = preparer.PrepareSectionCache(ctx, cacheSec)
	}

	const batchConcurrency = 6
	n := len(input.ObjectIDs)
	type resolvedSlot struct {
		obj *api.Object
		err error
	}
	resolved := make([]resolvedSlot, n)
	sem := make(chan struct{}, batchConcurrency)
	var wg sync.WaitGroup
	// Phase 1: Bounded-parallel object resolution.
	for i, id := range input.ObjectIDs {
		wg.Add(1)
		go func(idx int, objID string) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			if strings.HasPrefix(objID, "ntc_") {
				if s.Public == nil {
					resolved[idx] = resolvedSlot{err: failure(503, "public_data_unavailable")}
					return
				}
				reader, ok := s.Public.(api.NoticeReader)
				if !ok {
					resolved[idx] = resolvedSlot{err: failure(503, "public_data_unavailable")}
					return
				}
				nd, nerr := reader.ReadNotice(ctx, objID, v.basis)
				switch {
				case errors.Is(nerr, api.ErrNotFound):
					resolved[idx] = resolvedSlot{err: failure(404, "object_not_found")}
					return
				case errors.Is(nerr, api.ErrSourceRightsDenied):
					resolved[idx] = resolvedSlot{err: failure(403, "source_rights_denied")}
					return
				case nerr != nil:
					resolved[idx] = resolvedSlot{err: failure(503, "public_data_unavailable")}
					return
				case nd == nil || nd.ProjectID == "":
					resolved[idx] = resolvedSlot{err: failure(404, "notice_not_linked_to_project")}
					return
				}
				obj, err := s.resolve(ctx, nd.ProjectID, v.basis)
				resolved[idx] = resolvedSlot{obj: obj, err: err}
				return
			}
			obj, err := s.resolve(ctx, objID, v.basis)
			resolved[idx] = resolvedSlot{obj: obj, err: err}
		}(i, id)
	}
	wg.Wait()

	// Phase 2: Sequential metering in input order (preserves deterministic quota exhaustion).
	items := make([]BatchObjectItem, n)
	type meteredWork struct {
		idx     int
		obj     *api.Object
		allowed []string
		meter   *Meter
		secRes  map[string]*CompositeSectionResult
	}
	var toLoad []meteredWork
	okCount := 0
	exhaustedCount := 0
	var lastExh *Error
	for i, id := range input.ObjectIDs {
		rs := resolved[i]
		if rs.err != nil {
			var safe *Error
			if errors.As(rs.err, &safe) {
				switch safe.Status {
				case 404:
					items[i] = BatchObjectItem{ObjectID: id, Status: "not_found", ReasonCode: safe.Code}
				case 403:
					items[i] = BatchObjectItem{ObjectID: id, Status: "forbidden", ReasonCode: safe.Code, ObjectName: safe.Object}
				default:
					items[i] = BatchObjectItem{ObjectID: id, Status: "unavailable", ReasonCode: safe.Code}
				}
			} else {
				items[i] = BatchObjectItem{ObjectID: id, Status: "unavailable", ReasonCode: "public_data_unavailable"}
			}
			continue
		}
		obj := rs.obj
		subKey := deriveSubKey(parentKey, "objects_batch", obj.ID)
		m, err := s.meter(ctx, v.rc, commerce.ObjectView, obj.ID, subKey)
		if err != nil {
			var safe *Error
			if errors.As(err, &safe) && safe.Code == "quota.exhausted" {
				exhaustedCount++
				lastExh = safe
				used, limit, reset := safe.Used, safe.Limit, safe.ResetsAt.UTC()
				items[i] = BatchObjectItem{
					ObjectID:   obj.ID,
					Status:     "quota_exhausted",
					ReasonCode: "quota.exhausted",
					Used:       &used,
					Limit:      &limit,
					ResetsAt:   &reset,
				}
				continue
			}
			code := "metering_unavailable"
			if errors.As(err, &safe) && safe.Code != "" {
				code = safe.Code
			}
			items[i] = BatchObjectItem{ObjectID: obj.ID, Status: "unavailable", ReasonCode: code}
			continue
		}
		okCount++
		allowed := sections[obj.Type]
		secResults := make(map[string]*CompositeSectionResult, len(reqSections))
		for _, sec := range reqSections {
			if !slices.Contains(allowed, sec) {
				secResults[sec] = &CompositeSectionResult{
					Section:    sec,
					Status:     "not_applicable",
					ReasonCode: "unsupported_section_for_type",
					Items:      []map[string]any{},
					Truncated:  false,
				}
			}
		}
		toLoad = append(toLoad, meteredWork{idx: i, obj: obj, allowed: allowed, meter: m, secRes: secResults})
	}

	// Phase 3: Bounded-parallel section loading for metered-OK objects only.
	type secJob struct {
		workIdx int
		sec     string
	}
	var jobs []secJob
	for wi := range toLoad {
		for _, sec := range reqSections {
			if _, preset := toLoad[wi].secRes[sec]; !preset {
				jobs = append(jobs, secJob{workIdx: wi, sec: sec})
			}
		}
	}
	jobOut := make([]*CompositeSectionResult, len(jobs))
	for ji, job := range jobs {
		wg.Add(1)
		go func(k int, jb secJob) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			w := toLoad[jb.workIdx]
			loaded, err := s.loadSectionData(ctx, v, w.obj, jb.sec, input.Mine, sectionLimit, "")
			if err != nil {
				var safe *Error
				reason := "public_data_unavailable"
				if errors.As(err, &safe) && safe.Code != "" {
					reason = safe.Code
				}
				jobOut[k] = &CompositeSectionResult{
					Section:    jb.sec,
					Status:     "unavailable",
					ReasonCode: reason,
					Items:      []map[string]any{},
					Truncated:  false,
				}
				return
			}
			jobOut[k] = toCompositeSectionResult(loaded)
		}(ji, job)
	}
	wg.Wait()
	for ji, job := range jobs {
		toLoad[job.workIdx].secRes[job.sec] = jobOut[ji]
	}
	for _, w := range toLoad {
		ref := objectOut(w.obj)
		items[w.idx] = BatchObjectItem{
			ObjectID:       w.obj.ID,
			Status:         "ok",
			Object:         &ref,
			Sections:       w.allowed,
			SectionResults: w.secRes,
			Meter:          w.meter,
		}
	}

	if okCount == 0 && exhaustedCount > 0 && exhaustedCount == len(items) && lastExh != nil {
		return nil, &Error{
			Status:   429,
			Code:     "quota.exhausted",
			Used:     lastExh.Used,
			Limit:    lastExh.Limit,
			ResetsAt: lastExh.ResetsAt,
		}
	}

	return &BatchObjectsResponse{
		Basis:              basisOut(v.basis),
		SignalContext:      v.signal,
		ContextUnavailable: v.unavailable,
		Watermark:          Watermark{TenantID: v.rc.Tenant, Member: v.rc.Principal.ID, IssuedAt: s.now()},
		Items:              items,
	}, nil
}
