package bff

import (
	"context"
	"encoding/json"
	"errors"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/superailabs/miaoqia/services/contracts/publicspec"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/gateway/api"
)

const (
	capabilitiesCacheTTL      = 45 * time.Second
	capabilitiesDegradedTTL   = 10 * time.Second
	capabilitiesEmptyRetryTTL = 2 * time.Second
	capabilitiesFetchWait     = 12 * time.Second
	capabilitiesMaxStale      = 15 * time.Minute
	capabilitiesRefreshAhead  = 10 * time.Second
)

func isDegradedCapabilitiesSnapshot(snap *api.CapabilitiesSnapshot) bool {
	return snap == nil || snap.Coverage.TotalNotices == 0 || snap.Sources.HealthStatus == "unavailable"
}

func isHealthyCapabilitiesView(view *CapabilitiesView) bool {
	return view != nil && view.Coverage.TotalNotices > 0 && view.Sources.HealthStatus != "unavailable"
}

// ExternalDomainCapability 描述外部信息域在本实例上的实时连通状态。
type ExternalDomainCapability struct {
	Domain string `json:"domain"`
	Name   string `json:"name"`
	Status string `json:"status"`
	Reason string `json:"reason,omitempty"`
}

// CapabilitiesLimits 暴露 BFF 实际生效的硬性边界参数，供客户端/Agent 规划调用批次。
type CapabilitiesLimits struct {
	SectionPageLimit         int `json:"section_page_limit"`
	SectionDepthCap          int `json:"section_depth_cap"`
	CompositeMaxSectionLimit int `json:"composite_max_section_limit"`
	BatchObjectsMax          int `json:"batch_objects_max"`
	BatchEvidenceMax         int `json:"batch_evidence_max"`
}

// CapabilityEndpoint 描述网关公开 OpenAPI 契约中已注册的端点。
type CapabilityEndpoint struct {
	Method      string `json:"method"`
	Path        string `json:"path"`
	OperationID string `json:"operation_id,omitempty"`
	Summary     string `json:"summary,omitempty"`
}

// CapabilitiesView 是 GET /v1/capabilities 返回的运行态平台能力与数据覆盖清单。
type CapabilitiesView struct {
	GeneratedAt     time.Time                  `json:"generated_at"`
	CacheTTLSeconds int                        `json:"cache_ttl_seconds"`
	Sources         api.CapabilitiesSources    `json:"sources"`
	Coverage        api.CapabilitiesCoverage   `json:"coverage"`
	SearchIndex     api.SearchIndexStatus      `json:"search_index"`
	ExternalDomains []ExternalDomainCapability `json:"external_domains"`
	Limits          CapabilitiesLimits         `json:"limits"`
	OpenAPIURL      string                     `json:"openapi_url,omitempty"`
	Endpoints       []CapabilityEndpoint       `json:"endpoints,omitempty"`
}

var (
	capEndpointsOnce sync.Once
	capEndpointsList []CapabilityEndpoint
)

func truncateCapSummary(s string, maxRunes int) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) <= maxRunes {
		return s
	}
	return string(r[:maxRunes])
}

func defaultCapabilityEndpoints() []CapabilityEndpoint {
	capEndpointsOnce.Do(func() {
		var doc struct {
			Paths map[string]map[string]struct {
				OperationID string `json:"operationId"`
				Summary     string `json:"summary"`
			} `json:"paths"`
		}
		if err := json.Unmarshal(publicspec.SpecJSON, &doc); err != nil {
			return
		}
		validMethods := map[string]bool{
			"get": true, "post": true, "put": true, "patch": true, "delete": true,
		}
		var out []CapabilityEndpoint
		for path, ops := range doc.Paths {
			if len(path) == 0 || len(path) > 128 {
				continue
			}
			for m, op := range ops {
				lm := strings.ToLower(m)
				if !validMethods[lm] {
					continue
				}
				out = append(out, CapabilityEndpoint{
					Method:      strings.ToUpper(lm),
					Path:        path,
					OperationID: truncateCapSummary(op.OperationID, 64),
					Summary:     truncateCapSummary(op.Summary, 128),
				})
			}
		}
		sort.Slice(out, func(i, j int) bool {
			if out[i].Path != out[j].Path {
				return out[i].Path < out[j].Path
			}
			return out[i].Method < out[j].Method
		})
		if len(out) > 128 {
			out = out[:128]
		}
		capEndpointsList = out
	})
	if len(capEndpointsList) == 0 {
		return nil
	}
	copied := make([]CapabilityEndpoint, len(capEndpointsList))
	copy(copied, capEndpointsList)
	return copied
}

func defaultExternalDomains() []ExternalDomainCapability {
	return []ExternalDomainCapability{
		{
			Domain: "INF-PROC",
			Name:   "中国招投标与政府采购信息域",
			Status: "connected",
		},
		{
			Domain: "INF-ENTREG",
			Name:   "工商企业登记全库",
			Status: "not_connected",
			Reason: "本版本未接入工商登记外部源；当前企业注册号/法定代表人仅来自已抓取公告文本中的有限披露",
		},
		{
			Domain: "INF-CRED",
			Name:   "司法诉讼/失信/行政处罚信用库",
			Status: "not_connected",
			Reason: "未接入实时司法与信用数据源；credit 分区仅返回公共公告侧披露的风险信号（如有）",
		},
		{
			Domain: "INF-INVP",
			Name:   "投资备案与工程审批全库",
			Status: "not_connected",
			Reason: "未单独接入发改/审批独立外部库；investment/parent_projects 仅包含公告自身披露的批复代码",
		},
		{
			Domain: "INF-DRUG",
			Name:   "药监局器械注册与集采挂网目录",
			Status: "not_connected",
			Reason: "未接入药监局 UDI/注册证外部库；医疗器械型号与注册号以公告原文提及为准",
		},
	}
}

func capabilitiesLimits() CapabilitiesLimits {
	return CapabilitiesLimits{
		SectionPageLimit:         pageLimit,
		SectionDepthCap:          depthCap,
		CompositeMaxSectionLimit: pageLimit,
		BatchObjectsMax:          maxBatchObjects,
		BatchEvidenceMax:         maxBatchEvidence,
	}
}

// GetCapabilities 返回短缓存（45s TTL + singleflight）的运行态平台能力与四口径覆盖漏斗。
// 身份校验必须始终在读缓存之前执行（Auth-before-cache）。
func (s *Service) GetCapabilities(ctx context.Context) (*CapabilitiesView, error) {
	if _, err := s.member(ctx); err != nil {
		return nil, err
	}
	if s.Capabilities == nil {
		return nil, failure(503, "capabilities_unavailable")
	}

	hasAuth := api.ForwardedAuth(ctx) != ""
	now := s.now()
	if cached, expires, ok := s.cachedCapabilitiesWithExpiry(now); ok {
		if hasAuth && !now.Before(expires.Add(-capabilitiesRefreshAhead)) {
			bgCtx := api.WithForwardedAuth(context.WithoutCancel(ctx), api.ForwardedAuth(ctx))
			go func() {
				_, _, _ = s.capsFlight.Do("capabilities", func() (any, error) {
					return s.refreshCapabilities(bgCtx, true)
				})
			}()
		}
		return cached, nil
	}

	flightKey := "capabilities"
	if !hasAuth && s.SearchIndex != nil {
		flightKey = "capabilities:noauth"
	}
	v, err, _ := s.capsFlight.Do(flightKey, func() (any, error) {
		if cached, ok := s.cachedCapabilities(s.now()); ok {
			return cached, nil
		}
		return s.refreshCapabilities(ctx, hasAuth)
	})
	if err != nil {
		return nil, err
	}
	return v.(*CapabilitiesView), nil
}

// WarmupCapabilities 预热 capabilities 的 stale-while-revalidate 兜底快照（不污染 capsCache）。
func (s *Service) WarmupCapabilities(ctx context.Context) error {
	if s.Capabilities == nil {
		return nil
	}
	if _, ok := reqctx.From(ctx); !ok {
		ctx = reqctx.With(ctx, reqctx.Context{
			Tenant:    "system",
			Cell:      "c1",
			Principal: reqctx.Principal{ID: "svc:gateway", Kind: "service"},
			Purpose:   "monitoring",
		})
	}
	snap, err := s.Capabilities.ReadCapabilities(ctx)
	if err != nil || snap == nil {
		if err != nil {
			return err
		}
		return errors.New("empty capabilities snapshot")
	}
	if isDegradedCapabilitiesSnapshot(snap) {
		return errors.New("degraded empty capabilities snapshot")
	}
	genAt := snap.GeneratedAt
	if genAt.IsZero() {
		genAt = s.now()
	}
	view := &CapabilitiesView{
		GeneratedAt:     genAt,
		CacheTTLSeconds: int(capabilitiesCacheTTL / time.Second),
		Sources:         snap.Sources,
		Coverage:        snap.Coverage,
		SearchIndex:     api.SearchIndexStatus{Available: false},
		ExternalDomains: defaultExternalDomains(),
		Limits:          capabilitiesLimits(),
		OpenAPIURL:      "/v1/openapi.json",
		Endpoints:       defaultCapabilityEndpoints(),
	}
	s.storeStaleCapabilities(view, s.now())
	return nil
}

func (s *Service) refreshCapabilities(ctx context.Context, hasAuth bool) (*CapabilitiesView, error) {
	rpcCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), capabilitiesFetchWait)
	if auth := api.ForwardedAuth(ctx); auth != "" {
		rpcCtx = api.WithForwardedAuth(rpcCtx, auth)
	}
	defer cancel()

	var (
		wg     sync.WaitGroup
		snap   *api.CapabilitiesSnapshot
		capErr error
		idxSt  *api.SearchIndexStatus
		idxErr error
	)
	wg.Add(1)
	go func() {
		defer wg.Done()
		snap, capErr = s.Capabilities.ReadCapabilities(rpcCtx)
	}()
	if s.SearchIndex != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			idxSt, idxErr = s.SearchIndex.SearchIndexStatus(rpcCtx)
		}()
	}
	wg.Wait()

	if capErr != nil || snap == nil {
		if capErr != nil {
			s.logger().Warn("gateway：读取 data-api capabilities 失败", "error", capErr.Error())
		}
		if stale, ok := s.staleCapabilities(s.now()); ok {
			s.logger().Warn("gateway：capabilities 回退使用 stale-while-revalidate 快照")
			return stale, nil
		}
		return nil, failure(503, "capabilities_unavailable")
	}

	degradedSnap := isDegradedCapabilitiesSnapshot(snap)
	if degradedSnap {
		if stale, ok := s.staleCapabilities(s.now()); ok && isHealthyCapabilitiesView(stale) {
			s.logger().Warn("gateway：capabilities 上游返回空或不可用快照，回退使用非空 stale 快照")
			return stale, nil
		}
	}

	idxStatus := api.SearchIndexStatus{Available: false}
	if s.SearchIndex != nil {
		if idxErr != nil {
			s.logger().Warn("gateway：读取公共检索索引状态失败，降级为 unavailable", "error", idxErr.Error())
		} else if idxSt != nil {
			idxStatus = *idxSt
		}
	}

	ttl := capabilitiesCacheTTL
	if degradedSnap {
		ttl = capabilitiesEmptyRetryTTL
	} else if s.SearchIndex != nil && !idxStatus.Available {
		ttl = capabilitiesDegradedTTL
	}
	genAt := snap.GeneratedAt
	if genAt.IsZero() {
		genAt = s.now()
	}
	view := &CapabilitiesView{
		GeneratedAt:     genAt,
		CacheTTLSeconds: int(capabilitiesCacheTTL / time.Second),
		Sources:         snap.Sources,
		Coverage:        snap.Coverage,
		SearchIndex:     idxStatus,
		ExternalDomains: defaultExternalDomains(),
		Limits:          capabilitiesLimits(),
		OpenAPIURL:      "/v1/openapi.json",
		Endpoints:       defaultCapabilityEndpoints(),
	}
	// Never let a no-Bearer or unauthorized caller poison the shared capabilities cache with SearchIndex.Available=false.
	if !(s.SearchIndex != nil && !idxStatus.Available && (!hasAuth || errors.Is(idxErr, api.ErrSearchIndexUnauthorized))) {
		s.storeCapabilities(view, s.now().Add(ttl))
	}
	return view, nil
}

func (s *Service) cachedCapabilities(now time.Time) (*CapabilitiesView, bool) {
	v, _, ok := s.cachedCapabilitiesWithExpiry(now)
	return v, ok
}

func (s *Service) cachedCapabilitiesWithExpiry(now time.Time) (*CapabilitiesView, time.Time, bool) {
	s.capsCacheMu.Lock()
	defer s.capsCacheMu.Unlock()
	if s.capsCache == nil || !now.Before(s.capsExpires) {
		return nil, time.Time{}, false
	}
	return s.capsCache, s.capsExpires, true
}

func (s *Service) storeCapabilities(view *CapabilitiesView, expires time.Time) {
	now := s.now()
	s.capsCacheMu.Lock()
	defer s.capsCacheMu.Unlock()
	s.capsCache = view
	s.capsExpires = expires
	if isHealthyCapabilitiesView(view) {
		s.capsStale = view
		s.capsStaleAt = now
	}
}

func (s *Service) storeStaleCapabilities(view *CapabilitiesView, at time.Time) {
	if !isHealthyCapabilitiesView(view) {
		return
	}
	s.capsCacheMu.Lock()
	defer s.capsCacheMu.Unlock()
	s.capsStale = view
	s.capsStaleAt = at
}

func (s *Service) staleCapabilities(now time.Time) (*CapabilitiesView, bool) {
	s.capsCacheMu.Lock()
	defer s.capsCacheMu.Unlock()
	if s.capsStale == nil || now.Sub(s.capsStaleAt) > capabilitiesMaxStale {
		return nil, false
	}
	return s.capsStale, true
}
