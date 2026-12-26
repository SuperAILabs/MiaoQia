package main

import (
	"context"
	"encoding/json"
	"errors"
	"math/big"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/superailabs/miaoqia/services/contracts"
	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	identityapi "github.com/superailabs/miaoqia/services/subsystems/identity/api"
	"github.com/superailabs/miaoqia/services/subsystems/search"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
	"golang.org/x/sync/singleflight"
	"sort"
)

type publicSearchAuthority struct {
	reader      dataread.Reader
	discovery   map[string]bool
	authorizer  identityapi.Authorizer
	canonCache  *factCanonCache
	healthCache *sourceHealthCache
}

type sourceHealthCache struct {
	mu         sync.Mutex
	flight     singleflight.Group
	ttl        time.Duration
	staleTTL   time.Duration
	freshUntil time.Time
	staleUntil time.Time
	refreshing atomic.Bool
	summary    *searchapi.PublicCoverageSourceHealth
	cfgActive  int
	now        func() time.Time
}

func newSourceHealthCache(ttl time.Duration) *sourceHealthCache {
	if ttl <= 0 {
		ttl = 45 * time.Second
	}
	staleTTL := max(ttl*10, 10*time.Minute)
	return &sourceHealthCache{ttl: ttl, staleTTL: staleTTL}
}

func (c *sourceHealthCache) clockNow() time.Time {
	if c != nil && c.now != nil {
		return c.now().UTC()
	}
	return time.Now().UTC()
}

func (c *sourceHealthCache) getWithStale(now time.Time) (*searchapi.PublicCoverageSourceHealth, int, bool, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.summary == nil || !now.Before(c.staleUntil) {
		return nil, 0, false, false
	}
	cp := *c.summary
	stale := !now.Before(c.freshUntil)
	return &cp, c.cfgActive, true, stale
}

func (c *sourceHealthCache) setWithWindows(summary *searchapi.PublicCoverageSourceHealth, cfgActive int, now time.Time, freshTTL, staleTTL time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if summary != nil {
		cp := *summary
		c.summary = &cp
	} else {
		c.summary = nil
	}
	c.cfgActive = cfgActive
	if freshTTL <= 0 {
		freshTTL = c.ttl
	}
	if staleTTL < freshTTL {
		staleTTL = freshTTL
	}
	c.freshUntil = now.Add(freshTTL)
	c.staleUntil = now.Add(staleTTL)
}

func (c *sourceHealthCache) recordFailure(now time.Time, negTTL time.Duration) (*searchapi.PublicCoverageSourceHealth, int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if negTTL <= 0 {
		negTTL = min(c.ttl, 15*time.Second)
	}
	if c.summary != nil && c.summary.HealthStatus != "unavailable" && now.Before(c.staleUntil) {
		// Retain last healthy summary until staleUntil while backing off refreshes.
		c.freshUntil = now.Add(negTTL)
		cp := *c.summary
		return &cp, c.cfgActive
	}
	neg := &searchapi.PublicCoverageSourceHealth{HealthStatus: "unavailable"}
	c.summary = neg
	c.cfgActive = 0
	c.freshUntil = now.Add(negTTL)
	c.staleUntil = now.Add(negTTL)
	cp := *neg
	return &cp, 0
}

const sourceHealthEmptyRetryTTL = 2 * time.Second

func isDegradedSourceHealth(s *searchapi.PublicCoverageSourceHealth) bool {
	return s == nil || s.ConfiguredActive == 0 || s.HealthStatus == "unavailable"
}

func (a publicSearchAuthority) refreshSourceHealth(ctx context.Context, fetchTimeout time.Duration) (*searchapi.PublicCoverageSourceHealth, int) {
	capReader, ok := a.reader.(dataread.CapabilitiesReader)
	if !ok || capReader == nil {
		return nil, 0
	}
	if fetchTimeout <= 0 {
		fetchTimeout = 2500 * time.Millisecond
	}
	fetch := func() (*searchapi.PublicCoverageSourceHealth, int, error) {
		rpcCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), fetchTimeout)
		defer cancel()
		snap, err := capReader.ReadCapabilities(rpcCtx)
		if err != nil || snap == nil {
			return nil, 0, err
		}
		var degradedReasons map[string]int
		if m, ok := snap.Sources.DegradedReasons.Get(); ok && len(m) > 0 {
			degradedReasons = make(map[string]int, len(m))
			for k, v := range m {
				degradedReasons[k] = v
			}
		}
		return &searchapi.PublicCoverageSourceHealth{
			ConfiguredActive: snap.Sources.ConfiguredActive,
			CurrentlyHealthy: snap.Sources.CurrentlyHealthy,
			Degraded:         snap.Sources.Degraded,
			Unavailable:      snap.Sources.Unavailable,
			HealthStatus:     snap.Sources.HealthStatus.Or(""),
			DegradedReasons:  degradedReasons,
		}, snap.Sources.ConfiguredActive, nil
	}
	if a.healthCache == nil {
		summary, cfgActive, err := fetch()
		if err != nil {
			return &searchapi.PublicCoverageSourceHealth{HealthStatus: "unavailable"}, 0
		}
		return summary, cfgActive
	}
	type healthRes struct {
		summary   *searchapi.PublicCoverageSourceHealth
		cfgActive int
	}
	v, _, _ := a.healthCache.flight.Do("source_health", func() (any, error) {
		if cached, cfgActive, hit, stale := a.healthCache.getWithStale(a.healthCache.clockNow()); hit && !stale {
			return healthRes{summary: cached, cfgActive: cfgActive}, nil
		}
		summary, cfgActive, err := fetch()
		nowAfter := a.healthCache.clockNow()
		if err != nil || isDegradedSourceHealth(summary) {
			negTTL := sourceHealthEmptyRetryTTL
			if err != nil {
				if prev, _, hasPrev, _ := a.healthCache.getWithStale(nowAfter); hasPrev && !isDegradedSourceHealth(prev) {
					negTTL = min(a.healthCache.ttl, 15*time.Second)
				}
			}
			resSummary, resCfg := a.healthCache.recordFailure(nowAfter, negTTL)
			return healthRes{summary: resSummary, cfgActive: resCfg}, nil
		}
		a.healthCache.setWithWindows(summary, cfgActive, nowAfter, a.healthCache.ttl, a.healthCache.staleTTL)
		return healthRes{summary: summary, cfgActive: cfgActive}, nil
	})
	out, ok := v.(healthRes)
	if !ok || out.summary == nil {
		return &searchapi.PublicCoverageSourceHealth{HealthStatus: "unavailable"}, 0
	}
	cp := *out.summary
	return &cp, out.cfgActive
}

func sourceHealthServiceCtx(ctx context.Context) context.Context {
	return reqctx.With(ctx, reqctx.Context{
		Tenant:    "system",
		Cell:      "c1",
		Principal: reqctx.Principal{ID: "svc:" + publicSearchAPI, Kind: "service"},
		Purpose:   "monitoring",
	})
}

func (a publicSearchAuthority) WarmSourceHealth(ctx context.Context) {
	if _, ok := a.reader.(dataread.CapabilitiesReader); !ok || a.reader == nil {
		return
	}
	a.refreshSourceHealth(sourceHealthServiceCtx(ctx), 5*time.Second)
}

func (a publicSearchAuthority) SourceHealth(ctx context.Context) (*searchapi.PublicCoverageSourceHealth, int) {
	if !publicSearchScope(ctx) {
		return nil, 0
	}
	capReader, ok := a.reader.(dataread.CapabilitiesReader)
	if !ok || capReader == nil {
		return nil, 0
	}
	if a.healthCache == nil {
		return a.refreshSourceHealth(sourceHealthServiceCtx(context.Background()), 4*time.Second)
	}
	if cached, cfgActive, hit, stale := a.healthCache.getWithStale(a.healthCache.clockNow()); hit {
		if stale && a.healthCache.refreshing.CompareAndSwap(false, true) {
			go func() {
				defer a.healthCache.refreshing.Store(false)
				a.refreshSourceHealth(sourceHealthServiceCtx(context.Background()), 4*time.Second)
			}()
		}
		return cached, cfgActive
	}
	type healthRes struct {
		summary   *searchapi.PublicCoverageSourceHealth
		cfgActive int
	}
	ch := make(chan healthRes, 1)
	go func() {
		summary, cfgActive := a.refreshSourceHealth(sourceHealthServiceCtx(context.Background()), 4*time.Second)
		ch <- healthRes{summary: summary, cfgActive: cfgActive}
	}()
	timer := time.NewTimer(450 * time.Millisecond)
	defer timer.Stop()
	select {
	case out := <-ch:
		return out.summary, out.cfgActive
	case <-timer.C:
		return &searchapi.PublicCoverageSourceHealth{HealthStatus: "unavailable"}, 0
	case <-ctx.Done():
		return &searchapi.PublicCoverageSourceHealth{HealthStatus: "unavailable"}, 0
	}
}

type factCanonKey struct {
	factID    string
	version   int64
	sourceKey string
}

type factCanonEntry struct {
	regionOK        bool
	regionVal       string
	rawCatsOK       bool
	rawCatsVal      []string
	procCatOK       bool
	procCatVal      string
	filteredCatsOK  bool
	filteredCatsVal []string
	catsOK          bool
	catsVal         []string
	winnersOK       bool
	winNames        []string
	winUSCCs        []string
	candidatesOK    bool
	candidatesVal   []string
	brandsOK        bool
	brandsVal       []string
	buyerOK         bool
	buyerParts      []string
	buyerFallback   string
	evalMethodOK    bool
	evalMethodVal   string
	smePoliciesOK   bool
	smePoliciesVal  []string
	smeReservedOK   bool
	smeReservedVal  bool
	smeReservedHas  bool
	consortiumOK    bool
	consortiumVal   bool
	consortiumHas   bool
	authReqOK       bool
	authReqVal      bool
	authReqHas      bool
	semanticTagsOK  bool
	semanticTagsVal []string
	budgetOK        bool
	budgetVal       float64
	budgetHas       bool
	maxPriceOK      bool
	maxPriceVal     float64
	maxPriceHas     bool
	awardOK         bool
	awardVal        float64
	awardHas        bool
	effectiveAmtOK  bool
	effectiveAmtVal float64
	effectiveAmtHas bool
}

type factCanonCache struct {
	mu      sync.RWMutex
	maxSize int
	order   []factCanonKey
	entries map[factCanonKey]factCanonEntry
}

func newFactCanonCache(maxSize int) *factCanonCache {
	if maxSize < 1 {
		maxSize = 2048
	}
	return &factCanonCache{
		maxSize: maxSize,
		order:   make([]factCanonKey, 0, maxSize),
		entries: make(map[factCanonKey]factCanonEntry, maxSize),
	}
}

func (c *factCanonCache) apply(key factCanonKey, f *publicFactFields) {
	if c == nil || f == nil {
		return
	}
	c.mu.RLock()
	e, ok := c.entries[key]
	c.mu.RUnlock()
	if !ok {
		return
	}
	if e.regionOK {
		f.cachedRegionOK, f.cachedRegionVal = true, e.regionVal
	}
	if e.rawCatsOK {
		f.cachedRawCatsOK, f.cachedRawCatsVal = true, slices.Clone(e.rawCatsVal)
	}
	if e.procCatOK {
		f.cachedProcCatOK, f.cachedProcCatVal = true, e.procCatVal
	}
	if e.filteredCatsOK {
		f.cachedFilteredCatsOK, f.cachedFilteredCatsVal = true, slices.Clone(e.filteredCatsVal)
	}
	if e.catsOK {
		f.cachedCatsOK, f.cachedCatsVal = true, slices.Clone(e.catsVal)
	}
	if e.winnersOK {
		f.cachedWinnersOK = true
		f.cachedWinNames = slices.Clone(e.winNames)
		f.cachedWinUSCCs = slices.Clone(e.winUSCCs)
	}
	if e.candidatesOK {
		f.cachedCandidatesOK, f.cachedCandidatesVal = true, slices.Clone(e.candidatesVal)
	}
	if e.brandsOK {
		f.cachedBrandsOK, f.cachedBrandsVal = true, slices.Clone(e.brandsVal)
	}
	if e.buyerOK {
		f.cachedBuyerOK = true
		f.cachedBuyerParts = slices.Clone(e.buyerParts)
		f.cachedBuyerFallback = e.buyerFallback
	}
	if e.evalMethodOK {
		f.cachedEvalMethodOK, f.cachedEvalMethodVal = true, e.evalMethodVal
	}
	if e.smePoliciesOK {
		f.cachedSMEPoliciesOK, f.cachedSMEPoliciesVal = true, slices.Clone(e.smePoliciesVal)
	}
	if e.smeReservedOK {
		f.cachedSMEReservedOK, f.cachedSMEReservedVal, f.cachedSMEReservedHas = true, e.smeReservedVal, e.smeReservedHas
	}
	if e.consortiumOK {
		f.cachedConsortiumOK, f.cachedConsortiumVal, f.cachedConsortiumHas = true, e.consortiumVal, e.consortiumHas
	}
	if e.authReqOK {
		f.cachedAuthReqOK, f.cachedAuthReqVal, f.cachedAuthReqHas = true, e.authReqVal, e.authReqHas
	}
	if e.semanticTagsOK {
		f.cachedSemanticTagsOK, f.cachedSemanticTagsVal = true, slices.Clone(e.semanticTagsVal)
	}
	if e.budgetOK {
		f.cachedBudgetOK, f.cachedBudgetVal, f.cachedBudgetHas = true, e.budgetVal, e.budgetHas
	}
	if e.maxPriceOK {
		f.cachedMaxPriceOK, f.cachedMaxPriceVal, f.cachedMaxPriceHas = true, e.maxPriceVal, e.maxPriceHas
	}
	if e.awardOK {
		f.cachedAwardOK, f.cachedAwardVal, f.cachedAwardHas = true, e.awardVal, e.awardHas
	}
	if e.effectiveAmtOK {
		f.cachedEffectiveAmtOK, f.cachedEffectiveAmtVal, f.cachedEffectiveAmtHas = true, e.effectiveAmtVal, e.effectiveAmtHas
	}
}

func (c *factCanonCache) merge(key factCanonKey, f *publicFactFields) {
	if c == nil || f == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	e, exists := c.entries[key]
	if !exists && len(c.entries) >= c.maxSize && len(c.order) > 0 {
		evict := max(1, len(c.order)/2)
		for _, oldKey := range c.order[:evict] {
			delete(c.entries, oldKey)
		}
		c.order = append([]factCanonKey(nil), c.order[evict:]...)
	}
	if f.cachedRegionOK && !e.regionOK {
		e.regionOK, e.regionVal = true, f.cachedRegionVal
	}
	if f.cachedRawCatsOK && !e.rawCatsOK {
		e.rawCatsOK, e.rawCatsVal = true, slices.Clone(f.cachedRawCatsVal)
	}
	if f.cachedProcCatOK && !e.procCatOK {
		e.procCatOK, e.procCatVal = true, f.cachedProcCatVal
	}
	if f.cachedFilteredCatsOK && !e.filteredCatsOK {
		e.filteredCatsOK, e.filteredCatsVal = true, slices.Clone(f.cachedFilteredCatsVal)
	}
	if f.cachedCatsOK && !e.catsOK {
		e.catsOK, e.catsVal = true, slices.Clone(f.cachedCatsVal)
	}
	if f.cachedWinnersOK && !e.winnersOK {
		e.winnersOK = true
		e.winNames = slices.Clone(f.cachedWinNames)
		e.winUSCCs = slices.Clone(f.cachedWinUSCCs)
	}
	if f.cachedCandidatesOK && !e.candidatesOK {
		e.candidatesOK, e.candidatesVal = true, slices.Clone(f.cachedCandidatesVal)
	}
	if f.cachedBrandsOK && !e.brandsOK {
		e.brandsOK, e.brandsVal = true, slices.Clone(f.cachedBrandsVal)
	}
	if f.cachedBuyerOK && !e.buyerOK {
		e.buyerOK = true
		e.buyerParts = slices.Clone(f.cachedBuyerParts)
		e.buyerFallback = f.cachedBuyerFallback
	}
	if f.cachedEvalMethodOK && !e.evalMethodOK {
		e.evalMethodOK, e.evalMethodVal = true, f.cachedEvalMethodVal
	}
	if f.cachedSMEPoliciesOK && !e.smePoliciesOK {
		e.smePoliciesOK, e.smePoliciesVal = true, slices.Clone(f.cachedSMEPoliciesVal)
	}
	if f.cachedSMEReservedOK && !e.smeReservedOK {
		e.smeReservedOK, e.smeReservedVal, e.smeReservedHas = true, f.cachedSMEReservedVal, f.cachedSMEReservedHas
	}
	if f.cachedConsortiumOK && !e.consortiumOK {
		e.consortiumOK, e.consortiumVal, e.consortiumHas = true, f.cachedConsortiumVal, f.cachedConsortiumHas
	}
	if f.cachedAuthReqOK && !e.authReqOK {
		e.authReqOK, e.authReqVal, e.authReqHas = true, f.cachedAuthReqVal, f.cachedAuthReqHas
	}
	if f.cachedSemanticTagsOK && !e.semanticTagsOK {
		e.semanticTagsOK, e.semanticTagsVal = true, slices.Clone(f.cachedSemanticTagsVal)
	}
	if f.cachedBudgetOK && !e.budgetOK {
		e.budgetOK, e.budgetVal, e.budgetHas = true, f.cachedBudgetVal, f.cachedBudgetHas
	}
	if f.cachedMaxPriceOK && !e.maxPriceOK {
		e.maxPriceOK, e.maxPriceVal, e.maxPriceHas = true, f.cachedMaxPriceVal, f.cachedMaxPriceHas
	}
	if f.cachedAwardOK && !e.awardOK {
		e.awardOK, e.awardVal, e.awardHas = true, f.cachedAwardVal, f.cachedAwardHas
	}
	if f.cachedEffectiveAmtOK && !e.effectiveAmtOK {
		e.effectiveAmtOK, e.effectiveAmtVal, e.effectiveAmtHas = true, f.cachedEffectiveAmtVal, f.cachedEffectiveAmtHas
	}
	if !exists {
		c.order = append(c.order, key)
	}
	c.entries[key] = e
}

var (
	_ searchapi.PublicAuthority           = publicSearchAuthority{}
	_ searchapi.PublicSourceScopeProvider = publicSearchAuthority{}
)
var publicDiscoverySource = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,95}$`)

func (a publicSearchAuthority) discoverySourceIDs() []string {
	sources := make([]string, 0, len(a.discovery))
	for tag, ok := range a.discovery {
		if ok && strings.HasPrefix(tag, "public:") {
			sources = append(sources, strings.TrimPrefix(tag, "public:"))
		}
	}
	sort.Strings(sources)
	return sources
}

func (a publicSearchAuthority) AllowedPublicSources(ctx context.Context) ([]string, error) {
	if err := checkCanSearchPublic(ctx, a.authorizer); err != nil {
		return nil, err
	}
	if a.reader == nil || a.discovery == nil {
		return nil, searchapi.ErrPublicUnavailable
	}
	return a.discoverySourceIDs(), nil
}

func publicDiscoverySources(input string) (map[string]bool, error) {
	var sources []string
	if err := json.Unmarshal([]byte(input), &sources); err != nil || sources == nil {
		return nil, errors.New(publicSearchPrefix + "DISCOVERY_SOURCES requires a JSON source allowlist")
	}
	allowed := make(map[string]bool, len(sources))
	for _, source := range sources {
		tag := "public:" + source
		if !publicDiscoverySource.MatchString(source) || allowed[tag] {
			return nil, errors.New(publicSearchPrefix + "DISCOVERY_SOURCES contains an invalid or duplicate source")
		}
		allowed[tag] = true
	}
	return allowed, nil
}

func publicSearchScope(ctx context.Context) bool {
	scope, ok := reqctx.From(ctx)
	return ok && scope.Validate() == nil && scope.Tenant != "" &&
		scope.Purpose == "interactive" && scope.Principal.Kind == "user"
}

func checkCanSearchPublic(ctx context.Context, a identityapi.Authorizer) error {
	if !publicSearchScope(ctx) {
		return searchapi.ErrPublicDenied
	}
	if a == nil {
		return searchapi.ErrPublicUnavailable
	}
	rc, _ := reqctx.From(ctx)
	ok, err := a.Check(ctx, authz.Request{
		Subject:  authz.Subject(rc.Principal),
		Relation: "can_search_public",
		Object:   "tenant:" + rc.Tenant,
	})
	if err != nil {
		return searchapi.ErrPublicUnavailable
	}
	if !ok {
		return searchapi.ErrPublicDenied
	}
	return nil
}

// Public results use the owner's latest confirmed public fact view. Matching
// again there prevents an indexed-only term or filter from disclosing a ref.
var _ searchapi.PublicDetailedAuthority = publicSearchAuthority{}

func (a publicSearchAuthority) AuthorizePublicSearch(ctx context.Context, query searchapi.PublicQuery, refs []searchapi.PublicRef) ([]searchapi.PublicHit, error) {
	batch, err := a.AuthorizePublicSearchDetailed(ctx, query, refs)
	if err != nil {
		return nil, err
	}
	return batch.Hits, nil
}

func (a publicSearchAuthority) AuthorizePublicSearchDetailed(ctx context.Context, query searchapi.PublicQuery, refs []searchapi.PublicRef) (searchapi.PublicSearchAuthBatch, error) {
	if err := checkCanSearchPublic(ctx, a.authorizer); err != nil {
		return searchapi.PublicSearchAuthBatch{}, err
	}
	if a.reader == nil || a.discovery == nil {
		return searchapi.PublicSearchAuthBatch{}, searchapi.ErrPublicUnavailable
	}

	work, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	hits := make([]searchapi.PublicHit, len(refs))
	var rightsDeniedOrStale atomic.Bool

	type factSlot struct {
		idx int
		ref searchapi.PublicRef
		ver int64
	}
	var factSlots []factSlot
	var otherIndices []int
	_, canBatch := a.reader.(dataread.BatchFactReader)
	for i, ref := range refs {
		if (query.Kind != "" && query.Kind != ref.Kind) || (query.Domain != "" && query.Domain != ref.Domain) {
			continue
		}
		if canBatch {
			if req, ok := publicFactRequest(ref); ok {
				if ver, set := req.Version.Get(); set {
					factSlots = append(factSlots, factSlot{idx: i, ref: ref, ver: ver})
					continue
				}
			}
		}
		otherIndices = append(otherIndices, i)
	}

	var workers sync.WaitGroup
	if len(factSlots) > 0 {
		batchReader := a.reader.(dataread.BatchFactReader)
		workers.Go(func() {
			byID := make(map[string]dataapi.Fact, len(factSlots))
			linksByID := make(map[string]dataapi.FactProjectLink)
			temporalsByID := make(map[string]dataapi.FactNoticeTemporal)
			clustersByID := make(map[string]dataapi.FactNoticeCluster)
			allowedSources := a.discoverySourceIDs()
			const maxBatch = 20
			var chunks [][]dataapi.FactBatchItem
			for start := 0; start < len(factSlots) && work.Err() == nil; start += maxBatch {
				end := min(start+maxBatch, len(factSlots))
				batchReq := make([]dataapi.FactBatchItem, 0, end-start)
				seenVer := make(map[string]int64, end-start)
				for _, s := range factSlots[start:end] {
					if prior, exists := seenVer[s.ref.ID]; exists {
						if prior == s.ver {
							continue
						}
						// Conflicting versions for the same FactID cannot be queried in one batch item.
						if items, links, temporals, clusters, err := fetchBatchFactsSplit(work, batchReader, []dataapi.FactBatchItem{{FactID: s.ref.ID, Version: s.ver}}, allowedSources); err != nil {
							cancel(err)
							return
						} else if len(items) == 0 {
							rightsDeniedOrStale.Store(true)
						} else {
							var linkPtr *dataapi.FactProjectLink
							if link, ok := links[s.ref.ID]; ok {
								linkPtr = &link
							}
							var ntPtr *dataapi.FactNoticeTemporal
							if nt, ok := temporals[s.ref.ID]; ok {
								ntPtr = &nt
							}
							var ncPtr *dataapi.FactNoticeCluster
							if nc, ok := clusters[s.ref.ID]; ok {
								ncPtr = &nc
							}
							hit, err := a.evaluateFactSlot(items[0], s.ref, s.ver, query, linkPtr, ntPtr, ncPtr, &rightsDeniedOrStale)
							if err != nil {
								cancel(err)
								return
							}
							hits[s.idx] = hit
						}
						continue
					}
					seenVer[s.ref.ID] = s.ver
					batchReq = append(batchReq, dataapi.FactBatchItem{FactID: s.ref.ID, Version: s.ver})
				}
				if len(batchReq) > 0 {
					chunks = append(chunks, batchReq)
				}
			}
			type batchChunkResult struct {
				items     []dataapi.Fact
				links     map[string]dataapi.FactProjectLink
				temporals map[string]dataapi.FactNoticeTemporal
				clusters  map[string]dataapi.FactNoticeCluster
				err       error
			}
			if len(chunks) == 1 {
				items, links, temporals, clusters, err := fetchBatchFactsSplit(work, batchReader, chunks[0], allowedSources)
				if err != nil {
					cancel(err)
					return
				}
				for _, f := range items {
					byID[f.ID] = f
				}
				for fid, link := range links {
					linksByID[fid] = link
				}
				for fid, nt := range temporals {
					temporalsByID[fid] = nt
				}
				for fid, nc := range clusters {
					clustersByID[fid] = nc
				}
			} else if len(chunks) > 1 {
				chunkRes := make([]batchChunkResult, len(chunks))
				chunkParallel := min(3, len(chunks))
				var chunkWG sync.WaitGroup
				for wOff := range chunkParallel {
					chunkWG.Go(func() {
						for ci := wOff; ci < len(chunks) && work.Err() == nil; ci += chunkParallel {
							items, links, temporals, clusters, err := fetchBatchFactsSplit(work, batchReader, chunks[ci], allowedSources)
							chunkRes[ci] = batchChunkResult{
								items:     items,
								links:     links,
								temporals: temporals,
								clusters:  clusters,
								err:       err,
							}
							if err != nil {
								cancel(err)
								return
							}
						}
					})
				}
				chunkWG.Wait()
				for _, res := range chunkRes {
					if res.err != nil {
						cancel(res.err)
						return
					}
					for _, f := range res.items {
						byID[f.ID] = f
					}
					for fid, link := range res.links {
						linksByID[fid] = link
					}
					for fid, nt := range res.temporals {
						temporalsByID[fid] = nt
					}
					for fid, nc := range res.clusters {
						clustersByID[fid] = nc
					}
				}
			}
			factResults := make([]searchapi.PublicHit, len(factSlots))
			factWorkers := min(4, len(factSlots))
			var factWG sync.WaitGroup
			for wOff := range factWorkers {
				factWG.Go(func() {
					for i := wOff; i < len(factSlots) && work.Err() == nil; i += factWorkers {
						s := factSlots[i]
						if hits[s.idx].Ref.ID != "" {
							continue
						}
						fact, found := byID[s.ref.ID]
						if !found {
							rightsDeniedOrStale.Store(true)
							continue
						}
						var linkPtr *dataapi.FactProjectLink
						if link, ok := linksByID[s.ref.ID]; ok {
							linkPtr = &link
						}
						var ntPtr *dataapi.FactNoticeTemporal
						if nt, ok := temporalsByID[s.ref.ID]; ok {
							ntPtr = &nt
						}
						var ncPtr *dataapi.FactNoticeCluster
						if nc, ok := clustersByID[s.ref.ID]; ok {
							ncPtr = &nc
						}
						hit, err := a.evaluateFactSlot(fact, s.ref, s.ver, query, linkPtr, ntPtr, ncPtr, &rightsDeniedOrStale)
						if err != nil {
							cancel(err)
							return
						}
						if hit.Ref.ID != "" {
							factResults[i] = hit
						}
					}
				})
			}
			factWG.Wait()
			for i, s := range factSlots {
				if hits[s.idx].Ref.ID == "" && factResults[i].Ref.ID != "" {
					hits[s.idx] = factResults[i]
				}
			}
		})
	}

	if len(otherIndices) > 0 {
		parallelism := min(8, len(otherIndices))
		for offset := range parallelism {
			workers.Go(func() {
				for pos := offset; pos < len(otherIndices) && work.Err() == nil; pos += parallelism {
					idx := otherIndices[pos]
					hit, err := a.confirmRef(work, query, refs[idx])
					if err != nil {
						cancel(err)
						return
					}
					if hit.Ref.ID == "" {
						rightsDeniedOrStale.Store(true)
					}
					hits[idx] = hit
				}
			})
		}
	}
	workers.Wait()
	if err := context.Cause(work); err != nil {
		return searchapi.PublicSearchAuthBatch{}, err
	}
	allowed := hits[:0]
	for _, hit := range hits {
		if hit.Ref.ID != "" {
			allowed = append(allowed, hit)
		}
	}
	return searchapi.PublicSearchAuthBatch{
		Hits:                allowed,
		RightsDeniedOrStale: rightsDeniedOrStale.Load(),
	}, nil
}

func fetchBatchFactsSplit(ctx context.Context, reader dataread.BatchFactReader, items []dataapi.FactBatchItem, approvedSources []string) ([]dataapi.Fact, map[string]dataapi.FactProjectLink, map[string]dataapi.FactNoticeTemporal, map[string]dataapi.FactNoticeCluster, error) {
	if len(items) == 0 {
		return nil, nil, nil, nil, nil
	}
	basis := dataapi.Basis{View: dataapi.BasisViewCurrent}
	basis.RecordedCutoff.SetToNull()
	req := dataapi.FactBatchRequest{
		Basis: basis,
		Items: items,
	}
	if len(approvedSources) > 0 {
		req.ApprovedSources = approvedSources
	}
	resp, err := reader.ReadFactsBatch(ctx, req)
	if err == nil {
		if resp == nil {
			return nil, nil, nil, nil, searchapi.ErrPublicUnavailable
		}
		var links map[string]dataapi.FactProjectLink
		if rawLinks, ok := resp.ProjectLinks.Get(); ok {
			links = map[string]dataapi.FactProjectLink(rawLinks)
		}
		var temporals map[string]dataapi.FactNoticeTemporal
		if rawTemporals, ok := resp.NoticeTemporals.Get(); ok {
			temporals = map[string]dataapi.FactNoticeTemporal(rawTemporals)
		}
		var clusters map[string]dataapi.FactNoticeCluster
		if rawClusters, ok := resp.NoticeClusters.Get(); ok {
			clusters = map[string]dataapi.FactNoticeCluster(rawClusters)
		}
		return resp.Items, links, temporals, clusters, nil
	}
	var drErr *dataread.Error
	isTooLarge := (errors.As(err, &drErr) && drErr.Status == http.StatusRequestEntityTooLarge) ||
		strings.Contains(err.Error(), "exceeds limit")
	isChildDeadline := errors.Is(err, context.DeadlineExceeded) && ctx.Err() == nil
	if len(items) > 1 && (isTooLarge || isChildDeadline) {
		mid := len(items) / 2
		left, leftLinks, leftTemporals, leftClusters, err := fetchBatchFactsSplit(ctx, reader, items[:mid], approvedSources)
		if err != nil {
			return nil, nil, nil, nil, err
		}
		right, rightLinks, rightTemporals, rightClusters, err := fetchBatchFactsSplit(ctx, reader, items[mid:], approvedSources)
		if err != nil {
			return nil, nil, nil, nil, err
		}
		mergedLinks := make(map[string]dataapi.FactProjectLink, len(leftLinks)+len(rightLinks))
		for k, v := range leftLinks {
			mergedLinks[k] = v
		}
		for k, v := range rightLinks {
			mergedLinks[k] = v
		}
		mergedTemporals := make(map[string]dataapi.FactNoticeTemporal, len(leftTemporals)+len(rightTemporals))
		for k, v := range leftTemporals {
			mergedTemporals[k] = v
		}
		for k, v := range rightTemporals {
			mergedTemporals[k] = v
		}
		mergedClusters := make(map[string]dataapi.FactNoticeCluster, len(leftClusters)+len(rightClusters))
		for k, v := range leftClusters {
			mergedClusters[k] = v
		}
		for k, v := range rightClusters {
			mergedClusters[k] = v
		}
		return append(left, right...), mergedLinks, mergedTemporals, mergedClusters, nil
	}
	return nil, nil, nil, nil, publicReaderError(err)
}

func (a publicSearchAuthority) confirmRef(ctx context.Context, q searchapi.PublicQuery, ref searchapi.PublicRef) (searchapi.PublicHit, error) {
	var empty searchapi.PublicHit
	if (q.Kind != "" && q.Kind != ref.Kind) || (q.Domain != "" && q.Domain != ref.Domain) {
		return empty, nil
	}
	if chunk, ok := publicChunkRequest(ref); ok {
		return a.confirmChunk(ctx, q, ref, chunk)
	}
	if entity, ok := publicOrganizationRequest(ref); ok {
		return a.confirmOrganization(ctx, q, ref, entity)
	}
	if fact, ok := publicFactRequest(ref); ok {
		fields, allowed, err := a.confirmCandidate(ctx, q, ref, fact)
		if allowed && err == nil {
			return buildNoticeHitForQuery(ref, &fields, q), nil
		}
		return empty, err
	}
	return empty, nil
}

var publicChunkID = regexp.MustCompile(`^(ntc_[0-9A-HJKMNP-TV-Z]{26})~(0[0-9]|1[01])$`)
var publicOrganizationID = regexp.MustCompile(`^org_[0-9A-HJKMNP-TV-Z]{26}$`)

func publicVersion(value string) (int64, bool) {
	version, err := strconv.ParseInt(value, 10, 64)
	return version, err == nil && version > 0 && strconv.FormatInt(version, 10) == value
}

func publicChunkRequest(ref searchapi.PublicRef) (dataapi.NoticeChunkRequest, bool) {
	if ref.Kind != searchapi.PublicChunk || ref.Domain != "INF-PROC" {
		return dataapi.NoticeChunkRequest{}, false
	}
	id := publicChunkID.FindStringSubmatch(ref.ID)
	version, valid := publicVersion(ref.Version)
	if id == nil || !valid {
		return dataapi.NoticeChunkRequest{}, false
	}
	ordinal, _ := strconv.ParseInt(id[2], 10, 64)
	input := dataapi.NoticeChunkRequest{FactID: id[1], Version: version, Ordinal: ordinal}
	return input, input.Validate() == nil
}

func publicOrganizationRequest(ref searchapi.PublicRef) (dataapi.PublicOrganizationRequest, bool) {
	version, valid := publicVersion(ref.Version)
	if ref.Kind != searchapi.PublicEntity || ref.Domain != "INF-ORG" || !valid || !publicOrganizationID.MatchString(ref.ID) {
		return dataapi.PublicOrganizationRequest{}, false
	}
	request := dataapi.PublicOrganizationRequest{OrgID: ref.ID, Version: version}
	return request, request.Validate() == nil
}

func hasProcurementMetaFilter(q searchapi.PublicQuery) bool {
	return q.ProcurementCategory != "" || len(q.ProcurementCategories) != 0 ||
		q.Category != "" || len(q.Categories) != 0 || len(q.ExcludeCategories) != 0 ||
		q.Method != "" || len(q.Methods) != 0 || len(q.ExcludeMethods) != 0 ||
		q.TradingSystem != "" || len(q.TradingSystems) != 0 ||
		q.ProjectID != "" || q.ProjectStage != "" || len(q.ProjectStages) != 0 ||
		len(q.ExcludeProjectStages) != 0 ||
		q.Buyer != "" || q.Agency != "" || q.ProjectOwner != "" ||
		q.Winner != "" || q.ConsortiumRole != "" || q.SingleSourceSupplier != "" || q.FundingSource != "" ||
		q.Brand != "" || q.Requirement != "" || q.SMEPolicy != "" ||
		q.Tag != "" || len(q.Tags) != 0 ||
		q.EvaluationMethod != "" || q.ConsortiumAllowed != nil || q.AuthorizationRequired != nil || q.SMEReserved != nil || q.ExcludeSMEReserved != nil ||
		q.MinBudgetCNY != nil || q.MaxBudgetCNY != nil ||
		q.MinMaxPriceCNY != nil || q.MaxMaxPriceCNY != nil ||
		q.MinAwardCNY != nil || q.MaxAwardCNY != nil ||
		q.MinAmountCNY != nil || q.MaxAmountCNY != nil ||
		q.DeadlineFrom != nil || q.DeadlineBefore != nil ||
		q.DocObtainFrom != nil || q.DocObtainBefore != nil
}

func containsFoldTrimmed(values []string, target string) bool {
	needle := strings.TrimSpace(target)
	if needle == "" {
		return false
	}
	for _, v := range values {
		if strings.EqualFold(needle, strings.TrimSpace(v)) {
			return true
		}
	}
	return false
}

func (a publicSearchAuthority) confirmOrganization(ctx context.Context, q searchapi.PublicQuery, ref searchapi.PublicRef, request dataapi.PublicOrganizationRequest) (searchapi.PublicHit, error) {
	var hit searchapi.PublicHit
	if q.Region != "" || len(q.Regions) != 0 || q.NoticeType != "" || len(q.NoticeTypes) != 0 ||
		q.From != nil || q.Before != nil || hasProcurementMetaFilter(q) {
		return hit, nil
	}
	reader, ok := a.reader.(dataread.PublicOrganizationReader)
	if !ok {
		return hit, searchapi.ErrPublicUnavailable
	}
	value, err := reader.ReadPublicOrganization(ctx, request)
	if value == nil || err != nil {
		return hit, publicReaderError(err)
	}
	if value.OrgID != request.OrgID || value.Version != request.Version {
		return hit, searchapi.ErrPublicUnavailable
	}
	if !a.discoveryAllows(value.RightsTags) ||
		(q.Identifier != "" && !containsFoldTrimmed([]string{ref.ID, value.Uscc}, q.Identifier)) {
		return hit, nil
	}
	orgFields := []string{value.Name, ref.ID, value.Uscc}
	if !keywordFiltersMatch(orgFields, []string{value.Name}, q) {
		return hit, nil
	}
	if q.Text != "" {
		if !textQueryMatches([]string{value.Name}, []string{ref.ID, value.Uscc}, q.Text) {
			return hit, nil
		}
	}
	return searchapi.PublicHit{Ref: ref, Title: value.Name}, nil
}

func (a publicSearchAuthority) discoveryAllows(tags []string) bool {
	for _, tag := range tags {
		if !a.discovery[tag] {
			return false
		}
	}
	return len(tags) > 0
}

func (a publicSearchAuthority) confirmChunk(ctx context.Context, q searchapi.PublicQuery, ref searchapi.PublicRef, request dataapi.NoticeChunkRequest) (searchapi.PublicHit, error) {
	var hit searchapi.PublicHit
	if hasProcurementMetaFilter(q) {
		return hit, nil
	}
	reader, ok := a.reader.(dataread.NoticeChunkReader)
	if !ok {
		return hit, searchapi.ErrPublicUnavailable
	}
	value, err := reader.ReadNoticeChunk(ctx, request)
	if value == nil || err != nil {
		return hit, publicReaderError(err)
	}
	if value.FactID != request.FactID || value.Version != request.Version || value.Ordinal != request.Ordinal {
		return hit, searchapi.ErrPublicUnavailable
	}
	chunkRegion := effectiveRegionCodeFromRaw(value.Metadata.Region.Or(""), value.RightsTags)
	if !a.discoveryAllows(value.RightsTags) ||
		(q.Identifier != "" && !strings.EqualFold(strings.TrimSpace(q.Identifier), strings.TrimSpace(ref.ID)) && !containsFoldTrimmed(value.Metadata.Identifiers, q.Identifier)) ||
		(q.Region != "" && !regionMatches(chunkRegion, q.Region)) ||
		(len(q.Regions) != 0 && !regionMatchesAny(chunkRegion, q.Regions)) ||
		(q.NoticeType != "" && q.NoticeType != value.Metadata.NoticeType.Or("")) ||
		(len(q.NoticeTypes) != 0 && !slices.Contains(q.NoticeTypes, value.Metadata.NoticeType.Or(""))) {
		return hit, nil
	}
	chunkFields := make([]string, 0, 3+len(value.Metadata.Identifiers))
	chunkFields = append(chunkFields, value.Text, value.Metadata.Title.Or(""), ref.ID)
	chunkFields = append(chunkFields, value.Metadata.Identifiers...)
	if !keywordFiltersMatch(chunkFields, []string{value.Metadata.Title.Or("")}, q) {
		return hit, nil
	}
	if q.Text != "" {
		extra := append([]string{ref.ID}, value.Metadata.Identifiers...)
		if !textQueryMatches([]string{value.Text}, extra, q.Text) {
			return hit, nil
		}
	}
	date, dated := value.Metadata.PublishedAt.Get()
	if (q.From != nil && (!dated || date.Before(*q.From))) || (q.Before != nil && (!dated || !date.Before(*q.Before))) {
		return hit, nil
	}
	locator := searchapi.ChunkLocator{Block: value.Locator.Block, CharStart: value.Locator.CharStart, CharEnd: value.Locator.CharEnd}
	if row, rowSet := value.Locator.Row.Get(); rowSet {
		col, _ := value.Locator.Col.Get()
		locator.Row, locator.Col = &row, &col
	}
	return searchapi.PublicHit{Ref: ref, SnapshotRef: value.SnapshotRef, Locator: &locator, Text: value.Text}, nil
}

func publicFactRequest(ref searchapi.PublicRef) (dataapi.FactRequest, bool) {
	if ref.Domain != "INF-PROC" ||
		!((ref.Kind == searchapi.PublicNotice && strings.HasPrefix(ref.ID, "ntc_")) ||
			(ref.Kind == searchapi.PublicFact && strings.HasPrefix(ref.ID, "pp_"))) {
		return dataapi.FactRequest{}, false
	}
	version, valid := publicVersion(ref.Version)
	if !valid {
		return dataapi.FactRequest{}, false
	}
	request := dataapi.FactRequest{FactID: ref.ID, Basis: dataapi.Basis{View: dataapi.BasisViewCurrent}}
	request.Basis.RecordedCutoff.SetToNull()
	request.Version.SetTo(version)
	return request, request.Validate() == nil
}

func (a publicSearchAuthority) confirmCandidate(ctx context.Context, query searchapi.PublicQuery, ref searchapi.PublicRef, request dataapi.FactRequest) (publicFactFields, bool, error) {
	var zero publicFactFields
	version, _ := request.Version.Get()
	fixed, err := a.reader.ReadFact(ctx, request)
	if err != nil || fixed == nil {
		return zero, false, publicReaderError(err)
	}
	request.Version.SetToNull()
	current, err := a.reader.ReadFact(ctx, request)
	if err != nil || current == nil {
		return zero, false, publicReaderError(err)
	}
	if fixed.Fact.ID != ref.ID || current.Fact.ID != ref.ID {
		return zero, false, searchapi.ErrPublicUnavailable
	}
	if fixed.Fact.Version != version {
		return zero, false, searchapi.ErrPublicUnavailable
	}
	if current.Fact.Version != version {
		return zero, false, nil
	}

	fixedFields, err := publicDiscoveryFields(fixed.Fact)
	if err != nil {
		return zero, false, err
	}
	if nt, ok := fixed.NoticeTemporal.Get(); ok {
		fixedFields.NoticeTemporal = &nt
	}
	currentFields, err := publicDiscoveryFields(current.Fact)
	if err != nil {
		return zero, false, err
	}
	if nt, ok := current.NoticeTemporal.Get(); ok {
		currentFields.NoticeTemporal = &nt
	}
	if !fixedFields.matches(query, ref, a.discovery) || !currentFields.matches(query, ref, a.discovery) {
		return zero, false, nil
	}
	return currentFields, true, nil
}

func publicReaderError(err error) error {
	if err == nil {
		return nil // A confirmed null means there is no readable owner candidate.
	}
	var response *dataread.Error
	if errors.As(err, &response) && response.Status == http.StatusForbidden {
		// The current owner returns the same 403 for membership, delegation,
		// and source-rights denial. Withhold the whole page on that ambiguity.
		return searchapi.ErrPublicDenied
	}
	return searchapi.ErrPublicUnavailable
}

type publicOrgField struct {
	NameRaw string               `json:"name_raw"`
	USCC    string               `json:"uscc"`
	Prov    contracts.Provenance `json:"prov"`
}

type publicMoneyField struct {
	Value    string               `json:"value"`
	Currency string               `json:"currency"`
	Raw      string               `json:"raw"`
	Prov     contracts.Provenance `json:"prov"`
}

type publicCategoryCode struct {
	Scheme string `json:"scheme"`
	Code   string `json:"code"`
}

type publicItemFields struct {
	Name          contracts.Text       `json:"name"`
	Spec          contracts.Text       `json:"spec"`
	BrandRequired contracts.Text       `json:"brand_required"`
	ModelRequired contracts.Text       `json:"model_required"`
	Categories    []publicCategoryCode `json:"categories"`
}

type publicAwardedItemFields struct {
	Name         contracts.Text       `json:"name"`
	Spec         contracts.Text       `json:"spec"`
	Brand        contracts.Text       `json:"brand"`
	Model        contracts.Text       `json:"model"`
	Manufacturer *publicOrgField      `json:"manufacturer"`
	Categories   []publicCategoryCode `json:"categories"`
}

type publicRequirementFields struct {
	Kind          string         `json:"kind"`
	Text          contracts.Text `json:"text"`
	GradeRequired contracts.Text `json:"grade_required"`
}

type publicConditionsFields struct {
	Scope            contracts.Text `json:"scope"`
	SMEPolicy        contracts.Text `json:"sme_policy"`
	ConsortiumTerms  contracts.Text `json:"consortium_terms"`
	DeliveryLocation contracts.Text `json:"delivery_location"`
	SubmissionPlace  contracts.Text `json:"submission_place"`
	OpeningPlace     contracts.Text `json:"opening_place"`
}

type publicDeadlineFields struct {
	Type string             `json:"type"`
	At   *contracts.Instant `json:"at"`
}

type publicBidResultFields struct {
	Stage             string                    `json:"stage"`
	ResultKind        string                    `json:"result_kind"`
	IsWinner          *bool                     `json:"is_winner"`
	Rank              *int                      `json:"rank"`
	PriceKind         string                    `json:"price_kind"`
	Price             *publicMoneyField         `json:"price"`
	Bidder            *publicOrgField           `json:"bidder"`
	ConsortiumMembers []publicOrgField          `json:"consortium_members"`
	AwardedItems      []publicAwardedItemFields `json:"awarded_items"`
}

type publicLotFields struct {
	LotKey                string                    `json:"lot_key"`
	Name                  contracts.Text            `json:"name"`
	ProcurementCategory   string                    `json:"procurement_category"`
	Budget                *publicMoneyField         `json:"budget"`
	MaxPrice              *publicMoneyField         `json:"max_price"`
	AwardAmount           *publicMoneyField         `json:"award_amount"`
	EvaluationMethod      string                    `json:"evaluation_method"`
	ConsortiumAllowed     *bool                     `json:"consortium_allowed"`
	AuthorizationRequired *bool                     `json:"authorization_required"`
	Items                 []publicItemFields        `json:"items"`
	Requirements          []publicRequirementFields `json:"requirements"`
	Conditions            *publicConditionsFields   `json:"conditions"`
	Deadlines             []publicDeadlineFields    `json:"deadlines"`
	BidResults            []publicBidResultFields   `json:"bid_results"`
	Winners               []publicBidResultFields   `json:"winners"`
	Candidates            []publicBidResultFields   `json:"candidates"`
}

type publicFactFields struct {
	Domain               string                                 `json:"info_domain"`
	Classification       contracts.PublicFactMetaClassification `json:"classification"`
	RightsTags           []string                               `json:"rights_tags"`
	Title                contracts.Text                         `json:"title"`
	NoticeCode           contracts.Text                         `json:"notice_code"`
	ProjectCode          contracts.Text                         `json:"project_code"`
	ApprovalCode         contracts.Text                         `json:"approval_code"`
	Region               contracts.Region                       `json:"location"`
	NoticeType           contracts.NoticeType                   `json:"notice_type"`
	ProcurementCategory  string                                 `json:"procurement_category"`
	Method               string                                 `json:"method"`
	TradingSystem        string                                 `json:"trading_system"`
	Buyer                *publicOrgField                        `json:"buyer"`
	Agency               *publicOrgField                        `json:"agency"`
	ProjectOwner         *publicOrgField                        `json:"project_owner"`
	SingleSourceSupplier *publicOrgField                        `json:"single_source_supplier"`
	FundingSource        contracts.Text                         `json:"funding_source"`
	Budget               *publicMoneyField                      `json:"budget"`
	MaxPrice             *publicMoneyField                      `json:"max_price"`
	AwardAmount          *publicMoneyField                      `json:"award_amount"`
	ResultDetailsPending bool                                   `json:"result_details_pending"`
	PublishedAt          *contracts.Instant                     `json:"published_at"`
	PublishedAtSource    string                                 `json:"published_at_source"`
	ObservedAt           *time.Time                             `json:"observed_at"`
	SubjectCategories    []struct {
		Category publicCategoryCode `json:"category"`
	} `json:"subject_categories"`
	FlexibleAttributes []struct {
		Key   string `json:"key"`
		Value string `json:"value"`
	} `json:"flexible_attributes"`
	SemanticTags []struct {
		Tag string `json:"tag"`
	} `json:"semantic_tags"`
	SearchKeywords []struct {
		Keyword string `json:"keyword"`
	} `json:"search_keywords"`
	DecisionBrief *struct {
		Summary string `json:"summary"`
	} `json:"decision_brief"`
	Lots     []publicLotFields `json:"lots"`
	Contract *struct {
		AmountKind string                    `json:"amount_kind"`
		Amount     *publicMoneyField         `json:"amount"`
		Supplier   *publicOrgField           `json:"supplier"`
		Conditions *publicConditionsFields   `json:"conditions"`
		Items      []publicAwardedItemFields `json:"items"`
	} `json:"contract"`
	Acceptance *struct {
		Result string         `json:"result"`
		Scope  contracts.Text `json:"scope"`
	} `json:"acceptance"`
	ProjectLink    *dataapi.FactProjectLink    `json:"-"`
	NoticeTemporal *dataapi.FactNoticeTemporal `json:"-"`
	NoticeCluster  *dataapi.FactNoticeCluster  `json:"-"`

	memoizeCanon          bool
	cachedRegionOK        bool
	cachedRegionVal       string
	cachedRawCatsOK       bool
	cachedRawCatsVal      []string
	cachedProcCatOK       bool
	cachedProcCatVal      string
	cachedFilteredCatsOK  bool
	cachedFilteredCatsVal []string
	cachedCatsOK          bool
	cachedCatsVal         []string
	cachedWinnersOK       bool
	cachedWinNames        []string
	cachedWinUSCCs        []string
	cachedCandidatesOK    bool
	cachedCandidatesVal   []string
	cachedBrandsOK        bool
	cachedBrandsVal       []string
	cachedBuyerOK         bool
	cachedBuyerParts      []string
	cachedBuyerFallback   string
	cachedEvalMethodOK    bool
	cachedEvalMethodVal   string
	cachedSMEPoliciesOK   bool
	cachedSMEPoliciesVal  []string
	cachedSMEReservedOK   bool
	cachedSMEReservedVal  bool
	cachedSMEReservedHas  bool
	cachedConsortiumOK    bool
	cachedConsortiumVal   bool
	cachedConsortiumHas   bool
	cachedAuthReqOK       bool
	cachedAuthReqVal      bool
	cachedAuthReqHas      bool
	cachedSemanticTagsOK  bool
	cachedSemanticTagsVal []string
	cachedBudgetOK        bool
	cachedBudgetVal       float64
	cachedBudgetHas       bool
	cachedMaxPriceOK      bool
	cachedMaxPriceVal     float64
	cachedMaxPriceHas     bool
	cachedAwardOK         bool
	cachedAwardVal        float64
	cachedAwardHas        bool
	cachedEffectiveAmtOK  bool
	cachedEffectiveAmtVal float64
	cachedEffectiveAmtHas bool
}

func (a publicSearchAuthority) evaluateFactSlot(
	fact dataapi.Fact,
	ref searchapi.PublicRef,
	expectedVer int64,
	query searchapi.PublicQuery,
	link *dataapi.FactProjectLink,
	nt *dataapi.FactNoticeTemporal,
	nc *dataapi.FactNoticeCluster,
	rightsDeniedOrStale *atomic.Bool,
) (searchapi.PublicHit, error) {
	if fact.ID != ref.ID || fact.Version != expectedVer {
		rightsDeniedOrStale.Store(true)
		return searchapi.PublicHit{}, nil
	}
	fields, err := publicDiscoveryFields(fact)
	if err != nil {
		return searchapi.PublicHit{}, err
	}
	if link != nil {
		fields.ProjectLink = link
	}
	if nt != nil {
		fields.NoticeTemporal = nt
	}
	if nc != nil {
		fields.NoticeCluster = nc
	}
	if !fields.isAuthorizedForPublicSearch(ref, a.discovery) {
		rightsDeniedOrStale.Store(true)
		return searchapi.PublicHit{}, nil
	}
	fields.memoizeCanon = true
	var cacheKey factCanonKey
	useCache := a.canonCache != nil && ref.ID != "" && expectedVer > 0
	if useCache {
		srcKey := ""
		if nt != nil {
			srcKey = nt.SourceKey.Or("")
		}
		cacheKey = factCanonKey{factID: ref.ID, version: expectedVer, sourceKey: srcKey}
		a.canonCache.apply(cacheKey, &fields)
	}
	matched := fields.matchesQueryFilters(query, ref)
	var hit searchapi.PublicHit
	if matched {
		hit = buildNoticeHitForQuery(ref, &fields, query)
	}
	if useCache {
		a.canonCache.merge(cacheKey, &fields)
	}
	return hit, nil
}

func publicDiscoveryFields(fact dataapi.Fact) (publicFactFields, error) {
	var fields publicFactFields
	for k, raw := range fact.AdditionalProps {
		var err error
		switch k {
		case "info_domain":
			err = json.Unmarshal(raw, &fields.Domain)
		case "classification":
			err = json.Unmarshal(raw, &fields.Classification)
		case "rights_tags":
			err = json.Unmarshal(raw, &fields.RightsTags)
		case "title":
			err = json.Unmarshal(raw, &fields.Title)
		case "notice_code":
			err = json.Unmarshal(raw, &fields.NoticeCode)
		case "project_code":
			err = json.Unmarshal(raw, &fields.ProjectCode)
		case "approval_code":
			err = json.Unmarshal(raw, &fields.ApprovalCode)
		case "location":
			err = json.Unmarshal(raw, &fields.Region)
		case "notice_type":
			err = json.Unmarshal(raw, &fields.NoticeType)
		case "procurement_category":
			err = json.Unmarshal(raw, &fields.ProcurementCategory)
		case "method":
			err = json.Unmarshal(raw, &fields.Method)
		case "trading_system":
			err = json.Unmarshal(raw, &fields.TradingSystem)
		case "buyer":
			err = json.Unmarshal(raw, &fields.Buyer)
		case "agency":
			err = json.Unmarshal(raw, &fields.Agency)
		case "project_owner":
			err = json.Unmarshal(raw, &fields.ProjectOwner)
		case "single_source_supplier":
			err = json.Unmarshal(raw, &fields.SingleSourceSupplier)
		case "funding_source":
			err = json.Unmarshal(raw, &fields.FundingSource)
		case "budget":
			err = json.Unmarshal(raw, &fields.Budget)
		case "max_price":
			err = json.Unmarshal(raw, &fields.MaxPrice)
		case "award_amount":
			err = json.Unmarshal(raw, &fields.AwardAmount)
		case "result_details_pending":
			err = json.Unmarshal(raw, &fields.ResultDetailsPending)
		case "published_at":
			err = json.Unmarshal(raw, &fields.PublishedAt)
		case "published_at_source":
			err = json.Unmarshal(raw, &fields.PublishedAtSource)
		case "observed_at":
			err = json.Unmarshal(raw, &fields.ObservedAt)
		case "subject_categories":
			err = json.Unmarshal(raw, &fields.SubjectCategories)
		case "flexible_attributes":
			err = json.Unmarshal(raw, &fields.FlexibleAttributes)
		case "semantic_tags":
			err = json.Unmarshal(raw, &fields.SemanticTags)
		case "search_keywords":
			err = json.Unmarshal(raw, &fields.SearchKeywords)
		case "decision_brief":
			err = json.Unmarshal(raw, &fields.DecisionBrief)
		case "lots":
			err = json.Unmarshal(raw, &fields.Lots)
		case "contract":
			err = json.Unmarshal(raw, &fields.Contract)
		case "acceptance":
			err = json.Unmarshal(raw, &fields.Acceptance)
		}
		if err != nil {
			return fields, searchapi.ErrPublicUnavailable
		}
	}
	if fields.Domain == "" || fields.Classification == "" || len(fields.RightsTags) == 0 {
		return fields, searchapi.ErrPublicUnavailable
	}
	return fields, nil
}

func effectiveRegionCodeFromRaw(raw string, rightsTags []string) string {
	return canon.EffectiveRegionCode(raw, "", rightsTags)
}

func (f *publicFactFields) effectiveRegionCode() string {
	var base string
	if f.cachedRegionOK {
		base = f.cachedRegionVal
	} else {
		var hints canon.RegionHints
		if f.Region.NameRaw != nil {
			hints.LocationRaw = *f.Region.NameRaw
		}
		if f.Buyer != nil {
			hints.BuyerName = f.Buyer.NameRaw
			hints.BuyerUSCC = f.Buyer.USCC
		}
		if f.ProjectOwner != nil {
			hints.ProjectOwnerName = f.ProjectOwner.NameRaw
			hints.ProjectOwnerUSCC = f.ProjectOwner.USCC
		}
		for _, lot := range f.Lots {
			if lot.Conditions == nil {
				continue
			}
			for _, cand := range []string{lot.Conditions.DeliveryLocation.Value, lot.Conditions.SubmissionPlace.Value, lot.Conditions.OpeningPlace.Value} {
				if s := strings.TrimSpace(cand); s != "" {
					hints.ConditionLocations = append(hints.ConditionLocations, s)
				}
			}
		}
		hints.Title = f.Title.Value
		if f.DecisionBrief != nil {
			hints.Brief = f.DecisionBrief.Summary
		}
		hints.ProjectCode = f.ProjectCode.Value
		hints.NoticeCode = f.NoticeCode.Value
		hints.ApprovalCode = f.ApprovalCode.Value
		if f.NoticeTemporal != nil {
			hints.SourceKey = f.NoticeTemporal.SourceKey.Or("")
		}
		base = canon.EffectiveRegionCodeWithHints(f.Region.Code, "", f.RightsTags, hints)
		f.cachedRegionVal = base
		f.cachedRegionOK = true
	}
	if canon.IsSixDigits(base) && strings.HasSuffix(base, "0000") && base != "000000" && base != "100000" && f.ProjectLink != nil {
		pr := strings.TrimSpace(f.ProjectLink.ProjectRegion.Or(""))
		if canon.IsSixDigits(pr) && !strings.HasSuffix(pr, "0000") && pr[:2] == base[:2] {
			return pr
		}
	}
	return base
}

func regionMatches(factCode, queryCode string) bool {
	return search.RegionMatches(factCode, queryCode)
}

var (
	maxAuthorityCNYRat         = new(big.Rat).SetInt64(50_000_000_000)
	minWanyuanTypoCNYRat       = new(big.Rat).SetInt64(10_000_000_000)
	serviceBudgetOutlierRat    = new(big.Rat).SetInt64(500_000_000)
	smallFacilityOutlierRat    = new(big.Rat).SetInt64(2_000_000_000)
	oneCNYRat                  = big.NewRat(1, 1)
	twoRat                     = big.NewRat(2, 1)
	hundredCNYRat              = big.NewRat(100, 1)
	thousandCNYRat             = big.NewRat(1000, 1)
	tenThousandCNYRat          = big.NewRat(10_000, 1)
	millionCNYRat              = big.NewRat(1_000_000, 1)
	fiveRat                    = big.NewRat(5, 1)
	tenRat                     = big.NewRat(10, 1)
	wanyuanTypoPattern         = regexp.MustCompile(`\d{7,}(?:\.\d+)?\s*万元`)
	emallSmallOrderRe          = regexp.MustCompile(`网上超市|电子卖场|政采云超市|徽采商城|徽采云|商城直购|定点直购|竞价超市|电子商城|网上商城`)
	unitRatePrefixRe           = regexp.MustCompile(`(?:(?:(?:年|综合|固定|控制)?单价(?:\s*(?:总价|合计|汇总|总计|小计))?(?:报价)?|费率|下浮率|折扣率|优惠率|让利率|报价率|取费率|收费率|得分|评标得分)(?:\s*[（(][^（()）]{1,12}[）)])?\s*[：:]|(?:单价|下浮|折扣|优惠)\s*[0-9])`)
	unitRateCompoundTotalRe    = regexp.MustCompile(`单价\s*(?:总价|合计|汇总|总计|小计|报价)`)
	explicitTotalPriceLabelRe  = regexp.MustCompile(`(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]`)
	subprojectCodeRe           = regexp.MustCompile(`(?:^|[-_/])(XM[0-9]{1,6})(?:$|[-_/])`)
	alphanumLotCodeRe          = regexp.MustCompile(`(?:^|[^A-Za-z0-9])([A-Z]{2,8}(?:-[A-Z0-9]{1,8}){1,3}-?(?:SG|TJ|JL|BD|JD|LM|QL|SD|FZ|JA|ZB|GC)[0-9]{1,3}[A-Z]?|(?:SG|TJ|JL|BD|JD|LM|QL|SD)-?[0-9]{1,3}[A-Z]?)(?:$|[^A-Za-z0-9])`)
	lotSegPat1Re               = regexp.MustCompile(`第\s*([一二三四五六七八九十0-9]+)\s*(?:标段|标包|分包|包件|标项|包)`)
	lotSegPat2Re               = regexp.MustCompile(`(?:^|[^总承打包A-Za-z0-9])(?:标段|标包|分包|包件|标项|包)\s*([0-9A-Za-z一二三四五六七八九十]+)`)
	lotSegPat3Re               = regexp.MustCompile(`[（(]\s*([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:标段?|包)\s*[）)]`)
	lotSegPat4Re               = regexp.MustCompile(`(?:^|[^一二三四五六七八九十0-9A-Za-z总承打_-])([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:标段|标包|包)`)
	lotPhaseRe                 = regexp.MustCompile(`(?:第\s*)?([一二三四五六七八九十0-9]+)期`)
	subLotExplicitTitleRe      = regexp.MustCompile(`第.{1,4}[标包段]|(?:标段|分包|标包)[一二三四五六七八九十0-9A-Za-z]+|[一二三四五六七八九十0-9]+标段`)
	unitRateInlineRe           = regexp.MustCompile(`(?i)(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\p{Han}])`)
	totalInvestRawRe           = regexp.MustCompile(`项目总投资|工程总投资|计划总投资|批复总投资|概算总投资|总投资估算|估算总投资|投资总额|总投资|工程概算|项目概算|概算投资|投资估算`)
	resultAmendTitleRe         = regexp.MustCompile(`(?:中标|成交|采购)结果(?:变更|更正)公告|中标变更公告`)
	lot1OrUnitRawRe            = regexp.MustCompile(`^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价`)
	multiLotLeadStripRe        = regexp.MustCompile(`^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?(?:人民币|RMB|约)?\s*`)
	multiLotMarkerRe           = regexp.MustCompile(`(?:第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:[一二三四五六七八九十]+|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2}))`)
	multiLotAmountRe           = regexp.MustCompile(`(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))`)
	multiLotUnitRateAfterRe    = regexp.MustCompile(`(?i)^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)`)
	smallFacilityTitleRe = regexp.MustCompile(`学校|中学|小学|幼儿园|运动场|操场|村|社区|厕所|公厕|路灯|食堂|宿舍`)
	majorInfraExemptRe   = regexp.MustCompile(`城中村|片区|高速|铁路|地铁|轨道交通|机场|港口|跨海|特大桥|核电|电站|水库|产业园|城市更新|EPC总承包|工程总承包`)
)

func parseMultiLotRawCNYRat(rawText string) (*big.Rat, bool) {
	trimmed := strings.TrimSpace(rawText)
	if trimmed == "" {
		return nil, false
	}
	if loc := multiLotLeadStripRe.FindStringIndex(trimmed); loc != nil && loc[0] == 0 {
		trimmed = strings.TrimSpace(trimmed[loc[1]:])
	}
	if trimmed == "" {
		return nil, false
	}
	matches := multiLotMarkerRe.FindAllStringIndex(trimmed, -1)
	if len(matches) < 2 || matches[0][0] != 0 {
		return nil, false
	}
	total := new(big.Rat)
	replacer := strings.NewReplacer("，", ",", "（", "(", "）", ")")
	for idx, marker := range matches {
		segStart := marker[1]
		segEnd := len(trimmed)
		if idx+1 < len(matches) {
			segEnd = matches[idx+1][0]
		}
		seg := trimmed[segStart:segEnd]
		if idx == len(matches)-1 {
			if dot := strings.Index(seg, "。"); dot >= 0 {
				seg = seg[:dot]
			}
		}
		segNorm := replacer.Replace(seg)
		amtMatches := multiLotAmountRe.FindAllStringSubmatchIndex(segNorm, -1)
		if len(amtMatches) == 0 {
			return nil, false
		}
		var chosen *big.Rat
		for _, m := range amtMatches {
			// Go RE2 lacks lookbehind: reject matches that slice mid-number (e.g. "225亿元" inside "1.8225亿元").
			if m[2] > 0 && (segNorm[m[2]-1] == '.' || (segNorm[m[2]-1] >= '0' && segNorm[m[2]-1] <= '9')) {
				continue
			}
			after := segNorm[m[1]:]
			if multiLotUnitRateAfterRe.MatchString(after) {
				return nil, false
			}
			numStr := strings.ReplaceAll(strings.ReplaceAll(segNorm[m[2]:m[3]], ",", ""), " ", "")
			unitStr := ""
			if m[4] >= 0 {
				unitStr = segNorm[m[4]:m[5]]
			} else if m[6] >= 0 {
				unitStr = segNorm[m[6]:m[7]]
			}
			var mul int64
			switch unitStr {
			case "元":
				mul = 1
			case "万元":
				mul = 10_000
			case "亿元":
				mul = 100_000_000
			default:
				return nil, false
			}
			r, ok := new(big.Rat).SetString(numStr)
			if !ok {
				return nil, false
			}
			r.Mul(r, new(big.Rat).SetInt64(mul))
			preRunes := []rune(segNorm[:m[0]])
			if len(preRunes) > 12 {
				preRunes = preRunes[len(preRunes)-12:]
			}
			prefix := string(preRunes)
			if strings.Contains(prefix, "含税") && !strings.Contains(prefix, "不含税") {
				chosen = r
				break
			}
			if chosen == nil {
				chosen = r
			}
		}
		if chosen == nil || chosen.Sign() <= 0 {
			return nil, false
		}
		total.Add(total, chosen)
	}
	if total.Sign() <= 0 {
		return nil, false
	}
	return total, true
}

func parseCNYRat(m *publicMoneyField) (*big.Rat, bool) {
	return parseCNYRatForField(m, false)
}

var (
	spacedDecimalRe        = regexp.MustCompile(`(\d)\s+\.\s*(\d)|(\d)\s*\.\s+(\d)`)
	spacedDecimalNormRe    = regexp.MustCompile(`(\d)\s*\.\s*(\d)`)
	spacedMoneyRe          = regexp.MustCompile(`(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*\(?\s*(亿元|万元|元)\s*\)?`)
	spacedCurrencySymbolRe = regexp.MustCompile(`(?:￥|¥)\s*([0-9][0-9,]*(?:\.[0-9]+)?)`)
	spacedMoneyNormalizer  = strings.NewReplacer("，", ",", "（", "(", "）", ")")
)

func parseSingleSpacedCNYRaw(raw string) (*big.Rat, bool) {
	cleaned := spacedMoneyNormalizer.Replace(strings.TrimSpace(raw))
	numRaw := ""
	unit := ""
	if idx := spacedMoneyRe.FindStringSubmatchIndex(cleaned); len(idx) == 6 {
		if idx[2] > 0 && (cleaned[idx[2]-1] == '.' || (cleaned[idx[2]-1] >= '0' && cleaned[idx[2]-1] <= '9')) {
			return nil, false
		}
		numRaw, unit = cleaned[idx[2]:idx[3]], cleaned[idx[4]:idx[5]]
	} else if idx := spacedCurrencySymbolRe.FindStringSubmatchIndex(cleaned); len(idx) == 4 {
		if idx[2] > 0 && (cleaned[idx[2]-1] == '.' || (cleaned[idx[2]-1] >= '0' && cleaned[idx[2]-1] <= '9')) {
			return nil, false
		}
		numRaw, unit = cleaned[idx[2]:idx[3]], "元"
	} else {
		return nil, false
	}
	numStr := strings.ReplaceAll(numRaw, ",", "")
	r, ok := new(big.Rat).SetString(numStr)
	if !ok {
		return nil, false
	}
	var mul int64
	switch unit {
	case "亿元":
		mul = 100_000_000
	case "万元":
		mul = 10_000
	case "元":
		mul = 1
	default:
		return nil, false
	}
	return r.Mul(r, new(big.Rat).SetInt64(mul)), true
}

func parseCNYRatForField(m *publicMoneyField, allowMultiLot bool) (*big.Rat, bool) {
	if m == nil || m.Currency != "CNY" {
		return nil, false
	}
	raw := strings.TrimSpace(m.Value)
	if raw == "" || strings.Contains(raw, "/") {
		return nil, false
	}
	var r *big.Rat
	if allowMultiLot && m.Raw != "" {
		if mr, ok := parseMultiLotRawCNYRat(m.Raw); ok {
			r = mr
		}
	}
	if r == nil {
		parsed, ok := new(big.Rat).SetString(raw)
		if !ok {
			return nil, false
		}
		r = parsed
	}
	if r.Sign() == 0 && spacedDecimalRe.MatchString(m.Raw) {
		normRaw := spacedDecimalNormRe.ReplaceAllString(m.Raw, "${1}.${2}")
		if nr, ok := parseSingleSpacedCNYRaw(normRaw); ok {
			r = nr
		}
	}
	if r.Sign() < 0 || r.Cmp(maxAuthorityCNYRat) > 0 {
		return nil, false
	}
	if r.Sign() > 0 && r.Cmp(oneCNYRat) <= 0 {
		return nil, false
	}
	if r.Sign() > 0 && r.Cmp(thousandCNYRat) < 0 {
		if !new(big.Rat).Mul(r, thousandCNYRat).IsInt() {
			return nil, false
		}
		if (strings.Contains(m.Raw, "￥") || strings.Contains(m.Raw, "¥")) &&
			!strings.Contains(m.Raw, "元") &&
			!new(big.Rat).Mul(r, hundredCNYRat).IsInt() {
			return nil, false
		}
	}
	hasExplicitTotal := explicitTotalPriceLabelRe.MatchString(unitRateCompoundTotalRe.ReplaceAllString(m.Raw, ""))
	if (unitRatePrefixRe.MatchString(m.Raw) && !hasExplicitTotal) || (!hasExplicitTotal && unitRateInlineRe.MatchString(m.Raw)) {
		return nil, false
	}
	if r.Cmp(minWanyuanTypoCNYRat) >= 0 && strings.Contains(m.Raw, "万元") && wanyuanTypoPattern.MatchString(m.Raw) {
		return nil, false
	}
	return r, true
}

func (f publicFactFields) isBudgetMismatchTinyAmountRat(r *big.Rat) bool {
	if r == nil || r.Cmp(tenThousandCNYRat) >= 0 {
		return false
	}
	if b, ok := f.deriveLotSumRat(f.Budget, true, true, func(l publicLotFields) *publicMoneyField { return l.Budget }); ok && b.Cmp(millionCNYRat) >= 0 {
		return true
	}
	if mp, ok := f.deriveLotSumRat(f.MaxPrice, true, false, func(l publicLotFields) *publicMoneyField { return l.MaxPrice }); ok && mp.Cmp(millionCNYRat) >= 0 {
		return true
	}
	return false
}

func isImplausibleServiceBudgetRat(r *big.Rat, title string, maxPrice *big.Rat) bool {
	if r == nil || r.Cmp(serviceBudgetOutlierRat) < 0 {
		return false
	}
	if !(canon.IsPureAncillaryTitle(title) || canon.IsServiceBudgetTitle(title)) {
		return false
	}
	if maxPrice != nil && maxPrice.Sign() > 0 {
		fiveMax := new(big.Rat).Mul(maxPrice, fiveRat)
		if r.Cmp(fiveMax) <= 0 {
			return false
		}
	}
	return true
}

func isImplausibleSmallFacilityAmountRat(r *big.Rat, title string) bool {
	if r == nil || r.Cmp(smallFacilityOutlierRat) < 0 {
		return false
	}
	return smallFacilityTitleRe.MatchString(title) && !majorInfraExemptRe.MatchString(title)
}

func isImplausibleTinyUnitRateRat(r *big.Rat, title string) bool {
	if r == nil || r.Sign() <= 0 || r.Cmp(thousandCNYRat) >= 0 {
		return false
	}
	return !emallSmallOrderRe.MatchString(title)
}

// quantizeCNYRat mirrors Python Decimal.quantize(Decimal("0.01")) (ROUND_HALF_EVEN)
// and enforces 0 <= value <= 50_000_000_000 on the final summed amount with zero int64 overflow.
func quantizeCNYRat(r *big.Rat) (float64, bool) {
	if r == nil || r.Sign() < 0 || r.Cmp(maxAuthorityCNYRat) > 0 {
		return 0, false
	}
	// Scale by 100 and round half-to-even to exact integer fen.
	scaled := new(big.Rat).Mul(r, big.NewRat(100, 1))
	num, den := scaled.Num(), scaled.Denom()
	q, rem := new(big.Int).QuoRem(num, den, new(big.Int))
	twiceRem := new(big.Int).Lsh(rem, 1)
	cmp := twiceRem.Cmp(den)
	if cmp > 0 || (cmp == 0 && q.Bit(0) == 1) {
		q.Add(q, big.NewInt(1))
	}
	finalRat := new(big.Rat).SetFrac(q, big.NewInt(100))
	if finalRat.Cmp(maxAuthorityCNYRat) > 0 {
		return 0, false
	}
	f, _ := finalRat.Float64()
	return f, true
}

func parseCNYAmount(m *publicMoneyField) (float64, bool) {
	r, ok := parseCNYRat(m)
	if !ok {
		return 0, false
	}
	return quantizeCNYRat(r)
}

func (f *publicFactFields) deriveAwardCNY() (float64, bool) {
	if f.cachedAwardOK {
		return f.cachedAwardVal, f.cachedAwardHas
	}
	val, ok := f.computeAwardCNY()
	if f.memoizeCanon {
		f.cachedAwardOK = true
		f.cachedAwardVal = val
		f.cachedAwardHas = ok
	}
	return val, ok
}

func (f *publicFactFields) computeAwardCNY() (float64, bool) {
	var finalRat *big.Rat
	switch {
	case f.AwardAmount != nil:
		r, ok := parseCNYRat(f.AwardAmount)
		if !ok {
			return 0, false
		}
		finalRat = r
	case f.NoticeType == "contract":
		if f.Contract == nil || f.Contract.AmountKind == "ceiling" || f.Contract.AmountKind == "estimated" {
			return 0, false
		}
		r, ok := parseCNYRat(f.Contract.Amount)
		if !ok {
			return 0, false
		}
		finalRat = r
	case f.NoticeType == "award" && !f.ResultDetailsPending:
		total := new(big.Rat)
		winners := 0
		for _, lot := range f.Lots {
			seenLotW := make(map[string]bool)
			for _, br := range lot.BidResults {
				if br.Stage == "award" && br.ResultKind != "framework_shortlist" && (br.IsWinner == nil || *br.IsWinner) {
					if br.Price == nil && br.Bidder != nil && isJunkOrgName(br.Bidder.NameRaw) {
						continue
					}
					if br.Bidder != nil {
						braw := strings.TrimSpace(br.Bidder.NameRaw)
						bnorm := strings.ToLower(strings.TrimSpace(canon.CleanOrgName(braw)))
						if bnorm == "" {
							bnorm = strings.ToLower(braw)
						}
						pval := ""
						if br.Price != nil {
							pval = strings.TrimSpace(br.Price.Value)
						}
						if bnorm != "" {
							dk := bnorm + "\x00" + pval
							if seenLotW[dk] {
								continue
							}
							seenLotW[dk] = true
						}
					}
					if br.PriceKind != "total" {
						return 0, false
					}
					amt, ok := parseCNYRat(br.Price)
					if !ok {
						return 0, false
					}
					total.Add(total, amt)
					winners++
				}
			}
		}
		if winners == 0 {
			return 0, false
		}
		finalRat = total
	case f.NoticeType == "":
		total := new(big.Rat)
		count := 0
		for _, lot := range f.Lots {
			if lot.AwardAmount == nil {
				continue
			}
			amt, ok := parseCNYRat(lot.AwardAmount)
			if !ok || amt.Sign() <= 0 {
				continue
			}
			total.Add(total, amt)
			count++
		}
		if count == 0 {
			return 0, false
		}
		finalRat = total
	default:
		return 0, false
	}
	if finalRat.Sign() <= 0 || isImplausibleSmallFacilityAmountRat(finalRat, f.Title.Value) || isImplausibleTinyUnitRateRat(finalRat, f.Title.Value) || f.isBudgetMismatchTinyAmountRat(finalRat) {
		return 0, false
	}
	return quantizeCNYRat(finalRat)
}

func isJunkOrgName(raw string) bool {
	return canon.IsJunkOrg(raw) || canon.IsBareGenericOrgSuffix(raw)
}

func safeOrgName(org *publicOrgField) string {
	if org == nil {
		return ""
	}
	cleaned := canon.CleanOrgName(org.NameRaw)
	if cleaned == "" || canon.IsBareGenericOrgSuffix(cleaned) {
		return ""
	}
	return cleaned
}

func appendSplitOrgNames(dst []string, raw string) []string {
	for _, p := range canon.SplitConsortiumOrgs(raw) {
		if p != "" && !canon.IsBareGenericOrgSuffix(p) {
			dst = append(dst, p)
		}
	}
	return dst
}

func normalizeSearchText(s string) string {
	return strings.ToLower(canon.ToHalfwidthASCII(s))
}

func bidResultOrgNames(br publicBidResultFields) (names []string, usccs []string) {
	var memberNames []string
	for _, m := range br.ConsortiumMembers {
		memberNames = appendSplitOrgNames(memberNames, m.NameRaw)
		if u := strings.TrimSpace(m.USCC); u != "" {
			usccs = append(usccs, u)
		}
	}
	skipBidderWrapper := false
	if br.Bidder != nil && len(memberNames) > 0 {
		rawBidder := strings.TrimSpace(br.Bidder.NameRaw)
		if strings.Contains(rawBidder, "联合体") || len(appendSplitOrgNames(nil, rawBidder)) > 1 {
			skipBidderWrapper = true
		} else {
			for _, mn := range memberNames {
				if rawBidder != mn && strings.Contains(rawBidder, mn) {
					skipBidderWrapper = true
					break
				}
			}
		}
	}
	if br.Bidder != nil {
		if !skipBidderWrapper {
			names = appendSplitOrgNames(names, br.Bidder.NameRaw)
		}
		if u := strings.TrimSpace(br.Bidder.USCC); u != "" {
			usccs = append(usccs, u)
		}
	}
	names = append(names, memberNames...)
	return names, usccs
}

func (f publicFactFields) winnerConsortiumMatches(winnerQuery, consortiumRole string) bool {
	if f.NoticeType != "award" && f.NoticeType != "contract" {
		return false
	}
	var roleNames []string
	collectCons := func(members []string) {
		if len(members) < 2 {
			return
		}
		if consortiumRole == "lead" {
			roleNames = append(roleNames, members[0])
		} else if consortiumRole == "member" {
			roleNames = append(roleNames, members[1:]...)
		}
	}
	dedupAppend := func(dst []string, seen map[string]bool, parts []string) []string {
		for _, p := range parts {
			if p != "" && !seen[p] {
				seen[p] = true
				dst = append(dst, p)
			}
		}
		return dst
	}
	collectBr := func(br publicBidResultFields) {
		var cMembers []string
		seenMembers := make(map[string]bool)
		for _, m := range br.ConsortiumMembers {
			cMembers = dedupAppend(cMembers, seenMembers, appendSplitOrgNames(nil, m.NameRaw))
		}
		skipBidderWrapper := false
		if br.Bidder != nil && len(cMembers) > 0 {
			rawB := strings.TrimSpace(br.Bidder.NameRaw)
			if strings.Contains(rawB, "联合体") || len(canon.SplitConsortiumOrgs(rawB)) > 1 {
				skipBidderWrapper = true
			} else {
				for _, mn := range cMembers {
					if rawB != mn && strings.Contains(rawB, mn) {
						skipBidderWrapper = true
						break
					}
				}
			}
		}
		var rawMembers []string
		seenRaw := make(map[string]bool)
		if br.Bidder != nil && !skipBidderWrapper {
			rawMembers = dedupAppend(rawMembers, seenRaw, appendSplitOrgNames(nil, br.Bidder.NameRaw))
		}
		rawMembers = dedupAppend(rawMembers, seenRaw, cMembers)
		collectCons(rawMembers)
	}

	if f.NoticeType == "award" {
		for _, lot := range f.Lots {
			for _, br := range lot.BidResults {
				if br.ResultKind == "framework_shortlist" || br.Stage == "candidate" {
					continue
				}
				isWin := (br.Stage == "award" && (br.IsWinner == nil || *br.IsWinner)) || (br.IsWinner != nil && *br.IsWinner)
				if isWin {
					collectBr(br)
				}
			}
			for _, br := range lot.Winners {
				if br.ResultKind == "framework_shortlist" || br.Stage == "candidate" {
					continue
				}
				if br.IsWinner == nil || *br.IsWinner {
					collectBr(br)
				}
			}
		}
	} else if f.Contract != nil && f.Contract.Supplier != nil {
		rawMembers := dedupAppend(nil, make(map[string]bool), appendSplitOrgNames(nil, f.Contract.Supplier.NameRaw))
		collectCons(rawMembers)
	}
	if len(roleNames) == 0 {
		return false
	}
	if winnerQuery == "" {
		return true
	}
	aliases, excludes := search.ExpandOrgFilterQuery(winnerQuery)
	for _, alias := range aliases {
		target := roleNames
		if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			target = search.MaskExcludedSubstrings(roleNames, apEx)
		}
		if tokensMatchAny(target, alias) {
			return true
		}
	}
	return false
}

func (f *publicFactFields) winners() (names []string, usccs []string) {
	if f.cachedWinnersOK {
		return f.cachedWinNames, f.cachedWinUSCCs
	}
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if (br.Stage == "award" && br.ResultKind != "framework_shortlist" && (br.IsWinner == nil || *br.IsWinner)) || (br.IsWinner != nil && *br.IsWinner) {
				brNames, brUSCCs := bidResultOrgNames(br)
				names = append(names, brNames...)
				usccs = append(usccs, brUSCCs...)
			}
		}
		for _, w := range lot.Winners {
			brNames, brUSCCs := bidResultOrgNames(w)
			names = append(names, brNames...)
			usccs = append(usccs, brUSCCs...)
		}
	}
	if f.NoticeType == "contract" && f.Contract != nil && f.Contract.Supplier != nil {
		names = appendSplitOrgNames(names, f.Contract.Supplier.NameRaw)
		if u := strings.TrimSpace(f.Contract.Supplier.USCC); u != "" {
			usccs = append(usccs, u)
		}
	}
	f.cachedWinNames = names
	f.cachedWinUSCCs = usccs
	f.cachedWinnersOK = true
	return names, usccs
}

func regionMatchesAny(factCode string, queryCodes []string) bool {
	if len(queryCodes) == 0 {
		return true
	}
	for _, qc := range queryCodes {
		if regionMatches(factCode, qc) {
			return true
		}
	}
	return false
}

func tagMatchesAny(semTags, wants []string) bool {
	for _, want := range wants {
		wt := strings.TrimSpace(normalizeSearchText(want))
		if wt == "" {
			continue
		}
		for _, st := range semTags {
			if strings.TrimSpace(normalizeSearchText(st)) == wt {
				return true
			}
		}
	}
	return false
}

var cjkEnglishStopwords = map[string]bool{
	"a": true, "an": true, "and": true, "are": true, "as": true, "at": true,
	"be": true, "but": true, "by": true, "for": true, "if": true, "in": true,
	"into": true, "is": true, "it": true, "no": true, "not": true, "of": true,
	"on": true, "or": true, "s": true, "such": true, "t": true, "that": true,
	"the": true, "their": true, "then": true, "there": true, "these": true, "they": true,
	"this": true, "to": true, "was": true, "will": true, "with": true,
}

func isCJKScriptRune(r rune) bool {
	return unicode.Is(unicode.Han, r) || unicode.Is(unicode.Katakana, r) || unicode.Is(unicode.Hiragana, r) || unicode.Is(unicode.Hangul, r)
}

func extractCJKQuerySubtokens(query string) (tokens []string, hasNonSpace bool) {
	norm := normalizeSearchText(query)
	var cur []rune
	curKind := 0 // 0=none, 1=non-cjk alnum, 2=cjk
	flush := func() {
		if len(cur) == 0 {
			return
		}
		tok := string(cur)
		if !(curKind == 1 && cjkEnglishStopwords[tok]) {
			tokens = append(tokens, tok)
		}
		cur = cur[:0]
		curKind = 0
	}
	for _, r := range norm {
		if !unicode.IsSpace(r) {
			hasNonSpace = true
		}
		switch {
		case isCJKScriptRune(r):
			if curKind != 2 {
				flush()
				curKind = 2
			}
			cur = append(cur, r)
		case unicode.IsLetter(r) || unicode.IsDigit(r):
			if curKind != 1 {
				flush()
				curKind = 1
			}
			cur = append(cur, r)
		default:
			flush()
		}
	}
	flush()
	return tokens, hasNonSpace
}

// cjkTokensMatchAny aligns requirement matching with OpenSearch's cjk analyzer:
// splitting query runs across whitespace, punctuation, and ASCII<->CJK boundaries.
func cjkTokensMatchAny(fields []string, query string) bool {
	if strings.TrimSpace(query) == "" {
		return true
	}
	tokens, hasNonSpace := extractCJKQuerySubtokens(query)
	if len(tokens) == 0 {
		return !hasNonSpace
	}
	normalized := make([]string, 0, len(fields))
	for _, f := range fields {
		if trimmed := strings.TrimSpace(f); trimmed != "" {
			normalized = append(normalized, normalizeSearchText(trimmed))
		}
	}
	if len(normalized) == 0 {
		return false
	}
	for _, tok := range tokens {
		matched := false
		for _, hay := range normalized {
			if strings.Contains(hay, tok) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	return true
}

func exactBrandSliceContains(brands []string, target string) bool {
	targetLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(target)))
	if targetLow == "" {
		return false
	}
	for _, b := range brands {
		if strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(b))) == targetLow {
			return true
		}
	}
	return false
}

func evalAuthorityTextExpr(node *search.TextExprNode, negated bool, baseFields, singleTokenExtraFields, brandFields []string) bool {
	if node == nil {
		return true
	}
	switch node.Op {
	case "term":
		fields := baseFields
		if len(singleTokenExtraFields) > 0 {
			fields = append(append([]string(nil), baseFields...), singleTokenExtraFields...)
		}
		if negated {
			return tokensMatchAny(fields, node.Value)
		}
		valLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(node.Value)))
		aliases, excludes, isBrand := search.PositiveTextQuery(node.Value)
		for _, alias := range aliases {
			if isBrand && exactBrandSliceContains(brandFields, alias) {
				return true
			}
			isLiteral := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(alias))) == valLow
			if !isLiteral && search.IsAmbiguousShortASCIIAlias(alias) {
				continue
			}
			targetFields := fields
			if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
				targetFields = search.MaskExcludedSubstrings(fields, apEx)
			}
			if tokensMatchAny(targetFields, alias) {
				return true
			}
		}
		return false
	case "phrase":
		if negated {
			return phraseMatchesAny(baseFields, node.Value)
		}
		valLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(node.Value)))
		aliases, excludes, isBrand := search.PositiveTextQuery(node.Value)
		for _, alias := range aliases {
			if isBrand && exactBrandSliceContains(brandFields, alias) {
				return true
			}
			isLiteral := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(alias))) == valLow
			if !isLiteral && search.IsAmbiguousShortASCIIAlias(alias) {
				continue
			}
			targetFields := baseFields
			if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
				targetFields = search.MaskExcludedSubstrings(baseFields, apEx)
			}
			if phraseMatchesAny(targetFields, alias) {
				return true
			}
		}
		return false
	case "not":
		if len(node.Children) == 0 {
			return true
		}
		return !evalAuthorityTextExpr(node.Children[0], true, baseFields, singleTokenExtraFields, brandFields)
	case "and":
		for _, ch := range node.Children {
			if !evalAuthorityTextExpr(ch, negated, baseFields, singleTokenExtraFields, brandFields) {
				return false
			}
		}
		return true
	case "or":
		for _, ch := range node.Children {
			if evalAuthorityTextExpr(ch, negated, baseFields, singleTokenExtraFields, brandFields) {
				return true
			}
		}
		return false
	default:
		return false
	}
}

func textQueryMatches(baseFields, singleTokenExtraFields []string, raw string) bool {
	return textQueryMatchesWithBrands(baseFields, singleTokenExtraFields, nil, raw)
}

func textQueryMatchesWithBrands(baseFields, singleTokenExtraFields, brandFields []string, raw string) bool {
	root, err := search.ParseTextExpr(raw)
	if err != nil {
		return false
	}
	if root == nil {
		return true
	}
	return evalAuthorityTextExpr(root, false, baseFields, singleTokenExtraFields, brandFields)
}

func tokensMatchAny(fields []string, query string) bool {
	tokens := strings.Fields(normalizeSearchText(query))
	if len(tokens) == 0 {
		return true
	}
	normalized := make([]string, 0, len(fields))
	for _, f := range fields {
		if trimmed := strings.TrimSpace(f); trimmed != "" {
			normalized = append(normalized, normalizeSearchText(trimmed))
		}
	}
	if len(normalized) == 0 {
		return false
	}
	for _, tok := range tokens {
		matched := false
		for _, hay := range normalized {
			if strings.Contains(hay, tok) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	return true
}

func phraseMatchesAny(fields []string, phrase string) bool {
	target := strings.TrimSpace(normalizeSearchText(phrase))
	if target == "" {
		return true
	}
	for _, f := range fields {
		if trimmed := strings.TrimSpace(f); trimmed != "" {
			if strings.Contains(normalizeSearchText(trimmed), target) {
				return true
			}
		}
	}
	return false
}

func matchExpandedPositiveKeyword(fields, brandFields []string, kw string) bool {
	kwLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(kw)))
	aliases, excludes, isBrand := search.PositiveTextQuery(kw)
	for _, alias := range aliases {
		if isBrand && exactBrandSliceContains(brandFields, alias) {
			return true
		}
		isLiteral := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(alias))) == kwLow
		if !isLiteral && search.IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		targetFields := fields
		if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			targetFields = search.MaskExcludedSubstrings(fields, apEx)
		}
		if phraseMatchesAny(targetFields, alias) {
			return true
		}
	}
	return false
}

func matchExpandedTitleKeyword(titleFields []string, kw string) bool {
	kwLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(kw)))
	aliases, excludes, _ := search.PositiveTextQuery(kw)
	for _, alias := range aliases {
		isLiteral := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(alias))) == kwLow
		if !isLiteral && search.IsAmbiguousShortASCIIAlias(alias) {
			continue
		}
		targetFields := titleFields
		if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			targetFields = search.MaskExcludedSubstrings(titleFields, apEx)
		}
		if phraseMatchesAny(targetFields, alias) {
			return true
		}
	}
	return false
}

func keywordFiltersMatch(fields, titleFields []string, q searchapi.PublicQuery) bool {
	return keywordFiltersMatchWithBrands(fields, titleFields, nil, q)
}

func keywordFiltersMatchWithBrands(fields, titleFields, brandFields []string, q searchapi.PublicQuery) bool {
	if len(q.TitleKeywords) > 0 {
		matched := false
		for _, kw := range q.TitleKeywords {
			if matchExpandedTitleKeyword(titleFields, kw) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	if len(q.KeywordsAny) > 0 {
		matched := false
		for _, kw := range q.KeywordsAny {
			if matchExpandedPositiveKeyword(fields, brandFields, kw) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	for _, kw := range q.KeywordsAll {
		if !matchExpandedPositiveKeyword(fields, brandFields, kw) {
			return false
		}
	}
	for _, kw := range q.ExcludeKeywords {
		if strings.TrimSpace(kw) != "" && phraseMatchesAny(fields, kw) {
			return false
		}
	}
	return true
}

func (f publicFactFields) deriveLotSumRat(top *publicMoneyField, allowMultiLot bool, preferHigherMultiLotSum bool, lotGetter func(publicLotFields) *publicMoneyField) (*big.Rat, bool) {
	var topVal *big.Rat
	if top != nil {
		v, ok := parseCNYRatForField(top, allowMultiLot)
		if !ok {
			// Explicit non-CNY or out-of-bounds top-level amount must never fall through to lot sums.
			return nil, false
		}
		topVal = v
	}
	var lotTotal *big.Rat
	realCount := 0
	if len(f.Lots) > 0 {
		total := new(big.Rat)
		valid := true
		for _, lot := range f.Lots {
			if lot.LotKey == "all" {
				continue
			}
			realCount++
			r, ok := parseCNYRatForField(lotGetter(lot), allowMultiLot)
			if !ok {
				valid = false
				break
			}
			total.Add(total, r)
		}
		if valid && realCount > 0 {
			lotTotal = total
		}
	}
	if topVal != nil {
		if preferHigherMultiLotSum && lotTotal != nil && realCount >= 2 && lotTotal.Cmp(topVal) > 0 {
			return lotTotal, true
		}
		return topVal, true
	}
	if lotTotal != nil {
		return lotTotal, true
	}
	return nil, false
}

var lotTokenMap = map[string]string{
	"一": "1", "Ⅰ": "1", "二": "2", "Ⅱ": "2", "三": "3", "Ⅲ": "3",
	"四": "4", "Ⅳ": "4", "五": "5", "Ⅴ": "5", "六": "6", "Ⅵ": "6",
	"七": "7", "Ⅶ": "7", "八": "8", "Ⅷ": "8", "九": "9", "Ⅸ": "9",
	"十": "10", "Ⅹ": "10",
}

func normalizeLotToken(raw string) string {
	s := strings.ToUpper(strings.TrimSpace(raw))
	if v, ok := lotTokenMap[s]; ok {
		return v
	}
	if s != "" && strings.IndexFunc(s, func(r rune) bool { return r < '0' || r > '9' }) == -1 {
		if n, err := strconv.Atoi(s); err == nil {
			return strconv.Itoa(n)
		}
	}
	runes := []rune(s)
	if len(runes) >= 2 && runes[0] == '十' {
		tail := string(runes[1:])
		if len(runes) == 2 {
			if mapped, ok := lotTokenMap[tail]; ok {
				return "1" + mapped
			}
		}
		return "1" + tail
	}
	if len(runes) == 2 && runes[1] == '十' {
		if mapped, ok := lotTokenMap[string(runes[0])]; ok {
			return mapped + "0"
		}
	}
	return s
}

func scanGroup1WithLookaround(s string, re *regexp.Regexp, checkPrevForbidden string, checkPrevAlnum bool, checkSuffix string, checkNextForbidden string) []string {
	var hits []string
	offset := 0
	for offset < len(s) {
		loc := re.FindStringSubmatchIndex(s[offset:])
		if loc == nil {
			break
		}
		g1Start := offset + loc[2]
		g1End := offset + loc[3]
		matchEnd := offset + loc[1]
		accepted := true
		if offset > 0 && loc[2] == 0 {
			rPrev, _ := utf8.DecodeLastRuneInString(s[:offset])
			if checkPrevAlnum && ((rPrev >= 'A' && rPrev <= 'Z') || (rPrev >= 'a' && rPrev <= 'z') || (rPrev >= '0' && rPrev <= '9')) {
				accepted = false
			}
			if accepted && checkPrevForbidden != "" && strings.ContainsRune(checkPrevForbidden, rPrev) {
				accepted = false
			}
		}
		if accepted && checkNextForbidden != "" && matchEnd < len(s) {
			if checkSuffix == "" || strings.HasSuffix(s[:matchEnd], checkSuffix) {
				rNext, _ := utf8.DecodeRuneInString(s[matchEnd:])
				if strings.ContainsRune(checkNextForbidden, rNext) {
					accepted = false
				}
			}
		}
		if accepted && g1End > g1Start {
			hits = append(hits, s[g1Start:g1End])
		}
		next := g1End
		if !accepted || next <= offset {
			_, w := utf8.DecodeRuneInString(s[offset+loc[0]:])
			if w <= 0 {
				break
			}
			next = offset + loc[0] + w
		}
		offset = next
	}
	return hits
}

func hasSubprojectOrLotToken(pcode, title string) bool {
	if pcode != "" && subprojectCodeRe.MatchString(pcode) {
		return true
	}
	t := strings.ToUpper(canon.ToHalfwidthASCII(title))
	if t != "" && subprojectCodeRe.MatchString(t) {
		return true
	}
	if t != "" {
		codeUpper := strings.ToUpper(canon.ToHalfwidthASCII(pcode))
		alnumHits := make(map[string]struct{})
		for _, m := range scanGroup1WithLookaround(t, alphanumLotCodeRe, "", true, "", "") {
			if codeUpper != "" && m == codeUpper {
				continue
			}
			alnumHits[m] = struct{}{}
		}
		if len(alnumHits) == 1 {
			return true
		}
	}
	segHits := make(map[string]struct{})
	for _, spec := range []struct {
		re            *regexp.Regexp
		prevForbidden string
		checkSuffix   string
		nextForbidden string
	}{
		{lotSegPat1Re, "", "", ""},
		{lotSegPat2Re, "总承打包0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz", "", ""},
		{lotSegPat3Re, "", "", ""},
		{lotSegPat4Re, "一二三四五六七八九十0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz总承打_-", "包", "装括含退换修服务期"},
	} {
		for _, m := range scanGroup1WithLookaround(title, spec.re, spec.prevForbidden, false, spec.checkSuffix, spec.nextForbidden) {
			segHits[normalizeLotToken(m)] = struct{}{}
		}
	}
	if len(segHits) == 1 {
		return true
	}
	phaseHits := make(map[string]struct{})
	for _, m := range scanGroup1WithLookaround(title, lotPhaseRe, "", false, "", "限满货刊") {
		phaseHits[normalizeLotToken(m)] = struct{}{}
	}
	return len(phaseHits) == 1
}

func (f *publicFactFields) deriveBudgetCNY() (float64, bool) {
	if f.cachedBudgetOK {
		return f.cachedBudgetVal, f.cachedBudgetHas
	}
	val, ok := f.computeBudgetCNY()
	if f.memoizeCanon {
		f.cachedBudgetOK = true
		f.cachedBudgetVal = val
		f.cachedBudgetHas = ok
	}
	return val, ok
}

func (f *publicFactFields) computeBudgetCNY() (float64, bool) {
	b, ok := f.deriveLotSumRat(f.Budget, true, true, func(l publicLotFields) *publicMoneyField { return l.Budget })
	if !ok || b.Cmp(thousandCNYRat) < 0 {
		return 0, false
	}
	pureAncillary := canon.IsPureAncillaryTitle(f.Title.Value)
	if f.Budget != nil && len(f.Lots) == 1 && f.Lots[0].Budget != nil {
		if lb, lbOK := parseCNYRatForField(f.Lots[0].Budget, true); lbOK && lb.Cmp(tenThousandCNYRat) >= 0 {
			if (pureAncillary && b.Cmp(new(big.Rat).Mul(lb, twoRat)) >= 0) || b.Cmp(new(big.Rat).Mul(lb, tenRat)) >= 0 {
				b = lb
			}
		}
	}
	rawBudgetText := ""
	if f.Budget != nil {
		rawBudgetText = f.Budget.Raw
	} else if len(f.Lots) == 1 && f.Lots[0].Budget != nil {
		rawBudgetText = f.Lots[0].Budget.Raw
	}
	mp, hasMP := f.deriveLotSumRat(f.MaxPrice, true, false, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
	var mpPtr *big.Rat
	if hasMP {
		mpPtr = mp
	}
	if isImplausibleServiceBudgetRat(b, f.Title.Value, mpPtr) || isImplausibleSmallFacilityAmountRat(b, f.Title.Value) {
		return 0, false
	}
	pcode := strings.TrimSpace(f.ProjectCode.Value)
	if pcode == "" {
		pcode = strings.TrimSpace(f.NoticeCode.Value)
	}
	isSubLotNotice := hasSubprojectOrLotToken(pcode, f.Title.Value) ||
		(f.Lots != nil && len(f.Lots) <= 1 && subLotExplicitTitleRe.MatchString(f.Title.Value))
	fiveHundredMRat := big.NewRat(500_000_000, 1)
	if hasMP && mp.Cmp(tenThousandCNYRat) >= 0 {
		mpRaw := ""
		if f.MaxPrice != nil {
			mpRaw = f.MaxPrice.Raw
		} else if len(f.Lots) == 1 && f.Lots[0].MaxPrice != nil {
			mpRaw = f.Lots[0].MaxPrice.Raw
		}
		if !lot1OrUnitRawRe.MatchString(mpRaw) {
			if totalInvestRawRe.MatchString(rawBudgetText) {
				twentyOverTwentyOne := new(big.Rat).SetFrac64(21, 20)
				if b.Cmp(new(big.Rat).Mul(mp, twentyOverTwentyOne)) > 0 {
					return 0, false
				}
			}
			if pureAncillary && b.Cmp(new(big.Rat).Mul(mp, twoRat)) >= 0 {
				return 0, false
			}
			if len(f.Lots) <= 1 && b.Cmp(new(big.Rat).Mul(mp, tenRat)) >= 0 {
				return 0, false
			}
		}
	} else if isSubLotNotice && totalInvestRawRe.MatchString(rawBudgetText) {
		return 0, false
	} else if isSubLotNotice && b.Cmp(fiveHundredMRat) >= 0 {
		rawPC := f.ProcurementCategory
		if rawPC == "" && len(f.Lots) == 1 {
			rawPC = f.Lots[0].ProcurementCategory
		}
		if rawPC == "works" {
			return 0, false
		}
	}
	if len(f.Lots) <= 1 {
		if aw, awOK := f.deriveAwardCNY(); awOK && aw >= 10_000 {
			fiftyRat := new(big.Rat).SetInt64(50)
			if awRat := new(big.Rat).SetFloat64(aw); awRat != nil && b.Cmp(new(big.Rat).Mul(awRat, fiftyRat)) >= 0 {
				return 0, false
			}
		}
	}
	return quantizeCNYRat(b)
}

func (f *publicFactFields) deriveMaxPriceCNY() (float64, bool) {
	if f.cachedMaxPriceOK {
		return f.cachedMaxPriceVal, f.cachedMaxPriceHas
	}
	val, ok := f.computeMaxPriceCNY()
	if f.memoizeCanon {
		f.cachedMaxPriceOK = true
		f.cachedMaxPriceVal = val
		f.cachedMaxPriceHas = ok
	}
	return val, ok
}

func (f *publicFactFields) computeMaxPriceCNY() (float64, bool) {
	mpRat, ok := f.deriveLotSumRat(f.MaxPrice, true, false, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
	if !ok || isImplausibleSmallFacilityAmountRat(mpRat, f.Title.Value) || isImplausibleTinyUnitRateRat(mpRat, f.Title.Value) {
		return 0, false
	}
	mp, ok := quantizeCNYRat(mpRat)
	if !ok {
		return 0, false
	}
	if mp < 1000 {
		return 0, false
	}
	if budget, hasBudget := f.deriveBudgetCNY(); hasBudget && budget >= 1_000_000 && mp < 10_000 {
		return 0, false
	}
	return mp, true
}

func (f *publicFactFields) deriveEffectiveAmountCNY() (float64, bool) {
	if f.cachedEffectiveAmtOK {
		return f.cachedEffectiveAmtVal, f.cachedEffectiveAmtHas
	}
	val, ok := f.computeEffectiveAmountCNY()
	if f.memoizeCanon {
		f.cachedEffectiveAmtOK = true
		f.cachedEffectiveAmtVal = val
		f.cachedEffectiveAmtHas = ok
	}
	return val, ok
}

func (f *publicFactFields) computeEffectiveAmountCNY() (float64, bool) {
	if f.NoticeType == "award" || f.NoticeType == "contract" {
		if aw, ok := f.deriveAwardCNY(); ok {
			return aw, true
		}
	}
	budget, hasBudget := f.deriveBudgetCNY()
	mp, hasMP := f.deriveMaxPriceCNY()
	if len(f.Lots) <= 1 && hasBudget && hasMP && mp >= 10000 {
		budgetRaw := ""
		if f.Budget != nil {
			budgetRaw = f.Budget.Raw
		} else if len(f.Lots) == 1 && f.Lots[0].Budget != nil {
			budgetRaw = f.Lots[0].Budget.Raw
		}
		mpRaw := ""
		if f.MaxPrice != nil {
			mpRaw = f.MaxPrice.Raw
		} else if len(f.Lots) == 1 && f.Lots[0].MaxPrice != nil {
			mpRaw = f.Lots[0].MaxPrice.Raw
		}
		if !lot1OrUnitRawRe.MatchString(mpRaw) &&
			(budget > mp*1.5 ||
				(totalInvestRawRe.MatchString(budgetRaw) && budget > mp*1.05) ||
				(f.effectiveProcurementCategory() == "works" && budget > mp*1.15)) {
			return mp, true
		}
	}
	if hasBudget {
		return budget, true
	}
	if hasMP {
		return mp, true
	}
	if aw, ok := f.deriveAwardCNY(); ok {
		return aw, true
	}
	return f.deriveCandidateRank1AmountCNY()
}

func (f publicFactFields) deriveCandidateRank1AmountCNY() (float64, bool) {
	if f.NoticeType != "candidate" || f.ResultDetailsPending {
		return 0, false
	}
	procCat := f.effectiveProcurementCategory()
	minWorksTotalRat := thousandCNYRat
	if procCat == "works" {
		minWorksTotalRat = tenThousandCNYRat
	}
	total := new(big.Rat)
	lotsCount := 0
	for _, lot := range f.Lots {
		type rankedEntry struct {
			rank int
			br   publicBidResultFields
		}
		var cands []rankedEntry
		for idx, br := range lot.BidResults {
			if br.Stage != "candidate" {
				continue
			}
			effRank := idx + 1
			if br.Rank != nil && *br.Rank > 0 {
				effRank = *br.Rank
			}
			cands = append(cands, rankedEntry{rank: effRank, br: br})
		}
		if len(cands) == 0 {
			continue
		}
		minRank := cands[0].rank
		for _, c := range cands[1:] {
			if c.rank < minRank {
				minRank = c.rank
			}
		}
		if minRank != 1 {
			continue
		}
		var lotRank1 *big.Rat
		for _, c := range cands {
			if c.rank != 1 || c.br.PriceKind != "total" || c.br.Price == nil {
				continue
			}
			r, ok := parseCNYRat(c.br.Price)
			if !ok || r.Sign() <= 0 {
				continue
			}
			if isImplausibleSmallFacilityAmountRat(r, f.Title.Value) || r.Cmp(minWorksTotalRat) < 0 || f.isBudgetMismatchTinyAmountRat(r) {
				continue
			}
			lotRank1 = r
			break
		}
		if lotRank1 == nil {
			return 0, false
		}
		total.Add(total, lotRank1)
		lotsCount++
	}
	if lotsCount == 0 || total.Sign() <= 0 || total.Cmp(minWorksTotalRat) < 0 || total.Cmp(maxAuthorityCNYRat) > 0 || f.isBudgetMismatchTinyAmountRat(total) {
		return 0, false
	}
	return quantizeCNYRat(total)
}

func normalizeProcurementCategory(rawCat, title string, subjectCats []string) string {
	return canon.NormalizeProcurementCategory(rawCat, title, subjectCats)
}

func (f publicFactFields) effectiveMethod() string {
	m := strings.TrimSpace(f.Method)
	if emallSmallOrderRe.MatchString(f.Title.Value) && (m == "" || m == "comparison" || m == "inquiry" || m == "other" || m == "direct") {
		return "e_mall"
	}
	return m
}

func (f *publicFactFields) effectiveTradingSystem() string {
	var sourceID string
	for _, rt := range f.RightsTags {
		if sid, ok := strings.CutPrefix(strings.TrimSpace(rt), "public:"); ok && strings.TrimSpace(sid) != "" {
			sourceID = strings.TrimSpace(sid)
			break
		}
	}
	buyerName := ""
	if f.Buyer != nil {
		buyerName = f.Buyer.NameRaw
	}
	return canon.DeriveTradingSystem(
		f.TradingSystem,
		sourceID,
		f.ProjectCode.Value,
		f.effectiveMethod(),
		f.effectiveProcurementCategory(),
		f.Title.Value,
		buyerName,
	)
}

func (f *publicFactFields) effectiveProcurementCategory() string {
	if f.cachedProcCatOK {
		return f.cachedProcCatVal
	}
	raw := strings.TrimSpace(f.ProcurementCategory)
	if raw == "" {
		var distinct string
		for _, lot := range f.Lots {
			c := strings.TrimSpace(lot.ProcurementCategory)
			if c == "" {
				continue
			}
			if distinct == "" {
				distinct = c
			} else if distinct != c {
				distinct = ""
				break
			}
		}
		if distinct == "" {
			for _, cat := range f.catalogItemCategories() {
				if strings.TrimSpace(cat.Scheme) != "gov-procurement-catalog" {
					continue
				}
				pc, _ := canon.ClassifyCatalogCode(cat.Code)
				if pc == "" {
					continue
				}
				if distinct == "" {
					distinct = pc
				} else if distinct != pc {
					distinct = ""
					break
				}
			}
		}
		raw = distinct
	}
	f.cachedProcCatVal = canon.NormalizeProcurementCategory(raw, f.Title.Value, f.rawCategoryCodes())
	f.cachedProcCatOK = true
	return f.cachedProcCatVal
}

func (f *publicFactFields) effectiveAuthorizationRequired() (bool, bool) {
	if f.cachedAuthReqOK {
		return f.cachedAuthReqVal, f.cachedAuthReqHas
	}
	hasAny := false
	hasFalse := false
	var texts []string
	for _, lot := range f.Lots {
		if lot.AuthorizationRequired != nil {
			hasAny = true
			if *lot.AuthorizationRequired {
				if f.memoizeCanon {
					f.cachedAuthReqOK, f.cachedAuthReqVal, f.cachedAuthReqHas = true, true, true
				}
				return true, true
			}
			hasFalse = true
		}
		for _, req := range lot.Requirements {
			if req.Kind == "authorization" && strings.TrimSpace(req.Text.Value) != "" {
				texts = append(texts, req.Text.Value)
			}
		}
	}
	if okReq, hasSig := canon.ExtractOEMAuthRequired(texts); hasSig && okReq {
		if f.memoizeCanon {
			f.cachedAuthReqOK, f.cachedAuthReqVal, f.cachedAuthReqHas = true, true, true
		}
		return true, true
	}
	if hasAny && hasFalse {
		if f.memoizeCanon {
			f.cachedAuthReqOK, f.cachedAuthReqVal, f.cachedAuthReqHas = true, false, true
		}
		return false, true
	}
	if f.memoizeCanon {
		f.cachedAuthReqOK, f.cachedAuthReqVal, f.cachedAuthReqHas = true, false, false
	}
	return false, false
}

func isPureGuardNotice(title string) bool {
	return canon.IsPureGuardNotice(title, "")
}

func (f *publicFactFields) hasCategory(code string) bool {
	return slices.Contains(f.filteredCategories(), code)
}

func (f *publicFactFields) hasAnyCategory(codes []string) bool {
	filtered := f.filteredCategories()
	for _, c := range codes {
		if slices.Contains(filtered, c) {
			return true
		}
	}
	return false
}

func isTerminalDeadlineNoticeType(noticeType string) bool {
	switch noticeType {
	case "award", "candidate", "contract", "acceptance", "termination", "failure":
		return true
	default:
		return false
	}
}

func (f publicFactFields) earliestDeadline(kind string) (time.Time, bool) {
	var earliest time.Time
	found := false
	pubAt, hasPublished := sanitizePublishedAt(f.PublishedAt, f.ObservedAt)
	bodyPublished := hasPublished && f.PublishedAt != nil && !f.PublishedAt.Value.IsZero() && pubAt.Equal(f.PublishedAt.Value.UTC())
	ddlTolerance := 180 * 24 * time.Hour
	if bodyPublished {
		ddlTolerance = 24 * time.Hour
	}
	isAmendNotice := f.NoticeType == "amendment" || f.NoticeType == "clarification"
	var bidSub time.Time
	hasBidSub := false
	if kind == "doc_obtain_end" {
		bidSub, hasBidSub = f.earliestDeadline("bid_submission")
	}
	for _, lot := range f.Lots {
		var lotBest time.Time
		lotFound := false
		var lotBidSub time.Time
		hasLotBidSub := false
		if kind == "doc_obtain_end" {
			for _, ddl := range lot.Deadlines {
				if ddl.Type == "bid_submission" && ddl.At != nil && !ddl.At.Value.IsZero() {
					cand := ddl.At.Value
					if hasPublished && cand.Before(pubAt.Add(-ddlTolerance)) {
						continue
					}
					if !hasLotBidSub || cand.After(lotBidSub) {
						lotBidSub = cand
						hasLotBidSub = true
					}
				}
			}
			if !hasLotBidSub && len(f.Lots) <= 1 && hasBidSub {
				lotBidSub, hasLotBidSub = bidSub, true
			}
		}
		for _, ddl := range lot.Deadlines {
			if ddl.Type == kind && ddl.At != nil && !ddl.At.Value.IsZero() {
				ddlVal := ddl.At.Value
				if kind == "doc_obtain_end" {
					norm := canon.NormalizeDayPrecisionDocObtainEnd(ddlVal, "")
					locNorm := norm.In(time.FixedZone("CST", 8*3600))
					isDayEnd := ddl.At.Precision == "day" || !norm.Equal(ddlVal) || (locNorm.Hour() == 23 && locNorm.Minute() == 59 && locNorm.Second() == 59)
					if isDayEnd && hasLotBidSub && norm.After(lotBidSub) {
						norm = lotBidSub
					}
					ddlVal = norm
				}
				if hasPublished && ddlVal.Before(pubAt.Add(-ddlTolerance)) {
					continue
				}
				if !lotFound || ddlVal.After(lotBest) {
					lotBest = ddlVal
					lotFound = true
				}
			}
		}
		if lotFound {
			better := !found
			if found {
				if isAmendNotice {
					better = lotBest.After(earliest)
				} else {
					better = lotBest.Before(earliest)
				}
			}
			if better {
				earliest = lotBest
				found = true
			}
		}
	}
	if f.ProjectLink != nil && (!isTerminalDeadlineNoticeType(string(f.NoticeType)) || f.ProjectLink.HasOpenLots.Or(false)) {
		switch kind {
		case "bid_submission":
			if ts, ok := f.ProjectLink.BidSubmissionAt.Get(); ok && !ts.IsZero() {
				if !found || f.ProjectLink.Stage == "amended" || ts.UTC().After(earliest) {
					return ts.UTC(), true
				}
			}
		case "doc_obtain_end":
			if ts, ok := f.ProjectLink.DocObtainEndAt.Get(); ok && !ts.IsZero() {
				norm := canon.NormalizeDayPrecisionDocObtainEnd(ts, "")
				locNorm := norm.In(time.FixedZone("CST", 8*3600))
				isDayEnd := !norm.Equal(ts) || (locNorm.Hour() == 23 && locNorm.Minute() == 59 && locNorm.Second() == 59)
				if isDayEnd && hasBidSub && norm.After(bidSub) {
					norm = bidSub
				}
				ts = norm
				if !found || f.ProjectLink.Stage == "amended" || ts.UTC().After(earliest) {
					return ts.UTC(), true
				}
			}
		}
	}
	return earliest, found
}

func (f publicFactFields) hasEvaluationMethod(method string) bool {
	for _, lot := range f.Lots {
		if strings.TrimSpace(lot.EvaluationMethod) == method {
			return true
		}
	}
	for _, st := range f.SemanticTags {
		t := strings.TrimSpace(st.Tag)
		if method == "comprehensive_scoring" && (strings.Contains(t, "综合评分") || strings.Contains(t, "综合评估")) {
			return true
		}
		if method == "lowest_price" && (strings.Contains(t, "最低评标价") || strings.Contains(t, "最低投标价")) {
			return true
		}
	}
	return false
}

func (f publicFactFields) hasAnyEvaluationMethod(methods []string) bool {
	for _, m := range methods {
		if f.hasEvaluationMethod(m) {
			return true
		}
	}
	return false
}

func (f *publicFactFields) candidates() []string {
	if f.cachedCandidatesOK {
		return f.cachedCandidatesVal
	}
	type rankedCandidate struct {
		rank  int
		names []string
	}
	var items []rankedCandidate
	addCand := func(br publicBidResultFields) {
		names, _ := bidResultOrgNames(br)
		if len(names) == 0 {
			return
		}
		rank := 1 << 30
		if br.Rank != nil && *br.Rank > 0 {
			rank = *br.Rank
		}
		items = append(items, rankedCandidate{rank: rank, names: names})
	}
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Stage == "candidate" {
				addCand(br)
			}
		}
		for _, c := range lot.Candidates {
			addCand(c)
		}
	}
	sort.SliceStable(items, func(i, j int) bool {
		return items[i].rank < items[j].rank
	})
	var flat []string
	seen := make(map[string]bool)
	for _, it := range items {
		for _, name := range it.names {
			if !seen[name] {
				seen[name] = true
				flat = append(flat, name)
			}
		}
	}
	if f.memoizeCanon {
		f.cachedCandidatesVal = flat
		f.cachedCandidatesOK = true
	}
	return flat
}

func (f publicFactFields) lotBoolFlag(getter func(publicLotFields) *bool) (bool, bool) {
	hasTrue, hasFalse := false, false
	for _, lot := range f.Lots {
		v := getter(lot)
		if v == nil {
			continue
		}
		if *v {
			hasTrue = true
		} else {
			hasFalse = true
		}
	}
	if hasTrue {
		return true, true
	}
	if hasFalse {
		return false, true
	}
	return false, false
}

func splitBrandsSafe(raw string) []string {
	var parts []string
	var cur strings.Builder
	depth := 0
	for _, r := range raw {
		switch r {
		case '(', '（':
			depth++
			cur.WriteRune(r)
		case ')', '）':
			if depth > 0 {
				depth--
			}
			cur.WriteRune(r)
		case '、', '，', ',', '；', ';':
			parts = append(parts, cur.String())
			cur.Reset()
		case '/', '／':
			if depth == 0 {
				parts = append(parts, cur.String())
				cur.Reset()
			} else {
				cur.WriteRune(r)
			}
		default:
			cur.WriteRune(r)
		}
	}
	if cur.Len() > 0 {
		parts = append(parts, cur.String())
	}
	return parts
}

func appendSplitBrands(dst []string, raw string, isMedical bool) []string {
	for _, part := range splitBrandsSafe(raw) {
		cls := canon.ClassifyBrand(part, isMedical)
		if cls.Tier == "A" && cls.Canonical != "" {
			dst = append(dst, cls.Canonical)
		} else if cls.Tier == "C" || strings.HasSuffix(strings.TrimSpace(part), "公司") || strings.HasSuffix(strings.TrimSpace(part), "厂") {
			dst = append(dst, canon.ExtractBrandsFromText(part, false, isMedical)...)
		}
	}
	return dst
}

func collectBrandMaskOrgs(f publicFactFields) []string {
	var out []string
	seen := map[string]bool{}
	addOrg := func(org *publicOrgField) {
		if org == nil {
			return
		}
		var cands []string
		if raw := strings.TrimSpace(org.NameRaw); raw != "" {
			cands = append(cands, raw)
			if cleaned := canon.CleanOrgName(raw); cleaned != "" {
				cands = append(cands, cleaned)
				cands = append(cands, canon.ExpandOrgAliases(cleaned)...)
			}
		}
		if safe := strings.TrimSpace(safeOrgName(org)); safe != "" {
			cands = append(cands, safe)
		}
		for _, cand := range cands {
			s := strings.TrimSpace(cand)
			if utf8.RuneCountInString(s) >= 4 && !seen[s] {
				seen[s] = true
				out = append(out, s)
			}
		}
	}
	addOrgPtrs := func(orgs []publicOrgField) {
		for i := range orgs {
			addOrg(&orgs[i])
		}
	}
	for _, org := range []*publicOrgField{f.Buyer, f.Agency, f.ProjectOwner} {
		addOrg(org)
	}
	for _, lot := range f.Lots {
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners, lot.Candidates} {
			for _, br := range brList {
				addOrg(br.Bidder)
				addOrgPtrs(br.ConsortiumMembers)
			}
		}
	}
	if f.Contract != nil {
		addOrg(f.Contract.Supplier)
	}
	slices.SortFunc(out, func(a, b string) int {
		return utf8.RuneCountInString(b) - utf8.RuneCountInString(a)
	})
	return out
}

func maskOrgNamesForBrands(text string, orgs []string) string {
	if text == "" || len(orgs) == 0 {
		return text
	}
	masked := text
	for _, o := range orgs {
		if strings.Contains(masked, o) {
			masked = strings.ReplaceAll(masked, o, " ")
		}
	}
	return masked
}

func ownerBrandsExactOrBranch(org *publicOrgField, allowBranchStrip bool) []string {
	if org == nil {
		return nil
	}
	return canon.OwnerBrandsExactOrBranch(org.NameRaw, allowBranchStrip)
}

func (f *publicFactFields) brands() []string {
	if f.cachedBrandsOK {
		return f.cachedBrandsVal
	}
	var out []string
	var itemNames []string
	var itemModels []string
	var awItemBrands []string
	var awItemNames []string
	var awItemModels []string
	var winnerNames []string
	isMedical := f.hasCategory("medical_equipment") || f.hasCategory("medical_consumables")
	orgMaskNames := collectBrandMaskOrgs(*f)
	if t := strings.TrimSpace(maskOrgNamesForBrands(f.Title.Value, orgMaskNames)); t != "" {
		out = append(out, canon.ExtractBrandsFromText(t, true, isMedical)...)
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			if b := strings.TrimSpace(item.BrandRequired.Value); b != "" {
				out = appendSplitBrands(out, b, isMedical)
			}
			if n := strings.TrimSpace(item.Name.Value); n != "" {
				itemNames = append(itemNames, n)
			}
			if m := strings.TrimSpace(item.ModelRequired.Value); m != "" {
				itemModels = append(itemModels, m)
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					if b := strings.TrimSpace(aitem.Brand.Value); b != "" {
						out = appendSplitBrands(out, b, isMedical)
						awItemBrands = appendSplitBrands(awItemBrands, b, isMedical)
					}
					if aitem.Manufacturer != nil {
						if mfr := strings.TrimSpace(aitem.Manufacturer.NameRaw); mfr != "" {
							out = appendSplitBrands(out, mfr, isMedical)
							awItemBrands = appendSplitBrands(awItemBrands, mfr, isMedical)
						}
					}
					if n := strings.TrimSpace(aitem.Name.Value); n != "" {
						itemNames = append(itemNames, n)
						awItemNames = append(awItemNames, n)
					}
					if m := strings.TrimSpace(aitem.Model.Value); m != "" {
						itemModels = append(itemModels, m)
						awItemModels = append(awItemModels, m)
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			if b := strings.TrimSpace(citem.Brand.Value); b != "" {
				out = appendSplitBrands(out, b, isMedical)
				awItemBrands = appendSplitBrands(awItemBrands, b, isMedical)
			}
			if citem.Manufacturer != nil {
				if mfr := strings.TrimSpace(citem.Manufacturer.NameRaw); mfr != "" {
					out = appendSplitBrands(out, mfr, isMedical)
					awItemBrands = appendSplitBrands(awItemBrands, mfr, isMedical)
				}
			}
			if n := strings.TrimSpace(citem.Name.Value); n != "" {
				itemNames = append(itemNames, n)
				awItemNames = append(awItemNames, n)
			}
			if m := strings.TrimSpace(citem.Model.Value); m != "" {
				itemModels = append(itemModels, m)
				awItemModels = append(awItemModels, m)
			}
		}
	}
	extractedByText := make(map[string][]string, len(itemNames)+len(itemModels))
	extractTextBrands := func(s string) []string {
		if cached, ok := extractedByText[s]; ok {
			return cached
		}
		res := canon.ExtractBrandsFromText(s, true, isMedical)
		extractedByText[s] = res
		return res
	}
	for _, n := range itemNames {
		out = append(out, extractTextBrands(n)...)
	}
	for _, m := range itemModels {
		out = append(out, extractTextBrands(m)...)
	}
	for _, n := range awItemNames {
		awItemBrands = append(awItemBrands, extractTextBrands(n)...)
	}
	for _, m := range awItemModels {
		awItemBrands = append(awItemBrands, extractTextBrands(m)...)
	}
	out = append(out, ownerBrandsExactOrBranch(f.SingleSourceSupplier, true)...)
	if f.NoticeType == "single_source" && f.SingleSourceSupplier != nil {
		if n := strings.TrimSpace(f.SingleSourceSupplier.NameRaw); n != "" {
			winnerNames = append(winnerNames, n)
		}
	}
	if f.Contract != nil {
		out = append(out, ownerBrandsExactOrBranch(f.Contract.Supplier, true)...)
		if f.Contract.Supplier != nil {
			if n := strings.TrimSpace(f.Contract.Supplier.NameRaw); n != "" {
				winnerNames = append(winnerNames, n)
			}
		}
	}
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Stage == "award" && (br.IsWinner == nil || *br.IsWinner) {
				out = append(out, ownerBrandsExactOrBranch(br.Bidder, true)...)
				if br.Bidder != nil {
					if n := strings.TrimSpace(br.Bidder.NameRaw); n != "" {
						winnerNames = append(winnerNames, n)
					}
				}
			}
		}
		for _, w := range lot.Winners {
			if w.IsWinner == nil || *w.IsWinner {
				out = append(out, ownerBrandsExactOrBranch(w.Bidder, true)...)
				if w.Bidder != nil {
					if n := strings.TrimSpace(w.Bidder.NameRaw); n != "" {
						winnerNames = append(winnerNames, n)
					}
				}
			}
		}
	}
	// Wave 16C: search_keywords and decision_brief remain searchable via query.text and NEVER enter brands.
	deduped := uniqueCappedStrings(out, 32, 512)
	isMaintenance := strings.Contains(f.Title.Value, "维保") || strings.Contains(f.Title.Value, "维修") ||
		strings.Contains(f.Title.Value, "保养") || strings.Contains(f.Title.Value, "保修") ||
		strings.Contains(f.Title.Value, "运维") || strings.Contains(f.Title.Value, "维护")
	deduped = canon.FilterOEMSingleWinnerBrands(deduped, winnerNames, awItemBrands, isMaintenance)
	if !isMedical && slices.Contains(deduped, "富士施乐") && slices.Contains(deduped, "富士") {
		filtered := make([]string, 0, len(deduped)-1)
		for _, b := range deduped {
			if b != "富士" {
				filtered = append(filtered, b)
			}
		}
		f.cachedBrandsVal = filtered
		f.cachedBrandsOK = true
		return f.cachedBrandsVal
	}
	f.cachedBrandsVal = deduped
	f.cachedBrandsOK = true
	return f.cachedBrandsVal
}

func (f publicFactFields) requirements() []string {
	var out []string
	for _, lot := range f.Lots {
		for _, req := range lot.Requirements {
			if t := strings.TrimSpace(req.Text.Value); t != "" && !canon.IsDisqualificationReasonText(t) && !canon.IsJunkRequirementText(t) {
				out = append(out, t)
			}
			if g := strings.TrimSpace(req.GradeRequired.Value); g != "" {
				out = append(out, g)
			}
		}
	}
	return out
}

func (f *publicFactFields) smePolicies() []string {
	if f.cachedSMEPoliciesOK {
		return f.cachedSMEPoliciesVal
	}
	var out []string
	for _, lot := range f.Lots {
		if lot.Conditions != nil {
			if s := canon.CleanSMEPolicy(lot.Conditions.SMEPolicy.Value); s != "" && !canon.IsNegatedSMEPolicy(s) {
				out = append(out, s)
			}
		}
	}
	if f.Contract != nil && f.Contract.Conditions != nil {
		if s := canon.CleanSMEPolicy(f.Contract.Conditions.SMEPolicy.Value); s != "" && !canon.IsNegatedSMEPolicy(s) {
			out = append(out, s)
		}
	}
	if f.memoizeCanon {
		f.cachedSMEPoliciesVal = out
		f.cachedSMEPoliciesOK = true
	}
	return out
}

func classifySMEReserved(raw string) (bool, bool) {
	return canon.ClassifySMEReserved(raw)
}

func (f *publicFactFields) smeReserved() (bool, bool) {
	if f.cachedSMEReservedOK {
		return f.cachedSMEReservedVal, f.cachedSMEReservedHas
	}
	val, ok := f.computeSMEReserved()
	if f.memoizeCanon {
		f.cachedSMEReservedOK = true
		f.cachedSMEReservedVal = val
		f.cachedSMEReservedHas = ok
	}
	return val, ok
}

func (f *publicFactFields) effectiveSMEReserved() (bool, bool) {
	if val, ok := f.smeReserved(); ok {
		return val, true
	}
	if f.ProjectLink != nil {
		if val, ok := f.ProjectLink.ProjectSmeReserved.Get(); ok {
			return val, true
		}
	}
	if f.NoticeCluster != nil {
		if val, ok := f.NoticeCluster.ProjectSmeReserved.Get(); ok {
			return val, true
		}
	}
	return false, false
}

func (f *publicFactFields) computeSMEReserved() (bool, bool) {
	sawFalse := false
	check := func(cond *publicConditionsFields) bool {
		if cond == nil {
			return false
		}
		if res, ok := classifySMEReserved(cond.SMEPolicy.Value); ok {
			if res {
				return true
			}
			sawFalse = true
		}
		return false
	}
	for _, lot := range f.Lots {
		if check(lot.Conditions) {
			return true, true
		}
	}
	if f.Contract != nil && check(f.Contract.Conditions) {
		return true, true
	}
	if sawFalse {
		return false, true
	}
	for _, lot := range f.Lots {
		for _, req := range lot.Requirements {
			if res, ok := classifySMEReserved(req.Text.Value); ok {
				if res {
					return true, true
				}
				sawFalse = true
			}
		}
	}
	if sawFalse {
		return false, true
	}
	return false, false
}

func (f *publicFactFields) consortiumAllowed() (bool, bool) {
	if f.cachedConsortiumOK {
		return f.cachedConsortiumVal, f.cachedConsortiumHas
	}
	if ca, ok := f.lotBoolFlag(func(l publicLotFields) *bool { return l.ConsortiumAllowed }); ok {
		if f.memoizeCanon {
			f.cachedConsortiumOK, f.cachedConsortiumVal, f.cachedConsortiumHas = true, ca, true
		}
		return ca, true
	}
	hasTrue, hasFalse := false, false
	record := func(raw string) {
		if val, ok := canon.DeriveConsortiumFromText(raw); ok {
			if val {
				hasTrue = true
			} else {
				hasFalse = true
			}
		}
	}
	for _, lot := range f.Lots {
		if lot.Conditions != nil {
			record(lot.Conditions.ConsortiumTerms.Value)
		}
	}
	if f.Contract != nil && f.Contract.Conditions != nil {
		record(f.Contract.Conditions.ConsortiumTerms.Value)
	}
	for _, lot := range f.Lots {
		for _, req := range lot.Requirements {
			record(req.Text.Value)
		}
	}
	if hasTrue {
		if f.memoizeCanon {
			f.cachedConsortiumOK, f.cachedConsortiumVal, f.cachedConsortiumHas = true, true, true
		}
		return true, true
	}
	if hasFalse {
		if f.memoizeCanon {
			f.cachedConsortiumOK, f.cachedConsortiumVal, f.cachedConsortiumHas = true, false, true
		}
		return false, true
	}
	if f.memoizeCanon {
		f.cachedConsortiumOK, f.cachedConsortiumVal, f.cachedConsortiumHas = true, false, false
	}
	return false, false
}

func truncateUTF8Bytes(s string, maxBytes int) string {
	s = strings.TrimSpace(s)
	if s == "" || !utf8.ValidString(s) {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	out := make([]byte, 0, maxBytes)
	for _, r := range s {
		n := utf8.RuneLen(r)
		if len(out)+n > maxBytes {
			break
		}
		out = utf8.AppendRune(out, r)
	}
	return strings.TrimSpace(string(out))
}

func uniqueCappedStrings(src []string, maxItems, maxBytes int) []string {
	if len(src) == 0 {
		return nil
	}
	seen := make(map[string]bool, min(len(src), maxItems))
	out := make([]string, 0, min(len(src), maxItems))
	for _, s := range src {
		v := truncateUTF8Bytes(s, maxBytes)
		if v == "" || seen[v] {
			continue
		}
		seen[v] = true
		out = append(out, v)
		if len(out) >= maxItems {
			break
		}
	}
	return out
}

func (f publicFactFields) catalogItemCategories() []publicCategoryCode {
	var cats []publicCategoryCode
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			cats = append(cats, item.Categories...)
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					cats = append(cats, aitem.Categories...)
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			cats = append(cats, citem.Categories...)
		}
	}
	return cats
}

func (f *publicFactFields) rawCategoryCodes() []string {
	if f.cachedRawCatsOK {
		return f.cachedRawCatsVal
	}
	var raw []string
	for _, sc := range f.SubjectCategories {
		if c := strings.TrimSpace(sc.Category.Code); c != "" {
			raw = append(raw, c)
		}
	}
	for _, cat := range f.catalogItemCategories() {
		if c := strings.TrimSpace(cat.Code); c != "" {
			raw = append(raw, c)
			if strings.TrimSpace(cat.Scheme) == "gov-procurement-catalog" {
				_, mapped := canon.ClassifyCatalogCode(c)
				raw = append(raw, mapped...)
			}
		}
	}
	filtered := canon.FilterBlockedCategories(raw, f.Title.Value)
	if f.memoizeCanon {
		f.cachedRawCatsVal = filtered
		f.cachedRawCatsOK = true
	}
	return filtered
}

func (f *publicFactFields) filteredCategories() []string {
	if f.cachedFilteredCatsOK {
		return f.cachedFilteredCatsVal
	}
	filtered := canon.ReconcileNoticeCategories(f.rawCategoryCodes(), f.Title.Value, f.effectiveProcurementCategory(), "", 8)
	if f.memoizeCanon {
		f.cachedFilteredCatsVal = filtered
		f.cachedFilteredCatsOK = true
	}
	return filtered
}

func (f *publicFactFields) categoryCodes() []string {
	if f.cachedCatsOK {
		return f.cachedCatsVal
	}
	out := uniqueCappedStrings(f.filteredCategories(), 8, 128)
	if f.memoizeCanon {
		f.cachedCatsVal = out
		f.cachedCatsOK = true
	}
	return out
}

func deriveITSubcategoryTags(title string, itemNames, categories []string, procurementCategory string) []string {
	return canon.DeriveITSubcategoryTags(title, itemNames, categories, procurementCategory)
}

func (f publicFactFields) uniqueItemNamesForTags() []string {
	var out []string
	seen := make(map[string]bool, 8)
	add := func(raw string) bool {
		v := strings.TrimSpace(raw)
		if v == "" || seen[v] {
			return false
		}
		seen[v] = true
		out = append(out, v)
		return len(out) >= 8
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			if add(item.Name.Value) {
				return out
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					if add(aitem.Name.Value) {
						return out
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			if add(citem.Name.Value) {
				return out
			}
		}
	}
	return out
}

func (f *publicFactFields) semanticTags() []string {
	if f.cachedSemanticTagsOK {
		return f.cachedSemanticTagsVal
	}
	tags := deriveITSubcategoryTags(f.Title.Value, f.uniqueItemNamesForTags(), f.categoryCodes(), f.effectiveProcurementCategory())
	if strings.Contains(f.Title.Value, "特许经营") || strings.Contains(f.Title.Value, "投资人招标") ||
		strings.Contains(f.Title.Value, "社会资本方") || strings.Contains(f.Title.Value, "PPP项目") {
		tags = append(tags, "特许经营/投资人")
	}
	for _, st := range f.SemanticTags {
		if t := strings.TrimSpace(st.Tag); t != "" {
			tags = append(tags, t)
		}
	}
	out := uniqueCappedStrings(tags, 10, 64)
	if f.memoizeCanon {
		f.cachedSemanticTagsVal = out
		f.cachedSemanticTagsOK = true
	}
	return out
}

func (f publicFactFields) searchKeywords() []string {
	var kws []string
	for _, sk := range f.SearchKeywords {
		if kw := strings.TrimSpace(sk.Keyword); kw != "" {
			kws = append(kws, kw)
		}
	}
	return uniqueCappedStrings(kws, 32, 128)
}

func (f publicFactFields) flexibleAttributes() []searchapi.PublicFlexibleAttribute {
	if len(f.FlexibleAttributes) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(f.FlexibleAttributes))
	out := make([]searchapi.PublicFlexibleAttribute, 0, min(len(f.FlexibleAttributes), 8))
	for _, fa := range f.FlexibleAttributes {
		k := truncateUTF8Bytes(fa.Key, 64)
		v := truncateUTF8Bytes(fa.Value, 256)
		if k == "" || v == "" {
			continue
		}
		dk := k + "\x00" + v
		if seen[dk] {
			continue
		}
		seen[dk] = true
		out = append(out, searchapi.PublicFlexibleAttribute{Key: k, Value: v})
		if len(out) >= 8 {
			break
		}
	}
	return out
}

func (f publicFactFields) decisionBriefSummary() string {
	if f.DecisionBrief == nil {
		return ""
	}
	return truncateUTF8Bytes(f.DecisionBrief.Summary, 1536)
}

func (f *publicFactFields) firstEvaluationMethod() string {
	if f.cachedEvalMethodOK {
		return f.cachedEvalMethodVal
	}
	for _, lot := range f.Lots {
		if m := truncateUTF8Bytes(lot.EvaluationMethod, 64); m != "" {
			if f.memoizeCanon {
				f.cachedEvalMethodVal = m
				f.cachedEvalMethodOK = true
			}
			return m
		}
	}
	for _, st := range f.SemanticTags {
		t := strings.TrimSpace(st.Tag)
		var mapped string
		if strings.Contains(t, "综合评分") || strings.Contains(t, "综合评估") {
			mapped = "comprehensive_scoring"
		} else if strings.Contains(t, "最低评标价") || strings.Contains(t, "最低投标价") {
			mapped = "lowest_price"
		}
		if mapped != "" {
			if f.memoizeCanon {
				f.cachedEvalMethodVal = mapped
				f.cachedEvalMethodOK = true
			}
			return mapped
		}
	}
	if f.memoizeCanon {
		f.cachedEvalMethodOK = true
	}
	return ""
}

func (f *publicFactFields) buyerSummaryParts() ([]string, string) {
	if f.cachedBuyerOK {
		return f.cachedBuyerParts, f.cachedBuyerFallback
	}
	var parts []string
	var fallback string
	if f.Buyer != nil && strings.TrimSpace(f.Buyer.NameRaw) != "" {
		parts = appendSplitOrgNames(nil, f.Buyer.NameRaw)
		if len(parts) == 0 {
			fallback = safeOrgName(f.Buyer)
		}
	}
	if f.memoizeCanon {
		f.cachedBuyerParts = parts
		f.cachedBuyerFallback = fallback
		f.cachedBuyerOK = true
	}
	return parts, fallback
}

func hoistMatchedOrgs(names []string, needles []string) []string {
	if len(names) <= 1 || len(needles) == 0 {
		return names
	}
	normNeedles := make([]string, 0, len(needles))
	for _, n := range needles {
		if nn := normalizeSearchText(n); nn != "" {
			normNeedles = append(normNeedles, nn)
		}
	}
	if len(normNeedles) == 0 {
		return names
	}
	matched := make([]string, 0, len(names))
	rest := make([]string, 0, len(names))
	for _, name := range names {
		nw := normalizeSearchText(name)
		hit := false
		for _, nn := range normNeedles {
			if nn != "" && (strings.Contains(nw, nn) || (len([]rune(nw)) >= 4 && strings.Contains(nn, nw))) {
				hit = true
				break
			}
		}
		if hit {
			matched = append(matched, name)
		} else {
			rest = append(rest, name)
		}
	}
	if len(matched) == 0 {
		return names
	}
	return append(matched, rest...)
}

func orgQueryNeedles(raw string) []string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil
	}
	return search.ExpandOrgFilterAliases(trimmed)
}

func buildNoticeHit(ref searchapi.PublicRef, f publicFactFields) searchapi.PublicHit {
	return buildNoticeHitForQuery(ref, &f, searchapi.PublicQuery{})
}

func buildNoticeHitForQuery(ref searchapi.PublicRef, f *publicFactFields, query searchapi.PublicQuery) searchapi.PublicHit {
	hit := searchapi.PublicHit{
		Ref:   ref,
		Title: strings.TrimSpace(f.Title.Value),
	}
	reg := f.effectiveRegionCode()
	summary := &searchapi.PublicHitSummary{
		NoticeType:          truncateUTF8Bytes(string(f.NoticeType), 64),
		ProcurementCategory: truncateUTF8Bytes(f.effectiveProcurementCategory(), 64),
		Method:              truncateUTF8Bytes(f.effectiveMethod(), 64),
		Region:              truncateUTF8Bytes(reg, 64),
		RegionName:          regionDisplayName(reg),
		Categories:          f.categoryCodes(),
		EvaluationMethod:    f.firstEvaluationMethod(),
		Brands:              uniqueCappedStrings(f.brands(), 8, 512),
	}
	if f.Buyer != nil && strings.TrimSpace(f.Buyer.NameRaw) != "" {
		buyerParts, buyerFallback := f.buyerSummaryParts()
		if len(buyerParts) > 0 {
			if query.Buyer != "" {
				buyerParts = hoistMatchedOrgs(buyerParts, orgQueryNeedles(query.Buyer))
			}
			summary.Buyer = truncateUTF8Bytes(strings.Join(buyerParts, "、"), 512)
		} else if buyerFallback != "" {
			summary.Buyer = truncateUTF8Bytes(buyerFallback, 512)
		}
	}
	winnerNames, _ := f.winners()
	winnerNeedles := orgQueryNeedles(query.Winner)
	if len(winnerNeedles) == 0 && strings.TrimSpace(query.Text) != "" {
		for _, tok := range strings.Fields(query.Text) {
			if len([]rune(tok)) >= 2 {
				winnerNeedles = append(winnerNeedles, orgQueryNeedles(tok)...)
			}
		}
	}
	summary.Winners = uniqueCappedStrings(hoistMatchedOrgs(winnerNames, winnerNeedles), 10, 512)
	summary.Candidates = uniqueCappedStrings(f.candidates(), 10, 512)
	if eff, resolvedSource, estimated, ok := f.effectivePublishedAtWithProvenance(); ok {
		t := eff.UTC()
		summary.PublishedAt = &t
		summary.PublishedAtSource = resolvedSource
		summary.PublishedAtEstimated = &estimated
	}
	if f.ObservedAt != nil && !f.ObservedAt.IsZero() {
		t := f.ObservedAt.UTC()
		summary.ObservedAt = &t
	}
	if ddl, ok := f.earliestDeadline("bid_submission"); ok {
		t := ddl.UTC()
		summary.DeadlineAt = &t
	}
	if docDdl, ok := f.earliestDeadline("doc_obtain_end"); ok {
		t := docDdl.UTC()
		summary.DocObtainEndAt = &t
	}
	if b, ok := f.deriveBudgetCNY(); ok {
		summary.BudgetCNY = &b
	}
	if mp, ok := f.deriveMaxPriceCNY(); ok {
		summary.MaxPriceCNY = &mp
	}
	if aw, ok := f.deriveAwardCNY(); ok {
		summary.AwardAmountCNY = &aw
	}
	if ef, ok := f.deriveEffectiveAmountCNY(); ok {
		summary.EffectiveAmountCNY = &ef
	}
	if f.ProjectLink != nil && f.ProjectLink.ProjectEffectiveAmountCny.Set && f.ProjectLink.ProjectEffectiveAmountCny.Value > 0 {
		pef := f.ProjectLink.ProjectEffectiveAmountCny.Value
		summary.ProjectEffectiveAmountCNY = &pef
	} else if summary.EffectiveAmountCNY != nil {
		pef := *summary.EffectiveAmountCNY
		summary.ProjectEffectiveAmountCNY = &pef
	}
	if ca, ok := f.consortiumAllowed(); ok {
		summary.ConsortiumAllowed = &ca
	}
	if ar, ok := f.effectiveAuthorizationRequired(); ok {
		summary.AuthorizationRequired = &ar
	}
	if smes := f.smePolicies(); len(smes) > 0 {
		summary.SMEPolicy = truncateUTF8Bytes(smes[0], 512)
	}
	if sr, ok := f.effectiveSMEReserved(); ok {
		summary.SMEReserved = &sr
	}
	summary.SemanticTags = f.semanticTags()
	summary.SearchKeywords = f.searchKeywords()
	summary.DecisionBrief = f.decisionBriefSummary()
	summary.FlexibleAttributes = f.flexibleAttributes()
	if f.ProjectLink != nil {
		summary.ProjectID = f.ProjectLink.ProjectID
		if f.ProjectLink.NoticeCount > 0 {
			cnt := f.ProjectLink.NoticeCount
			summary.ProjectNoticeCount = &cnt
		}
		if hol, ok := f.ProjectLink.HasOpenLots.Get(); ok && hol {
			summary.HasOpenLots = &hol
		}
	}
	if f.NoticeCluster != nil {
		summary.ClusterID = f.NoticeCluster.ClusterID
		// Wave 16C: preserve f.ProjectLink.NoticeCount (= len(notice_timeline)); do not overwrite with cluster member count.
	}
	if stage := f.effectiveProjectStage(); stage != "" {
		summary.ProjectStage = stage
	}
	summary.PrimaryEvidenceID = f.primaryEvidenceID()

	if summary.DecisionBrief != "" {
		hit.Excerpt = summary.DecisionBrief
	} else {
		var parts []string
		if summary.Buyer != "" {
			parts = append(parts, "采购人: "+summary.Buyer)
		}
		if len(summary.Winners) > 0 {
			parts = append(parts, "中标: "+strings.Join(summary.Winners, "、"))
		} else if len(summary.Candidates) > 0 {
			parts = append(parts, "候选人: "+strings.Join(summary.Candidates, "、"))
		}
		for _, lot := range f.Lots {
			if lot.Conditions != nil {
				if sc := truncateUTF8Bytes(lot.Conditions.Scope.Value, 120); sc != "" {
					parts = append(parts, sc)
					break
				}
			}
		}
		if len(parts) > 0 {
			hit.Excerpt = truncateUTF8Bytes(strings.Join(parts, " | "), 512)
		}
	}
	if hasSummaryContent(summary) {
		hit.Summary = summary
	}
	return hit
}

func hasSummaryContent(s *searchapi.PublicHitSummary) bool {
	if s == nil {
		return false
	}
	return s.NoticeType != "" || s.ProcurementCategory != "" || s.Method != "" || s.Region != "" || s.RegionName != "" ||
		s.PublishedAt != nil || s.ObservedAt != nil || s.DeadlineAt != nil || s.DocObtainEndAt != nil ||
		s.BudgetCNY != nil || s.MaxPriceCNY != nil || s.AwardAmountCNY != nil || s.EffectiveAmountCNY != nil || s.ProjectEffectiveAmountCNY != nil ||
		s.Buyer != "" || len(s.Winners) > 0 || len(s.Candidates) > 0 || len(s.Categories) > 0 || s.EvaluationMethod != "" ||
		s.ConsortiumAllowed != nil || s.AuthorizationRequired != nil || s.SMEReserved != nil || s.SMEPolicy != "" || len(s.Brands) > 0 ||
		len(s.SemanticTags) > 0 || len(s.SearchKeywords) > 0 || s.DecisionBrief != "" || len(s.FlexibleAttributes) > 0 ||
		s.PrimaryEvidenceID != "" || s.ClusterID != "" || s.ProjectID != "" || s.ProjectStage != "" || s.ProjectNoticeCount != nil || s.HasOpenLots != nil
}

func validEvidenceID(s string) bool {
	if len(s) != 29 || !strings.HasPrefix(s, "ev_") {
		return false
	}
	for i := 3; i < len(s); i++ {
		c := s[i]
		isDigit := c >= '0' && c <= '9'
		isUpper := (c >= 'A' && c <= 'H') || c == 'J' || c == 'K' || c == 'M' || c == 'N' || (c >= 'P' && c <= 'T') || (c >= 'V' && c <= 'Z')
		if !isDigit && !isUpper {
			return false
		}
	}
	return true
}

func (f publicFactFields) primaryEvidenceID() string {
	add := func(ref string) (string, bool) {
		trimmed := strings.TrimSpace(ref)
		if validEvidenceID(trimmed) {
			return trimmed, true
		}
		return "", false
	}
	if f.AwardAmount != nil {
		if id, ok := add(f.AwardAmount.Prov.EvidenceRef); ok {
			return id
		}
	}
	if f.Contract != nil && f.Contract.Amount != nil {
		if id, ok := add(f.Contract.Amount.Prov.EvidenceRef); ok {
			return id
		}
	}
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Price != nil {
				if id, ok := add(br.Price.Prov.EvidenceRef); ok {
					return id
				}
			}
		}
	}
	if f.Budget != nil {
		if id, ok := add(f.Budget.Prov.EvidenceRef); ok {
			return id
		}
	}
	if f.MaxPrice != nil {
		if id, ok := add(f.MaxPrice.Prov.EvidenceRef); ok {
			return id
		}
	}
	for _, lot := range f.Lots {
		if lot.Budget != nil {
			if id, ok := add(lot.Budget.Prov.EvidenceRef); ok {
				return id
			}
		}
		if lot.MaxPrice != nil {
			if id, ok := add(lot.MaxPrice.Prov.EvidenceRef); ok {
				return id
			}
		}
	}
	for _, lot := range f.Lots {
		for _, ddl := range lot.Deadlines {
			if ddl.At != nil {
				if id, ok := add(ddl.At.Prov.EvidenceRef); ok {
					return id
				}
			}
		}
		for _, req := range lot.Requirements {
			if id, ok := add(req.Text.Prov.EvidenceRef); ok {
				return id
			}
		}
		for _, it := range lot.Items {
			if id, ok := add(it.Name.Prov.EvidenceRef); ok {
				return id
			}
		}
	}
	if f.Buyer != nil {
		if id, ok := add(f.Buyer.Prov.EvidenceRef); ok {
			return id
		}
	}
	if f.Contract != nil && f.Contract.Supplier != nil {
		if id, ok := add(f.Contract.Supplier.Prov.EvidenceRef); ok {
			return id
		}
	}
	for _, lot := range f.Lots {
		if id, ok := add(lot.Name.Prov.EvidenceRef); ok {
			return id
		}
		if lot.Conditions != nil {
			if id, ok := add(lot.Conditions.Scope.Prov.EvidenceRef); ok {
				return id
			}
		}
		for _, br := range lot.BidResults {
			if br.Bidder != nil {
				if id, ok := add(br.Bidder.Prov.EvidenceRef); ok {
					return id
				}
			}
		}
	}
	if id, ok := add(f.Title.Prov.EvidenceRef); ok {
		return id
	}
	return ""
}

func (f *publicFactFields) searchableTexts(refID string, winnerNames []string, winnerUSCCs []string) []string {
	out := []string{
		f.Title.Value,
		refID,
		f.NoticeCode.Value,
		f.ProjectCode.Value,
		f.ApprovalCode.Value,
	}
	for _, org := range []*publicOrgField{f.Buyer, f.Agency, f.ProjectOwner, f.SingleSourceSupplier} {
		if org != nil && strings.TrimSpace(org.USCC) != "" {
			out = append(out, org.USCC)
		}
	}
	if buyerName := safeOrgName(f.Buyer); buyerName != "" {
		out = append(out, buyerName)
	}
	out = append(out, winnerUSCCs...)

	const maxRichListBytes = 8192
	richBytes := 0
	fitList := func(values []string, maxItems, maxFieldBytes, maxItemBytes int) {
		fieldBytes := 0
		count := 0
		for _, raw := range values {
			if count >= maxItems {
				break
			}
			item := strings.TrimSpace(raw)
			if item == "" {
				continue
			}
			size := len(item)
			if size > maxItemBytes {
				continue
			}
			if fieldBytes+size > maxFieldBytes || richBytes+size > maxRichListBytes {
				continue
			}
			out = append(out, item)
			count++
			fieldBytes += size
			richBytes += size
		}
	}

	fitList(winnerNames, 64, 2048, 512)
	fitList(f.candidates(), 64, 2048, 512)

	var lotNames, itemNames, scopes, itemSpecs, flexTexts []string
	for _, lot := range f.Lots {
		if n := strings.TrimSpace(lot.Name.Value); n != "" && !canon.IsJunkLotName(n) {
			lotNames = append(lotNames, n)
		}
		for _, item := range lot.Items {
			itemNames = append(itemNames, item.Name.Value)
			itemSpecs = append(itemSpecs, item.Spec.Value, item.ModelRequired.Value)
		}
		if lot.Conditions != nil {
			scopes = append(scopes, lot.Conditions.Scope.Value)
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					itemNames = append(itemNames, aitem.Name.Value)
					itemSpecs = append(itemSpecs, aitem.Spec.Value, aitem.Model.Value)
				}
			}
		}
	}
	if f.Contract != nil {
		if f.Contract.Conditions != nil {
			scopes = append(scopes, f.Contract.Conditions.Scope.Value)
		}
		for _, citem := range f.Contract.Items {
			itemNames = append(itemNames, citem.Name.Value)
			itemSpecs = append(itemSpecs, citem.Spec.Value, citem.Model.Value)
		}
	}
	if f.Acceptance != nil {
		scopes = append(scopes, f.Acceptance.Scope.Value)
	}
	itemSpecs = append(itemSpecs, f.tierCItemBrandStrings()...)
	for _, fa := range f.FlexibleAttributes {
		k := truncateUTF8Bytes(fa.Key, 64)
		v := truncateUTF8Bytes(fa.Value, 256)
		if k != "" && v != "" {
			flexTexts = append(flexTexts, k+": "+v)
		}
	}

	// Match notice_projection.py:1215-1237 priority order & shared 8192 B budget.
	fitList(f.brands(), 32, 1024, 512)
	fitList(f.searchKeywords(), 32, 1536, 128)
	fitList(f.semanticTags(), 32, 512, 128)
	fitList(flexTexts, 32, 1024, 256)
	fitList(itemNames, 32, 2048, 512)
	fitList(lotNames, 32, 1024, 512)
	fitList(f.requirements(), 32, 2048, 512)
	fitList(scopes, 32, 2048, 1024)
	fitList(f.smePolicies(), 32, 1024, 512)
	fitList(itemSpecs, 32, 1024, 512)

	if brief := f.decisionBriefSummary(); brief != "" {
		out = append(out, brief)
	}
	return out
}

func (f publicFactFields) hasIdentifier(id string, refID string, winnerUSCCs []string) bool {
	target := strings.TrimSpace(normalizeSearchText(id))
	if target == "" {
		return true
	}
	eqCode := func(candidate string) bool {
		return target == strings.TrimSpace(normalizeSearchText(candidate))
	}
	if eqCode(refID) || eqCode(f.NoticeCode.Value) || eqCode(f.ProjectCode.Value) || eqCode(f.ApprovalCode.Value) {
		return true
	}
	for _, org := range []*publicOrgField{f.Buyer, f.Agency, f.ProjectOwner, f.SingleSourceSupplier} {
		if org != nil && eqCode(org.USCC) {
			return true
		}
	}
	for _, u := range winnerUSCCs {
		if eqCode(u) {
			return true
		}
	}
	return false
}

func orgNameMatches(org *publicOrgField, needle string) bool {
	if needle == "" {
		return true
	}
	if org == nil || strings.TrimSpace(org.NameRaw) == "" {
		return false
	}
	names := canon.SplitConsortiumOrgs(org.NameRaw)
	if len(names) == 0 {
		if fallback := safeOrgName(org); fallback != "" {
			names = []string{fallback}
		}
	}
	if len(names) == 0 {
		return false
	}
	aliases, excludes := search.ExpandOrgFilterQuery(needle)
	for _, alias := range aliases {
		target := names
		if apEx := search.AliasPrefixExcludes(alias, excludes); len(apEx) > 0 {
			target = search.MaskExcludedSubstrings(names, apEx)
		}
		if tokensMatchAny(target, alias) {
			return true
		}
	}
	return false
}

func amountInRange(amount float64, ok bool, low, high *float64) bool {
	if low == nil && high == nil {
		return true
	}
	if !ok {
		return false
	}
	if low != nil && amount < *low {
		return false
	}
	if high != nil && amount > *high {
		return false
	}
	return true
}

func (f publicFactFields) isAuthorizedForPublicSearch(ref searchapi.PublicRef, discovery map[string]bool) bool {
	if f.Classification != contracts.PublicFactMetaClassificationPublic || f.Domain != ref.Domain {
		return false
	}
	for _, tag := range f.RightsTags {
		if !discovery[tag] {
			return false
		}
	}
	return true
}

func (f *publicFactFields) matches(q searchapi.PublicQuery, ref searchapi.PublicRef, discovery map[string]bool) bool {
	return f.isAuthorizedForPublicSearch(ref, discovery) && f.matchesQueryFilters(q, ref)
}

func (f *publicFactFields) matchesQueryFilters(q searchapi.PublicQuery, ref searchapi.PublicRef) bool {
	if (q.Kind != "" && q.Kind != ref.Kind) || (q.Domain != "" && q.Domain != ref.Domain) {
		return false
	}
	winnerNames, winnerUSCCs := f.winners()
	if q.Identifier != "" && !f.hasIdentifier(q.Identifier, ref.ID, winnerUSCCs) {
		return false
	}
	procCat := f.effectiveProcurementCategory()
	method := f.effectiveMethod()
	tradingSys := f.effectiveTradingSystem()
	stage := f.effectiveProjectStage()
	reg := f.effectiveRegionCode()
	if !regionMatches(reg, q.Region) ||
		!regionMatchesAny(reg, q.Regions) ||
		(q.NoticeType != "" && q.NoticeType != string(f.NoticeType)) ||
		(len(q.NoticeTypes) != 0 && !slices.Contains(q.NoticeTypes, string(f.NoticeType))) ||
		(q.ProcurementCategory != "" && q.ProcurementCategory != procCat) ||
		(len(q.ProcurementCategories) != 0 && !slices.Contains(q.ProcurementCategories, procCat)) ||
		(q.Category != "" && !f.hasCategory(q.Category)) ||
		(len(q.Categories) != 0 && !f.hasAnyCategory(q.Categories)) ||
		(len(q.ExcludeCategories) != 0 && f.hasAnyCategory(q.ExcludeCategories)) ||
		(q.Method != "" && q.Method != method) ||
		(len(q.Methods) != 0 && !slices.Contains(q.Methods, method)) ||
		(len(q.ExcludeMethods) != 0 && method != "" && slices.Contains(q.ExcludeMethods, method)) ||
		(q.TradingSystem != "" && q.TradingSystem != tradingSys) ||
		(len(q.TradingSystems) != 0 && !slices.Contains(q.TradingSystems, tradingSys)) ||
		((q.ProjectID != "" || q.ProjectStage != "" || len(q.ProjectStages) != 0 || len(q.ExcludeProjectStages) != 0 || len(q.ExcludeCategories) != 0 || len(q.ExcludeMethods) != 0 || q.SMEReserved != nil || q.ExcludeSMEReserved != nil) && ref.Kind != searchapi.PublicNotice) ||
		(q.ProjectID != "" && (f.ProjectLink == nil || f.ProjectLink.ProjectID != q.ProjectID)) ||
		(q.ProjectStage != "" && stage != q.ProjectStage) ||
		(len(q.ProjectStages) != 0 && (stage == "" || !slices.Contains(q.ProjectStages, stage))) ||
		(len(q.ExcludeProjectStages) != 0 && stage != "" && slices.Contains(q.ExcludeProjectStages, stage)) ||
		(q.EvaluationMethod != "" && !f.hasEvaluationMethod(q.EvaluationMethod)) ||
		(len(q.EvaluationMethods) != 0 && !f.hasAnyEvaluationMethod(q.EvaluationMethods)) {
		return false
	}
	if q.ConsortiumAllowed != nil {
		val, ok := f.consortiumAllowed()
		if !ok || val != *q.ConsortiumAllowed {
			return false
		}
	}
	if q.AuthorizationRequired != nil {
		val, ok := f.effectiveAuthorizationRequired()
		if !ok || val != *q.AuthorizationRequired {
			return false
		}
	}
	if q.SMEReserved != nil {
		val, ok := f.effectiveSMEReserved()
		if !ok || val != *q.SMEReserved {
			return false
		}
	}
	if q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		val, ok := f.effectiveSMEReserved()
		if ok && val {
			return false
		}
	}
	if !orgNameMatches(f.Buyer, q.Buyer) || !orgNameMatches(f.Agency, q.Agency) ||
		!orgNameMatches(f.ProjectOwner, q.ProjectOwner) ||
		!orgNameMatches(f.SingleSourceSupplier, q.SingleSourceSupplier) {
		return false
	}
	if q.ConsortiumRole != "" {
		if !f.winnerConsortiumMatches(q.Winner, q.ConsortiumRole) {
			return false
		}
	} else if q.Winner != "" {
		winnerMatched := false
		wAliases, wExcludes := search.ExpandOrgFilterQuery(q.Winner)
		for _, alias := range wAliases {
			target := winnerNames
			if apEx := search.AliasPrefixExcludes(alias, wExcludes); len(apEx) > 0 {
				target = search.MaskExcludedSubstrings(winnerNames, apEx)
			}
			if tokensMatchAny(target, alias) {
				winnerMatched = true
				break
			}
		}
		if !winnerMatched {
			return false
		}
	}
	if q.Candidate != "" {
		cands := f.candidates()
		candMatched := false
		cAliases, cExcludes := search.ExpandOrgFilterQuery(q.Candidate)
		for _, alias := range cAliases {
			target := cands
			if apEx := search.AliasPrefixExcludes(alias, cExcludes); len(apEx) > 0 {
				target = search.MaskExcludedSubstrings(cands, apEx)
			}
			if tokensMatchAny(target, alias) {
				candMatched = true
				break
			}
		}
		if !candMatched {
			return false
		}
	}
	if q.FundingSource != "" && !tokensMatchAny([]string{f.FundingSource.Value}, q.FundingSource) {
		return false
	}
	if q.Brand != "" && !f.brandQueryMatches(q.Brand) {
		return false
	}
	if q.Requirement != "" && !cjkTokensMatchAny(f.requirements(), q.Requirement) {
		return false
	}
	if q.SMEPolicy != "" && !tokensMatchAny(f.smePolicies(), q.SMEPolicy) {
		return false
	}
	if q.Tag != "" && !tagMatchesAny(f.semanticTags(), []string{q.Tag}) {
		return false
	}
	if len(q.Tags) != 0 && !tagMatchesAny(f.semanticTags(), q.Tags) {
		return false
	}
	if q.MinBudgetCNY != nil || q.MaxBudgetCNY != nil {
		budget, ok := f.deriveBudgetCNY()
		if !amountInRange(budget, ok, q.MinBudgetCNY, q.MaxBudgetCNY) {
			return false
		}
	}
	if q.MinMaxPriceCNY != nil || q.MaxMaxPriceCNY != nil {
		maxPrice, ok := f.deriveMaxPriceCNY()
		if !amountInRange(maxPrice, ok, q.MinMaxPriceCNY, q.MaxMaxPriceCNY) {
			return false
		}
	}
	if q.MinAwardCNY != nil || q.MaxAwardCNY != nil {
		award, ok := f.deriveAwardCNY()
		if !amountInRange(award, ok, q.MinAwardCNY, q.MaxAwardCNY) {
			return false
		}
	}
	if q.MinAmountCNY != nil || q.MaxAmountCNY != nil {
		effective, ok := f.deriveEffectiveAmountCNY()
		if !amountInRange(effective, ok, q.MinAmountCNY, q.MaxAmountCNY) {
			return false
		}
	}
	if q.From != nil || q.Before != nil {
		pubAt, hasPub := f.effectivePublishedAt()
		if !hasPub ||
			(q.From != nil && pubAt.Before(*q.From)) ||
			(q.Before != nil && !pubAt.Before(*q.Before)) {
			return false
		}
	}
	if q.DeadlineFrom != nil || q.DeadlineBefore != nil {
		ddl, ok := f.earliestDeadline("bid_submission")
		if !ok ||
			(q.DeadlineFrom != nil && ddl.Before(*q.DeadlineFrom)) ||
			(q.DeadlineBefore != nil && !ddl.Before(*q.DeadlineBefore)) {
			return false
		}
	}
	if q.DocObtainFrom != nil || q.DocObtainBefore != nil {
		ddl, ok := f.earliestDeadline("doc_obtain_end")
		if !ok ||
			(q.DocObtainFrom != nil && ddl.Before(*q.DocObtainFrom)) ||
			(q.DocObtainBefore != nil && !ddl.Before(*q.DocObtainBefore)) {
			return false
		}
	}
	hasKeywordOrText := len(q.TitleKeywords) > 0 || len(q.KeywordsAny) > 0 || len(q.KeywordsAll) > 0 || len(q.ExcludeKeywords) > 0 || q.Text != ""
	if !hasKeywordOrText {
		return true
	}
	fBrands := f.brands()
	searchable := f.searchableTexts(ref.ID, winnerNames, winnerUSCCs)
	if !keywordFiltersMatchWithBrands(searchable, []string{f.Title.Value}, fBrands, q) {
		return false
	}
	return q.Text == "" || textQueryMatchesWithBrands(searchable, nil, fBrands, q.Text)
}

func (f publicFactFields) tierCItemBrandStrings() []string {
	isMedical := f.hasCategory("medical_equipment") || f.hasCategory("medical_consumables")
	var out []string
	collect := func(raw string) {
		for _, part := range splitBrandsSafe(raw) {
			if canon.ClassifyBrand(part, isMedical).Tier == "C" {
				if trimmed := strings.TrimSpace(part); trimmed != "" {
					out = append(out, trimmed)
				}
			}
		}
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			if b := strings.TrimSpace(item.BrandRequired.Value); b != "" {
				collect(b)
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					if b := strings.TrimSpace(aitem.Brand.Value); b != "" {
						collect(b)
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			if b := strings.TrimSpace(citem.Brand.Value); b != "" {
				collect(b)
			}
		}
	}
	return out
}

func (f publicFactFields) brandQueryMatches(rawQuery string) bool {
	trimmed := strings.TrimSpace(rawQuery)
	if trimmed == "" {
		return true
	}
	rawLow := strings.ToLower(canon.ToHalfwidthASCII(trimmed))
	seen := make(map[string]bool, 8)
	terms := make([]string, 0, 8)
	add := func(v string) {
		v = strings.TrimSpace(v)
		if v == "" {
			return
		}
		low := strings.ToLower(canon.ToHalfwidthASCII(v))
		if !seen[low] {
			seen[low] = true
			terms = append(terms, v)
		}
	}
	add(trimmed)
	add(canon.ToHalfwidthASCII(trimmed))
	for _, a := range search.ExpandBrandAliases(trimmed, false) {
		add(a)
	}
	for _, a := range search.ExpandBrandAliases(trimmed, true) {
		add(a)
	}
	fBrands := f.brands()
	for _, t := range terms {
		if tokensMatchAny(fBrands, t) {
			return true
		}
	}
	if !search.IsTierABrand(trimmed) {
		itemBrands := f.tierCItemBrandStrings()
		for _, t := range terms {
			isLiteral := strings.ToLower(canon.ToHalfwidthASCII(t)) == rawLow
			if (isLiteral || !search.IsAmbiguousShortASCIIAlias(t)) && phraseMatchesAny(itemBrands, t) {
				return true
			}
		}
	}
	return false
}

func sanitizePublishedAt(pub *contracts.Instant, obs *time.Time) (time.Time, bool) {
	var pubPtr *time.Time
	if pub != nil && !pub.Value.IsZero() {
		t := pub.Value
		pubPtr = &t
	}
	return search.SanitizePublishedAt(pubPtr, obs)
}

func (f publicFactFields) effectivePublishedAtWithProvenance() (time.Time, string, bool, bool) {
	obsRef := f.ObservedAt
	var firstObsPtr *time.Time
	if f.NoticeTemporal != nil {
		if fo, hasFirst := f.NoticeTemporal.FirstObservedAt.Get(); hasFirst && !fo.IsZero() {
			t := fo.UTC()
			firstObsPtr = &t
		}
	}
	if obsRef == nil || obsRef.IsZero() {
		obsRef = firstObsPtr
	}
	var pubPtr *time.Time
	if f.PublishedAt != nil && !f.PublishedAt.Value.IsZero() {
		t := f.PublishedAt.Value
		pubPtr = &t
	}
	if sanitized, ok := search.SanitizePublishedAt(pubPtr, obsRef); ok {
		src := f.PublishedAtSource
		if src != search.PublishedAtSourcePortalList && f.NoticeTemporal != nil &&
			f.NoticeTemporal.PublishedAtSource == dataapi.FactNoticeTemporalPublishedAtSourcePortalList {
			src = search.PublishedAtSourcePortalList
		}
		resolved := search.NormalizePublishedAtSource(src)
		return sanitized, resolved, resolved == search.PublishedAtSourceObservedFallback, true
	}
	if f.NoticeTemporal != nil {
		if ntPub, hasNtPub := f.NoticeTemporal.PublishedAt.Get(); hasNtPub {
			if sanitized, ok := search.SanitizePublishedAt(&ntPub, obsRef); ok {
				src := search.NormalizePublishedAtSource(string(f.NoticeTemporal.PublishedAtSource))
				est := f.NoticeTemporal.PublishedAtEstimated || src == search.PublishedAtSourceObservedFallback
				return sanitized, src, est, true
			}
		}
	}
	fallbackObs := obsRef
	if firstObsPtr != nil && (obsRef == nil || obsRef.IsZero() || !firstObsPtr.After(obsRef.UTC())) {
		fallbackObs = firstObsPtr
	}
	eff, source, estimated, _, _ := search.ResolveEffectivePublishedAt(nil, "", fallbackObs)
	if eff.IsZero() {
		return time.Time{}, "", false, false
	}
	return eff, source, estimated, true
}

func projectStageRank(stage string) int {
	switch strings.TrimSpace(stage) {
	case "intent":
		return 1
	case "announced":
		return 2
	case "amended":
		return 3
	case "candidate_published":
		return 4
	case "awarded", "terminated", "failed":
		return 5
	case "contracted":
		return 6
	case "partially_accepted", "acceptance_failed", "accepted":
		return 7
	default:
		return 0
	}
}

func (f publicFactFields) baseProjectStage() string {
	if f.ProjectLink != nil && f.ProjectLink.Stage != "" {
		if f.NoticeType == "award" &&
			(f.ProjectLink.Stage == "announced" || f.ProjectLink.Stage == "amended" || f.ProjectLink.Stage == "candidate_published") {
			return "awarded"
		}
		return f.ProjectLink.Stage
	}
	switch string(f.NoticeType) {
	case "acceptance":
		if f.Acceptance != nil {
			switch strings.TrimSpace(f.Acceptance.Result) {
			case "failed":
				return "acceptance_failed"
			case "partial":
				return "partially_accepted"
			}
		}
		return "accepted"
	case "contract":
		return "contracted"
	case "award":
		return "awarded"
	case "termination":
		return "terminated"
	case "failure":
		return "failed"
	case "candidate":
		return "candidate_published"
	case "framework":
		return "announced"
	case "amendment", "clarification":
		if f.NoticeType == "amendment" && resultAmendTitleRe.MatchString(f.Title.Value) {
			return "awarded"
		}
		return "amended"
	case "tender", "prequalification", "inquiry", "consultation", "negotiation", "single_source", "price_limit":
		return "announced"
	case "intent", "plan", "supplier_enrollment":
		return "intent"
	default:
		return ""
	}
}

func (f publicFactFields) effectiveProjectStage() string {
	stage := f.baseProjectStage()
	if f.NoticeCluster != nil && projectStageRank(f.NoticeCluster.ClusterStage) > projectStageRank(stage) {
		if f.ProjectLink != nil && strings.TrimSpace(f.ProjectLink.Stage) != "" &&
			(stage == "announced" || stage == "amended" || stage == "candidate_published") {
			cs := strings.TrimSpace(f.NoticeCluster.ClusterStage)
			if cs == "contracted" || cs == "accepted" || cs == "partially_accepted" || cs == "acceptance_failed" {
				return cs
			}
			return stage
		}
		return f.NoticeCluster.ClusterStage
	}
	return stage
}

func (f publicFactFields) effectivePublishedAt() (time.Time, bool) {
	eff, _, _, ok := f.effectivePublishedAtWithProvenance()
	return eff, ok
}
