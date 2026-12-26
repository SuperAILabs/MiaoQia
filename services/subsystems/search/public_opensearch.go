package search

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"golang.org/x/sync/singleflight"

	"github.com/superailabs/miaoqia/services/kernel/canon"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

const (
	maxPublicIndexResponse = 1 << 20
	maxPublicCandidates    = 256
	publicPITLifetime      = "60s"
)

var (
	publicNamespace = regexp.MustCompile(`^[a-z][a-z0-9-]{0,39}$`)
	generationID    = regexp.MustCompile(`^[0-9a-f]{32}$`)
	errPublicPIT    = errors.New("search: public search snapshot expired")
)

// ErrPublicIndexUnpublished indicates that the configured alias has no target.
var ErrPublicIndexUnpublished = errors.New("search: public index has no active alias")

// PublicOpenSearch is scoped to one dedicated public index namespace. The caller
// supplies the role-specific authenticated transport and its OpenSearch endpoint.
type PublicOpenSearch struct {
	base   *url.URL
	client http.Client
	prefix string
	alias  string

	effIdxMu     sync.Mutex
	effIdxGen    string
	effIdxVal    time.Time
	effIdxExpiry time.Time
	effIdxFlight singleflight.Group
}

func NewPublicOpenSearch(endpoint, namespace string, client *http.Client) (*PublicOpenSearch, error) {
	base, err := url.Parse(endpoint)
	if err != nil || base.Host == "" || base.User != nil || base.RawQuery != "" || base.Fragment != "" ||
		(base.Scheme != "https" && base.Scheme != "http") || client == nil || !publicNamespace.MatchString(namespace) {
		return nil, errors.New("search: invalid OpenSearch configuration")
	}
	prefix := "mq-public-" + namespace + "-"
	copy := *client
	copy.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &PublicOpenSearch{base: base, client: copy, prefix: prefix, alias: prefix + "current"}, nil
}

// PublicMutation uses an owner-supplied strictly monotone revision per kind,
// domain and stable ID. Version identifies the exact owner record; Revision is
// its ordering token for the projection, including withdrawals and merges.
type PublicMutation struct {
	Ref                   api.PublicRef
	Revision              int64
	Withdrawn             bool
	SourceIDs             []string
	Identifiers           []string
	Region                string
	NoticeType            string
	ProcurementCategory   string
	Categories            []string
	Method                string
	TradingSystem         string
	ClusterID             string
	IsContentDup          *bool
	IsClusterRep          *bool
	DedupRoles            []string
	ProjectID             string
	ProjectGroupKey       string
	ProjectStage          string
	ProjectNoticeCount    *int64
	HasOpenLots           *bool
	ProjectSMEReserved    *bool
	Buyer                 string
	Buyers                []string
	BuyerEntities         []api.PublicBuyerEntity
	Agency                string
	ProjectOwner          string
	Winners                 []string
	WinnerEntries           []api.PublicWinnerEntry
	Candidates              []string
	BidEntries              []api.PublicBidEntry
	SingleSourceSupplier    string
	FundingSource           string
	LotNames                []string
	ItemNames               []string
	ItemSpecs               []string
	Brands                  []string
	BrandEntries            []api.PublicBrandEntry
	Requirements            []string
	Scopes                  []string
	SMEPolicies             []string
	EvaluationMethods       []string
	SemanticTags            []string
	SearchKeywords          []string
	FlexibleAttributes      []string
	DecisionBrief           string
	ConsortiumAllowed       *bool
	AuthorizationRequired   *bool
	SMEReserved             *bool
	BudgetCNY               *float64
	MaxPriceCNY             *float64
	AwardAmountCNY           *float64
	EffectiveAmountCNY       *float64
	ProjectEffectiveAmountCNY *float64
	ActiveBudgetCNY          *float64
	ActiveMaxPriceCNY       *float64
	ActiveAwardAmountCNY    *float64
	ActiveEffectiveAmountCNY *float64
	CandidateRank1AmountCNY *float64
	PublishedAt             *time.Time
	PublishedAtSource       string
	ObservedAt              *time.Time
	BidSubmissionAt         *time.Time
	DocObtainEndAt          *time.Time
	Title                   string
	Text                    string
}

type publicDocument struct {
	Ref                     api.PublicRef        `json:"ref"`
	Key                     string               `json:"key"`
	Withdrawn               bool                 `json:"withdrawn"`
	SourceIDs               []string             `json:"source_ids,omitempty"`
	Identifiers             []string             `json:"identifiers,omitempty"`
	Region                  []string             `json:"region,omitempty"`
	NoticeType              string               `json:"notice_type,omitempty"`
	ProcurementCategory     string               `json:"procurement_category,omitempty"`
	Categories              []string             `json:"categories,omitempty"`
	Method                  string               `json:"method,omitempty"`
	TradingSystem           string               `json:"trading_system,omitempty"`
	ClusterID               string               `json:"cluster_id,omitempty"`
	IsContentDup            *bool                `json:"is_content_dup,omitempty"`
	IsClusterRep            *bool                `json:"is_cluster_rep,omitempty"`
	DedupRoles              []string             `json:"dedup_roles,omitempty"`
	ProjectID               string               `json:"project_id,omitempty"`
	ProjectGroupKey         string               `json:"project_group_key,omitempty"`
	ProjectStage            string               `json:"project_stage,omitempty"`
	ProjectNoticeCount      *int64               `json:"project_notice_count,omitempty"`
	HasOpenLots             *bool                `json:"has_open_lots,omitempty"`
	ProjectSMEReserved      *bool                `json:"project_sme_reserved,omitempty"`
	Buyer                   string               `json:"-"`
	BuyerField              any                  `json:"buyer,omitempty"`
	Agency                  string                  `json:"agency,omitempty"`
	ProjectOwner            string                  `json:"project_owner,omitempty"`
	BuyerEntities           []api.PublicBuyerEntity `json:"buyer_entities,omitempty"`
	Winners                 []string                `json:"winners,omitempty"`
	WinnerEntries           []api.PublicWinnerEntry `json:"winner_entries,omitempty"`
	Candidates              []string                `json:"candidates,omitempty"`
	BidEntries              []api.PublicBidEntry `json:"bid_entries,omitempty"`
	SingleSourceSupplier    string               `json:"single_source_supplier,omitempty"`
	FundingSource           string               `json:"funding_source,omitempty"`
	LotNames                []string             `json:"lot_names,omitempty"`
	ItemNames               []string               `json:"item_names,omitempty"`
	ItemSpecs               []string               `json:"item_specs,omitempty"`
	Brands                  []string               `json:"brands,omitempty"`
	BrandEntries            []api.PublicBrandEntry `json:"brand_entries,omitempty"`
	Requirements            []string               `json:"requirements,omitempty"`
	Scopes                  []string             `json:"scopes,omitempty"`
	SMEPolicies             []string             `json:"sme_policies,omitempty"`
	EvaluationMethods       []string             `json:"evaluation_methods,omitempty"`
	SemanticTags            []string             `json:"semantic_tags,omitempty"`
	SearchKeywords          []string             `json:"search_keywords,omitempty"`
	FlexibleAttributes      []string             `json:"flexible_attributes,omitempty"`
	DecisionBrief           string               `json:"decision_brief,omitempty"`
	ConsortiumAllowed       *bool                `json:"consortium_allowed,omitempty"`
	AuthorizationRequired   *bool                `json:"authorization_required,omitempty"`
	SMEReserved             *bool                `json:"sme_reserved,omitempty"`
	BudgetCNY                *float64             `json:"budget_cny,omitempty"`
	MaxPriceCNY              *float64             `json:"max_price_cny,omitempty"`
	AwardAmountCNY            *float64             `json:"award_amount_cny,omitempty"`
	EffectiveAmountCNY        *float64             `json:"effective_amount_cny,omitempty"`
	ProjectEffectiveAmountCNY *float64             `json:"project_effective_amount_cny,omitempty"`
	ActiveBudgetCNY           *float64             `json:"active_budget_cny,omitempty"`
	ActiveMaxPriceCNY        *float64             `json:"active_max_price_cny,omitempty"`
	ActiveAwardAmountCNY     *float64             `json:"active_award_amount_cny,omitempty"`
	ActiveEffectiveAmountCNY *float64             `json:"active_effective_amount_cny,omitempty"`
	CandidateRank1AmountCNY  *float64             `json:"candidate_rank1_amount_cny,omitempty"`
	PublishedAt             *time.Time           `json:"published_at,omitempty"`
	ObservedAt              *time.Time           `json:"observed_at,omitempty"`
	EffectivePublishedAt    *time.Time           `json:"effective_published_at,omitempty"`
	PublishedAtSource       string               `json:"published_at_source,omitempty"`
	PublishedAtEstimated    *bool                `json:"published_at_estimated,omitempty"`
	PublishedDayCST         *int                 `json:"published_day_cst,omitempty"`
	PublishedProvenanceRank *int                 `json:"published_provenance_rank,omitempty"`
	BidSubmissionAt         *time.Time           `json:"bid_submission_at,omitempty"`
	DocObtainEndAt          *time.Time           `json:"doc_obtain_end_at,omitempty"`
	Title                   string               `json:"title,omitempty"`
	Text                    string               `json:"text,omitempty"`
	Digest                  string               `json:"digest,omitempty"`
}

func validPublicKind(kind api.PublicKind) bool {
	switch kind {
	case api.PublicNotice, api.PublicChunk, api.PublicFact, api.PublicEntity:
		return true
	default:
		return false
	}
}

func validPublicRef(ref api.PublicRef) bool {
	return validPublicKind(ref.Kind) && ref.Domain != "" && len(ref.Domain) <= 128 &&
		ref.ID != "" && len(ref.ID) <= 512 && ref.Version != "" && len(ref.Version) <= 256 &&
		utf8.ValidString(ref.Domain) && utf8.ValidString(ref.ID) && utf8.ValidString(ref.Version)
}

func publicKey(ref api.PublicRef) string {
	basis, _ := json.Marshal([]string{string(ref.Kind), ref.Domain, ref.ID})
	sum := sha256.Sum256(basis)
	return hex.EncodeToString(sum[:])
}

func regionHierarchy(code string) []string {
	if code == "" || code == "000000" {
		return nil
	}
	if code == "100000" {
		return []string{"100000"}
	}
	// Expand 6-digit GB/T 2260 administrative codes so province/city queries
	// match nested district/city records cleanly with exact keyword terms.
	if IsSixDigits(code) {
		out := []string{code}
		city := code[:4] + "00"
		if city != code {
			out = append(out, city)
		}
		province := code[:2] + "0000"
		if province != code && province != city {
			out = append(out, province)
		}
		return out
	}
	return []string{code}
}

func (m PublicMutation) document() (publicDocument, error) {
	if !validPublicRef(m.Ref) || m.Revision < 1 {
		return publicDocument{}, errors.New("search: projection requires a fixed reference and positive revision")
	}
	doc := publicDocument{Ref: m.Ref, Key: publicKey(m.Ref), Withdrawn: m.Withdrawn}
	if !m.Withdrawn {
		if !validPublicAmount(m.BudgetCNY) || !validPublicAmount(m.MaxPriceCNY) ||
			!validPublicAmount(m.AwardAmountCNY) || !validPublicAmount(m.EffectiveAmountCNY) || !validPublicAmount(m.ProjectEffectiveAmountCNY) ||
			!validPublicAmount(m.ActiveBudgetCNY) || !validPublicAmount(m.ActiveMaxPriceCNY) ||
			!validPublicAmount(m.ActiveAwardAmountCNY) || !validPublicAmount(m.ActiveEffectiveAmountCNY) ||
			!validPublicAmount(m.CandidateRank1AmountCNY) ||
			(m.ProjectNoticeCount != nil && *m.ProjectNoticeCount < 1) {
			return publicDocument{}, errors.New("search: projection amount or project count out of bounds")
		}
		doc.SourceIDs = m.SourceIDs
		doc.Identifiers = m.Identifiers
		doc.Region = regionHierarchy(m.Region)
		doc.NoticeType = m.NoticeType
		doc.ProcurementCategory = m.ProcurementCategory
		doc.Categories = m.Categories
		doc.Method = m.Method
		doc.TradingSystem = m.TradingSystem
		doc.ProjectID = m.ProjectID
		if m.Ref.Kind == api.PublicNotice {
			doc.ClusterID = m.ClusterID
			isDup := false
			if m.IsContentDup != nil {
				isDup = *m.IsContentDup
			}
			isRep := !isDup
			if m.IsClusterRep != nil {
				isRep = *m.IsClusterRep
			}
			doc.IsContentDup = &isDup
			doc.IsClusterRep = &isRep
			if len(m.DedupRoles) > 0 {
				doc.DedupRoles = m.DedupRoles
			} else if m.IsClusterRep == nil && m.ClusterID == "" && !isDup {
				roles := []string{"cluster_rep", "stage_rep"}
				if m.BudgetCNY != nil || m.MaxPriceCNY != nil {
					roles = append(roles, "budget_active")
				}
				doc.DedupRoles = roles
			}
		}
		if m.ProjectGroupKey != "" {
			doc.ProjectGroupKey = m.ProjectGroupKey
		} else if m.ProjectID != "" {
			doc.ProjectGroupKey = m.ProjectID
		} else if m.Ref.Kind == api.PublicNotice {
			doc.ProjectGroupKey = m.Ref.ID
		}
		doc.ProjectStage = m.ProjectStage
		doc.ProjectNoticeCount = m.ProjectNoticeCount
		doc.HasOpenLots = m.HasOpenLots
		doc.ProjectSMEReserved = m.ProjectSMEReserved
		var buyers []string
		seenBuyers := make(map[string]bool)
		addBuyer := func(raw string) {
			trimmed := strings.TrimSpace(raw)
			if trimmed == "" {
				return
			}
			low := strings.ToLower(trimmed)
			if !seenBuyers[low] {
				seenBuyers[low] = true
				buyers = append(buyers, trimmed)
			}
		}
		if len(m.Buyers) > 0 {
			for _, b := range m.Buyers {
				addBuyer(b)
			}
		} else if m.Buyer != "" {
			split := canon.SplitConsortiumOrgs(m.Buyer)
			if len(split) > 0 {
				for _, b := range split {
					addBuyer(b)
				}
			} else {
				addBuyer(m.Buyer)
			}
		}
		if len(buyers) > 0 {
			doc.Buyer = buyers[0]
			if len(buyers) == 1 {
				doc.BuyerField = buyers[0]
			} else {
				doc.BuyerField = buyers
			}
		}
		doc.Agency = m.Agency
		doc.ProjectOwner = m.ProjectOwner
		doc.BuyerEntities = m.BuyerEntities
		doc.Winners = m.Winners
		doc.WinnerEntries = m.WinnerEntries
		doc.Candidates = m.Candidates
		doc.BidEntries = m.BidEntries
		doc.SingleSourceSupplier = m.SingleSourceSupplier
		doc.FundingSource = m.FundingSource
		doc.LotNames = m.LotNames
		doc.ItemNames = m.ItemNames
		doc.ItemSpecs = m.ItemSpecs
		doc.Brands = m.Brands
		doc.BrandEntries = m.BrandEntries
		doc.Requirements = m.Requirements
		doc.Scopes = m.Scopes
		doc.SMEPolicies = m.SMEPolicies
		doc.EvaluationMethods = m.EvaluationMethods
		doc.SemanticTags = m.SemanticTags
		doc.SearchKeywords = m.SearchKeywords
		doc.FlexibleAttributes = m.FlexibleAttributes
		doc.DecisionBrief = m.DecisionBrief
		doc.ConsortiumAllowed = m.ConsortiumAllowed
		doc.AuthorizationRequired = m.AuthorizationRequired
		doc.SMEReserved = m.SMEReserved
		doc.BudgetCNY = m.BudgetCNY
		doc.MaxPriceCNY = m.MaxPriceCNY
		doc.AwardAmountCNY = m.AwardAmountCNY
		doc.EffectiveAmountCNY = m.EffectiveAmountCNY
		doc.ProjectEffectiveAmountCNY = m.ProjectEffectiveAmountCNY
		doc.ActiveBudgetCNY = m.ActiveBudgetCNY
		doc.ActiveMaxPriceCNY = m.ActiveMaxPriceCNY
		doc.ActiveAwardAmountCNY = m.ActiveAwardAmountCNY
		doc.ActiveEffectiveAmountCNY = m.ActiveEffectiveAmountCNY
		doc.CandidateRank1AmountCNY = m.CandidateRank1AmountCNY
		doc.PublishedAt = m.PublishedAt
		doc.ObservedAt = m.ObservedAt
		if eff, resolvedSource, est, dayCST, provRank := ResolveEffectivePublishedAt(m.PublishedAt, m.PublishedAtSource, m.ObservedAt); !eff.IsZero() {
			doc.EffectivePublishedAt = &eff
			doc.PublishedAtSource = resolvedSource
			doc.PublishedAtEstimated = &est
			doc.PublishedDayCST = &dayCST
			doc.PublishedProvenanceRank = &provRank
		}
		doc.BidSubmissionAt = m.BidSubmissionAt
		doc.DocObtainEndAt = m.DocObtainEndAt
		doc.Title = m.Title
		doc.Text = m.Text
	}
	body, err := json.Marshal(doc)
	if err != nil {
		return publicDocument{}, err
	}
	sum := sha256.Sum256(body)
	doc.Digest = hex.EncodeToString(sum[:])
	return doc, nil
}

// Use OpenSearch's built-in CJK analyzer so installation needs no extra plugin.
// Only projection fields are accepted. Text is indexed without storing its original value.
func (s *PublicOpenSearch) create(ctx context.Context, generation string) error {
	mapping := json.RawMessage(`{
	    "dynamic": "strict",
	    "_source": {"includes": ["ref", "digest"]},
	    "properties": {
	      "ref": {"properties": {
	        "kind": {"type": "keyword"}, "domain": {"type": "keyword"},
	        "id": {"type": "keyword", "index": false},
	        "version": {"type": "keyword", "index": false}
	      }},
	      "key": {"type": "keyword"},
	      "withdrawn": {"type": "boolean"},
	      "source_ids": {"type": "keyword"},
	      "identifiers": {"type": "keyword"},
	      "region": {"type": "keyword"},
	      "notice_type": {"type": "keyword"},
	      "procurement_category": {"type": "keyword"},
	      "categories": {"type": "keyword"},
	      "method": {"type": "keyword"},
	      "trading_system": {"type": "keyword"},
	      "project_id": {"type": "keyword"},
	      "cluster_id": {"type": "keyword"},
	      "is_content_dup": {"type": "boolean"},
	      "is_cluster_rep": {"type": "boolean"},
	      "dedup_roles": {"type": "keyword"},
	      "project_group_key": {"type": "keyword"},
	      "project_stage": {"type": "keyword"},
	      "project_notice_count": {"type": "integer"},
	      "has_open_lots": {"type": "boolean"},
	      "project_sme_reserved": {"type": "boolean"},
	      "buyer": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "agency": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "project_owner": {"type": "text", "analyzer": "cjk"},
	      "winners": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "candidates": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "single_source_supplier": {"type": "text", "analyzer": "cjk"},
	      "funding_source": {"type": "text", "analyzer": "cjk"},
	      "lot_names": {"type": "text", "analyzer": "cjk"},
	      "item_names": {"type": "text", "analyzer": "cjk"},
	      "item_specs": {"type": "text", "analyzer": "cjk"},
	      "brands": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "requirements": {"type": "text", "analyzer": "cjk"},
	      "scopes": {"type": "text", "analyzer": "cjk"},
	      "sme_policies": {"type": "text", "analyzer": "cjk"},
	      "evaluation_methods": {"type": "keyword"},
	      "semantic_tags": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "search_keywords": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	      "flexible_attributes": {"type": "text", "analyzer": "cjk"},
	      "decision_brief": {"type": "text", "analyzer": "cjk"},
	      "consortium_allowed": {"type": "boolean"},
	      "authorization_required": {"type": "boolean"},
	      "sme_reserved": {"type": "boolean"},
	      "budget_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "max_price_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "award_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "effective_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "project_effective_amount_cny": {"type": "double"},
	      "active_budget_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "active_max_price_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "active_award_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "active_effective_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	      "candidate_rank1_amount_cny": {"type": "double"},
	      "bid_entries": {
	        "type": "nested",
	        "properties": {
	          "rank": {"type": "integer"},
	          "bidder_name": {"type": "keyword"},
	          "bidder_uscc": {"type": "keyword"},
	          "price_cny": {"type": "double"},
	          "price_kind": {"type": "keyword"}
	        }
	      },
	      "winner_entries": {
	        "type": "nested",
	        "properties": {
	          "winner_name": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	          "winner_org_id": {"type": "keyword"},
	          "winner_role": {"type": "keyword"},
	          "consortium_role": {"type": "keyword"},
	          "is_lead": {"type": "boolean"},
	          "consortium_size": {"type": "integer"},
	          "lot_key_norm": {"type": "keyword"},
	          "stage": {"type": "keyword"},
	          "is_project_active": {"type": "boolean"},
	          "is_stage_active": {"type": "boolean"},
	          "full_lot_award_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "pro_rata_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "budget_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "max_price_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "brands": {"type": "keyword"}
	        }
	      },
	      "buyer_entities": {
	        "type": "nested",
	        "properties": {
	          "buyer_name": {"type": "text", "analyzer": "cjk", "fields": {"raw": {"type": "keyword"}}},
	          "buyer_org_id": {"type": "keyword"},
	          "is_project_active": {"type": "boolean"},
	          "is_stage_active": {"type": "boolean"},
	          "is_budget_active": {"type": "boolean"},
	          "budget_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "max_price_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "award_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "effective_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "candidate_rank1_amount_cny": {"type": "double"}
	        }
	      },
	      "brand_entries": {
	        "type": "nested",
	        "properties": {
	          "brand": {"type": "keyword"},
	          "attribution_basis": {"type": "keyword"},
	          "is_project_active": {"type": "boolean"},
	          "is_stage_active": {"type": "boolean"},
	          "is_budget_active": {"type": "boolean"},
	          "budget_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "max_price_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "award_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "effective_amount_cny": {"type": "scaled_float", "scaling_factor": 100},
	          "candidate_rank1_amount_cny": {"type": "double"}
	        }
	      },
	      "published_at": {"type": "date"},
	      "observed_at": {"type": "date"},
	      "effective_published_at": {"type": "date"},
	      "published_at_source": {"type": "keyword"},
	      "published_at_estimated": {"type": "boolean"},
	      "published_day_cst": {"type": "integer"},
	      "published_provenance_rank": {"type": "integer"},
	      "bid_submission_at": {"type": "date"},
	      "doc_obtain_end_at": {"type": "date"},
	      "title": {"type": "text", "analyzer": "cjk"},
	      "text": {"type": "text", "analyzer": "cjk"},
	      "digest": {"type": "keyword", "index": false, "doc_values": false}
	    }
	}`)
	return s.acknowledged(ctx, http.MethodPut, "/"+s.prefix+generation, map[string]any{
		"settings": map[string]any{
			"number_of_shards":   1,
			"number_of_replicas": 0,
		},
		"mappings": mapping,
		"aliases":  map[string]any{s.writeAlias(generation): map[string]any{"is_write_index": true}},
	})
}

func (s *PublicOpenSearch) writeAlias(generation string) string {
	return s.prefix + generation + "-write"
}

func (s *PublicOpenSearch) apply(ctx context.Context, generation string, mutation PublicMutation) error {
	doc, err := mutation.document()
	if err != nil {
		return err
	}
	params := url.Values{
		"version": {strconv.FormatInt(mutation.Revision, 10)}, "version_type": {"external"},
		"require_alias": {"true"},
	}
	status, err := s.call(ctx, http.MethodPut, "/"+s.writeAlias(generation)+"/_doc/"+doc.Key, params, doc, nil)
	if err == nil || status != http.StatusConflict {
		return err
	}
	return s.verifyConflict(ctx, generation, doc, mutation.Revision)
}

// applyBatch writes multiple mutations using OpenSearch's _bulk API (falling back
// to single-doc PUT when len(mutations) == 1) and resolves any 409 conflicts
// against stored _version and digest with identical idempotency guarantees.
func (s *PublicOpenSearch) applyBatch(ctx context.Context, generation string, mutations []PublicMutation) error {
	if len(mutations) == 0 {
		return nil
	}
	if len(mutations) == 1 {
		return s.apply(ctx, generation, mutations[0])
	}
	docs := make([]publicDocument, len(mutations))
	var ndjson bytes.Buffer
	for i, mutation := range mutations {
		doc, err := mutation.document()
		if err != nil {
			return err
		}
		docs[i] = doc
		meta, err := json.Marshal(map[string]any{
			"index": map[string]any{
				"_id":          doc.Key,
				"version":      mutation.Revision,
				"version_type": "external",
			},
		})
		if err != nil {
			return err
		}
		body, err := json.Marshal(doc)
		if err != nil {
			return err
		}
		ndjson.Write(meta)
		ndjson.WriteByte('\n')
		ndjson.Write(body)
		ndjson.WriteByte('\n')
	}

	var result struct {
		Errors bool `json:"errors"`
		Items  []struct {
			Index *struct {
				ID     string `json:"_id"`
				Status int    `json:"status"`
			} `json:"index"`
		} `json:"items"`
	}
	params := url.Values{"require_alias": {"true"}}
	if _, err := s.callRaw(ctx, http.MethodPost, "/"+s.writeAlias(generation)+"/_bulk", params, "application/x-ndjson", ndjson.Bytes(), &result); err != nil {
		return err
	}
	if len(result.Items) != len(docs) {
		return errors.New("search: incomplete OpenSearch bulk response")
	}
	sawConflict := false
	for i, item := range result.Items {
		if item.Index == nil || item.Index.ID != docs[i].Key {
			return errors.New("search: malformed OpenSearch bulk item")
		}
		if item.Index.Status >= 200 && item.Index.Status < 300 {
			continue
		}
		if item.Index.Status == http.StatusConflict {
			sawConflict = true
			if err := s.verifyConflict(ctx, generation, docs[i], mutations[i].Revision); err != nil {
				return err
			}
			continue
		}
		return fmt.Errorf("search: OpenSearch bulk item status %d", item.Index.Status)
	}
	if result.Errors && !sawConflict {
		return errors.New("search: OpenSearch bulk reported errors without a resolved conflict")
	}
	return nil
}

func (s *PublicOpenSearch) verifyConflict(ctx context.Context, generation string, doc publicDocument, revision int64) error {
	// A retained tombstone uses the same version rules as a live document.
	// A retry can acknowledge an identical write, including one that reached
	// OpenSearch immediately before the process lost its SQL commit.
	resource := "/" + s.prefix + generation + "/_doc/" + doc.Key
	var existing struct {
		Version int64 `json:"_version"`
		Found   bool  `json:"found"`
		Source  struct {
			Digest string `json:"digest"`
		} `json:"_source"`
	}
	if _, err := s.call(ctx, http.MethodGet, resource, nil, nil, &existing); err != nil {
		return err
	}
	if !existing.Found || existing.Version < revision ||
		(existing.Version == revision && existing.Source.Digest != doc.Digest) {
		return errors.New("search: conflicting public projection revision")
	}
	return nil
}

func (s *PublicOpenSearch) refresh(ctx context.Context, generation string) error {
	var result struct {
		Shards struct {
			Failed int `json:"failed"`
		} `json:"_shards"`
	}
	_, err := s.call(ctx, http.MethodPost, "/"+s.prefix+generation+"/_refresh", nil, nil, &result)
	if err == nil && result.Shards.Failed != 0 {
		err = errors.New("search: public index refresh was incomplete")
	}
	return err
}

// PublicPublication comes from the atomic alias state, including an activation
// token that changes on rollback to a previous physical generation.
type PublicPublication struct {
	Generation     string     `json:"generation"`
	Activation     string     `json:"activation"`
	IndexedAt      time.Time  `json:"indexed_at"`
	LastReplayedAt *time.Time `json:"last_replayed_at,omitempty"`
}

// LatestObservedAt queries OpenSearch doc_values max(observed_at) for non-withdrawn
// documents to report the freshest event timestamp reflected in the active index.
func (s *PublicOpenSearch) LatestObservedAt(ctx context.Context) (*time.Time, error) {
	var resp struct {
		Aggregations struct {
			LatestObservedAt struct {
				Value *float64 `json:"value"`
			} `json:"latest_observed_at"`
		} `json:"aggregations"`
	}
	_, err := s.call(ctx, http.MethodPost, "/"+s.alias+"/_search", nil, map[string]any{
		"size":             0,
		"track_total_hits": false,
		"query":            map[string]any{"term": map[string]any{"withdrawn": false}},
		"aggs": map[string]any{
			"latest_observed_at": map[string]any{
				"max": map[string]any{"field": "observed_at"},
			},
		},
	}, &resp)
	if err != nil {
		return nil, err
	}
	v := resp.Aggregations.LatestObservedAt.Value
	if v == nil || *v <= 0 {
		return nil, nil
	}
	t := time.UnixMilli(int64(*v)).UTC()
	return &t, nil
}

// Warmup resolves the current public alias and executes a lightweight zero-hit query to warm OpenSearch connections and caches.
func (s *PublicOpenSearch) Warmup(ctx context.Context) error {
	if _, err := s.Current(ctx); err != nil {
		return err
	}
	if cur, err := s.Current(ctx); err == nil {
		_ = s.EffectiveIndexedAt(ctx, cur)
	}
	var discard struct {
		Took int `json:"took"`
	}
	_, err := s.call(ctx, http.MethodPost, "/"+s.alias+"/_search", nil, map[string]any{
		"size":             0,
		"track_total_hits": false,
		"query":            map[string]any{"match_all": map[string]any{}},
	}, &discard)
	return err
}

func (s *PublicOpenSearch) Current(ctx context.Context) (PublicPublication, error) {
	var aliases map[string]struct {
		Aliases map[string]struct {
			Filter struct {
				MatchAll struct {
					Name string `json:"_name"`
				} `json:"match_all"`
			} `json:"filter"`
		} `json:"aliases"`
	}
	status, err := s.call(ctx, http.MethodGet, "/"+s.alias+"/_alias/"+s.alias, nil, nil, &aliases)
	if status == http.StatusNotFound {
		return PublicPublication{}, ErrPublicIndexUnpublished
	}
	if err != nil {
		return PublicPublication{}, err
	}
	if len(aliases) != 1 {
		return PublicPublication{}, errors.New("search: invalid public alias target count")
	}
	for index, entry := range aliases {
		generation, scoped := strings.CutPrefix(index, s.prefix)
		activation := entry.Aliases[s.alias].Filter.MatchAll.Name
		token, millis, _ := strings.Cut(activation, ":")
		stamp, err := strconv.ParseInt(millis, 10, 64)
		if !scoped || !generationID.MatchString(generation) || !generationID.MatchString(token) || err != nil || stamp <= 0 {
			return PublicPublication{}, errors.New("search: invalid public alias metadata")
		}
		return PublicPublication{Generation: generation, Activation: activation, IndexedAt: time.UnixMilli(stamp).UTC()}, nil
	}
	return PublicPublication{}, ErrPublicIndexUnpublished
}

// EffectiveIndexedAt returns max(current.IndexedAt, latestObservedAt) cached for 30s per generation via singleflight.
func (s *PublicOpenSearch) EffectiveIndexedAt(ctx context.Context, current PublicPublication) time.Time {
	if s == nil || current.Generation == "" {
		return current.IndexedAt
	}
	now := time.Now()
	s.effIdxMu.Lock()
	if s.effIdxGen == current.Generation && now.Before(s.effIdxExpiry) && !s.effIdxVal.IsZero() {
		val := s.effIdxVal
		s.effIdxMu.Unlock()
		if val.After(current.IndexedAt) {
			return val
		}
		return current.IndexedAt
	}
	s.effIdxMu.Unlock()

	v, err, _ := s.effIdxFlight.Do(current.Generation, func() (any, error) {
		qctx, cancel := context.WithTimeout(ctx, 2*time.Second)
		defer cancel()
		return s.LatestObservedAt(qctx)
	})
	best := current.IndexedAt
	if err == nil {
		if obs, ok := v.(*time.Time); ok && obs != nil && obs.After(best) {
			best = obs.UTC()
		}
		s.effIdxMu.Lock()
		s.effIdxGen = current.Generation
		s.effIdxVal = best
		s.effIdxExpiry = time.Now().Add(30 * time.Second)
		s.effIdxMu.Unlock()
	}
	return best
}

// CachedIndexedAt returns the last cached EffectiveIndexedAt without issuing a network request.
func (s *PublicOpenSearch) CachedIndexedAt(current PublicPublication) time.Time {
	if s == nil || current.Generation == "" {
		return current.IndexedAt
	}
	s.effIdxMu.Lock()
	defer s.effIdxMu.Unlock()
	if s.effIdxGen == current.Generation && !s.effIdxVal.IsZero() && s.effIdxVal.After(current.IndexedAt) {
		return s.effIdxVal
	}
	return current.IndexedAt
}

func (s *PublicOpenSearch) switchAlias(ctx context.Context, current, next PublicPublication) error {
	actions := make([]map[string]any, 0, 2)
	if current.Generation != "" {
		actions = append(actions, map[string]any{"remove": map[string]any{
			"index": s.prefix + current.Generation, "alias": s.alias, "must_exist": true,
		}})
	}
	actions = append(actions, map[string]any{"add": map[string]any{
		"index": s.prefix + next.Generation, "alias": s.alias,
		"filter": map[string]any{"match_all": map[string]any{"_name": next.Activation}},
	}})
	return s.acknowledged(ctx, http.MethodPost, "/_aliases", map[string]any{"actions": actions})
}

func randomPublicID() string {
	var id [16]byte
	rand.Read(id[:])
	return hex.EncodeToString(id[:])
}

func (s *PublicOpenSearch) acknowledged(ctx context.Context, method, path string, body any) error {
	var result struct {
		Acknowledged bool `json:"acknowledged"`
		Errors       bool `json:"errors"`
	}
	_, err := s.call(ctx, method, path, nil, body, &result)
	if err == nil && (!result.Acknowledged || result.Errors) {
		err = errors.New("search: OpenSearch did not acknowledge the change")
	}
	return err
}

func (s *PublicOpenSearch) call(ctx context.Context, method, path string, query url.Values, body, result any) (int, error) {
	var payload []byte
	contentType := ""
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return 0, err
		}
		payload = raw
		contentType = "application/json"
	}
	return s.callRaw(ctx, method, path, query, contentType, payload, result)
}

func isTransientOpenSearchFailure(status int, body []byte) bool {
	if status == http.StatusTooManyRequests {
		return true
	}
	if status >= 500 {
		msg := strings.ToLower(string(body))
		return strings.Contains(msg, "circuit_breaking_exception") ||
			strings.Contains(msg, "es_rejected_execution_exception")
	}
	return false
}

func (s *PublicOpenSearch) callRawOnce(ctx context.Context, targetURL, method, contentType string, payload []byte) (int, []byte, error) {
	var input io.Reader
	if payload != nil {
		input = bytes.NewReader(payload)
	}
	req, err := http.NewRequestWithContext(ctx, method, targetURL, input)
	if err != nil {
		return 0, nil, err
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	res, err := s.client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer res.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(res.Body, maxPublicIndexResponse+1))
	if err != nil || len(raw) > maxPublicIndexResponse {
		return res.StatusCode, raw, errors.New("search: invalid OpenSearch response")
	}
	return res.StatusCode, raw, nil
}

func (s *PublicOpenSearch) callRaw(ctx context.Context, method, path string, query url.Values, contentType string, payload []byte, result any) (int, error) {
	u := *s.base
	u.Path = strings.TrimRight(u.Path, "/") + path
	u.RawPath = ""
	u.RawQuery = query.Encode()
	targetURL := u.String()

	const maxAttempts = 3
	baseBackoffs := []time.Duration{120 * time.Millisecond, 260 * time.Millisecond}
	var lastStatus int
	for attempt := 0; attempt < maxAttempts; attempt++ {
		status, raw, err := s.callRawOnce(ctx, targetURL, method, contentType, payload)
		if err != nil {
			return status, err
		}
		lastStatus = status
		if status >= 200 && status < 300 {
			if result != nil {
				if err := json.Unmarshal(raw, result); err != nil {
					return status, errors.New("search: invalid OpenSearch response")
				}
			}
			return status, nil
		}
		if attempt+1 < maxAttempts && isTransientOpenSearchFailure(status, raw) {
			wait := baseBackoffs[attempt] + time.Duration(time.Now().UnixNano()%40)*time.Millisecond
			timer := time.NewTimer(wait)
			select {
			case <-ctx.Done():
				timer.Stop()
				return status, ctx.Err()
			case <-timer.C:
			}
			continue
		}
		return status, fmt.Errorf("search: OpenSearch status %d", status)
	}
	return lastStatus, fmt.Errorf("search: OpenSearch status %d", lastStatus)
}
