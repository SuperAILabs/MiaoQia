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
	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
	"sort"
)

type publicSearchAuthority struct {
	reader    dataread.Reader
	discovery map[string]bool
}

var (
	_ searchapi.PublicAuthority           = publicSearchAuthority{}
	_ searchapi.PublicSourceScopeProvider = publicSearchAuthority{}
)
var publicDiscoverySource = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,95}$`)

func (a publicSearchAuthority) AllowedPublicSources(ctx context.Context) ([]string, error) {
	if !publicSearchScope(ctx) {
		return nil, searchapi.ErrPublicDenied
	}
	if a.reader == nil || a.discovery == nil {
		return nil, searchapi.ErrPublicUnavailable
	}
	sources := make([]string, 0, len(a.discovery))
	for tag, ok := range a.discovery {
		if ok && strings.HasPrefix(tag, "public:") {
			sources = append(sources, strings.TrimPrefix(tag, "public:"))
		}
	}
	sort.Strings(sources)
	return sources, nil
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
	if !publicSearchScope(ctx) {
		return searchapi.PublicSearchAuthBatch{}, searchapi.ErrPublicDenied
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
			allowedSources, _ := a.AllowedPublicSources(ctx)
			const maxBatch = 64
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
						} else if len(items) == 0 || items[0].ID != s.ref.ID || items[0].Version != s.ver {
							rightsDeniedOrStale.Store(true)
						} else {
							hits[s.idx] = func() searchapi.PublicHit {
								fields, err := publicDiscoveryFields(items[0])
								if err != nil {
									cancel(err)
									return searchapi.PublicHit{}
								}
								if link, ok := links[s.ref.ID]; ok {
									fields.ProjectLink = &link
								}
								if nt, ok := temporals[s.ref.ID]; ok {
									fields.NoticeTemporal = &nt
								}
								if nc, ok := clusters[s.ref.ID]; ok {
									fields.NoticeCluster = &nc
								}
								if !fields.isAuthorizedForPublicSearch(s.ref, a.discovery) {
									rightsDeniedOrStale.Store(true)
									return searchapi.PublicHit{}
								}
								if fields.matchesQueryFilters(query, s.ref) {
									return buildNoticeHitForQuery(s.ref, &fields, query)
								}
								return searchapi.PublicHit{}
							}()
						}
						continue
					}
					seenVer[s.ref.ID] = s.ver
					batchReq = append(batchReq, dataapi.FactBatchItem{FactID: s.ref.ID, Version: s.ver})
				}
				items, links, temporals, clusters, err := fetchBatchFactsSplit(work, batchReader, batchReq, allowedSources)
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
						if !found || fact.Version != s.ver {
							rightsDeniedOrStale.Store(true)
							continue
						}
						fields, err := publicDiscoveryFields(fact)
						if err != nil {
							cancel(err)
							return
						}
						if link, ok := linksByID[s.ref.ID]; ok {
							fields.ProjectLink = &link
						}
						if nt, ok := temporalsByID[s.ref.ID]; ok {
							fields.NoticeTemporal = &nt
						}
						if nc, ok := clustersByID[s.ref.ID]; ok {
							fields.NoticeCluster = &nc
						}
						if !fields.isAuthorizedForPublicSearch(s.ref, a.discovery) {
							rightsDeniedOrStale.Store(true)
							continue
						}
						if fields.matchesQueryFilters(query, s.ref) {
							factResults[i] = buildNoticeHitForQuery(s.ref, &fields, query)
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
	if len(items) > 1 && isTooLarge {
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
	Code string `json:"code"`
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

	cachedRegionOK   bool
	cachedRegionVal  string
	cachedProcCatOK  bool
	cachedProcCatVal string
	cachedWinnersOK  bool
	cachedWinNames   []string
	cachedWinUSCCs   []string
	cachedCatsOK     bool
	cachedCatsVal    []string
	cachedBrandsOK   bool
	cachedBrandsVal  []string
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

func isSixDigits(s string) bool {
	if len(s) != 6 {
		return false
	}
	for i := 0; i < 6; i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func effectiveRegionCodeFromRaw(raw string, rightsTags []string) string {
	return canon.EffectiveRegionCode(raw, "", rightsTags)
}

func (f *publicFactFields) effectiveRegionCode() string {
	if f.cachedRegionOK {
		return f.cachedRegionVal
	}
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
	f.cachedRegionVal = canon.EffectiveRegionCodeWithHints(f.Region.Code, "", f.RightsTags, hints)
	f.cachedRegionOK = true
	return f.cachedRegionVal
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
	emallSmallOrderRe          = regexp.MustCompile(`网上超市|电子卖场|政采云超市|徽采云|竞价超市|定点直购`)
	unitRatePrefixRe           = regexp.MustCompile(`(?:(?:综合单价|固定单价|控制单价|单价|费率|下浮率|折扣率|优惠率|让利率|报价率|取费率|收费率|得分|评标得分)\s*[：:]|(?:单价|下浮|折扣|优惠)\s*[0-9])`)
	explicitTotalPriceLabelRe  = regexp.MustCompile(`(?:总价|合计|总报价|中标总价|成交总价)\s*[：:]`)
	junkLotNamePrefixRe        = regexp.MustCompile(`^[□■☑✓√¨£￡]`)
	junkLotNameClauseRe        = regexp.MustCompile(`^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)`)
	subprojectCodeRe           = regexp.MustCompile(`(?:^|[-_/])(XM[0-9]{1,6})(?:$|[-_/])`)
	alphanumLotCodeRe          = regexp.MustCompile(`(?:^|[^A-Za-z0-9])([A-Z]{2,8}(?:-[A-Z0-9]{1,8}){1,3}-?(?:SG|TJ|JL|BD|JD|LM|QL|SD|FZ|JA|ZB|GC)[0-9]{1,3}[A-Z]?|(?:SG|TJ|JL|BD|JD|LM|QL|SD)-?[0-9]{1,3}[A-Z]?)(?:$|[^A-Za-z0-9])`)
	lotSegPat1Re               = regexp.MustCompile(`第\s*([一二三四五六七八九十0-9]+)\s*(?:标段|标包|分包|包件|标项|包)`)
	lotSegPat2Re               = regexp.MustCompile(`(?:^|[^总承打包A-Za-z0-9])(?:标段|标包|分包|包件|标项|包)\s*([0-9A-Za-z一二三四五六七八九十]+)`)
	lotSegPat3Re               = regexp.MustCompile(`[（(]\s*([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:标段?|包)\s*[）)]`)
	lotSegPat4Re               = regexp.MustCompile(`(?:^|[^一二三四五六七八九十0-9A-Za-z总承打_-])([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:标段|标包|包)`)
	lotPhaseRe                 = regexp.MustCompile(`(?:第\s*)?([一二三四五六七八九十0-9]+)期`)
	subLotExplicitTitleRe      = regexp.MustCompile(`第.{1,4}[标包段]|(?:标段|分包|标包)[一二三四五六七八九十0-9A-Za-z]+|[一二三四五六七八九十0-9]+标段`)
	unitRateInlineRe           = regexp.MustCompile(`(?i)(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\p{Han}])`)
	totalInvestRawRe           = regexp.MustCompile(`总投资|概算总投资`)
	constructionAgencyRe       = regexp.MustCompile(`建设工程(?:咨询|项目管理|管理|监理|招标代理|代理|有限公司|有限责任公司|集团|公司|事务所|中心)`)
	designInstituteRe          = regexp.MustCompile(`(?:检验检测|检测|综合服务|事务服务|便民服务|政务服务|管理服务|技术服务|保障服务|卫生服务|服务)中心|设计(?:研究)?院|(?:[一-龥]{0,10})?工程(?:大学|学院|职业技术(?:大学|学院)|职业学院|技术学院|技术大学|系|研究院|研究所|中心|技术研究中心|实验室)|(?:EPC|EPCO|工程|施工)总承包项目部`)
	explicitGoodsPurchaseRe    = regexp.MustCompile(`设备采购|仪器采购|货物采购|物资采购|硬件采购|服务器采购|电脑采购|终端采购|家具采购|车辆采购|耗材采购|药品采购|食材采购|设备更新|设备购置|仪器购置|软件采购|信息系统采购|监控系统采购|视频监管系统采购`)
	pureEngServiceTitleRe      = regexp.MustCompile(`(?i)监理|造价咨询|全过程(?:工程)?咨询|工程咨询|工程造价|造价审核|造价服务|全过程造价|结算审核|决算审核|预算评审|预算编制|工程量清单编制|工程勘察|地质勘察|岩土勘察|岩土工程勘察|水文勘察|勘察设计|勘察[、及与和]设计|勘察(?:招标|采购|项目|标段|标包|合同|服务|比选|结果|中标|候选人|公示|公告|$)|勘测(?:服务|项目)|物探|管线探测|航测|方案设计|初步设计|施工图设计|施工图审查|图审|工程设计|施工图及相关专项设计|专项设计|可行性报告编制|工程检测|试验检测|质量检测|第三方检测|桩基检测|基坑监测|变形监测|安全监测|交工检测|竣工检测|消防检测|防雷检测|环境监测|监测服务|检测服务|检测项目|检验检测|见证取样|无损检测|实体检测|地基基础检测|钢结构检测|沉降观测|消防维保|消防设施(?:维保|检测|维护)|维保检测|安全评估|风险评估|稳定性评估|抗震鉴定|安全鉴定|检测评估|检测鉴定|检测(?:服务|项目|招标|采购|标段|标包|机构|合同)|工程测绘|测绘服务|地形测绘|竣工测绘|不动产测绘|可行性研究|可研|招标代理|项目管理(?:服务)?|代建(?:服务|项目)?|跟踪审计|第三方评估|后评价|咨询服务|前期咨询|环境影响评价|环评|环境保护技术服务|水土保持(?:监测|方案)|安全评价|评估咨询|项目评估|防洪评价|交通影响评价|规划编制|专项规划|运行维护|运维服务|系统运维|信息化运维|网络运维|机房运维|设备运维|数据中心运维|安全运维|云运维|IT运维|技术运维|代维(?:服务)?|综合代维|代维|年度运维|驻场运维|运维保障|运维外包|无人机运维|运维(?:服务|项目|招标|采购|标段|标包|合同)|(?:网络|线路|通信|光缆|基站|设备|系统|平台|机房|站点|监控|安防|弱电|电力|空调|电梯|暖通|水务|污水|排水)(?:维护|运维|维保|代维)|维修维护|综合维护|维护服务|维护项目|(?:机电|公路|道路|桥梁|隧道|绿化|市政|河道|航道|园林|照明|路灯|交通|设施|管网|日常)(?:养护|管养|维护|维保)|养护服务|养护项目|维保(?:服务|项目|招标|采购|合同)?|软件开发|定制开发|系统开发|应用开发|平台开发|研发服务|技术开发|信息系统建设|信息化建设|数据平台建设|数字孪生|人工智能平台|大模型(?:建设|服务)?|云算力(?:服务|租赁)?|算力服务|算力租赁|云服务|云资源(?:租赁|服务)?|系统集成(?:服务)?|集成服务|信息系统集成|等保测评|密码测评|密评|信息安全服务|网络安全服务|继续教育|业务培训|培训服务|培训项目|宣传服务|宣传片|媒体宣传|广告宣传|文艺汇演|演出服务|晚会|校车|班车|通勤车|接送服务|车辆租赁|物业管理|物业服务|保安服务|安保服务|保洁服务|法律顾问|法律服务|财务审计|会计师事务所|体检服务|健康体检|设计服务|设计咨询|项目设计|(?:工程|项目|标段|一期|二期|三期)[）)]?\s*设计(?:[/／、，,\s（(]|招标|采购|中标|成交|结果|候选人|合同|比选|竞争性|公开|邀请|询价|服务|标段|标包|$)|(?:规划|建筑|景观|园林|室内|装饰|装修|市政|水利|电力|照明|幕墙|暖通|机电|深化|概念|总体|详细|优化|改造|修缮|改扩建|勘测|道路|公路|桥梁|隧道|管网|排水|给排水|房建|土建|工艺|消防|弱电|智能化|结构|展陈|人防|装配式)设计|设计(?:招标|采购|标段|标包|项目|合同)|[（(]设计[）)]|化粪池(?:清掏|清理|抽粪|吸污|疏通|运维|运营|维护|管护|维修|服务)?|清掏|抽粪|吸污|清淤疏通|管网疏通|管道疏通|管网(?:清淤|运维|管护|养护|维护)|设施(?:运维|管护|养护|运营)|(?:污水|排水|环卫|公厕|农村改厕).{0,8}(?:清掏|运维|运营|管护|养护|维护|托管)|日常(?:运维|维护|管护|养护|保洁)|物业化管理|平台运维|运维项目|运营维护|维保项目|维保服务`)
	packagedSoftwareGoodsRe    = regexp.MustCompile(`(?i)(?:WPS|OFD|办公软件|正版软件|版式软件|操作系统|数据库软件|杀毒软件|防病毒软件|安全软件|工具软件|通用软件|商业软件|CAD软件|软件许可|软件授权|正版化|信创数据库|国产数据库|Adobe|Microsoft|Windows|Office|SQL\s*Server|Oracle|VMware|AutoCAD|MATLAB|SPSS|SAS|Ansys|SolidWorks|CATIA|ArcGIS|Photoshop|中望CAD|浩辰CAD|达梦数据库|人大金仓|南大通用|高斯数据库|麒麟(?:操作系统|软件)|统信(?:UOS|操作系统|软件)|中间件|虚拟化软件|备份软件|终端安全软件|正版(?:办公|系统|工具|杀毒)?软件|软件(?:使用权|订阅|License|授权许可)|数据库(?:采购|授权|许可))`)
	customSoftwareDevRe        = regexp.MustCompile(`开发|定制|运维|维保|升级改造|对接开发|系统建设|运行维护|技术服务|咨询服务|整合项目|系统整合|云算力(?:服务|租赁)?|算力服务|算力租赁|系统集成(?:服务)?|集成服务|信息系统集成|云资源(?:租赁|服务)`)
	worksConstructionExempt    = regexp.MustCompile(`施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|施工及监理|施工、监理|设计施工|设计[及、与+]施工(?:$|[^图])|勘察设计施工|采购施工`)
	epcTailServiceRe           = regexp.MustCompile(`(?:EPC|EPCO|工程总承包|施工总承包|施工招标|施工标段|建筑安装|设计施工)[^。]{0,64}(?:监理|全过程(?:工程)?咨询|工程咨询|造价咨询|招标代理|代理|工程检测|试验检测|质量检测|第三方检测|基坑监测|变形监测|监测|测绘|图审|施工图审查|项目管理|代建|造价审核|结算审核|跟踪审计|审计|运营维护|运维|维保|维护|养护|安全评估|评估|鉴定|勘察|设计|环评|水保)`)
	epcTailDisqualifyAfterRe   = regexp.MustCompile(`^(?:总承包|施工)`)
	pureMaterialGoodsProcRe    = regexp.MustCompile(`(?:材料|物资|设备|货物|块石|砂石|石料|碎石|混凝土|水泥|钢筋|钢材|管材|电缆|沥青|构件|管片|商品混凝土|苗木|管件|建材|钢结构构件|预制构件|机电设备|消防设备|照明灯具).{0,12}(?:框架)?(?:采购|招标|供应|供货)`)
	worksMaterialExemptRe      = regexp.MustCompile(`施工|安装工程|总承包|EPC|EPCO|劳务分包|土建|房建|装修|修缮|改造工程|维修工程|零星工程|绿化工程|拆除工程|含[^）)]{0,8}(?:设备|材料|物资)`)
	civilWorksSafeguardRe      = regexp.MustCompile(`施工|工程总承包|施工总承包|EPC|EPCO|土建|房建|建筑工程|改扩建|迁建|机电工程|安装工程|机房建设|装修|修缮|管网|道路|桥梁|隧道|水利`)
	jointWorksSupRe            = regexp.MustCompile(`施工[及、与]监理`)
	resultAmendTitleRe         = regexp.MustCompile(`(?:中标|成交|采购)结果(?:变更|更正)公告|中标变更公告`)
	lot1OrUnitRawRe            = regexp.MustCompile(`^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价`)
	multiLotLeadStripRe        = regexp.MustCompile(`^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?(?:人民币|RMB|约)?\s*`)
	multiLotMarkerRe           = regexp.MustCompile(`(?:第\s*(?:[一二三四五六七八九十百]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:[一二三四五六七八九十]+|[0-9]{1,2})\s*(?:标段|分包|标包|包件|标项|包)|(?:标段|分包|标包|包件|标项|包)\s*(?:[一二三四五六七八九十]+|[A-Za-z]+[0-9]{0,2}|[0-9]{1,2}))`)
	multiLotAmountRe           = regexp.MustCompile(`(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\s*\.\s*[0-9]+)?)\s*(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))`)
	multiLotUnitRateAfterRe    = regexp.MustCompile(`(?i)^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)`)
	worksInferTitleRe          = regexp.MustCompile(`施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|施工工程|设计[及、与+]施工(?:$|[^图])|建筑安装|土建工程|房建工程|市政工程|道路工程|桥梁工程|水利工程|改扩建工程|新建工程|建设工程|改造工程|修缮工程|加固工程|装修工程|装饰装修|管网工程|高标准农田建设|工程施工|(?:运动场|操场|体育馆|教学楼|办公楼|宿舍楼|厂房|仓库|基础设施)建设|提升工程|治理工程|整治工程|修复工程|除险加固|雨污分流|生态修复|基坑支护|土石方工程|绿化工程|景观工程|照明工程|消防工程|机电工程|安装工程|排水工程|给排水工程|供水工程|污水处理工程|防洪工程|电力工程|变电工程|输变电工程|暖通工程|弱电工程|智能化工程|幕墙工程|钢结构工程|桩基工程|农田建设|老旧小区|配套基础设施|基础设施改造|基础设施升级|拆迁重建|(?:用房|房屋|建筑|屋面|外墙|道路|桥梁|管网|校舍|教学楼|办公楼|宿舍楼|食堂)维修|维修改造|局部更新改造|无障碍设施(?:提升|改造)|装修改造|智能化改造|保护提升|改造提升|压缩中转站|和美乡村|周转房改造|公寓改造|燃气管网|室外配套工程|零星工程|改造更新工程|施工总价承包|提升改造|配套提升|美化工程|实验室改造|项目施工|扩容工程|完善工程|水毁修复|配套工程|水泵房采购安装|排污口整治|配电深化工程|菜田建设|保障性租赁住房|预舾装工场`)
	servicesInferTitleRe       = regexp.MustCompile(`(?i)物业管理|物业服务|保安服务|安保服务|保洁服务|环卫保洁|运维服务|运行维护|维保服务|维护服务|软件开发|信息化运维|无人机运维|技术服务|咨询服务|审计服务|法律服务|检测服务|检验服务|评估服务|培训服务|租赁服务|车辆租赁|运输服务|物流服务|配送服务|代理服务|服务采购|服务项目|运维项目|系统运维|信息系统|管理系统|质控平台|管理平台|服务平台|云服务平台|视频会议系统|升级改造|适配改造|对接开发|系统开发|系统建设|功能扩展|软件采购|数据中心|整合项目|系统整合|智慧校园|智慧医院|智慧政务|智慧城市|智慧园区|智慧交通|数字化转型|数字化建设|大数据平台|数据平台|云平台|AI平台|人工智能|大模型|智能体|系统集成|集成服务|信息系统集成|网络安全|信息安全|等保|等级保护|密评|信创改造|国产化替代|国产化改造|OA系统|ERP|HIS|PACS|LIS|EMR|电子病历|互联网医院|网站建设|门户建设|专线|宽带接入|数据治理|云算力|算力租赁|云主机|云存储|云资源|政府采购服务|经办服务|保险服务|餐饮服务|食堂服务|清运服务|清扫服务|垃圾清运|卫生保洁|绿化养护|管养服务|养护服务|运营服务|托管服务|外包服务|金融服务|印刷服务|广告服务|会议服务|会务服务|翻译服务|安保|保安|物业|保洁|溯源项目|监测项目|监测服务|代建服务|评估及训练|第三方服务|技术支持服务|维保|维修保养|决算审核|财务决算|审计项目|专项审计|造价审核|预算评审|服务系统|服务门户|资源配置建设|能力建设|土地承包|洗涤服务|布类洗涤|管护项目|管护服务|绿化管护|行道树管护|运行服务|污染溯源|信息化建设|照护服务|养护管理|中转运营|运营项目|变更调查|调查项目|水生态调查|调查与评估|增殖放流|培育项目|服务外包|辅助服务|定点会议场所|会议场所|第三方检测|研究项目|平台服务|管理服务|后勤服务|服务保障|道路养护|养护项目|风险普查|数据更新|系统升级|划界复核|复核项目|可行性报告|报告编制|安全鉴定|抗震鉴定|辅警服务|交通辅警|广告投放|运输外包|委办运输|作业服务|环卫作业|链路租赁|电子期刊数据库|期刊数据库|设备维护|安全秩序管理`)
	goodsInferTitleRe          = regexp.MustCompile(`(?i)医疗设备|医疗器械|医用设备|设备采购|仪器采购|物资采购|货物采购|材料采购|家具采购|图书采购|教材采购|车辆采购|公务用车|食材采购|粮油采购|耗材采购|药品采购|办公用品|办公设备|计算机采购|服务器采购|空调采购|电梯采购|彩超|磁共振|核磁|呼吸机|监护仪|分析仪|内窥镜|PCR仪|荧光定量PCR|病房基础设备|耳鼻喉科设备|口腔设备|检验设备|监护设备|消毒供应|内镜系统|骨科设备|康复类?设备|正电子发射|PET-?CT|测试仪|测定仪|衍射仪|显微镜|切片机|测序仪|质谱仪|色谱仪|光谱仪|试验机|实验设备|科研设备|教学设备|仪器设备|成像设备|影像设备|服务器|超融合|交换机|路由器|负载均衡|存储设备|算力设备|智算设备|集群设备|超节点|信创终端|信创电脑|安全设备|密码机|堡垒机|拼接屏|监控设备|摄像机|门禁设备|机柜|UPS|视频会议设备|防火墙|空调机组|制冷机组|灭火器|冰箱|冷柜|电梯|钢丝绳|阀门|导轨|EDA工具|训练系统|测量系统|测试系统|地胶|健身器材|换笼柜|生物安全柜|器具|信号源|肥料|相机|蓄水罐|水罐|无人机|食材|奶粉|零食|办公家具|教学家具|网络设备|安防设备|消防设备|专用设备|通用设备|空调|电脑|计算机|打印机|投影仪|一体机|显示屏|LED屏|大屏|车辆|救护车|消防车|环卫车|清洗车|垃圾车|乘用车|客车|货车|图书|教材|被装|服装|校服|家具|厨具|厨房设备|净水设备|照明灯具|灯具|电缆|管材|管道|变压器|配电柜|开关柜|水泵|风机|锅炉|制冷设备|发电设备|充电桩|设施设备|声光电设备|食品设备|设备更新|含设备|设备一批|一批设备|记录仪|刺激仪|复苏机|灭菌器|玩教具|教具|慰问品|面粉|米面|食用油|粮油|接触线|部件|器材|仪器|质谱|医疗耗材|检测试剂|试剂|腹腔镜|宫腔镜|X射线|胃镜|肠镜|执法装备|救援装备|特种装备|号牌|慰问项目|会员福利|职工福利|奖牌|奖杯|奖状|牵引车|直放站设备|健身驿站|数控车削中心|政府采购货物|取证终端|米、面、油|试验装置|潜标系统|救生类?器材|生日蛋糕|块石|石料|碎石|材料框架采购|物资框架采购`)
	goodsExcludeRe             = regexp.MustCompile(`施工|工程|维保|维修|保养|维护|运维|运营|服务|监理|设计|咨询|检测|代理|租赁`)
	smallFacilityTitleRe       = regexp.MustCompile(`学校|中学|小学|幼儿园|运动场|操场|村|社区|厕所|公厕|路灯|食堂|宿舍`)
	majorInfraExemptRe         = regexp.MustCompile(`城中村|片区|高速|铁路|地铁|轨道交通|机场|港口|跨海|特大桥|核电|电站|水库|产业园|城市更新|EPC总承包|工程总承包`)
	oemAuthReqPosRe            = regexp.MustCompile(`(?:原厂|制造商|生产厂家|生产厂商|生产企业|品牌|产品|代理商|经销|总代理|厂商)\s*(?:项目)?(?:专项)?(?:授权|售后服务承诺)|授权书|授权函|售后服务承诺函`)
	oemAuthReqNegRe            = regexp.MustCompile(`无需提供|不要求提供|不得要求提供|不须提供|无需原厂授权`)
	minValidPublishedAt        = time.Date(2010, 1, 1, 0, 0, 0, 0, time.UTC)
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
	if m := spacedMoneyRe.FindStringSubmatch(cleaned); len(m) == 3 {
		numRaw, unit = m[1], m[2]
	} else if m := spacedCurrencySymbolRe.FindStringSubmatch(cleaned); len(m) == 2 {
		numRaw, unit = m[1], "元"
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
	hasExplicitTotal := explicitTotalPriceLabelRe.MatchString(m.Raw)
	if (unitRatePrefixRe.MatchString(m.Raw) && !hasExplicitTotal) || (!hasExplicitTotal && unitRateInlineRe.MatchString(m.Raw)) {
		return nil, false
	}
	if r.Cmp(minWanyuanTypoCNYRat) >= 0 && strings.Contains(m.Raw, "万元") && wanyuanTypoPattern.MatchString(m.Raw) {
		return nil, false
	}
	return r, true
}

func isPureAncillaryTitle(title string) bool {
	stripped := designInstituteRe.ReplaceAllString(canon.StripAgencyAboutPrefix(title), "")
	stripped = strings.ReplaceAll(stripped, "检验检测设备", "设备")
	stripped = strings.ReplaceAll(stripped, "检验检测仪器", "仪器")
	epcTailSvc := false
	if loc := epcTailServiceRe.FindStringIndex(stripped); loc != nil {
		epcTailSvc = !epcTailDisqualifyAfterRe.MatchString(stripped[loc[1]:]) && !jointWorksSupRe.MatchString(stripped)
	}
	return pureEngServiceTitleRe.MatchString(stripped) && (!worksConstructionExempt.MatchString(stripped) || epcTailSvc)
}

func (f publicFactFields) isBudgetMismatchTinyAmountRat(r *big.Rat) bool {
	if r == nil || r.Cmp(tenThousandCNYRat) >= 0 {
		return false
	}
	if b, ok := f.deriveLotSumRat(f.Budget, true, func(l publicLotFields) *publicMoneyField { return l.Budget }); ok && b.Cmp(millionCNYRat) >= 0 {
		return true
	}
	if mp, ok := f.deriveLotSumRat(f.MaxPrice, true, func(l publicLotFields) *publicMoneyField { return l.MaxPrice }); ok && mp.Cmp(millionCNYRat) >= 0 {
		return true
	}
	return false
}

func isImplausibleServiceBudgetRat(r *big.Rat, title string, maxPrice *big.Rat) bool {
	if r == nil || r.Cmp(serviceBudgetOutlierRat) < 0 {
		return false
	}
	if !isPureAncillaryTitle(title) {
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

func (f publicFactFields) deriveAwardCNY() (float64, bool) {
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

func normalizeOrgText(raw string) string {
	return canon.CleanOrgName(raw)
}

func isJunkOrgName(raw string) bool {
	return canon.IsJunkOrg(raw)
}

func safeOrgName(org *publicOrgField) string {
	if org == nil {
		return ""
	}
	return canon.CleanOrgName(org.NameRaw)
}

func appendSplitOrgNames(dst []string, raw string) []string {
	return append(dst, canon.SplitConsortiumOrgs(raw)...)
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

func (f publicFactFields) deriveLotSumRat(top *publicMoneyField, allowMultiLot bool, lotGetter func(publicLotFields) *publicMoneyField) (*big.Rat, bool) {
	if top != nil {
		return parseCNYRatForField(top, allowMultiLot)
	}
	if len(f.Lots) == 0 {
		return nil, false
	}
	total := new(big.Rat)
	for _, lot := range f.Lots {
		r, ok := parseCNYRatForField(lotGetter(lot), allowMultiLot)
		if !ok {
			return nil, false
		}
		total.Add(total, r)
	}
	return total, true
}

func (f publicFactFields) deriveLotSumCNY(top *publicMoneyField, lotGetter func(publicLotFields) *publicMoneyField) (float64, bool) {
	total, ok := f.deriveLotSumRat(top, false, lotGetter)
	if !ok {
		return 0, false
	}
	return quantizeCNYRat(total)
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

func (f publicFactFields) deriveBudgetCNY() (float64, bool) {
	b, ok := f.deriveLotSumRat(f.Budget, true, func(l publicLotFields) *publicMoneyField { return l.Budget })
	if !ok || b.Cmp(thousandCNYRat) < 0 {
		return 0, false
	}
	pureAncillary := isPureAncillaryTitle(f.Title.Value)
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
	mp, hasMP := f.deriveLotSumRat(f.MaxPrice, true, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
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

func (f publicFactFields) deriveMaxPriceCNY() (float64, bool) {
	mpRat, ok := f.deriveLotSumRat(f.MaxPrice, true, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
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

func (f publicFactFields) deriveEffectiveAmountCNY() (float64, bool) {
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

var goodsSubjectCategories = map[string]bool{
	"medical_equipment":    true,
	"medical_consumables":  true,
	"industrial_equipment": true,
	"building_materials":   true,
	"office_supplies":      true,
	"food_catering":        true,
	"vehicles_fuel":        true,
}

func cleanWorkTitle(title string) (string, string) {
	strippedCore := canon.StripAgencyAboutPrefix(title)
	strippedWork := strings.ReplaceAll(strippedCore, "检验检测设备", "设备")
	strippedWork = strings.ReplaceAll(strippedWork, "检验检测仪器", "仪器")
	strippedWork = designInstituteRe.ReplaceAllString(strippedWork, "")
	if strippedWork == "" {
		strippedWork = strippedCore
	}
	return strippedCore, strippedWork
}

func matchesWorksInferTitle(title string) bool {
	_, strippedWork := cleanWorkTitle(title)
	return worksInferTitleRe.MatchString(constructionAgencyRe.ReplaceAllString(strippedWork, ""))
}

func normalizeProcurementCategory(rawCat, title string, subjectCats []string) string {
	cat := strings.TrimSpace(rawCat)
	pureEngSvc := isPureAncillaryTitle(title)
	strippedCore, strippedWork := cleanWorkTitle(title)
	consultingOnlySvc := slices.Contains(subjectCats, "consulting_design") &&
		!civilWorksSafeguardRe.MatchString(strippedWork) &&
		(strippedCore == strings.TrimSpace(title) || canon.MatchesPositiveSubject("consulting_design", strippedWork))
	worksInfer := matchesWorksInferTitle(title)
	isPackagedSW := packagedSoftwareGoodsRe.MatchString(title) &&
		!customSoftwareDevRe.MatchString(title) &&
		!worksInfer
	isPureMaterialGoods := pureMaterialGoodsProcRe.MatchString(strippedWork) &&
		!worksConstructionExempt.MatchString(strippedWork) &&
		!worksMaterialExemptRe.MatchString(strippedWork)
	isExplicitGoodsNoCivil := explicitGoodsPurchaseRe.MatchString(strippedWork) &&
		!worksConstructionExempt.MatchString(strippedWork) &&
		!civilWorksSafeguardRe.MatchString(strippedWork) &&
		!customSoftwareDevRe.MatchString(strippedWork)
	if cat == "works" && (pureEngSvc || (consultingOnlySvc && !isPackagedSW)) {
		return "services"
	}
	if cat == "works" && (isPureMaterialGoods || isExplicitGoodsNoCivil) {
		return "goods"
	}
	if cat == "services" && isPackagedSW && !pureEngSvc {
		return "goods"
	}
	if cat == "goods" && pureEngSvc && !explicitGoodsPurchaseRe.MatchString(strippedWork) {
		return "services"
	}
	titleGoods := strings.ReplaceAll(title, "无服务器", "")
	if cat == "goods" && !pureEngSvc && !consultingOnlySvc && !isPackagedSW && !isPureMaterialGoods && worksInfer &&
		!explicitGoodsPurchaseRe.MatchString(strippedWork) && !goodsInferTitleRe.MatchString(titleGoods) {
		return "works"
	}
	if cat == "goods" || cat == "works" || cat == "services" {
		return cat
	}
	if pureEngSvc || (consultingOnlySvc && !isPackagedSW) {
		return "services"
	}
	if isPureMaterialGoods || isExplicitGoodsNoCivil {
		return "goods"
	}
	if worksInfer {
		return "works"
	}
	if isPackagedSW {
		return "goods"
	}
	cleanedExc := canon.StripAgencyAboutPrefix(title)
	cleanedExc = strings.ReplaceAll(cleanedExc, "服务器", "")
	cleanedExc = strings.ReplaceAll(cleanedExc, "检验检测设备", "设备")
	cleanedExc = strings.ReplaceAll(cleanedExc, "检验检测仪器", "仪器")
	titleExc := designInstituteRe.ReplaceAllString(cleanedExc, "")
	goodsExcluded := goodsExcludeRe.MatchString(titleExc)
	if goodsInferTitleRe.MatchString(titleGoods) && !goodsExcluded {
		return "goods"
	}
	if servicesInferTitleRe.MatchString(title) {
		return "services"
	}
	for _, sc := range subjectCats {
		if goodsSubjectCategories[sc] && !goodsExcluded {
			return "goods"
		}
	}
	return ""
}

func (f publicFactFields) effectiveMethod() string {
	if m := strings.TrimSpace(f.Method); m != "" {
		return m
	}
	if emallSmallOrderRe.MatchString(f.Title.Value) {
		return "e_mall"
	}
	return ""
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
		raw = distinct
	}
	f.cachedProcCatVal = normalizeProcurementCategory(raw, f.Title.Value, f.rawCategoryCodes())
	f.cachedProcCatOK = true
	return f.cachedProcCatVal
}

func (f publicFactFields) effectiveAuthorizationRequired() (bool, bool) {
	hasAny := false
	hasFalse := false
	for _, lot := range f.Lots {
		if lot.AuthorizationRequired != nil {
			hasAny = true
			if *lot.AuthorizationRequired {
				return true, true
			}
			hasFalse = true
		}
		for _, req := range lot.Requirements {
			if req.Kind == "authorization" {
				t := strings.TrimSpace(req.Text.Value)
				if t != "" && oemAuthReqPosRe.MatchString(t) && !oemAuthReqNegRe.MatchString(t) {
					return true, true
				}
			}
		}
	}
	if hasAny && hasFalse {
		return false, true
	}
	return false, false
}

func isPureGuardNotice(title string) bool {
	return canon.IsPureGuardNotice(title, "")
}

func isBlockedMedicalNotice(title string) bool {
	return canon.IsBlockedMedicalTitle(title, "")
}

func isBlockedOfficeSuppliesNotice(title string) bool {
	return canon.IsBlockedOfficeSuppliesTitle(title)
}

func (f publicFactFields) hasCategory(code string) bool {
	if !canon.IsCategoryAllowedForNotice(code, f.Title.Value, f.effectiveProcurementCategory()) {
		return false
	}
	for _, sc := range f.SubjectCategories {
		if strings.TrimSpace(sc.Category.Code) == code {
			return true
		}
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			for _, cat := range item.Categories {
				if strings.TrimSpace(cat.Code) == code {
					return true
				}
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					for _, cat := range aitem.Categories {
						if strings.TrimSpace(cat.Code) == code {
							return true
						}
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			for _, cat := range citem.Categories {
				if strings.TrimSpace(cat.Code) == code {
					return true
				}
			}
		}
	}
	return false
}

func (f publicFactFields) hasAnyCategory(codes []string) bool {
	for _, c := range codes {
		if f.hasCategory(c) {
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
	for _, lot := range f.Lots {
		var lotBest time.Time
		lotFound := false
		for _, ddl := range lot.Deadlines {
			if ddl.Type == kind && ddl.At != nil && !ddl.At.Value.IsZero() {
				if hasPublished && ddl.At.Value.Before(pubAt.Add(-ddlTolerance)) {
					continue
				}
				if !lotFound || ddl.At.Value.After(lotBest) {
					lotBest = ddl.At.Value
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
	if f.ProjectLink != nil && !isTerminalDeadlineNoticeType(string(f.NoticeType)) {
		switch kind {
		case "bid_submission":
			if ts, ok := f.ProjectLink.BidSubmissionAt.Get(); ok && !ts.IsZero() {
				if !found || f.ProjectLink.Stage == "amended" || ts.UTC().After(earliest) {
					return ts.UTC(), true
				}
			}
		case "doc_obtain_end":
			if ts, ok := f.ProjectLink.DocObtainEndAt.Get(); ok && !ts.IsZero() {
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

func (f publicFactFields) candidates() []string {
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

func normalizeBrand(raw string) string {
	return canon.NormalizeBrand(raw)
}

func isJunkBrand(raw string) bool {
	return canon.IsJunkBrand(raw, false)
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

var orgBrandKeywordSuffixes = []string{"医院", "大学", "学院", "局", "委", "办", "政府", "事务所", "代理", "咨询"}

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

func isOrgLikeBrandKeyword(kw string, orgs []string) bool {
	if kw == "" {
		return true
	}
	for _, o := range orgs {
		if kw == o || strings.Contains(o, kw) {
			return true
		}
	}
	for _, suf := range orgBrandKeywordSuffixes {
		if strings.HasSuffix(kw, suf) {
			return true
		}
	}
	return false
}

var branchOrgSuffixRe = regexp.MustCompile(`(公司|集团|院|所)(?:[（(]?[\p{Han}A-Za-z0-9]{1,10}[）)]?)?(?:分公司|办事处|营业部|代表处)$`)

func ownerBrandsExactOrBranch(org *publicOrgField, allowBranchStrip bool) []string {
	if org == nil {
		return nil
	}
	raw := strings.TrimSpace(org.NameRaw)
	if raw == "" {
		return nil
	}
	cands := []string{raw}
	if cleaned := strings.TrimSpace(canon.CleanOrgName(raw)); cleaned != "" && !slices.Contains(cands, cleaned) {
		cands = append(cands, cleaned)
	}
	if allowBranchStrip {
		for _, base := range append([]string(nil), cands...) {
			stripped := strings.TrimSpace(branchOrgSuffixRe.ReplaceAllString(base, "${1}"))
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

func (f *publicFactFields) brands() []string {
	if f.cachedBrandsOK {
		return f.cachedBrandsVal
	}
	var out []string
	var itemNames []string
	var itemModels []string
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
					}
					if aitem.Manufacturer != nil {
						if mfr := strings.TrimSpace(aitem.Manufacturer.NameRaw); mfr != "" {
							out = appendSplitBrands(out, mfr, isMedical)
						}
					}
					if n := strings.TrimSpace(aitem.Name.Value); n != "" {
						itemNames = append(itemNames, n)
					}
					if m := strings.TrimSpace(aitem.Model.Value); m != "" {
						itemModels = append(itemModels, m)
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			if b := strings.TrimSpace(citem.Brand.Value); b != "" {
				out = appendSplitBrands(out, b, isMedical)
			}
			if citem.Manufacturer != nil {
				if mfr := strings.TrimSpace(citem.Manufacturer.NameRaw); mfr != "" {
					out = appendSplitBrands(out, mfr, isMedical)
				}
			}
			if n := strings.TrimSpace(citem.Name.Value); n != "" {
				itemNames = append(itemNames, n)
			}
			if m := strings.TrimSpace(citem.Model.Value); m != "" {
				itemModels = append(itemModels, m)
			}
		}
	}
	for _, n := range itemNames {
		out = append(out, canon.ExtractBrandsFromText(n, true, isMedical)...)
	}
	for _, m := range itemModels {
		out = append(out, canon.ExtractBrandsFromText(m, true, isMedical)...)
	}
	out = append(out, ownerBrandsExactOrBranch(f.SingleSourceSupplier, true)...)
	if f.Contract != nil {
		out = append(out, ownerBrandsExactOrBranch(f.Contract.Supplier, false)...)
	}
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Stage == "award" && (br.IsWinner == nil || *br.IsWinner) {
				out = append(out, ownerBrandsExactOrBranch(br.Bidder, false)...)
			}
		}
		for _, w := range lot.Winners {
			if w.IsWinner == nil || *w.IsWinner {
				out = append(out, ownerBrandsExactOrBranch(w.Bidder, false)...)
			}
		}
	}
	// Wave 16C: search_keywords and decision_brief remain searchable via query.text and NEVER enter brands.
	deduped := uniqueCappedStrings(out, 32, 512)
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
			if t := strings.TrimSpace(req.Text.Value); t != "" && !canon.IsDisqualificationReasonText(t) {
				out = append(out, t)
			}
			if g := strings.TrimSpace(req.GradeRequired.Value); g != "" {
				out = append(out, g)
			}
		}
	}
	return out
}

var negatedSMEMarkers = []string{
	"非专门面向",
	"不属于专门面向",
	"不专门面向",
	"不是专门面向",
	"未专门面向",
	"非面向中小企业",
	"不面向中小企业",
	"不适用",
	"不宜专门面向",
	"不适宜专门面向",
	"是否专门面向中小企业：否",
	"是否专门面向中小企业:否",
	"专门面向中小企业：否",
	"专门面向中小企业:否",
	"是否专门面向中小企业采购：否",
	"是否专门面向中小企业采购:否",
	"专门面向中小企业采购：否",
	"专门面向中小企业采购:否",
	"是否专门面向中小企业采购项目：否",
	"是否专门面向中小企业采购项目:否",
}

var nonReservedSMEMarkers = []string{
	"预留采购份额或价格折扣",
	"或价格折扣",
	"价格评审优惠",
	"评审价格扣除",
	"享受价格扣除",
}

var (
	smeHasCheckedRe      = regexp.MustCompile(`[■☑✓√þ]|(?:^|[\s：:，,])R(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利)`)
	smeHasUncheckedRe    = regexp.MustCompile(`[□¨£￡]`)
	smeUncheckedClauseRe = regexp.MustCompile(`[□¨£￡]\s*[^■☑✓√þ□¨£￡。；;，,\n]+`)
	smeStandaloneRRe     = regexp.MustCompile(`(^|[\s：:，,])R((?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))`)
	smeSpaceRe           = regexp.MustCompile(`\s+`)
	smeTitleSuffixRe     = regexp.MustCompile(`(?:项目|公告|公示)[。；，,！!]*$`)
	smePolicyCueRe       = regexp.MustCompile(`专门面向|预留|价格扣除|价格评审|评审优惠|监狱企业|残疾人福利|政策|扶持|中小企业声明函`)
	smeReservedPosRe     = regexp.MustCompile(`专门面向|预留|仅限.{0,6}(?:中小|小微|小型|微型)|仅面向.{0,6}(?:中小|小微|小型|微型)`)
)

func cleanSMEPolicy(s string) string {
	cleaned := strings.TrimSpace(s)
	if cleaned == "" {
		return ""
	}
	if (strings.ContainsRune(cleaned, '□') || strings.ContainsRune(cleaned, '\uf06f')) && !smeHasCheckedRe.MatchString(cleaned) && !strings.ContainsRune(cleaned, '￡') {
		return ""
	}
	if smeHasCheckedRe.MatchString(cleaned) && smeHasUncheckedRe.MatchString(cleaned) {
		cleaned = smeUncheckedClauseRe.ReplaceAllString(cleaned, " ")
	}
	cleaned = strings.Map(func(r rune) rune {
		if strings.ContainsRune("￡£■□☑√✓●◆▪·þ¨▇", r) {
			return ' '
		}
		return r
	}, cleaned)
	cleaned = smeStandaloneRRe.ReplaceAllString(cleaned, "${1} ${2}")
	cleaned = strings.TrimLeft(cleaned, "R ")
	cleaned = smeSpaceRe.ReplaceAllString(cleaned, " ")
	cleaned = strings.ReplaceAll(cleaned, " ：", "：")
	cleaned = strings.ReplaceAll(cleaned, "： ", "：")
	cleaned = strings.ReplaceAll(cleaned, " 。", "。")
	return strings.TrimSpace(cleaned)
}

func isNegatedSMEPolicy(s string) bool {
	compact := strings.Join(strings.Fields(s), "")
	if compact == "" {
		return true
	}
	if smeTitleSuffixRe.MatchString(compact) && !smePolicyCueRe.MatchString(compact) {
		return true
	}
	for _, marker := range negatedSMEMarkers {
		if strings.Contains(compact, marker) {
			return true
		}
	}
	if !strings.Contains(compact, "专门面向") {
		for _, marker := range nonReservedSMEMarkers {
			if strings.Contains(compact, marker) {
				return true
			}
		}
	}
	return false
}

func (f publicFactFields) smePolicies() []string {
	var out []string
	for _, lot := range f.Lots {
		if lot.Conditions != nil {
			if s := cleanSMEPolicy(lot.Conditions.SMEPolicy.Value); s != "" && !isNegatedSMEPolicy(s) {
				out = append(out, s)
			}
		}
	}
	if f.Contract != nil && f.Contract.Conditions != nil {
		if s := cleanSMEPolicy(f.Contract.Conditions.SMEPolicy.Value); s != "" && !isNegatedSMEPolicy(s) {
			out = append(out, s)
		}
	}
	return out
}

func classifySMEReserved(raw string) (bool, bool) {
	cleaned := cleanSMEPolicy(raw)
	if cleaned == "" {
		return false, false
	}
	compact := strings.Join(strings.Fields(cleaned), "")
	if smeTitleSuffixRe.MatchString(compact) && !smePolicyCueRe.MatchString(compact) {
		return false, false
	}
	if isNegatedSMEPolicy(cleaned) {
		return false, true
	}
	if smeReservedPosRe.MatchString(compact) {
		return true, true
	}
	return false, false
}

func (f publicFactFields) smeReserved() (bool, bool) {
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

func (f publicFactFields) rawCategoryCodes() []string {
	var raw []string
	for _, sc := range f.SubjectCategories {
		if c := strings.TrimSpace(sc.Category.Code); c != "" {
			raw = append(raw, c)
		}
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			for _, cat := range item.Categories {
				if c := strings.TrimSpace(cat.Code); c != "" {
					raw = append(raw, c)
				}
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					for _, cat := range aitem.Categories {
						if c := strings.TrimSpace(cat.Code); c != "" {
							raw = append(raw, c)
						}
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			for _, cat := range citem.Categories {
				if c := strings.TrimSpace(cat.Code); c != "" {
					raw = append(raw, c)
				}
			}
		}
	}
	return canon.FilterBlockedCategories(raw, f.Title.Value)
}

func (f *publicFactFields) categoryCodes() []string {
	if f.cachedCatsOK {
		return f.cachedCatsVal
	}
	filtered := canon.FilterBlockedCategoriesWithProcCat(f.rawCategoryCodes(), f.Title.Value, f.effectiveProcurementCategory())
	f.cachedCatsVal = uniqueCappedStrings(filtered, 8, 128)
	f.cachedCatsOK = true
	return f.cachedCatsVal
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

func (f publicFactFields) semanticTags() []string {
	tags := deriveITSubcategoryTags(f.Title.Value, f.uniqueItemNamesForTags(), f.categoryCodes(), f.effectiveProcurementCategory())
	for _, st := range f.SemanticTags {
		if t := strings.TrimSpace(st.Tag); t != "" {
			tags = append(tags, t)
		}
	}
	return uniqueCappedStrings(tags, 10, 64)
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

func (f publicFactFields) firstEvaluationMethod() string {
	for _, lot := range f.Lots {
		if m := truncateUTF8Bytes(lot.EvaluationMethod, 64); m != "" {
			return m
		}
	}
	return ""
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
		Region:              truncateUTF8Bytes(reg, 64),
		RegionName:          regionDisplayName(reg),
		Categories:          f.categoryCodes(),
		EvaluationMethod:    f.firstEvaluationMethod(),
		Brands:              uniqueCappedStrings(f.brands(), 8, 512),
	}
	if f.Buyer != nil && strings.TrimSpace(f.Buyer.NameRaw) != "" {
		buyerParts := canon.SplitConsortiumOrgs(f.Buyer.NameRaw)
		if len(buyerParts) > 0 {
			if query.Buyer != "" {
				buyerParts = hoistMatchedOrgs(buyerParts, orgQueryNeedles(query.Buyer))
			}
			summary.Buyer = truncateUTF8Bytes(strings.Join(buyerParts, "、"), 512)
		} else if buyerName := safeOrgName(f.Buyer); buyerName != "" {
			summary.Buyer = truncateUTF8Bytes(buyerName, 512)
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
	if ca, ok := f.lotBoolFlag(func(l publicLotFields) *bool { return l.ConsortiumAllowed }); ok {
		summary.ConsortiumAllowed = &ca
	}
	if ar, ok := f.effectiveAuthorizationRequired(); ok {
		summary.AuthorizationRequired = &ar
	}
	if smes := f.smePolicies(); len(smes) > 0 {
		summary.SMEPolicy = truncateUTF8Bytes(smes[0], 512)
	}
	if sr, ok := f.smeReserved(); ok {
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
	return s.NoticeType != "" || s.ProcurementCategory != "" || s.Region != "" || s.RegionName != "" ||
		s.PublishedAt != nil || s.ObservedAt != nil || s.DeadlineAt != nil || s.DocObtainEndAt != nil ||
		s.BudgetCNY != nil || s.MaxPriceCNY != nil || s.AwardAmountCNY != nil || s.EffectiveAmountCNY != nil ||
		s.Buyer != "" || len(s.Winners) > 0 || len(s.Candidates) > 0 || len(s.Categories) > 0 || s.EvaluationMethod != "" ||
		s.ConsortiumAllowed != nil || s.AuthorizationRequired != nil || s.SMEReserved != nil || s.SMEPolicy != "" || len(s.Brands) > 0 ||
		len(s.SemanticTags) > 0 || len(s.SearchKeywords) > 0 || s.DecisionBrief != "" || len(s.FlexibleAttributes) > 0 ||
		s.PrimaryEvidenceID != "" || s.ClusterID != "" || s.ProjectID != "" || s.ProjectStage != "" || s.ProjectNoticeCount != nil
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

func (f publicFactFields) searchableTexts(refID string, winnerNames []string, winnerUSCCs []string) []string {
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
		if n := strings.TrimSpace(lot.Name.Value); n != "" && !junkLotNamePrefixRe.MatchString(n) && !junkLotNameClauseRe.MatchString(n) {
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
	tradingSys := strings.TrimSpace(f.TradingSystem)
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
		val, ok := f.lotBoolFlag(func(l publicLotFields) *bool { return l.ConsortiumAllowed })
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
		val, ok := f.smeReserved()
		if !ok || val != *q.SMEReserved {
			return false
		}
	}
	if q.ExcludeSMEReserved != nil && *q.ExcludeSMEReserved {
		val, ok := f.smeReserved()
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
		return f.NoticeCluster.ClusterStage
	}
	return stage
}

func (f publicFactFields) effectivePublishedAt() (time.Time, bool) {
	eff, _, _, ok := f.effectivePublishedAtWithProvenance()
	return eff, ok
}
