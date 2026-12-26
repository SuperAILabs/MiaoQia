package bff

import (
	"bytes"
	"context"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"go.yaml.in/yaml/v3"

	customercontext "github.com/superailabs/miaoqia/services/subsystems/customercontext/api"
)

const (
	maxPresetFilterItems     = 32
	maxPresetStringBytes     = 512
	maxPresetItems           = 64
	maxPresetAmountCNY       = 1e15
	presetProfileCacheTTL    = 5 * time.Minute
	presetProfileSyncTimeout = 400 * time.Millisecond
	maxProfileCacheEntries   = 512
)

func (s *Service) profileFetchSyncTimeout() time.Duration {
	if s != nil && s.profileSyncTimeout > 0 {
		return s.profileSyncTimeout
	}
	return presetProfileSyncTimeout
}

type presetProfileEntry struct {
	expiresAt      time.Time
	profileApplied bool
	ctxVersion     *int64
	regions        []string
	categories     []string
	brands         []string
}

type presetProfileCache struct {
	entries map[string]presetProfileEntry
	order   []string
}

func removeCacheOrderKey(order []string, key string) []string {
	if idx := slices.Index(order, key); idx >= 0 {
		return append(order[:idx], order[idx+1:]...)
	}
	return order
}

func (s *Service) cachedProfile(key string, now time.Time) (presetProfileEntry, bool) {
	s.profileCacheMu.Lock()
	defer s.profileCacheMu.Unlock()
	if s.profileCache == nil {
		return presetProfileEntry{}, false
	}
	ent, ok := s.profileCache.entries[key]
	if !ok || !now.Before(ent.expiresAt) {
		if ok {
			delete(s.profileCache.entries, key)
			s.profileCache.order = removeCacheOrderKey(s.profileCache.order, key)
		}
		return presetProfileEntry{}, false
	}
	return ent, true
}

func (s *Service) storeProfile(key string, ent presetProfileEntry) {
	s.profileCacheMu.Lock()
	defer s.profileCacheMu.Unlock()
	if s.profileCache == nil {
		s.profileCache = &presetProfileCache{entries: make(map[string]presetProfileEntry, 16)}
	}
	if _, exists := s.profileCache.entries[key]; exists {
		s.profileCache.order = removeCacheOrderKey(s.profileCache.order, key)
	} else {
		for len(s.profileCache.order) >= maxProfileCacheEntries {
			evict := s.profileCache.order[0]
			s.profileCache.order = s.profileCache.order[1:]
			delete(s.profileCache.entries, evict)
		}
	}
	s.profileCache.order = append(s.profileCache.order, key)
	s.profileCache.entries[key] = ent
}

// PresetTimeWindows defines relative UTC day offsets resolved at request time.
type PresetTimeWindows struct {
	FromOffsetDays            *int `yaml:"from_offset_days"`
	BeforeOffsetDays          *int `yaml:"before_offset_days"`
	DeadlineFromOffsetDays    *int `yaml:"deadline_from_offset_days"`
	DeadlineBeforeOffsetDays  *int `yaml:"deadline_before_offset_days"`
	DocObtainFromOffsetDays   *int `yaml:"doc_obtain_from_offset_days"`
	DocObtainBeforeOffsetDays *int `yaml:"doc_obtain_before_offset_days"`
}

// PresetQueryTemplate defines the static POST /v1/search query skeleton in pack YAML.
type PresetQueryTemplate struct {
	Kind                  string   `yaml:"kind"`
	Domain                string   `yaml:"domain"`
	NoticeTypes           []string `yaml:"notice_types"`
	ProcurementCategories []string `yaml:"procurement_categories"`
	Categories            []string `yaml:"categories"`
	ExcludeCategories     []string `yaml:"exclude_categories"`
	Methods               []string `yaml:"methods"`
	ExcludeMethods        []string `yaml:"exclude_methods"`
	TradingSystems        []string `yaml:"trading_systems"`
	ExcludeProjectStages  []string `yaml:"exclude_project_stages"`
	EvaluationMethod      string   `yaml:"evaluation_method"`
	ConsortiumAllowed     *bool    `yaml:"consortium_allowed"`
	AuthorizationRequired *bool    `yaml:"authorization_required"`
	SMEReserved           *bool    `yaml:"sme_reserved"`
	SMEPolicy             string   `yaml:"sme_policy"`
	Requirement           string   `yaml:"requirement"`
	MinBudgetCNY          *float64 `yaml:"min_budget_cny"`
	MaxBudgetCNY          *float64 `yaml:"max_budget_cny"`
	MinMaxPriceCNY        *float64 `yaml:"min_max_price_cny"`
	MaxMaxPriceCNY        *float64 `yaml:"max_max_price_cny"`
	MinAwardCNY           *float64 `yaml:"min_award_cny"`
	MaxAwardCNY           *float64 `yaml:"max_award_cny"`
	MinAmountCNY          *float64 `yaml:"min_amount_cny"`
	MaxAmountCNY          *float64 `yaml:"max_amount_cny"`
}

// PresetTemplate is one declarative business search shortcut loaded from application-domain packs.
type PresetTemplate struct {
	ID              string              `yaml:"id"`
	Order           int                 `yaml:"order"`
	Name            string              `yaml:"name"`
	Say             string              `yaml:"say"`
	Objective       string              `yaml:"objective"`
	Roles           []string            `yaml:"roles"`
	Tier            string              `yaml:"tier"`
	Sort            string              `yaml:"sort"`
	GroupBy         string              `yaml:"group_by"`
	PageSize        int                 `yaml:"page_size"`
	Query           PresetQueryTemplate `yaml:"query"`
	TimeWindows     PresetTimeWindows   `yaml:"time_windows"`
	ProfileBindings []string            `yaml:"profile_bindings"`
	RequiredSlots   []string            `yaml:"required_slots"`
}

// Response DTOs matching contracts/apis/gateway/openapi.yaml SearchPresetList 1-to-1.

type SearchPresetQuery struct {
	Kind                  string     `json:"kind,omitempty"`
	Domain                string     `json:"domain,omitempty"`
	Regions               []string   `json:"regions,omitempty"`
	NoticeTypes           []string   `json:"notice_types,omitempty"`
	ProcurementCategories []string   `json:"procurement_categories,omitempty"`
	Categories            []string   `json:"categories,omitempty"`
	ExcludeCategories     []string   `json:"exclude_categories,omitempty"`
	Methods               []string   `json:"methods,omitempty"`
	ExcludeMethods        []string   `json:"exclude_methods,omitempty"`
	TradingSystems        []string   `json:"trading_systems,omitempty"`
	ExcludeProjectStages  []string   `json:"exclude_project_stages,omitempty"`
	Brand                 string     `json:"brand,omitempty"`
	Requirement           string     `json:"requirement,omitempty"`
	SMEPolicy             string     `json:"sme_policy,omitempty"`
	EvaluationMethod      string     `json:"evaluation_method,omitempty"`
	ConsortiumAllowed     *bool      `json:"consortium_allowed,omitempty"`
	AuthorizationRequired *bool      `json:"authorization_required,omitempty"`
	SMEReserved           *bool      `json:"sme_reserved,omitempty"`
	MinBudgetCNY          *float64   `json:"min_budget_cny,omitempty"`
	MaxBudgetCNY          *float64   `json:"max_budget_cny,omitempty"`
	MinMaxPriceCNY        *float64   `json:"min_max_price_cny,omitempty"`
	MaxMaxPriceCNY        *float64   `json:"max_max_price_cny,omitempty"`
	MinAwardCNY           *float64   `json:"min_award_cny,omitempty"`
	MaxAwardCNY           *float64   `json:"max_award_cny,omitempty"`
	MinAmountCNY          *float64   `json:"min_amount_cny,omitempty"`
	MaxAmountCNY          *float64   `json:"max_amount_cny,omitempty"`
	From                  *time.Time `json:"from,omitempty"`
	Before                *time.Time `json:"before,omitempty"`
	DeadlineFrom          *time.Time `json:"deadline_from,omitempty"`
	DeadlineBefore        *time.Time `json:"deadline_before,omitempty"`
	DocObtainFrom         *time.Time `json:"doc_obtain_from,omitempty"`
	DocObtainBefore       *time.Time `json:"doc_obtain_before,omitempty"`
}

type SearchPresetRequest struct {
	Query    SearchPresetQuery `json:"query"`
	Sort     string            `json:"sort"`
	GroupBy  string            `json:"group_by,omitempty"`
	PageSize int               `json:"page_size"`
}

type SearchPreset struct {
	ID                   string              `json:"id"`
	Order                int                 `json:"order"`
	Name                 string              `json:"name"`
	Say                  string              `json:"say"`
	Objective            string              `json:"objective"`
	Roles                []string            `json:"roles"`
	Tier                 string              `json:"tier"`
	Request              SearchPresetRequest `json:"request"`
	ProfileBindings      []string            `json:"profile_bindings,omitempty"`
	AppliedProfileFields []string            `json:"applied_profile_fields,omitempty"`
	RequiredSlots        []string            `json:"required_slots,omitempty"`
}

type SearchPresetList struct {
	GeneratedAt           time.Time      `json:"generated_at"`
	ProfileApplied        bool           `json:"profile_applied"`
	ProfileContextVersion *int64         `json:"profile_context_version,omitempty"`
	Presets               []SearchPreset `json:"presets"`
}

// LoadSearchPresets loads declarative search presets registered under pack.provides.search_presets
// across application-domain packs, sorted by ascending order.
func LoadSearchPresets(packsDir string) ([]PresetTemplate, error) {
	info, err := os.Stat(packsDir)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("gateway: %q is not a directory", packsDir)
	}
	appDomainsDir := filepath.Join(packsDir, "application_domains")
	appInfo, err := os.Stat(appDomainsDir)
	if err != nil {
		return nil, err
	}
	if !appInfo.IsDir() {
		return nil, fmt.Errorf("gateway: %q is not a directory", appDomainsDir)
	}
	manifests, err := filepath.Glob(filepath.Join(appDomainsDir, "*", "pack.yaml"))
	if err != nil {
		return nil, err
	}
	if len(manifests) == 0 {
		return nil, fmt.Errorf("gateway: no application domain packs found in %q", appDomainsDir)
	}
	sort.Strings(manifests)

	var out []PresetTemplate
	seenIDs := map[string]bool{}
	seenOrders := map[int]bool{}
	for _, manifestPath := range manifests {
		raw, err := os.ReadFile(manifestPath)
		if err != nil {
			return nil, err
		}
		var mf struct {
			Pack struct {
				Provides struct {
					SearchPresets []string `yaml:"search_presets"`
				} `yaml:"provides"`
			} `yaml:"pack"`
		}
		if err := yaml.Unmarshal(raw, &mf); err != nil {
			return nil, fmt.Errorf("%s: %w", manifestPath, err)
		}
		packDir := filepath.Clean(filepath.Dir(manifestPath))
		for _, relPath := range mf.Pack.Provides.SearchPresets {
			if relPath == "" || filepath.IsAbs(relPath) {
				return nil, fmt.Errorf("gateway: invalid search_presets path %q in %s", relPath, manifestPath)
			}
			target := filepath.Clean(filepath.Join(packDir, relPath))
			relCheck, err := filepath.Rel(packDir, target)
			if err != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {
				return nil, fmt.Errorf("gateway: search_presets path %q escapes pack directory %s", relPath, packDir)
			}
			fileBytes, err := os.ReadFile(target)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", target, err)
			}
			var doc struct {
				SearchPresets struct {
					ID      string           `yaml:"id"`
					Version string           `yaml:"version"`
					Items   []PresetTemplate `yaml:"items"`
				} `yaml:"search_presets"`
			}
			dec := yaml.NewDecoder(bytes.NewReader(fileBytes))
			dec.KnownFields(true)
			if err := dec.Decode(&doc); err != nil {
				return nil, fmt.Errorf("%s: %w", target, err)
			}
			for _, item := range doc.SearchPresets.Items {
				if seenIDs[item.ID] {
					return nil, fmt.Errorf("gateway: duplicate search preset id %q", item.ID)
				}
				if seenOrders[item.Order] {
					return nil, fmt.Errorf("gateway: duplicate search preset order %d", item.Order)
				}
				if err := validatePresetTemplate(item); err != nil {
					return nil, fmt.Errorf("%s (%s): %w", target, item.ID, err)
				}
				seenIDs[item.ID] = true
				seenOrders[item.Order] = true
				out = append(out, item)
				if len(out) > maxPresetItems {
					return nil, fmt.Errorf("gateway: search presets exceed max %d items", maxPresetItems)
				}
			}
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Order < out[j].Order })
	return out, nil
}

func validPresetString(s string) bool {
	return len(s) <= maxPresetStringBytes && utf8.ValidString(s)
}

var validPresetProjectStages = map[string]bool{
	"intent":              true,
	"announced":           true,
	"amended":             true,
	"candidate_published": true,
	"awarded":             true,
	"contracted":          true,
	"accepted":            true,
	"partially_accepted":  true,
	"acceptance_failed":   true,
	"failed":              true,
	"terminated":          true,
}

func validPresetAmount(v *float64) bool {
	return v == nil || (!math.IsNaN(*v) && !math.IsInf(*v, 0) && *v >= 0 && *v <= maxPresetAmountCNY)
}

func validatePresetTemplate(item PresetTemplate) error {
	if item.ID == "" || !validPresetString(item.ID) {
		return fmt.Errorf("empty or invalid preset id %q", item.ID)
	}
	if item.Order < 1 {
		return fmt.Errorf("invalid order %d", item.Order)
	}
	if strings.TrimSpace(item.Name) == "" || strings.TrimSpace(item.Say) == "" || strings.TrimSpace(item.Objective) == "" {
		return fmt.Errorf("name, say, and objective are required")
	}
	if len(item.Roles) == 0 {
		return fmt.Errorf("at least one role is required")
	}
	for _, role := range item.Roles {
		if strings.TrimSpace(role) == "" || !validPresetString(role) {
			return fmt.Errorf("invalid role %q", role)
		}
	}
	switch item.Tier {
	case "primary", "enriched":
	default:
		return fmt.Errorf("invalid tier %q", item.Tier)
	}
	switch item.Sort {
	case "relevance", "opportunity", "research", "urgent", "high_value", "published_desc", "budget_desc", "deadline_asc":
	default:
		return fmt.Errorf("invalid sort %q", item.Sort)
	}
	switch item.GroupBy {
	case "", "project", "none":
	default:
		return fmt.Errorf("invalid group_by %q", item.GroupBy)
	}
	if item.PageSize < 1 || item.PageSize > 50 {
		return fmt.Errorf("page_size %d out of range [1,50]", item.PageSize)
	}
	q := item.Query
	switch q.Kind {
	case "", "notice", "chunk", "fact", "entity":
	default:
		return fmt.Errorf("invalid query.kind %q", q.Kind)
	}
	for _, s := range []string{q.Kind, q.Domain, q.EvaluationMethod, q.SMEPolicy, q.Requirement} {
		if !validPresetString(s) {
			return fmt.Errorf("query scalar string exceeds %d bytes or is invalid UTF-8", maxPresetStringBytes)
		}
	}
	for _, list := range [][]string{q.NoticeTypes, q.ProcurementCategories, q.Categories, q.ExcludeCategories, q.Methods, q.ExcludeMethods, q.TradingSystems, q.ExcludeProjectStages} {
		if len(list) > maxPresetFilterItems {
			return fmt.Errorf("query filter slice exceeds %d items", maxPresetFilterItems)
		}
		for _, v := range list {
			if v == "" || !validPresetString(v) {
				return fmt.Errorf("query filter item %q invalid", v)
			}
		}
	}
	for _, st := range q.ExcludeProjectStages {
		if !validPresetProjectStages[st] {
			return fmt.Errorf("invalid query.exclude_project_stages value %q", st)
		}
	}
	for _, w := range [][2]*int{
		{item.TimeWindows.FromOffsetDays, item.TimeWindows.BeforeOffsetDays},
		{item.TimeWindows.DeadlineFromOffsetDays, item.TimeWindows.DeadlineBeforeOffsetDays},
		{item.TimeWindows.DocObtainFromOffsetDays, item.TimeWindows.DocObtainBeforeOffsetDays},
	} {
		if w[0] != nil && w[1] != nil && *w[0] >= *w[1] {
			return fmt.Errorf("inverted time_windows bounds (%d >= %d)", *w[0], *w[1])
		}
	}
	for _, pair := range [][2]*float64{
		{q.MinBudgetCNY, q.MaxBudgetCNY},
		{q.MinMaxPriceCNY, q.MaxMaxPriceCNY},
		{q.MinAwardCNY, q.MaxAwardCNY},
		{q.MinAmountCNY, q.MaxAmountCNY},
	} {
		if !validPresetAmount(pair[0]) || !validPresetAmount(pair[1]) {
			return fmt.Errorf("amount bound invalid or out of range [0, 1e15]")
		}
		if pair[0] != nil && pair[1] != nil && *pair[0] > *pair[1] {
			return fmt.Errorf("inverted amount bounds (%v > %v)", *pair[0], *pair[1])
		}
	}
	for _, b := range item.ProfileBindings {
		switch b {
		case "regions", "categories", "brand":
		default:
			return fmt.Errorf("unknown profile_binding %q", b)
		}
	}
	for _, slot := range item.RequiredSlots {
		switch slot {
		case "text", "buyer", "winner", "single_source_supplier", "brand", "requirement", "identifier":
		default:
			return fmt.Errorf("invalid required_slot %q", slot)
		}
	}
	return nil
}

func cloneStrings(src []string) []string {
	if len(src) == 0 {
		return nil
	}
	return append([]string(nil), src...)
}

func uniqueBoundedStrings(src []string) []string {
	if len(src) == 0 {
		return nil
	}
	seen := make(map[string]bool, min(len(src), maxPresetFilterItems))
	out := make([]string, 0, min(len(src), maxPresetFilterItems))
	for _, s := range src {
		trimmed := strings.TrimSpace(s)
		if trimmed == "" || !validPresetString(trimmed) || seen[trimmed] {
			continue
		}
		seen[trimmed] = true
		out = append(out, trimmed)
		if len(out) >= maxPresetFilterItems {
			break
		}
	}
	return out
}

func offsetTime(base time.Time, days *int) *time.Time {
	if days == nil {
		return nil
	}
	t := base.AddDate(0, 0, *days).UTC()
	return &t
}

func canonicalPresetRole(role string) string {
	trimmed := strings.TrimSpace(role)
	switch strings.ToUpper(trimmed) {
	case "ROLE-INTEGRATOR", "ROLE-BIDDER", "BIDDER", "INTEGRATOR":
		return "ROLE-BIDDER"
	case "ROLE-MFR", "MFR", "OEM":
		return "ROLE-MFR"
	case "ROLE-PRIME", "PRIME", "EPC":
		return "ROLE-PRIME"
	case "ROLE-DEALER", "DEALER", "CHANNEL", "DISTRIBUTOR", "ROLE-DISTRIBUTOR", "SUPPLIER", "ROLE-SUPPLIER":
		return "ROLE-DEALER"
	default:
		return strings.ToUpper(trimmed)
	}
}

// ListSearchPresets enforces tenant search membership first, optionally reads the tenant's
// PolicyView from customer-context, and resolves matching presets into executable POST /v1/search requests.
func (s *Service) ListSearchPresets(ctx context.Context, role, objective, tier string, applyProfile bool) (*SearchPresetList, error) {
	rc, err := s.member(ctx)
	if err != nil {
		return nil, err
	}
	now := s.now().Truncate(time.Second)
	effectiveRole := canonicalPresetRole(role)

	var (
		profileApplied bool
		ctxVersion     *int64
		regions        []string
		categories     []string
		brands         []string
	)
	if applyProfile && s.Context != nil {
		cacheKey := fmt.Sprintf("%s\x00%s", rc.Tenant, rc.Cell)
		if ent, ok := s.cachedProfile(cacheKey, now); ok {
			profileApplied = ent.profileApplied
			ctxVersion = ent.ctxVersion
			regions = ent.regions
			categories = ent.categories
			brands = ent.brands
		} else {
			ch := s.profileFlight.DoChan(cacheKey, func() (any, error) {
				flightNow := s.now()
				if ent, ok := s.cachedProfile(cacheKey, flightNow); ok {
					return ent, nil
				}
				fetchCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
				defer cancel()
				snap, err := s.Context.ContextSnapshot(fetchCtx, customercontext.RootUnit, 0)
				if err != nil {
					if strings.Contains(err.Error(), "context_not_initialized") {
						s.logger().Debug("gateway: customer context not initialized for search presets", "error", err)
						ent := presetProfileEntry{expiresAt: flightNow.Add(presetProfileCacheTTL)}
						s.storeProfile(cacheKey, ent)
						return ent, nil
					}
					s.logger().Warn("gateway: failed to read customer context for search presets", "error", err)
					return presetProfileEntry{}, nil
				}
				if snap == nil {
					return presetProfileEntry{}, nil
				}
				v := snap.ContextVersion
				ent := presetProfileEntry{
					expiresAt:      flightNow.Add(presetProfileCacheTTL),
					profileApplied: true,
					ctxVersion:     &v,
					regions:        uniqueBoundedStrings(snap.PolicyView.ServiceRegions),
					categories:     uniqueBoundedStrings(snap.PolicyView.OfferingCategories),
					brands:         uniqueBoundedStrings(snap.PolicyView.Brands),
				}
				s.storeProfile(cacheKey, ent)
				return ent, nil
			})
			timer := time.NewTimer(s.profileFetchSyncTimeout())
			defer timer.Stop()
			select {
			case res := <-ch:
				if ent, ok := res.Val.(presetProfileEntry); ok {
					profileApplied = ent.profileApplied
					ctxVersion = ent.ctxVersion
					regions = ent.regions
					categories = ent.categories
					brands = ent.brands
				}
			case <-timer.C:
				s.logger().Info("gateway: customer context snapshot slow for search presets, returning unprofiled presets while warming cache")
			}
		}
	}

	presets := make([]SearchPreset, 0, len(s.Presets))
	for _, tpl := range s.Presets {
		if effectiveRole != "" && !slices.Contains(tpl.Roles, effectiveRole) {
			continue
		}
		if objective != "" && tpl.Objective != objective {
			continue
		}
		if tier != "" && tpl.Tier != tier {
			continue
		}
		q := SearchPresetQuery{
			Kind:                  tpl.Query.Kind,
			Domain:                tpl.Query.Domain,
			NoticeTypes:           cloneStrings(tpl.Query.NoticeTypes),
			ProcurementCategories: cloneStrings(tpl.Query.ProcurementCategories),
			Categories:            cloneStrings(tpl.Query.Categories),
			ExcludeCategories:     cloneStrings(tpl.Query.ExcludeCategories),
			Methods:               cloneStrings(tpl.Query.Methods),
			ExcludeMethods:        cloneStrings(tpl.Query.ExcludeMethods),
			TradingSystems:        cloneStrings(tpl.Query.TradingSystems),
			ExcludeProjectStages:  cloneStrings(tpl.Query.ExcludeProjectStages),
			EvaluationMethod:      tpl.Query.EvaluationMethod,
			ConsortiumAllowed:     tpl.Query.ConsortiumAllowed,
			AuthorizationRequired: tpl.Query.AuthorizationRequired,
			SMEReserved:           tpl.Query.SMEReserved,
			SMEPolicy:             tpl.Query.SMEPolicy,
			Requirement:           tpl.Query.Requirement,
			MinBudgetCNY:          tpl.Query.MinBudgetCNY,
			MaxBudgetCNY:          tpl.Query.MaxBudgetCNY,
			MinMaxPriceCNY:        tpl.Query.MinMaxPriceCNY,
			MaxMaxPriceCNY:        tpl.Query.MaxMaxPriceCNY,
			MinAwardCNY:           tpl.Query.MinAwardCNY,
			MaxAwardCNY:           tpl.Query.MaxAwardCNY,
			MinAmountCNY:          tpl.Query.MinAmountCNY,
			MaxAmountCNY:          tpl.Query.MaxAmountCNY,
			From:                  offsetTime(now, tpl.TimeWindows.FromOffsetDays),
			Before:                offsetTime(now, tpl.TimeWindows.BeforeOffsetDays),
			DeadlineFrom:          offsetTime(now, tpl.TimeWindows.DeadlineFromOffsetDays),
			DeadlineBefore:        offsetTime(now, tpl.TimeWindows.DeadlineBeforeOffsetDays),
			DocObtainFrom:         offsetTime(now, tpl.TimeWindows.DocObtainFromOffsetDays),
			DocObtainBefore:       offsetTime(now, tpl.TimeWindows.DocObtainBeforeOffsetDays),
		}
		var appliedFields []string
		if profileApplied {
			for _, binding := range tpl.ProfileBindings {
				switch binding {
				case "regions":
					if len(q.Regions) == 0 && len(regions) > 0 {
						q.Regions = cloneStrings(regions)
						appliedFields = append(appliedFields, "regions")
					}
				case "categories":
					if len(q.Categories) == 0 && len(categories) > 0 {
						q.Categories = cloneStrings(categories)
						appliedFields = append(appliedFields, "categories")
					}
				case "brand":
					if q.Brand == "" && len(brands) > 0 {
						q.Brand = brands[0]
						appliedFields = append(appliedFields, "brand")
					}
				}
			}
		}
		presets = append(presets, SearchPreset{
			ID:        tpl.ID,
			Order:     tpl.Order,
			Name:      tpl.Name,
			Say:       tpl.Say,
			Objective: tpl.Objective,
			Roles:     cloneStrings(tpl.Roles),
			Tier:      tpl.Tier,
			Request: SearchPresetRequest{
				Query:    q,
				Sort:     tpl.Sort,
				GroupBy:  tpl.GroupBy,
				PageSize: tpl.PageSize,
			},
			ProfileBindings:      cloneStrings(tpl.ProfileBindings),
			AppliedProfileFields: appliedFields,
			RequiredSlots:        cloneStrings(tpl.RequiredSlots),
		})
	}
	return &SearchPresetList{
		GeneratedAt:           now,
		ProfileApplied:        profileApplied,
		ProfileContextVersion: ctxVersion,
		Presets:               presets,
	}, nil
}
