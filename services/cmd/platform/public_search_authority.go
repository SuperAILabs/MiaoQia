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

	"github.com/superailabs/miaoqia/services/contracts"
	dataapi "github.com/superailabs/miaoqia/services/contracts/apis/data-api"
	"github.com/superailabs/miaoqia/services/kernel/dataread"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type publicSearchAuthority struct {
	reader    dataread.Reader
	discovery map[string]bool
}

var _ searchapi.PublicAuthority = publicSearchAuthority{}
var publicDiscoverySource = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,95}$`)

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
	var workers sync.WaitGroup
	parallelism := min(8, len(refs))
	hits := make([]searchapi.PublicHit, len(refs))
	for offset := range parallelism {
		workers.Go(func() {
			for i := offset; i < len(refs) && work.Err() == nil; i += parallelism {
				hit, err := a.confirmRef(work, query, refs[i])
				if err != nil {
					cancel(err)
					return
				}
				hits[i] = hit
			}
		})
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
		allowed, err := a.confirmCandidate(ctx, q, ref, fact)
		if allowed && err == nil {
			return searchapi.PublicHit{Ref: ref}, nil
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
	return q.ProcurementCategory != "" || q.Category != "" || q.Method != "" ||
		q.TradingSystem != "" || q.Buyer != "" || q.Agency != "" || q.ProjectOwner != "" ||
		q.Winner != "" || q.FundingSource != "" || q.MinBudgetCNY != nil || q.MaxBudgetCNY != nil ||
		q.MinAwardCNY != nil || q.MaxAwardCNY != nil || q.DeadlineFrom != nil || q.DeadlineBefore != nil
}

func (a publicSearchAuthority) confirmOrganization(ctx context.Context, q searchapi.PublicQuery, ref searchapi.PublicRef, request dataapi.PublicOrganizationRequest) (searchapi.PublicHit, error) {
	var hit searchapi.PublicHit
	if q.Region != "" || q.NoticeType != "" || q.From != nil || q.Before != nil || hasProcurementMetaFilter(q) {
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
		(q.Identifier != "" && q.Identifier != ref.ID && q.Identifier != value.Uscc) ||
		(q.Text != "" && !strings.Contains(strings.ToLower(value.Name), strings.ToLower(q.Text))) {
		return hit, nil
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
	if !a.discoveryAllows(value.RightsTags) ||
		(q.Identifier != "" && q.Identifier != ref.ID && !slices.Contains(value.Metadata.Identifiers, q.Identifier)) ||
		(q.Region != "" && !regionMatches(value.Metadata.Region.Or(""), q.Region)) ||
		(q.NoticeType != "" && q.NoticeType != value.Metadata.NoticeType.Or("")) ||
		(q.Text != "" && !strings.Contains(strings.ToLower(value.Text), strings.ToLower(q.Text))) {
		return hit, nil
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

func (a publicSearchAuthority) confirmCandidate(ctx context.Context, query searchapi.PublicQuery, ref searchapi.PublicRef, request dataapi.FactRequest) (bool, error) {
	version, _ := request.Version.Get()
	fixed, err := a.reader.ReadFact(ctx, request)
	if err != nil || fixed == nil {
		return false, publicReaderError(err)
	}
	request.Version.SetToNull()
	current, err := a.reader.ReadFact(ctx, request)
	if err != nil || current == nil {
		return false, publicReaderError(err)
	}
	if fixed.Fact.ID != ref.ID || current.Fact.ID != ref.ID {
		return false, searchapi.ErrPublicUnavailable
	}
	if fixed.Fact.Version != version {
		return false, searchapi.ErrPublicUnavailable
	}
	if current.Fact.Version != version {
		return false, nil
	}

	fixedFields, err := publicDiscoveryFields(fixed.Fact)
	if err != nil {
		return false, err
	}
	currentFields, err := publicDiscoveryFields(current.Fact)
	if err != nil {
		return false, err
	}
	return fixedFields.matches(query, ref, a.discovery) && currentFields.matches(query, ref, a.discovery), nil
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
	NameRaw string `json:"name_raw"`
	USCC    string `json:"uscc"`
}

type publicMoneyField struct {
	Value    string `json:"value"`
	Currency string `json:"currency"`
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
	FundingSource        contracts.Text                         `json:"funding_source"`
	Budget               *publicMoneyField                      `json:"budget"`
	MaxPrice             *publicMoneyField                      `json:"max_price"`
	AwardAmount          *publicMoneyField                      `json:"award_amount"`
	ResultDetailsPending bool                                   `json:"result_details_pending"`
	PublishedAt          *contracts.Instant                     `json:"published_at"`
	SubjectCategories    []struct {
		Category struct {
			Code string `json:"code"`
		} `json:"category"`
	} `json:"subject_categories"`
	Lots []struct {
		Items []struct {
			Categories []struct {
				Code string `json:"code"`
			} `json:"categories"`
		} `json:"items"`
		Deadlines []struct {
			Type string             `json:"type"`
			At   *contracts.Instant `json:"at"`
		} `json:"deadlines"`
		BidResults []struct {
			Stage             string            `json:"stage"`
			ResultKind        string            `json:"result_kind"`
			IsWinner          *bool             `json:"is_winner"`
			PriceKind         string            `json:"price_kind"`
			Price             *publicMoneyField `json:"price"`
			Bidder            *publicOrgField   `json:"bidder"`
			ConsortiumMembers []publicOrgField  `json:"consortium_members"`
		} `json:"bid_results"`
	} `json:"lots"`
	Contract *struct {
		AmountKind string            `json:"amount_kind"`
		Amount     *publicMoneyField `json:"amount"`
		Supplier   *publicOrgField   `json:"supplier"`
	} `json:"contract"`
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

func regionMatches(factCode, queryCode string) bool {
	if queryCode == "" {
		return true
	}
	if factCode == "" {
		return false
	}
	if factCode == queryCode {
		return true
	}
	if isSixDigits(factCode) && isSixDigits(queryCode) {
		if strings.HasSuffix(queryCode, "0000") {
			return factCode[:2] == queryCode[:2]
		}
		if strings.HasSuffix(queryCode, "00") {
			return factCode[:4] == queryCode[:4]
		}
	}
	return false
}

var maxAuthorityCNYRat = new(big.Rat).SetInt64(1_000_000_000_000_000)

func parseCNYRat(m *publicMoneyField) (*big.Rat, bool) {
	if m == nil || m.Currency != "CNY" {
		return nil, false
	}
	raw := strings.TrimSpace(m.Value)
	if raw == "" || strings.Contains(raw, "/") {
		return nil, false
	}
	r, ok := new(big.Rat).SetString(raw)
	if !ok {
		return nil, false
	}
	return r, true
}

// quantizeCNYRat mirrors Python Decimal.quantize(Decimal("0.01")) (ROUND_HALF_EVEN)
// and enforces 0 <= value <= 1e15 on the final summed amount with zero int64 overflow.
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
	if f.AwardAmount != nil {
		return parseCNYAmount(f.AwardAmount)
	}
	if f.NoticeType == "contract" {
		if f.Contract == nil || f.Contract.AmountKind == "ceiling" || f.Contract.AmountKind == "estimated" {
			return 0, false
		}
		return parseCNYAmount(f.Contract.Amount)
	}
	if f.NoticeType != "award" || f.ResultDetailsPending {
		return 0, false
	}
	total := new(big.Rat)
	winners := 0
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Stage == "award" && br.ResultKind != "framework_shortlist" && (br.IsWinner == nil || *br.IsWinner) {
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
	return quantizeCNYRat(total)
}

func (f publicFactFields) winners() (names []string, usccs []string) {
	for _, lot := range f.Lots {
		for _, br := range lot.BidResults {
			if br.Stage == "award" || (br.IsWinner != nil && *br.IsWinner) {
				if br.Bidder != nil {
					if n := strings.TrimSpace(br.Bidder.NameRaw); n != "" {
						names = append(names, n)
					}
					if u := strings.TrimSpace(br.Bidder.USCC); u != "" {
						usccs = append(usccs, u)
					}
				}
				for _, m := range br.ConsortiumMembers {
					if n := strings.TrimSpace(m.NameRaw); n != "" {
						names = append(names, n)
					}
					if u := strings.TrimSpace(m.USCC); u != "" {
						usccs = append(usccs, u)
					}
				}
			}
		}
	}
	if f.NoticeType == "contract" && f.Contract != nil && f.Contract.Supplier != nil {
		if n := strings.TrimSpace(f.Contract.Supplier.NameRaw); n != "" {
			names = append(names, n)
		}
		if u := strings.TrimSpace(f.Contract.Supplier.USCC); u != "" {
			usccs = append(usccs, u)
		}
	}
	return names, usccs
}

func (f publicFactFields) hasCategory(code string) bool {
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
	}
	return false
}

func (f publicFactFields) earliestBidSubmission() (time.Time, bool) {
	var earliest time.Time
	found := false
	for _, lot := range f.Lots {
		for _, ddl := range lot.Deadlines {
			if ddl.Type == "bid_submission" && ddl.At != nil && !ddl.At.Value.IsZero() {
				if !found || ddl.At.Value.Before(earliest) {
					earliest = ddl.At.Value
					found = true
				}
			}
		}
	}
	return earliest, found
}

func (f publicFactFields) hasIdentifier(id string, refID string, winnerUSCCs []string) bool {
	if id == refID || id == strings.TrimSpace(f.NoticeCode.Value) ||
		id == strings.TrimSpace(f.ProjectCode.Value) || id == strings.TrimSpace(f.ApprovalCode.Value) {
		return true
	}
	for _, org := range []*publicOrgField{f.Buyer, f.Agency, f.ProjectOwner} {
		if org != nil && id == strings.TrimSpace(org.USCC) {
			return true
		}
	}
	return slices.Contains(winnerUSCCs, id)
}

func orgNameMatches(org *publicOrgField, needle string) bool {
	if needle == "" {
		return true
	}
	return org != nil && strings.Contains(strings.ToLower(org.NameRaw), strings.ToLower(needle))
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
	if !regionMatches(f.Region.Code, q.Region) ||
		(q.NoticeType != "" && q.NoticeType != string(f.NoticeType)) ||
		(q.ProcurementCategory != "" && q.ProcurementCategory != strings.TrimSpace(f.ProcurementCategory)) ||
		(q.Category != "" && !f.hasCategory(q.Category)) ||
		(q.Method != "" && q.Method != strings.TrimSpace(f.Method)) ||
		(q.TradingSystem != "" && q.TradingSystem != strings.TrimSpace(f.TradingSystem)) {
		return false
	}
	if !orgNameMatches(f.Buyer, q.Buyer) || !orgNameMatches(f.Agency, q.Agency) ||
		!orgNameMatches(f.ProjectOwner, q.ProjectOwner) {
		return false
	}
	if q.Winner != "" {
		needle := strings.ToLower(q.Winner)
		matched := false
		for _, w := range winnerNames {
			if strings.Contains(strings.ToLower(w), needle) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	if q.FundingSource != "" && !strings.Contains(strings.ToLower(f.FundingSource.Value), strings.ToLower(q.FundingSource)) {
		return false
	}
	if q.MinBudgetCNY != nil || q.MaxBudgetCNY != nil {
		budget, ok := parseCNYAmount(f.Budget)
		if !amountInRange(budget, ok, q.MinBudgetCNY, q.MaxBudgetCNY) {
			return false
		}
	}
	if q.MinAwardCNY != nil || q.MaxAwardCNY != nil {
		award, ok := f.deriveAwardCNY()
		if !amountInRange(award, ok, q.MinAwardCNY, q.MaxAwardCNY) {
			return false
		}
	}
	if q.From != nil || q.Before != nil {
		if f.PublishedAt == nil || f.PublishedAt.Value.IsZero() ||
			(q.From != nil && f.PublishedAt.Value.Before(*q.From)) ||
			(q.Before != nil && !f.PublishedAt.Value.Before(*q.Before)) {
			return false
		}
	}
	if q.DeadlineFrom != nil || q.DeadlineBefore != nil {
		ddl, ok := f.earliestBidSubmission()
		if !ok ||
			(q.DeadlineFrom != nil && ddl.Before(*q.DeadlineFrom)) ||
			(q.DeadlineBefore != nil && !ddl.Before(*q.DeadlineBefore)) {
			return false
		}
	}
	return q.Text == "" || strings.Contains(strings.ToLower(f.Title.Value), strings.ToLower(q.Text))
}
