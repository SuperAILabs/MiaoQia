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
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/superailabs/miaoqia/services/contracts"
	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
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
func (a publicSearchAuthority) AuthorizePublicSearch(ctx context.Context, query searchapi.PublicQuery, refs []searchapi.PublicRef) ([]searchapi.PublicHit, error) {
	if !publicSearchScope(ctx) {
		return nil, searchapi.ErrPublicDenied
	}
	if a.reader == nil || a.discovery == nil {
		return nil, searchapi.ErrPublicUnavailable
	}

	work, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	hits := make([]searchapi.PublicHit, len(refs))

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
						if items, links, temporals, err := fetchBatchFactsSplit(work, batchReader, []dataapi.FactBatchItem{{FactID: s.ref.ID, Version: s.ver}}); err != nil {
							cancel(err)
							return
						} else if len(items) > 0 && items[0].ID == s.ref.ID && items[0].Version == s.ver {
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
								if fields.matches(query, s.ref, a.discovery) {
									return buildNoticeHit(s.ref, fields)
								}
								return searchapi.PublicHit{}
							}()
						}
						continue
					}
					seenVer[s.ref.ID] = s.ver
					batchReq = append(batchReq, dataapi.FactBatchItem{FactID: s.ref.ID, Version: s.ver})
				}
				items, links, temporals, err := fetchBatchFactsSplit(work, batchReader, batchReq)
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
			}
			for _, s := range factSlots {
				if hits[s.idx].Ref.ID != "" {
					continue
				}
				fact, found := byID[s.ref.ID]
				if !found || fact.Version != s.ver {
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
				if fields.matches(query, s.ref, a.discovery) {
					hits[s.idx] = buildNoticeHit(s.ref, fields)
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
					hits[idx] = hit
				}
			})
		}
	}
	workers.Wait()
	if err := context.Cause(work); err != nil {
		return nil, err
	}
	allowed := hits[:0]
	for _, hit := range hits {
		if hit.Ref.ID != "" {
			allowed = append(allowed, hit)
		}
	}
	return allowed, nil
}

func fetchBatchFactsSplit(ctx context.Context, reader dataread.BatchFactReader, items []dataapi.FactBatchItem) ([]dataapi.Fact, map[string]dataapi.FactProjectLink, map[string]dataapi.FactNoticeTemporal, error) {
	if len(items) == 0 {
		return nil, nil, nil, nil
	}
	basis := dataapi.Basis{View: dataapi.BasisViewCurrent}
	basis.RecordedCutoff.SetToNull()
	resp, err := reader.ReadFactsBatch(ctx, dataapi.FactBatchRequest{
		Basis: basis,
		Items: items,
	})
	if err == nil {
		if resp == nil {
			return nil, nil, nil, searchapi.ErrPublicUnavailable
		}
		var links map[string]dataapi.FactProjectLink
		if rawLinks, ok := resp.ProjectLinks.Get(); ok {
			links = map[string]dataapi.FactProjectLink(rawLinks)
		}
		var temporals map[string]dataapi.FactNoticeTemporal
		if rawTemporals, ok := resp.NoticeTemporals.Get(); ok {
			temporals = map[string]dataapi.FactNoticeTemporal(rawTemporals)
		}
		return resp.Items, links, temporals, nil
	}
	var drErr *dataread.Error
	isTooLarge := (errors.As(err, &drErr) && drErr.Status == http.StatusRequestEntityTooLarge) ||
		strings.Contains(err.Error(), "exceeds limit")
	if len(items) > 1 && isTooLarge {
		mid := len(items) / 2
		left, leftLinks, leftTemporals, err := fetchBatchFactsSplit(ctx, reader, items[:mid])
		if err != nil {
			return nil, nil, nil, err
		}
		right, rightLinks, rightTemporals, err := fetchBatchFactsSplit(ctx, reader, items[mid:])
		if err != nil {
			return nil, nil, nil, err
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
		return append(left, right...), mergedLinks, mergedTemporals, nil
	}
	return nil, nil, nil, publicReaderError(err)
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
			return buildNoticeHit(ref, fields), nil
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
		q.Method != "" || len(q.Methods) != 0 ||
		q.TradingSystem != "" || len(q.TradingSystems) != 0 ||
		q.ProjectID != "" || q.ProjectStage != "" || len(q.ProjectStages) != 0 ||
		len(q.ExcludeProjectStages) != 0 ||
		q.Buyer != "" || q.Agency != "" || q.ProjectOwner != "" ||
		q.Winner != "" || q.SingleSourceSupplier != "" || q.FundingSource != "" ||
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
	Name       contracts.Text       `json:"name"`
	Spec       contracts.Text       `json:"spec"`
	Brand      contracts.Text       `json:"brand"`
	Model      contracts.Text       `json:"model"`
	Categories []publicCategoryCode `json:"categories"`
}

type publicRequirementFields struct {
	Kind          string         `json:"kind"`
	Text          contracts.Text `json:"text"`
	GradeRequired contracts.Text `json:"grade_required"`
}

type publicConditionsFields struct {
	Scope     contracts.Text `json:"scope"`
	SMEPolicy contracts.Text `json:"sme_policy"`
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
}

func publicDiscoveryFields(fact dataapi.Fact) (publicFactFields, error) {
	var fields publicFactFields
	body, err := json.Marshal(&fact)
	if err != nil || json.Unmarshal(body, &fields) != nil || fields.Domain == "" ||
		fields.Classification == "" || len(fields.RightsTags) == 0 {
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

var sourceFallbackRegion = map[string]string{
	"anhui-ggzy-construction":               "340000",
	"anhui-government-procurement-spa":      "340000",
	"beijing-ccgp":                          "110000",
	"beijing-ggzy":                          "110000",
	"changzhou-ggzy":                        "320400",
	"chongqing-ggzy-trade-014":              "500000",
	"fudan-cggg":                            "310000",
	"guangxi-government-procurement":        "450000",
	"guizhou-government-procurement":        "520000",
	"hefei-ggzy-engineer":                   "340100",
	"henan-ggzy-homepage-direct":            "410000",
	"henan-government-procurement-home":     "410000",
	"hubei-ggzy-construction":               "420000",
	"hubei-government-procurement-homepage": "420000",
	"hunan-ggzy-construction":               "430000",
	"hunan-government-procurement":          "430000",
	"jiangsu-ggzy-construction":             "320000",
	"jiangxi-ggzy-announcements":            "360000",
	"js-218-206-153-6-trade":                "320000",
	"jsjyztb-web-list":                      "320623",
	"luzhou-ggzy-tzgg":                      "510500",
	"nanjing-ggzy":                          "320100",
	"scbid-zbxx":                            "510000",
	"shaanxi-ggzy-construction":             "610000",
	"shaanxi-government-procurement":        "610000",
	"shanghai-government-procurement":       "310000",
	"shanxi-government-procurement":         "140000",
	"shanxi-prec":                           "140000",
	"shenzhen-ggzy":                         "440300",
	"shijiazhuang-ggzy-construction":        "130100",
	"sichuan-ggzy-construction":             "510000",
	"suzhou-ggzy-trade":                     "320500",
	"tibet-ggzy-construction":               "540000",
	"tibet-government-procurement-home":     "540000",
	"xinjiang-ggzy-construction":            "650000",
	"xinjiang-government-procurement-home":  "650000",
	"xuzhou-ggzy":                           "320300",
	"ygcgfwpt-transaction":                  "361100",
	"zhejiang-ggzy":                         "330000",
	"zhejiang-government-procurement":       "330000",
}

func effectiveRegionCodeFromRaw(raw string, rightsTags []string) string {
	var pubSources []string
	for _, tag := range rightsTags {
		if sid, ok := strings.CutPrefix(tag, "public:"); ok && sid != "" {
			pubSources = append(pubSources, sid)
		}
	}
	fallback := ""
	if len(pubSources) == 1 {
		fallback = sourceFallbackRegion[pubSources[0]]
	}
	if code := strings.TrimSpace(raw); code != "" {
		if fallback != "" && isSixDigits(code) && isSixDigits(fallback) && code[:2] != fallback[:2] {
			return fallback
		}
		return code
	}
	return fallback
}

func (f publicFactFields) effectiveRegionCode() string {
	return effectiveRegionCodeFromRaw(f.Region.Code, f.RightsTags)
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
	fiveRat                    = big.NewRat(5, 1)
	tenRat                     = big.NewRat(10, 1)
	wanyuanTypoPattern         = regexp.MustCompile(`\d{7,}(?:\.\d+)?\s*万元`)
	unitRatePrefixRe           = regexp.MustCompile(`(?:(?:单价|费率|下浮率|折扣率)\s*[：:]|单价\s*[0-9])`)
	unitRateInlineRe           = regexp.MustCompile(`(?i)(?:亿元|万元|元|[0-9])\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)(?:$|[^A-Za-z0-9\p{Han}])`)
	totalInvestRawRe           = regexp.MustCompile(`总投资|概算总投资`)
	pureGuardEscortTitleRe     = regexp.MustCompile(`(?:保安(?:人员|力量)?|门卫|门岗|巡逻|护卫|特勤|秩序维护)(?:服务|外包|驻点|看护|执勤|项目|采购)?|保安看护|专案保安|保安执勤|校园保安|医院保安|安保外包|安保项目|安保人员|安保力量|校园安保|安全保卫|人防服务|治安巡防|值守服务|安检服务|安检人员|物业[（(]?(?:安保|保安|保洁)[）)]?服务|安保服务|武装押运|押运寄库|守押|押运|警服|制服|被装|劳务外包|劳保用品|后勤(?:保障|管理)?服务?|后勤外包|校园消防|消防外包|消控室(?:值守|运维|服务)?|消防设施(?:年度)?(?:检测|维保)|消防维保|消防器材|灭火器|微型消防站|防雷检测|物业服务|物业管理|保洁服务|保洁外包`)
	itWeakCurrentCueRe         = regexp.MustCompile(`视频监控|安防监控|监控系统|摄像|门禁系统|门禁|道闸|安检仪|安检设备|安保设施|安防设施|弱电工程|弱电系统|弱电|信息系统|软件系统|软件采购|软件开发|智能化系统|智能化工程|信息化|服务器|交换机|网络设备|网络安全|等保|信创|大数据|云平台|安防设备|指挥中心|机房`)
	nonMedicalEquipmentTitleRe      = regexp.MustCompile(`(?:工业|显微|纳米)\s*CT|无损检测|(?:工业|超导)\s*X\s*射线|X\s*射线(?:探伤|衍射|光电子|能谱|荧光|晶体)|同步辐射|激光平台|激光加工|激光切割|激光焊接|激光清洗|(?:金属|水质|烟气|尾气|气体).{0,4}分析仪|动物防疫|动物疫病|兽用|兽医|畜牧(?:防疫|局|站|场|中心)?|动物医院|宠物医院|动物诊疗|超声波?(?:水表|液位计|物位计|测厚|测距|热量表|燃气表|风速|雷达|清洗|流量|探伤|焊接|破碎|萃取)|机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?`)
	unconditionalNonMedicalTitleRe = regexp.MustCompile(`机房屏蔽|屏蔽工程|射线防护(?:工程|改造|施工)?`)
	clinicalMedicalCueRe           = regexp.MustCompile(`医疗|医用|临床|病理|放疗|放射科|影像科|体检`)
	pureEngServiceTitleRe      = regexp.MustCompile(`监理|造价咨询|全过程(?:工程)?咨询|工程咨询|工程勘察|勘察设计|方案设计|初步设计|施工图设计|施工图审查|图审|工程检测|工程测绘|测绘服务|可行性研究|可研|招标代理|项目管理服务|跟踪审计|环境影响评价|环评|环境保护技术服务|水土保持(?:监测|方案)|安全评价|评估咨询|项目评估|防洪评价|交通影响评价|规划编制|专项规划|运行维护|运维服务|系统运维|信息化运维|继续教育|业务培训|培训服务|培训项目|宣传服务|宣传片|媒体宣传|广告宣传|物业管理|物业服务|保安服务|安保服务|保洁服务|法律顾问|法律服务|财务审计|会计师事务所|体检服务|健康体检`)
	worksConstructionExempt    = regexp.MustCompile(`施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|施工及监理|施工、监理|设计施工|勘察设计施工|采购施工`)
	epcTailServiceRe           = regexp.MustCompile(`(?:EPC|EPCO|工程总承包|施工总承包)[^。]{0,20}(?:监理|全过程(?:工程)?咨询|造价咨询|招标代理|工程检测|跟踪审计)`)
	jointWorksSupRe            = regexp.MustCompile(`施工[及、与]监理`)
	resultAmendTitleRe         = regexp.MustCompile(`(?:中标|成交|采购)结果(?:变更|更正)公告|中标变更公告`)
	lot1OrUnitRawRe            = regexp.MustCompile(`^\s*(?:标包|包|标段|分包|第)\s*[1一]|单价`)
	multiLotLeadStripRe        = regexp.MustCompile(`^(?:(?:预算金额|最高限价|招标控制价|控制价|采购预算)\s*[：:]\s*)?(?:人民币|RMB|约)?\s*`)
	multiLotMarkerRe           = regexp.MustCompile(`(?:第\s*[一二三四五六七八九十百0-9A-Za-z]+\s*(?:标段|分包|标包|包件|标项|包)|[一二三四五六七八九十0-9]+\s*(?:标段|分包|标包|包件|标项|包)|(?:标段|分包|标包|包件|标项|包)\s*[一二三四五六七八九十0-9A-Za-z]+)`)
	multiLotAmountRe           = regexp.MustCompile(`(?:人民币|￥|¥|RMB)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:\(\s*(?:人民币)?\s*(亿元|万元|元)\s*\)|(亿元|万元|元))`)
	multiLotUnitRateAfterRe    = regexp.MustCompile(`(?i)^\s*/\s*(?:平方米|㎡|m2|m²|m3|m³|立方米|方|kwh|千瓦时|度|台|件|套|项|次|米|km|公里|kg|千克|吨|升|人|天|日|月|年|小时|户|亩|株|棵|块|片|根|支|盒|瓶|袋|包|箱|组|辆|座|条|本|份|页|张|斤|克|g|ml|毫升|m|cm|mm|人次|人天|人月|车次|台班|工日)`)
	worksInferTitleRe          = regexp.MustCompile(`施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|土建工程|房建工程|市政工程|道路工程|桥梁工程|水利工程|改扩建工程|新建工程|建设工程|改造工程|修缮工程|加固工程|装修工程|装饰装修|管网工程|高标准农田建设|工程施工|(?:运动场|操场|体育馆|教学楼|办公楼|宿舍楼|厂房|仓库|基础设施)建设`)
	servicesInferTitleRe       = regexp.MustCompile(`物业管理|物业服务|保安服务|安保服务|保洁服务|环卫保洁|运维服务|运行维护|维保服务|维护服务|软件开发|信息化运维|技术服务|咨询服务|审计服务|法律服务|检测服务|检验服务|评估服务|培训服务|租赁服务|运输服务|物流服务|配送服务|代理服务|服务采购|服务项目|运维项目|系统运维|信息系统|管理系统|质控平台|管理平台|服务平台|云服务平台|视频会议系统|升级改造|适配改造|对接开发|系统开发|系统建设|功能扩展|软件采购|数据中心`)
	goodsInferTitleRe          = regexp.MustCompile(`医疗设备|医疗器械|医用设备|设备采购|仪器采购|物资采购|货物采购|材料采购|家具采购|图书采购|教材采购|车辆采购|公务用车|食材采购|粮油采购|耗材采购|药品采购|办公用品|办公设备|计算机采购|服务器采购|空调采购|电梯采购|彩超|磁共振|核磁|呼吸机|监护仪|分析仪|内窥镜|PCR仪|荧光定量PCR|病房基础设备|耳鼻喉科设备|口腔设备|检验设备|监护设备|消毒供应|内镜系统|骨科设备|康复类?设备|正电子发射|PET-?CT|测试仪|测定仪|衍射仪|显微镜|切片机|测序仪|质谱仪|色谱仪|光谱仪|试验机|实验设备|科研设备|教学设备|仪器设备|成像设备|服务器|超融合|交换机|防火墙|空调机组|制冷机组|灭火器|冰箱|冷柜|电梯|钢丝绳|阀门|导轨|EDA工具|训练系统|测量系统|测试系统|地胶|健身器材|换笼柜|生物安全柜|器具|信号源|肥料`)
	goodsExcludeRe             = regexp.MustCompile(`施工|工程|维保|维修|保养|运维|运营|服务|监理|设计|咨询|检测|代理|租赁`)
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
			numStr := strings.ReplaceAll(segNorm[m[2]:m[3]], ",", "")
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
	if unitRatePrefixRe.MatchString(m.Raw) || unitRateInlineRe.MatchString(m.Raw) {
		return nil, false
	}
	if r.Cmp(minWanyuanTypoCNYRat) >= 0 && strings.Contains(m.Raw, "万元") && wanyuanTypoPattern.MatchString(m.Raw) {
		return nil, false
	}
	return r, true
}

func isImplausibleServiceBudgetRat(r *big.Rat, title string, maxPrice *big.Rat) bool {
	if r == nil || r.Cmp(serviceBudgetOutlierRat) < 0 {
		return false
	}
	epcTailSvc := epcTailServiceRe.MatchString(title) && !jointWorksSupRe.MatchString(title)
	if !pureEngServiceTitleRe.MatchString(title) || (worksConstructionExempt.MatchString(title) && !epcTailSvc) {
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
			for _, br := range lot.BidResults {
				if br.Stage == "award" && br.ResultKind != "framework_shortlist" && (br.IsWinner == nil || *br.IsWinner) {
					if br.Price == nil && br.Bidder != nil && isJunkOrgName(br.Bidder.NameRaw) {
						continue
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
	if finalRat.Sign() <= 0 || isImplausibleSmallFacilityAmountRat(finalRat, f.Title.Value) {
		return 0, false
	}
	return quantizeCNYRat(finalRat)
}

var junkOrgHeaders = map[string]bool{
	"名称": true, "单位名称": true, "机构名称": true, "企业名称": true, "公司名称": true,
	"采购人": true, "采购人名称": true, "采购单位": true, "采购单位名称": true,
	"招标人": true, "招标人名称": true, "招标单位": true, "招标单位名称": true,
	"发包人": true, "发包人名称": true, "建设单位": true, "建设单位名称": true, "甲方": true, "甲方名称": true,
	"代理机构": true, "代理机构名称": true, "采购代理机构": true, "采购代理机构名称": true, "招标代理机构": true,
	"供应商": true, "供应商名称": true, "中标人": true, "中标人名称": true, "中标单位": true, "中标单位名称": true,
	"中标供应商": true, "中标供应商名称": true, "成交供应商": true, "成交供应商名称": true, "成交人": true, "成交单位": true, "拟中标人": true,
	"投标人": true, "投标人名称": true, "报价人": true, "报价人名称": true, "候选人": true, "候选人名称": true,
	"中标价格": true, "中标金额": true, "成交金额": true, "投标报价": true, "中标价": true, "成交价": true, "大写中标价格": true, "中标总价": true,
	"响应报价": true, "评审价": true, "投标总价": true,
	"项目经理": true, "项目负责人": true, "工期": true, "工期（天）": true, "工期/交货期": true, "交货期": true, "质量标准": true,
	"统一社会信用代码": true, "信用代码": true,
	"包号": true, "包件号": true, "标段": true, "标段号": true, "标段名称": true, "分包号": true,
	"包名称": true, "包件名称": true, "标包名称": true, "分包名称": true, "标段（包）名称": true,
	"项目名称": true, "物资名称": true, "货物名称": true, "设备名称": true, "产品名称": true, "标的名称": true, "服务名称": true,
	"联系地址": true, "联系方式": true, "联系人": true, "地址": true, "供应商地址": true, "中标供应商地址": true, "成交供应商地址": true, "候选人地址": true, "投标人地址": true,
	"电话": true, "邮编": true, "备注": true, "序号": true, "排名": true, "合计": true, "小计": true,
	"预计需求金额": true, "预计需求金额（万元）": true, "预计需求金额(万元)": true, "预算金额": true,
	"投标报价（元）": true, "投标报价(元)": true, "质量目标": true, "环保目标（如有）": true, "安全目标（如有）": true, "工期（日历天）": true, "详细评": true,
	"工程总承包项目经理": true, "设计项目负责人": true, "施工项目负责人": true, "技术负责人": true, "施工员": true, "质量员": true, "材料员": true, "资料员": true, "安全员": true,
	"职务": true, "岗位": true, "姓名": true, "职称": true, "专业": true, "执业资格": true, "证书编号": true, "注册编号": true, "资格证书": true, "拟派项目经理": true, "总监理工程师": true,
}

var (
	gluedOrgClauseRe     = regexp.MustCompile(`\s+(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:招标|采购)?(?:项目名称|项目编号|项目概况|项目基本情况|联系方式|联系地址|联系方法)[：:].*$`)
	esealPlaceholderRe   = regexp.MustCompile(`&&&[^&\n]{1,40}&&&`)
	gluedPhoneRe         = regexp.MustCompile(`(?:1[3-9]\d{9}|0\d{2,3}-\d{7,8})`)
	orgEntityAnchorRe    = regexp.MustCompile(`(?:公司|集团|医院|局|委员会|中心|大学|学院|研究院|厂|学校|政府)(?:[（(][^（()）]{1,24}[）)])?[、，,]`)
	junkOrgInvalidRe     = regexp.MustCompile(`详见(?:PDF|pdf)?附件|见(?:PDF|pdf)?附件|^[-—/\\无暂无空【】\[\]()（）<>＜＞]+$|^第[一二三四五六七八九十\d]+(?:中标|成交)?候选人$|^(?:中标|成交)候选人$|^联合体(?:牵头人|牵头单位|牵头方|成员|成员单位|成员方|单位)?$|^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+)$|综合评估得分|综合评标得分|经评审的投标价|否决投标|评分项|评审情况|除中标候选人之外|^(?:投标报价|响应报价|质量目标|环保目标|安全目标|工期|投标人资质|投标人安全生产|工程总承包项目经理|设计项目负责人|施工项目负责人|技术负责人|施工员|质量员|材料员|资料员|安全员|职务|岗位|姓名|职称|专业|执业资格|证书编号|注册编号|资格证书|拟派项目经理|总监理工程师|中标供应商地址|成交供应商地址|候选人地址|投标人地址|详细评)(?:[（(].*[）)])?$`)
	junkOrgClauseRe      = regexp.MustCompile(`^\s*(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)|^(?:名\s*称|单\s*位|地\s*址|联\s*系|法定代表|项目编号|中标金额|成交金额|预计需求金额)\s*[：:]`)
	junkOrgProseRe       = regexp.MustCompile(`[。；！？]|本项目|本次招标|本次采购|预计需求金额|须满足|不接受联合体|进行公开招标|具备.{0,6}(?:招标|采购)条件|请潜在投标人|潜在投标人|详见(?:招标|采购)文件`)
	winnerSplitRe        = regexp.MustCompile(`[；;]+|(?:\s*[，,、]\s*|[（(])?(?:[（(]?(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*|单位)[）)]?)\s*[：:]\s*`)
	winnerPrefixRe       = regexp.MustCompile(`^\s*(?:【联合体】|\[联合体\]|联合体[：:]?\s*|[（(]?(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*|单位)[）)]?|第[一二三四五六七八九十\d]+(?:中标|成交)?候选人|(?:中标|成交)?候选人|中标人|成交人)\s*[：:]?\s*`)
	winnerCreditSuffixRe = regexp.MustCompile(`\s*[（(]\s*(?:统一社会信用代码|统一信用代码|社会信用代码|组织机构代码)\s*[：:]?\s*[0-9A-Za-z-]+\s*[）)]\s*$`)
	orgSuffixSplitRe     = regexp.MustCompile(`(?:[、/／，,]+|\s*(?:和|与|及)\s*)`)
	orgDashSplitRe       = regexp.MustCompile(`[-—]+`)
	bidForProjectSuffix  = regexp.MustCompile(`\s*对项目[A-Za-z0-9_-]+投标\s*$`)
	orgRoleSuffixRe      = regexp.MustCompile(`\s*[（(]\s*(?:联合体)?(?:牵头人|牵头单位|牵头方|成员(?:单位|方|名称)?\s*[0-9一二三四五六七八九十]*)\s*[）)]\s*$`)
	orgEntityEndRe       = regexp.MustCompile(`(?:公司|集团|研究院|设计院|研究所|事务所|中心|医院|学院|大学|银行|局|厂|院|所|总院|分院|部|队|站|馆|社|处|学校|中学|小学|委员会|普通合伙|有限合伙|特殊普通合伙)(?:[（(][^（()）]{1,24}[）)])?$`)
	emptyParenSuffixRe   = regexp.MustCompile(`\s*[（(]\s*[/／、，,\-—]*\s*[）)]\s*$`)
	noConsortiumSuffixRe = regexp.MustCompile(`\s*[（(]\s*无联合体\s*[）)]\s*$`)
)

var nonOrgLegalFormSuffixes = map[string]bool{
	"有限合伙":   true,
	"普通合伙":   true,
	"特殊普通合伙": true,
	"独资企业":   true,
}

func stripGluedOrgTail(s string) string {
	cleaned := esealPlaceholderRe.ReplaceAllString(s, "")
	cleaned = strings.TrimSpace(gluedOrgClauseRe.ReplaceAllString(cleaned, ""))
	if gluedPhoneRe.MatchString(cleaned) {
		if loc := orgEntityAnchorRe.FindStringIndex(cleaned); loc != nil {
			_, sepSize := utf8.DecodeLastRuneInString(cleaned[:loc[1]])
			cleaned = strings.TrimSpace(cleaned[:loc[1]-sepSize])
		}
	}
	return cleaned
}

func trimUnbalancedBrackets(s string) string {
	s = strings.TrimSpace(s)
	for _, pair := range [][2]string{{"<", ">"}, {"＜", "＞"}} {
		for strings.HasPrefix(s, pair[0]) && strings.HasSuffix(s, pair[1]) && len(s) >= len(pair[0])+len(pair[1]) {
			s = strings.TrimSpace(s[len(pair[0]) : len(s)-len(pair[1])])
		}
	}
	for _, pair := range [][2]rune{{'【', '】'}, {'（', '）'}, {'(', ')'}} {
		openCh, closeCh := string(pair[0]), string(pair[1])
		for strings.HasSuffix(s, closeCh) && strings.Count(s, closeCh) > strings.Count(s, openCh) {
			s = strings.TrimSpace(strings.TrimSuffix(s, closeCh))
		}
		for strings.HasPrefix(s, openCh) && strings.Count(s, openCh) > strings.Count(s, closeCh) {
			s = strings.TrimSpace(strings.TrimPrefix(s, openCh))
		}
	}
	return strings.TrimSpace(s)
}

func collapseCJKSingleSpaces(s string) string {
	runes := []rune(s)
	out := make([]rune, 0, len(runes))
	for i := 0; i < len(runes); i++ {
		r := runes[i]
		if r == ' ' || r == '\t' || r == '\u3000' {
			if len(out) > 0 && unicode.Is(unicode.Han, out[len(out)-1]) {
				j := i + 1
				for j < len(runes) && (runes[j] == ' ' || runes[j] == '\t' || runes[j] == '\u3000') {
					j++
				}
				if j < len(runes) && unicode.Is(unicode.Han, runes[j]) {
					i = j - 1
					continue
				}
			}
		}
		out = append(out, r)
	}
	return string(out)
}

func normalizeOrgText(raw string) string {
	cleaned := trimUnbalancedBrackets(stripGluedOrgTail(raw))
	cleaned = strings.TrimSpace(noConsortiumSuffixRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(collapseCJKSingleSpaces(cleaned))
	return trimUnbalancedBrackets(cleaned)
}

func isJunkOrgName(raw string) bool {
	cleaned := normalizeOrgText(raw)
	if cleaned == "" || len(cleaned) > 1024 || utf8.RuneCountInString(cleaned) < 2 {
		return true
	}
	if junkOrgInvalidRe.MatchString(cleaned) || junkOrgClauseRe.MatchString(cleaned) || junkOrgProseRe.MatchString(cleaned) {
		return true
	}
	if strings.ContainsAny(cleaned, "\r\n") {
		return true
	}
	compact := strings.Map(func(r rune) rune {
		if r == ' ' || r == '\t' || r == '　' || r == '：' || r == ':' {
			return -1
		}
		return r
	}, cleaned)
	if junkOrgHeaders[compact] {
		return true
	}
	if utf8.RuneCountInString(cleaned) > 80 && !orgEntityEndRe.MatchString(cleaned) {
		return true
	}
	return false
}

func safeOrgName(org *publicOrgField) string {
	if org == nil {
		return ""
	}
	cleaned := normalizeOrgText(org.NameRaw)
	if isJunkOrgName(cleaned) {
		return ""
	}
	return cleaned
}

func cleanSplitOrgPart(raw string) string {
	cleaned := winnerPrefixRe.ReplaceAllString(strings.TrimSpace(raw), "")
	cleaned = trimUnbalancedBrackets(stripGluedOrgTail(cleaned))
	cleaned = winnerPrefixRe.ReplaceAllString(cleaned, "")
	cleaned = bidForProjectSuffix.ReplaceAllString(cleaned, "")
	cleaned = winnerCreditSuffixRe.ReplaceAllString(cleaned, "")
	cleaned = orgRoleSuffixRe.ReplaceAllString(cleaned, "")
	cleaned = emptyParenSuffixRe.ReplaceAllString(cleaned, "")
	cleaned = noConsortiumSuffixRe.ReplaceAllString(cleaned, "")
	cleaned = trimUnbalancedBrackets(stripGluedOrgTail(cleaned))
	// Strip stray wrapper words around consortium member delimiters like "... （"
	cleaned = strings.TrimSpace(strings.TrimSuffix(cleaned, "联合体"))
	cleaned = orgRoleSuffixRe.ReplaceAllString(cleaned, "")
	cleaned = emptyParenSuffixRe.ReplaceAllString(cleaned, "")
	return normalizeOrgText(cleaned)
}

func splitParentheticalConsortium(cleaned string) ([]string, bool) {
	runes := []rune(cleaned)
	n := len(runes)
	if n < 10 {
		return nil, false
	}
	closeCh := runes[n-1]
	var openCh rune
	switch closeCh {
	case '）':
		openCh = '（'
	case ')':
		openCh = '('
	default:
		return nil, false
	}
	depth := 0
	openIdx := -1
	for i := n - 1; i >= 0; i-- {
		if runes[i] == closeCh {
			depth++
		} else if runes[i] == openCh {
			depth--
			if depth == 0 {
				openIdx = i
				break
			}
		}
	}
	if openIdx <= 3 {
		return nil, false
	}
	outer := cleanSplitOrgPart(string(runes[:openIdx]))
	innerRaw := strings.TrimSpace(string(runes[openIdx+1 : n-1]))
	if outer == "" || innerRaw == "" {
		return nil, false
	}
	if utf8.RuneCountInString(outer) < 4 || !orgEntityEndRe.MatchString(outer) || isJunkOrgName(outer) {
		return nil, false
	}
	var rawInners []string
	if orgSuffixSplitRe.MatchString(innerRaw) {
		rawInners = orgSuffixSplitRe.Split(innerRaw, -1)
	} else {
		rawInners = []string{innerRaw}
	}
	var cleanInners []string
	for _, ri := range rawInners {
		if strings.TrimSpace(ri) == "" {
			continue
		}
		p := cleanSplitOrgPart(ri)
		if utf8.RuneCountInString(p) < 4 || nonOrgLegalFormSuffixes[p] || !orgEntityEndRe.MatchString(p) || isJunkOrgName(p) {
			return nil, false
		}
		cleanInners = append(cleanInners, p)
	}
	if len(cleanInners) == 0 {
		return nil, false
	}
	if len(cleanInners) == 1 {
		only := cleanInners[0]
		if strings.HasSuffix(only, "分公司") || strings.HasSuffix(only, "办事处") || strings.HasSuffix(only, "项目部") {
			return nil, false
		}
	}
	out := make([]string, 0, 1+len(cleanInners))
	out = append(out, outer)
	out = append(out, cleanInners...)
	return out, true
}

func appendSplitOrgNames(dst []string, raw string) []string {
	for _, part := range winnerSplitRe.Split(raw, -1) {
		cleaned := cleanSplitOrgPart(part)
		if cleaned == "" {
			continue
		}
		if parenSubs, ok := splitParentheticalConsortium(cleaned); ok {
			dst = append(dst, parenSubs...)
			continue
		}
		if orgSuffixSplitRe.MatchString(cleaned) {
			subParts := orgSuffixSplitRe.Split(cleaned, -1)
			var cleanSubs []string
			allLookOrg := len(subParts) > 1
			for _, sp := range subParts {
				subClean := cleanSplitOrgPart(sp)
				if utf8.RuneCountInString(subClean) < 4 || !orgEntityEndRe.MatchString(subClean) || isJunkOrgName(subClean) {
					allLookOrg = false
					break
				}
				cleanSubs = append(cleanSubs, subClean)
			}
			if allLookOrg {
				dst = append(dst, cleanSubs...)
				continue
			}
		}
		if orgDashSplitRe.MatchString(cleaned) {
			dashParts := orgDashSplitRe.Split(cleaned, -1)
			var cleanDash []string
			allLookOrg := len(dashParts) > 1
			for _, dp := range dashParts {
				subClean := cleanSplitOrgPart(dp)
				if utf8.RuneCountInString(subClean) < 4 || !orgEntityEndRe.MatchString(subClean) || isJunkOrgName(subClean) {
					allLookOrg = false
					break
				}
				cleanDash = append(cleanDash, subClean)
			}
			if allLookOrg {
				dst = append(dst, cleanDash...)
				continue
			}
		}
		if !isJunkOrgName(cleaned) {
			dst = append(dst, cleaned)
		}
	}
	return dst
}

func normalizeSearchText(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		switch {
		case r >= 0xFF01 && r <= 0xFF5E:
			b.WriteRune(r - 0xFEE0)
		case r == 0x3000:
			b.WriteByte(' ')
		default:
			b.WriteRune(r)
		}
	}
	return strings.ToLower(b.String())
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

func (f publicFactFields) winners() (names []string, usccs []string) {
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

func textQueryMatches(baseFields, singleTokenExtraFields []string, raw string) bool {
	root, err := search.ParseTextExpr(raw)
	if err != nil {
		return false
	}
	if root == nil {
		return true
	}
	var allFields []string
	getAllFields := func() []string {
		if allFields == nil {
			allFields = make([]string, 0, len(baseFields)+len(singleTokenExtraFields))
			allFields = append(allFields, baseFields...)
			allFields = append(allFields, singleTokenExtraFields...)
		}
		return allFields
	}
	return search.EvalTextExpr(root, func(value string, isPhrase bool) bool {
		fields := baseFields
		if len(singleTokenExtraFields) > 0 {
			fields = getAllFields()
		}
		if isPhrase {
			return phraseMatchesAny(fields, value)
		}
		return tokensMatchAny(fields, value)
	})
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

func keywordFiltersMatch(fields, titleFields []string, q searchapi.PublicQuery) bool {
	if len(q.TitleKeywords) > 0 {
		matched := false
		for _, kw := range q.TitleKeywords {
			if phraseMatchesAny(titleFields, kw) {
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
			if phraseMatchesAny(fields, kw) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	for _, kw := range q.KeywordsAll {
		if !phraseMatchesAny(fields, kw) {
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

func (f publicFactFields) deriveBudgetCNY() (float64, bool) {
	b, ok := f.deriveLotSumRat(f.Budget, true, func(l publicLotFields) *publicMoneyField { return l.Budget })
	if !ok || b.Cmp(thousandCNYRat) < 0 {
		return 0, false
	}
	epcTailSvc := epcTailServiceRe.MatchString(f.Title.Value) && !jointWorksSupRe.MatchString(f.Title.Value)
	pureAncillary := pureEngServiceTitleRe.MatchString(f.Title.Value) && (!worksConstructionExempt.MatchString(f.Title.Value) || epcTailSvc)
	if f.Budget != nil && len(f.Lots) == 1 && f.Lots[0].Budget != nil {
		if lb, lbOK := parseCNYRatForField(f.Lots[0].Budget, true); lbOK && lb.Cmp(tenThousandCNYRat) >= 0 {
			if (pureAncillary && b.Cmp(new(big.Rat).Mul(lb, twoRat)) >= 0) || b.Cmp(new(big.Rat).Mul(lb, tenRat)) >= 0 {
				b = lb
			}
		}
	}
	mp, hasMP := f.deriveLotSumRat(f.MaxPrice, true, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
	var mpPtr *big.Rat
	if hasMP {
		mpPtr = mp
	}
	if isImplausibleServiceBudgetRat(b, f.Title.Value, mpPtr) || isImplausibleSmallFacilityAmountRat(b, f.Title.Value) {
		return 0, false
	}
	if hasMP && mp.Cmp(tenThousandCNYRat) >= 0 {
		mpRaw := ""
		if f.MaxPrice != nil {
			mpRaw = f.MaxPrice.Raw
		} else if len(f.Lots) == 1 && f.Lots[0].MaxPrice != nil {
			mpRaw = f.Lots[0].MaxPrice.Raw
		}
		if !lot1OrUnitRawRe.MatchString(mpRaw) {
			if pureAncillary && b.Cmp(new(big.Rat).Mul(mp, twoRat)) >= 0 {
				return 0, false
			}
			if len(f.Lots) <= 1 && b.Cmp(new(big.Rat).Mul(mp, tenRat)) >= 0 {
				return 0, false
			}
		}
	}
	return quantizeCNYRat(b)
}

func (f publicFactFields) deriveMaxPriceCNY() (float64, bool) {
	mpRat, ok := f.deriveLotSumRat(f.MaxPrice, true, func(l publicLotFields) *publicMoneyField { return l.MaxPrice })
	if !ok || isImplausibleSmallFacilityAmountRat(mpRat, f.Title.Value) {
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
	return f.deriveAwardCNY()
}

var goodsSubjectCategories = map[string]bool{
	"medical_equipment":    true,
	"industrial_equipment": true,
	"building_materials":   true,
	"office_supplies":      true,
	"food_catering":        true,
	"vehicles_fuel":        true,
}

func normalizeProcurementCategory(rawCat, title string, subjectCats []string) string {
	cat := strings.TrimSpace(rawCat)
	epcTailSvc := epcTailServiceRe.MatchString(title) && !jointWorksSupRe.MatchString(title)
	pureEngSvc := pureEngServiceTitleRe.MatchString(title) && (!worksConstructionExempt.MatchString(title) || epcTailSvc)
	if cat == "works" && pureEngSvc {
		return "services"
	}
	if cat == "goods" || cat == "works" || cat == "services" {
		return cat
	}
	if pureEngSvc {
		return "services"
	}
	if worksInferTitleRe.MatchString(title) {
		return "works"
	}
	titleGoods := strings.ReplaceAll(title, "无服务器", "")
	titleExc := strings.ReplaceAll(title, "服务器", "")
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

func (f publicFactFields) effectiveProcurementCategory() string {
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
	return normalizeProcurementCategory(raw, f.Title.Value, f.categoryCodes())
}

func (f publicFactFields) effectiveAuthorizationRequired() (bool, bool) {
	for _, lot := range f.Lots {
		for _, req := range lot.Requirements {
			if req.Kind == "authorization" {
				t := strings.TrimSpace(req.Text.Value)
				if t != "" && oemAuthReqPosRe.MatchString(t) && !oemAuthReqNegRe.MatchString(t) {
					return true, true
				}
			}
		}
	}
	return f.lotBoolFlag(func(l publicLotFields) *bool { return l.AuthorizationRequired })
}

func isPureGuardNotice(title string) bool {
	return pureGuardEscortTitleRe.MatchString(title) && !itWeakCurrentCueRe.MatchString(title)
}

func isNonMedicalEquipmentNotice(title string) bool {
	if unconditionalNonMedicalTitleRe.MatchString(title) {
		return true
	}
	return nonMedicalEquipmentTitleRe.MatchString(title) && !clinicalMedicalCueRe.MatchString(title)
}

func (f publicFactFields) hasCategory(code string) bool {
	if (code == "security_weak_current" || code == "it_software") && isPureGuardNotice(f.Title.Value) {
		return false
	}
	if code == "medical_equipment" && isNonMedicalEquipmentNotice(f.Title.Value) {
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
	for _, lot := range f.Lots {
		for _, ddl := range lot.Deadlines {
			if ddl.Type == kind && ddl.At != nil && !ddl.At.Value.IsZero() {
				if hasPublished && ddl.At.Value.Before(pubAt.Add(-180*24*time.Hour)) {
					continue
				}
				if !found || ddl.At.Value.Before(earliest) {
					earliest = ddl.At.Value
					found = true
				}
			}
		}
	}
	if !found && f.ProjectLink != nil && !isTerminalDeadlineNoticeType(string(f.NoticeType)) {
		switch kind {
		case "bid_submission":
			if ts, ok := f.ProjectLink.BidSubmissionAt.Get(); ok && !ts.IsZero() {
				return ts.UTC(), true
			}
		case "doc_obtain_end":
			if ts, ok := f.ProjectLink.DocObtainEndAt.Get(); ok && !ts.IsZero() {
				return ts.UTC(), true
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

var junkBrands = map[string]bool{
	"详见清单": true, "详见附件": true, "见附件": true, "见清单": true,
	"国产品牌": true, "国产": true, "国产化": true, "国产设备": true, "进口品牌": true, "进口": true,
	"同等档次": true, "同档次": true, "参考品牌": true, "指定品牌": true, "精密": true,
	"按附件要求": true, "详见招标文件": true, "详见采购文件": true,
	"品牌不限": true, "无品牌": true, "一线品牌": true, "知名品牌": true, "国标": true, "优质": true, "定制": true, "自产": true,
	"无要求": true, "待定": true, "FibroScan": true, "Center": true,
	"无": true, "暂无": true, "不限": true, "-": true, "/": true, "—": true,
	"图书": true, "教材": true, "报刊": true, "期刊": true, "文献": true, "电子书": true,
	"蔬菜": true, "水果": true, "粮食": true, "大米": true, "面粉": true, "食用油": true, "猪肉": true, "牛肉": true, "羊肉": true, "鸡肉": true, "鸡蛋": true, "牛奶": true, "鲜奶": true,
	"苗木": true, "种子": true, "树苗": true, "化肥": true, "农药": true, "饲料": true, "宝萝1号": true,
	"办公用品": true, "劳保用品": true, "耗材": true, "配件": true, "辅材": true, "设备": true, "仪器": true, "家具": true, "服装": true, "工作服": true, "校服": true, "制服": true,
	"其他": true, "其它": true, "通用": true, "标准": true, "常规": true, "常规品牌": true, "详见参数": true, "详见技术参数": true, "详见规格": true,
	"山西黑": true, "中国黑": true, "芝麻黑": true, "芝麻灰": true, "芝麻白": true, "黄锈石": true, "黄金麻": true,
	"五莲红": true, "五莲花": true, "福鼎黑": true, "蒙古黑": true, "鲁灰": true, "青石": true, "花岗岩": true, "大理石": true,
	"北京": true, "北京市": true, "上海": true, "上海市": true, "天津": true, "天津市": true, "重庆": true, "重庆市": true,
	"深圳": true, "深圳市": true, "广州": true, "广州市": true, "成都": true, "成都市": true, "杭州": true, "杭州市": true,
	"南京": true, "南京市": true, "苏州": true, "苏州市": true, "合肥": true, "合肥市": true, "长沙": true, "长沙市": true,
	"武汉": true, "武汉市": true, "西安": true, "西安市": true, "青岛": true, "青岛市": true, "宁波": true, "宁波市": true,
	"郑州": true, "郑州市": true, "济南": true, "济南市": true, "福州": true, "福州市": true, "厦门": true, "厦门市": true,
	"沈阳": true, "沈阳市": true, "大连": true, "大连市": true, "哈尔滨": true, "哈尔滨市": true, "长春": true, "长春市": true,
	"昆明": true, "昆明市": true, "贵阳": true, "贵阳市": true, "南宁": true, "南宁市": true, "海口": true, "海口市": true,
	"兰州": true, "兰州市": true, "银川": true, "银川市": true, "西宁": true, "西宁市": true, "乌鲁木齐": true, "乌鲁木齐市": true,
	"拉萨": true, "拉萨市": true, "呼和浩特": true, "呼和浩特市": true, "太原": true, "太原市": true, "石家庄": true, "石家庄市": true,
	"南昌": true, "南昌市": true, "珠海": true, "东莞": true, "佛山": true, "无锡": true, "常州": true, "温州": true, "泉州": true,
	"广东": true, "广东省": true, "江苏": true, "江苏省": true, "浙江": true, "浙江省": true, "安徽": true, "安徽省": true,
	"湖南": true, "湖南省": true, "湖北": true, "湖北省": true, "四川": true, "四川省": true, "河南": true, "河南省": true,
	"河北": true, "河北省": true, "山东": true, "山东省": true, "福建": true, "福建省": true, "江西": true, "江西省": true,
	"陕西": true, "陕西省": true, "山西": true, "山西省": true, "辽宁": true, "辽宁省": true, "吉林": true, "吉林省": true,
	"黑龙江": true, "黑龙江省": true, "云南": true, "云南省": true, "贵州": true, "贵州省": true, "广西": true, "海南": true,
	"甘肃": true, "青海": true, "内蒙古": true, "宁夏": true, "新疆": true, "西藏": true,
}

type brandRuleSpec struct {
	canonical string
	aliases   []string
}

type canonicalBrandRule struct {
	canonical string
	re        *regexp.Regexp
}

func compileBrandRules(specs []brandRuleSpec) []canonicalBrandRule {
	rules := make([]canonicalBrandRule, 0, len(specs))
	for _, spec := range specs {
		aliases := append([]string(nil), spec.aliases...)
		sort.Slice(aliases, func(i, j int) bool { return len(aliases[i]) > len(aliases[j]) })
		parts := make([]string, 0, len(aliases))
		for _, a := range aliases {
			isASCII := true
			for i := 0; i < len(a); i++ {
				if a[i] >= 128 {
					isASCII = false
					break
				}
			}
			escaped := regexp.QuoteMeta(a)
			if isASCII {
				escaped = `(?:^|[^A-Za-z0-9])` + escaped + `(?:$|[^A-Za-z0-9])`
			}
			parts = append(parts, escaped)
		}
		rules = append(rules, canonicalBrandRule{
			canonical: spec.canonical,
			re:        regexp.MustCompile(`(?i)` + strings.Join(parts, `|`)),
		})
	}
	return rules
}

var (
	canonicalBrandSpecs = []brandRuleSpec{
		{"华为", []string{"华为", "华为云", "华为海思", "Huawei", "华为 HUAWEI", "华为/HUAWEI", "HUAWEI 华为", "Huawei/华为"}},
		{"迈瑞", []string{"迈瑞", "迈瑞医疗", "Mindray"}},
		{"联影", []string{"联影", "联影医疗", "上海联影", "UIH"}},
		{"西门子", []string{"西门子", "西门子医疗", "Siemens"}},
		{"飞利浦", []string{"飞利浦", "飞利浦医疗", "Philips"}},
		{"GE", []string{"GE", "GE医疗", "通用电气"}},
		{"奥林巴斯", []string{"奥林巴斯", "Olympus"}},
		{"富士", []string{"富士", "富士胶片", "Fujifilm"}},
		{"富士施乐", []string{"富士施乐", "Fuji Xerox", "富士胶片商业创新"}},
		{"爱普生", []string{"爱普生", "Epson"}},
		{"理光", []string{"理光", "Ricoh"}},
		{"柯尼卡美能达", []string{"柯尼卡美能达", "Konica Minolta"}},
		{"东软医疗", []string{"东软医疗", "东软医疗系统", "Neusoft Medical"}},
		{"海康威视", []string{"海康威视", "海康", "Hikvision"}},
		{"大华", []string{"大华", "大华股份", "Dahua"}},
		{"新华三", []string{"新华三", "H3C", "紫光华智"}},
		{"锐捷", []string{"锐捷", "锐捷网络", "Ruijie"}},
		{"浪潮", []string{"浪潮", "Inspur"}},
		{"曙光", []string{"曙光", "中科曙光", "Sugon"}},
		{"超聚变", []string{"超聚变", "xFusion"}},
		{"深信服", []string{"深信服", "Sangfor"}},
		{"奇安信", []string{"奇安信"}},
		{"启明星辰", []string{"启明星辰"}},
		{"绿盟", []string{"绿盟", "绿盟科技"}},
		{"天融信", []string{"天融信"}},
		{"山石网科", []string{"山石网科"}},
		{"迪普", []string{"迪普", "迪普科技"}},
		{"安恒", []string{"安恒", "安恒信息"}},
		{"联想", []string{"联想", "Lenovo", "联想智慧", "联想智慧科技", "联想开天", "联想至像"}},
		{"奔图", []string{"奔图", "Pantum"}},
		{"立思辰", []string{"立思辰", "LANXUM"}},
		{"得实", []string{"得实", "DASCOM"}},
		{"光电通", []string{"光电通", "TOEC"}},
		{"戴尔", []string{"戴尔", "Dell"}},
		{"惠普", []string{"惠普", "HP", "HPE"}},
		{"思科", []string{"思科", "Cisco"}},
		{"宇视", []string{"宇视", "宇视科技", "Uniview"}},
		{"佳能", []string{"佳能", "Canon"}},
		{"岛津", []string{"岛津", "Shimadzu"}},
		{"罗氏", []string{"罗氏", "Roche"}},
		{"雅培", []string{"雅培", "Abbott"}},
		{"贝克曼", []string{"贝克曼", "贝克曼库尔特", "Beckman"}},
		{"希森美康", []string{"希森美康", "Sysmex"}},
		{"鱼跃", []string{"鱼跃", "Yuwell"}},
		{"开立", []string{"开立", "开立医疗", "Sonoscape", "深圳开立", "开立生物"}},
		{"理邦", []string{"理邦", "Edan"}},
		{"威高", []string{"威高", "Weigao"}},
		{"万东", []string{"万东", "万东医疗", "Wandong"}},
		{"新华医疗", []string{"新华医疗", "Shinva"}},
		{"美敦力", []string{"美敦力", "Medtronic"}},
		{"史赛克", []string{"史赛克", "Stryker"}},
		{"卡尔史托斯", []string{"卡尔史托斯", "Karl Storz", "KARLSTORZ", "Storz"}},
		{"徕卡", []string{"徕卡", "Leica"}},
		{"蔡司", []string{"蔡司", "Zeiss"}},
		{"施耐德", []string{"施耐德", "Schneider"}},
		{"伊顿", []string{"伊顿", "Eaton"}},
		{"维谛", []string{"维谛", "Vertiv"}},
		{"麒麟", []string{"银河麒麟", "麒麟软件", "麒麟系统", "麒麟操作系统", "KylinOS"}},
		{"统信", []string{"统信", "统信软件", "UOS"}},
		{"达梦", []string{"达梦", "达梦数据库"}},
		{"人大金仓", []string{"人大金仓"}},
		{"格力", []string{"格力", "GREE格力", "格力电器", "Gree"}},
		{"美的", []string{"美的"}},
		{"海尔", []string{"海尔"}},
	}
	canonicalBrandRules    = compileBrandRules(canonicalBrandSpecs)
	canonicalBrandAliasMap = func() map[string]string {
		m := make(map[string]string, 128)
		for _, spec := range canonicalBrandSpecs {
			for _, alias := range spec.aliases {
				m[strings.ToLower(alias)] = spec.canonical
			}
		}
		return m
	}()
	strongTextBrandRules = compileBrandRules([]brandRuleSpec{
		{"华为", []string{"华为", "华为云", "华为海思", "Huawei"}},
		{"迈瑞", []string{"迈瑞", "迈瑞医疗", "Mindray"}},
		{"联影", []string{"联影", "联影医疗", "上海联影"}},
		{"西门子", []string{"西门子", "西门子医疗", "Siemens"}},
		{"飞利浦", []string{"飞利浦", "飞利浦医疗", "Philips"}},
		{"GE", []string{"GE医疗"}},
		{"奥林巴斯", []string{"奥林巴斯", "Olympus"}},
		{"富士", []string{"富士胶片", "Fujifilm"}},
		{"富士施乐", []string{"富士施乐", "Fuji Xerox", "富士胶片商业创新"}},
		{"爱普生", []string{"爱普生", "Epson"}},
		{"理光", []string{"理光", "Ricoh"}},
		{"柯尼卡美能达", []string{"柯尼卡美能达", "Konica Minolta"}},
		{"东软医疗", []string{"东软医疗", "东软医疗系统", "Neusoft Medical"}},
		{"海康威视", []string{"海康威视", "Hikvision"}},
		{"大华", []string{"大华股份", "Dahua"}},
		{"新华三", []string{"新华三", "H3C", "紫光华智"}},
		{"锐捷", []string{"锐捷网络", "Ruijie"}},
		{"曙光", []string{"中科曙光", "Sugon"}},
		{"超聚变", []string{"超聚变", "xFusion"}},
		{"深信服", []string{"深信服", "Sangfor"}},
		{"奇安信", []string{"奇安信"}},
		{"启明星辰", []string{"启明星辰"}},
		{"绿盟", []string{"绿盟科技"}},
		{"天融信", []string{"天融信"}},
		{"山石网科", []string{"山石网科"}},
		{"迪普", []string{"迪普科技"}},
		{"安恒", []string{"安恒信息"}},
		{"希森美康", []string{"希森美康", "Sysmex"}},
		{"贝克曼", []string{"贝克曼库尔特"}},
		{"开立", []string{"开立医疗", "Sonoscape"}},
		{"万东", []string{"万东医疗", "Wandong"}},
		{"新华医疗", []string{"新华医疗", "Shinva"}},
		{"美敦力", []string{"美敦力", "Medtronic"}},
		{"史赛克", []string{"史赛克", "Stryker"}},
		{"卡尔史托斯", []string{"卡尔史托斯", "Karl Storz", "KARLSTORZ"}},
		{"施耐德", []string{"施耐德", "Schneider"}},
		{"维谛", []string{"维谛", "Vertiv"}},
		{"麒麟", []string{"银河麒麟", "麒麟软件", "麒麟系统", "麒麟操作系统", "KylinOS"}},
		{"统信", []string{"统信软件", "UOS"}},
		{"达梦", []string{"达梦数据库"}},
		{"人大金仓", []string{"人大金仓"}},
		{"格力", []string{"GREE格力", "格力电器"}},
	})
	medicalNeusoftRe      = regexp.MustCompile(`(?i)东软|(?:^|[^A-Za-z0-9])Neusoft(?:$|[^A-Za-z0-9])`)
	fujiXeroxExcludeRe    = regexp.MustCompile(`富士(?:施乐|胶片商业创新)`)
	haikangPlaceExcludeRe = regexp.MustCompile(`海康(?:路|街|道|巷|桥|村|镇|乡|区|县|市|园|苑|广场|大厦|小区)`)
	companyBrandSuffixRe  = regexp.MustCompile(`(?:有限责任公司|股份有限公司|有限公司|集团公司|总厂|制衣厂|服装厂|器材厂|制造厂|科技公司|贸易公司|商贸公司|工程公司)$`)
)

func normalizeBrand(raw string) string {
	return search.NormalizeBrand(raw)
}

func appendMatchingBrands(dst []string, text string, rules []canonicalBrandRule, isMedical bool) []string {
	if text == "" {
		return dst
	}
	fujiMasked := ""
	fujiChecked := false
	haikangMasked := ""
	haikangChecked := false
	for _, rule := range rules {
		hay := text
		switch rule.canonical {
		case "富士":
			if !fujiChecked {
				fujiChecked = true
				if fujiXeroxExcludeRe.MatchString(text) {
					fujiMasked = fujiXeroxExcludeRe.ReplaceAllString(text, " ")
				}
			}
			if fujiMasked != "" {
				hay = fujiMasked
			}
		case "海康威视":
			if !haikangChecked {
				haikangChecked = true
				if haikangPlaceExcludeRe.MatchString(text) {
					haikangMasked = haikangPlaceExcludeRe.ReplaceAllString(text, " ")
				}
			}
			if haikangMasked != "" {
				hay = haikangMasked
			}
		}
		if rule.re.MatchString(hay) {
			dst = append(dst, rule.canonical)
		}
	}
	if isMedical && medicalNeusoftRe.MatchString(text) {
		dst = append(dst, "东软医疗")
	}
	return dst
}

func isJunkBrand(raw string) bool {
	b := strings.TrimSpace(raw)
	if b == "" || junkBrands[b] || utf8.RuneCountInString(b) > 40 {
		return true
	}
	if strings.ContainsAny(b, "。；") {
		return true
	}
	if strings.Contains(b, "需与") && strings.Contains(b, "相同") {
		return true
	}
	for _, noise := range []string{"按附件", "提供授权", "注明品牌", "品牌要求", "详见招标", "详见采购"} {
		if strings.Contains(b, noise) {
			return true
		}
	}
	if companyBrandSuffixRe.MatchString(b) {
		return true
	}
	return false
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
		b := normalizeBrand(part)
		if b != "" && !isJunkBrand(b) {
			dst = append(dst, b)
			dst = appendMatchingBrands(dst, b, canonicalBrandRules, isMedical)
		} else if b != "" && companyBrandSuffixRe.MatchString(b) {
			dst = appendMatchingBrands(dst, part, canonicalBrandRules, isMedical)
		}
	}
	return dst
}

func (f publicFactFields) brands() []string {
	var out []string
	isMedical := f.hasCategory("medical_equipment")
	if t := strings.TrimSpace(f.Title.Value); t != "" {
		out = appendMatchingBrands(out, t, strongTextBrandRules, isMedical)
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			if b := strings.TrimSpace(item.BrandRequired.Value); b != "" {
				out = appendSplitBrands(out, b, isMedical)
			}
			if n := strings.TrimSpace(item.Name.Value); n != "" {
				out = appendMatchingBrands(out, n, strongTextBrandRules, isMedical)
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					if b := strings.TrimSpace(aitem.Brand.Value); b != "" {
						out = appendSplitBrands(out, b, isMedical)
					}
					if n := strings.TrimSpace(aitem.Name.Value); n != "" {
						out = appendMatchingBrands(out, n, strongTextBrandRules, isMedical)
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
			if n := strings.TrimSpace(citem.Name.Value); n != "" {
				out = appendMatchingBrands(out, n, strongTextBrandRules, isMedical)
			}
		}
	}
	for _, kw := range f.searchKeywords() {
		out = appendMatchingBrands(out, kw, canonicalBrandRules, isMedical)
	}
	if brief := f.decisionBriefSummary(); brief != "" {
		out = appendMatchingBrands(out, brief, strongTextBrandRules, isMedical)
	}
	return uniqueCappedStrings(out, 32, 512)
}

func (f publicFactFields) requirements() []string {
	var out []string
	for _, lot := range f.Lots {
		for _, req := range lot.Requirements {
			if t := strings.TrimSpace(req.Text.Value); t != "" {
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

func (f publicFactFields) categoryCodes() []string {
	var codes []string
	suppressGuard := isPureGuardNotice(f.Title.Value)
	suppressNonMed := isNonMedicalEquipmentNotice(f.Title.Value)
	appendCode := func(raw string) {
		c := strings.TrimSpace(raw)
		if c == "" ||
			(suppressGuard && (c == "security_weak_current" || c == "it_software")) ||
			(suppressNonMed && c == "medical_equipment") {
			return
		}
		codes = append(codes, c)
	}
	for _, sc := range f.SubjectCategories {
		appendCode(sc.Category.Code)
	}
	for _, lot := range f.Lots {
		for _, item := range lot.Items {
			for _, cat := range item.Categories {
				appendCode(cat.Code)
			}
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					for _, cat := range aitem.Categories {
						appendCode(cat.Code)
					}
				}
			}
		}
	}
	if f.Contract != nil {
		for _, citem := range f.Contract.Items {
			for _, cat := range citem.Categories {
				appendCode(cat.Code)
			}
		}
	}
	return uniqueCappedStrings(codes, 8, 128)
}

func (f publicFactFields) semanticTags() []string {
	var tags []string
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

func buildNoticeHit(ref searchapi.PublicRef, f publicFactFields) searchapi.PublicHit {
	hit := searchapi.PublicHit{
		Ref:   ref,
		Title: strings.TrimSpace(f.Title.Value),
	}
	reg := f.effectiveRegionCode()
	summary := &searchapi.PublicHitSummary{
		NoticeType:          truncateUTF8Bytes(string(f.NoticeType), 64),
		ProcurementCategory: truncateUTF8Bytes(f.effectiveProcurementCategory(), 64),
		Region:              truncateUTF8Bytes(reg, 64),
		RegionName:          regionCodeToName(reg),
		Categories:          f.categoryCodes(),
		EvaluationMethod:    f.firstEvaluationMethod(),
		Brands:              uniqueCappedStrings(f.brands(), 8, 512),
	}
	if buyerName := safeOrgName(f.Buyer); buyerName != "" {
		summary.Buyer = truncateUTF8Bytes(buyerName, 512)
	}
	winnerNames, _ := f.winners()
	summary.Winners = uniqueCappedStrings(winnerNames, 5, 512)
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
		s.PrimaryEvidenceID != "" || s.ProjectID != "" || s.ProjectStage != "" || s.ProjectNoticeCount != nil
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
	out = append(out, winnerNames...)
	out = append(out, f.candidates()...)
	out = append(out, winnerUSCCs...)
	out = append(out, f.requirements()...)
	for _, lot := range f.Lots {
		if n := strings.TrimSpace(lot.Name.Value); n != "" {
			out = append(out, n)
		}
		for _, item := range lot.Items {
			out = append(out, item.Name.Value, item.Spec.Value, item.BrandRequired.Value, item.ModelRequired.Value)
		}
		if lot.Conditions != nil {
			out = append(out, lot.Conditions.Scope.Value)
		}
		for _, brList := range [][]publicBidResultFields{lot.BidResults, lot.Winners} {
			for _, br := range brList {
				for _, aitem := range br.AwardedItems {
					out = append(out, aitem.Name.Value, aitem.Spec.Value, aitem.Brand.Value, aitem.Model.Value)
				}
			}
		}
	}
	if f.Contract != nil {
		if f.Contract.Conditions != nil {
			out = append(out, f.Contract.Conditions.Scope.Value)
		}
		for _, citem := range f.Contract.Items {
			out = append(out, citem.Name.Value, citem.Spec.Value, citem.Brand.Value, citem.Model.Value)
		}
	}
	if f.Acceptance != nil {
		out = append(out, f.Acceptance.Scope.Value)
	}
	out = append(out, f.semanticTags()...)
	out = append(out, f.searchKeywords()...)
	out = append(out, f.brands()...)
	for _, fa := range f.FlexibleAttributes {
		k := truncateUTF8Bytes(fa.Key, 64)
		v := truncateUTF8Bytes(fa.Value, 256)
		if k != "" && v != "" {
			out = append(out, k+": "+v, k, v)
		}
	}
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
	name := safeOrgName(org)
	return name != "" && tokensMatchAny([]string{name}, needle)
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

func (f publicFactFields) matches(q searchapi.PublicQuery, ref searchapi.PublicRef, discovery map[string]bool) bool {
	if f.Classification != contracts.PublicFactMetaClassificationPublic || f.Domain != ref.Domain ||
		(q.Kind != "" && q.Kind != ref.Kind) || (q.Domain != "" && q.Domain != ref.Domain) {
		return false
	}
	for _, tag := range f.RightsTags {
		if !discovery[tag] {
			return false
		}
	}
	winnerNames, winnerUSCCs := f.winners()
	if q.Identifier != "" && !f.hasIdentifier(q.Identifier, ref.ID, winnerUSCCs) {
		return false
	}
	procCat := f.effectiveProcurementCategory()
	method := strings.TrimSpace(f.Method)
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
		(q.TradingSystem != "" && q.TradingSystem != tradingSys) ||
		(len(q.TradingSystems) != 0 && !slices.Contains(q.TradingSystems, tradingSys)) ||
		((q.ProjectID != "" || q.ProjectStage != "" || len(q.ProjectStages) != 0 || len(q.ExcludeProjectStages) != 0 || q.SMEReserved != nil || q.ExcludeSMEReserved != nil) && ref.Kind != searchapi.PublicNotice) ||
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
	if q.Winner != "" {
		cands := f.candidates()
		competitors := make([]string, 0, len(winnerNames)+len(cands))
		competitors = append(competitors, winnerNames...)
		competitors = append(competitors, cands...)
		if !tokensMatchAny(competitors, q.Winner) {
			return false
		}
	}
	if q.FundingSource != "" && !tokensMatchAny([]string{f.FundingSource.Value}, q.FundingSource) {
		return false
	}
	if q.Brand != "" && !tokensMatchAny(f.brands(), normalizeBrand(q.Brand)) {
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
	searchable := f.searchableTexts(ref.ID, winnerNames, winnerUSCCs)
	if !keywordFiltersMatch(searchable, []string{f.Title.Value}, q) {
		return false
	}
	return q.Text == "" || textQueryMatches(searchable, nil, q.Text)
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

func (f publicFactFields) effectiveProjectStage() string {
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

func (f publicFactFields) effectivePublishedAt() (time.Time, bool) {
	eff, _, _, ok := f.effectivePublishedAtWithProvenance()
	return eff, ok
}
