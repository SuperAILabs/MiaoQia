package api

import (
	"context"
	"errors"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/binding"
)

// ServiceBinding 是 assessment 判断与决策服务在绑定表中的名称。
const ServiceBinding = "assessment.Service"

const FrameworkTenderSupply = "AF-TENDER-SUPPLY"

var (
	ErrInvalidRequest              = errors.New("assessment: invalid request")
	ErrAccessDenied                = errors.New("assessment: access denied")
	ErrAdmissionUnavailable        = errors.New("assessment: admission unavailable")
	ErrNotFound                    = errors.New("assessment: not found")
	ErrServiceUnavailable          = errors.New("assessment: service unavailable")
	ErrOverrideApprovalUnavailable = errors.New("assessment: override approval port not wired")
)

// OverrideApprovalRequest 是硬门槛失败后例外推进的审批请求。
type OverrideApprovalRequest struct {
	AssessmentID string
	OrgUnitID    string
	SubjectID    string
	Rationale    string
}

// OverrideApprover 是硬门槛覆盖审批的显式出站端口；未接入时请求审批必须失败闭合。
type OverrideApprover interface {
	RequestHardGateOverride(ctx context.Context, req OverrideApprovalRequest, idempotencyKey string) (string, error)
}

// DimensionResult 描述单个硬门槛或规则特征维度的独立求值结论。
type DimensionResult struct {
	ID          string `json:"id"`
	Kind        string `json:"kind"`
	Status      string `json:"status"`
	Reason      string `json:"reason"`
	EvidenceRef string `json:"evidence_ref,omitempty"`
}

// SupplyInputs 是 AF-TENDER-SUPPLY 的确定性输入；未观测项保持空值并在求值中记为 unknown。
type SupplyInputs struct {
	WinnerIdentified           *bool    `json:"winner_identified,omitempty"`
	WinnerOrgID                string   `json:"winner_org_id,omitempty"`
	WinnerName                 string   `json:"winner_name,omitempty"`
	WinnerEvidenceRef          string   `json:"winner_evidence_ref,omitempty"`
	SelfOrgIDs                 []string `json:"self_org_ids"`
	BlockedOrgIDs              []string `json:"blocked_org_ids"`
	FactCategories             []string `json:"fact_categories,omitempty"`
	TargetCategories           []string `json:"target_categories,omitempty"`
	CategoryEvidenceRef        string   `json:"category_evidence_ref,omitempty"`
	FactRegion                 string   `json:"fact_region,omitempty"`
	TargetRegions              []string `json:"target_regions,omitempty"`
	RegionEvidenceRef          string   `json:"region_evidence_ref,omitempty"`
	AmountCNY                  *int64   `json:"amount_cny,omitempty"`
	AmountCurrency             string   `json:"amount_currency,omitempty"`
	LargeAmountCNY             int64    `json:"large_amount_cny,omitempty"`
	AmountEvidenceRef          string   `json:"amount_evidence_ref,omitempty"`
	CustomerOrgIDs             []string `json:"customer_org_ids"`
	WinnerBuysOurCategories    *bool    `json:"winner_buys_our_categories,omitempty"`
	WinnerAwardCount           *int64   `json:"winner_award_count,omitempty"`
	WinnerValueEvidenceRef     string   `json:"winner_value_evidence_ref,omitempty"`
	EventType                  string   `json:"event_type,omitempty"`
	ContactWindowOpen          *bool    `json:"contact_window_open,omitempty"`
	ContactWindowEvidenceRef   string   `json:"contact_window_evidence_ref,omitempty"`
	WinnerCreditRiskCount      *int     `json:"winner_credit_risk_count,omitempty"`
	PaymentRiskEvidence        string   `json:"payment_risk_evidence_ref,omitempty"`
	WinnerUsesCompetitorBrands *bool    `json:"winner_uses_competitor_brands,omitempty"`
	CompetitorBrandEvidenceRef string   `json:"competitor_brand_evidence_ref,omitempty"`
}

// CreateAssessmentRequest 创建一条 AF-TENDER-SUPPLY 判断记录。
type CreateAssessmentRequest struct {
	OrgUnitID      string       `json:"org_unit_id"`
	SubjectID      string       `json:"subject_id"`
	SignalID       string       `json:"signal_id,omitempty"`
	ResearchCaseID string       `json:"research_case_id,omitempty"`
	FrameworkID    string       `json:"framework_id,omitempty"`
	Inputs         SupplyInputs `json:"inputs"`
}

// Assessment 是一条持久化的判断记录及其关联决策历史。
type Assessment struct {
	ID                string            `json:"id"`
	TenantID          string            `json:"tenant_id"`
	OrgUnitID         string            `json:"org_unit_id"`
	SubjectID         string            `json:"subject_id"`
	SignalID          string            `json:"signal_id,omitempty"`
	ResearchCaseID    string            `json:"research_case_id,omitempty"`
	FrameworkID       string            `json:"framework_id"`
	FrameworkVersion  string            `json:"framework_version"`
	HardGates         []DimensionResult `json:"hard_gates"`
	RuleFeatures      []DimensionResult `json:"rule_features"`
	UnknownDimensions []string          `json:"unknown_dimensions"`
	HardGateStatus    string            `json:"hard_gate_status"`
	Recommendation    string            `json:"recommendation"`
	Status            string            `json:"status"`
	Decisions         []Decision        `json:"decisions,omitempty"`
	CreatedBy         string            `json:"created_by"`
	CreatedAt         time.Time         `json:"created_at"`
}

// RecordDecisionRequest 对一条判断记录追加决策或硬门槛覆盖草案。
type RecordDecisionRequest struct {
	AssessmentID    string `json:"assessment_id,omitempty"`
	Action          string `json:"action"` // pursue / hold / drop
	Rationale       string `json:"rationale"`
	RequestApproval bool   `json:"request_approval,omitempty"`
}

// Decision 是一条不可变追加式决策记录。
type Decision struct {
	ID                  string    `json:"id"`
	AssessmentID        string    `json:"assessment_id"`
	TenantID            string    `json:"tenant_id"`
	OrgUnitID           string    `json:"org_unit_id"`
	Action              string    `json:"action"`
	Rationale           string    `json:"rationale"`
	OverridesFailedGate bool      `json:"overrides_failed_gate"`
	ApprovalID          string    `json:"approval_id,omitempty"`
	State               string    `json:"state"` // draft / pending_approval / recorded
	DecidedBy           string    `json:"decided_by"`
	CreatedAt           time.Time `json:"created_at"`
}

// Service 管理判断求值与决策记录。
type Service interface {
	CreateAssessment(ctx context.Context, req CreateAssessmentRequest) (*Assessment, error)
	GetAssessment(ctx context.Context, assessmentID string) (*Assessment, error)
	ListAssessments(ctx context.Context, limit int) ([]Assessment, error)
	RecordDecision(ctx context.Context, req RecordDecisionRequest) (*Decision, error)
}

// LocalService 把本地实现包装为经调用管线的接口。
func LocalService(impl Service) Service { return localService{impl} }

type localService struct{ impl Service }

func (l localService) CreateAssessment(ctx context.Context, req CreateAssessmentRequest) (*Assessment, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "CreateAssessment"},
		func(ctx context.Context) (*Assessment, error) { return l.impl.CreateAssessment(ctx, req) })
}

func (l localService) GetAssessment(ctx context.Context, assessmentID string) (*Assessment, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "GetAssessment", Idempotent: true},
		func(ctx context.Context) (*Assessment, error) { return l.impl.GetAssessment(ctx, assessmentID) })
}

func (l localService) ListAssessments(ctx context.Context, limit int) ([]Assessment, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "ListAssessments", Idempotent: true},
		func(ctx context.Context) ([]Assessment, error) { return l.impl.ListAssessments(ctx, limit) })
}

func (l localService) RecordDecision(ctx context.Context, req RecordDecisionRequest) (*Decision, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "RecordDecision"},
		func(ctx context.Context) (*Decision, error) { return l.impl.RecordDecision(ctx, req) })
}
