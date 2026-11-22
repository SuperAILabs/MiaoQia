package assessment

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/superailabs/miaoqia/services/kernel/authz"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/api"
	"github.com/superailabs/miaoqia/services/subsystems/assessment/internal/domain"
)

const (
	defaultListLimit = 50
	maxListLimit     = 200
)

var (
	tenantIDRe       = regexp.MustCompile(`^tnt_[0-9A-HJKMNP-TV-Z]{26}$`)
	orgUnitIDRe      = regexp.MustCompile(`^unt_[0-9A-HJKMNP-TV-Z]{26}$`)
	signalIDRe       = regexp.MustCompile(`^sig_[0-9A-HJKMNP-TV-Z]{26}$`)
	researchCaseIDRe = regexp.MustCompile(`^rsc_[0-9A-HJKMNP-TV-Z]{26}$`)
	assessmentIDRe   = regexp.MustCompile(`^asm_[0-9A-HJKMNP-TV-Z]{26}$`)
	approvalIDRe     = regexp.MustCompile(`^apr_[0-9A-HJKMNP-TV-Z]{26}$`)
)

func validOrgUnit(id string) bool {
	return id == "root" || orgUnitIDRe.MatchString(id)
}

// ServiceImpl 实现 AF-TENDER-SUPPLY 判断求值与追加式决策记录。
type ServiceImpl struct {
	db       *db.DB
	decider  authz.Decider
	approver api.OverrideApprover
}

var _ api.Service = (*ServiceImpl)(nil)

// NewService 构造持久化判断服务；approver 为可选硬门槛覆盖审批端口（未接入时 RequestApproval=true 失败闭合）。
func NewService(database *db.DB, decider authz.Decider, approver api.OverrideApprover) (*ServiceImpl, error) {
	if database == nil || decider == nil {
		return nil, errors.New("assessment: database and authorizer are required")
	}
	return &ServiceImpl{db: database, decider: decider, approver: approver}, nil
}

func requireInteractiveUser(ctx context.Context) (reqctx.Context, error) {
	rc, ok := reqctx.From(ctx)
	if !ok || rc.Validate() != nil || !tenantIDRe.MatchString(rc.Tenant) ||
		rc.Principal.Kind != "user" || rc.Purpose != "interactive" {
		return reqctx.Context{}, api.ErrAccessDenied
	}
	return rc, nil
}

func (s *ServiceImpl) authorizeUnit(ctx context.Context, orgUnitID string) error {
	if !validOrgUnit(orgUnitID) {
		return api.ErrAccessDenied
	}
	err := authz.Require(ctx, s.decider, "can_start_research", "org_unit:"+orgUnitID)
	switch {
	case errors.Is(err, authz.ErrForbidden):
		return api.ErrAccessDenied
	case err != nil:
		return api.ErrAdmissionUnavailable
	default:
		return nil
	}
}

func (s *ServiceImpl) CreateAssessment(ctx context.Context, req api.CreateAssessmentRequest) (*api.Assessment, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	subjectID := strings.TrimSpace(req.SubjectID)
	fw := strings.TrimSpace(req.FrameworkID)
	if fw == "" {
		fw = api.FrameworkTenderSupply
	}
	if !validOrgUnit(req.OrgUnitID) || subjectID == "" || fw != api.FrameworkTenderSupply ||
		(req.SignalID != "" && !signalIDRe.MatchString(req.SignalID)) ||
		(req.ResearchCaseID != "" && !researchCaseIDRe.MatchString(req.ResearchCaseID)) {
		return nil, api.ErrInvalidRequest
	}
	if err := s.authorizeUnit(ctx, req.OrgUnitID); err != nil {
		return nil, err
	}

	eval := domain.EvaluateTenderSupply(toDomainInputs(req.Inputs))
	hardGates := toAPIDimensions(eval.HardGates)
	ruleFeatures := toAPIDimensions(eval.RuleFeatures)
	hardGatesJSON, err := json.Marshal(hardGates)
	if err != nil {
		return nil, fmt.Errorf("marshal hard_gates: %w", err)
	}
	ruleFeaturesJSON, err := json.Marshal(ruleFeatures)
	if err != nil {
		return nil, fmt.Errorf("marshal rule_features: %w", err)
	}

	assessmentID := ids.New("asm")
	var createdAt time.Time
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		return tx.QueryRow(ctx, `
			INSERT INTO asm_assessments (
				id, tenant_id, org_unit_id, subject_id, signal_id, research_case_id,
				framework_id, framework_version, hard_gates_json, rule_features_json,
				unknown_dimensions, hard_gate_status, recommendation, status, created_by
			) VALUES (
				$1, $2, $3, $4, NULLIF($5, ''), NULLIF($6, ''),
				$7, $8, $9, $10,
				$11, $12, $13, 'open', $14
			)
			RETURNING created_at`,
			assessmentID, rc.Tenant, req.OrgUnitID, subjectID, req.SignalID, req.ResearchCaseID,
			eval.FrameworkID, eval.FrameworkVersion, hardGatesJSON, ruleFeaturesJSON,
			eval.UnknownDimensions, eval.HardGateStatus, eval.Recommendation, rc.Principal.ID,
		).Scan(&createdAt)
	})
	if err != nil {
		return nil, err
	}

	return &api.Assessment{
		ID:                assessmentID,
		TenantID:          rc.Tenant,
		OrgUnitID:         req.OrgUnitID,
		SubjectID:         subjectID,
		SignalID:          req.SignalID,
		ResearchCaseID:    req.ResearchCaseID,
		FrameworkID:       eval.FrameworkID,
		FrameworkVersion:  eval.FrameworkVersion,
		HardGates:         hardGates,
		RuleFeatures:      ruleFeatures,
		UnknownDimensions: eval.UnknownDimensions,
		HardGateStatus:    eval.HardGateStatus,
		Recommendation:    eval.Recommendation,
		Status:            "open",
		CreatedBy:         rc.Principal.ID,
		CreatedAt:         createdAt,
	}, nil
}

func (s *ServiceImpl) GetAssessment(ctx context.Context, assessmentID string) (*api.Assessment, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	if !assessmentIDRe.MatchString(assessmentID) {
		return nil, api.ErrInvalidRequest
	}

	var got api.Assessment
	var found bool
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		row := tx.QueryRow(ctx, `
			SELECT id, tenant_id, org_unit_id, subject_id, COALESCE(signal_id, ''), COALESCE(research_case_id, ''),
			       framework_id, framework_version, hard_gates_json, rule_features_json,
			       unknown_dimensions, hard_gate_status, recommendation, status, created_by, created_at
			FROM asm_assessments
			WHERE id = $1 AND tenant_id = $2`, assessmentID, rc.Tenant)
		a, err := scanAssessment(row)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		rows, err := tx.Query(ctx, `
			SELECT id, assessment_id, tenant_id, org_unit_id, action, rationale,
			       overrides_failed_gate, COALESCE(approval_id, ''), state, decided_by, created_at
			FROM asm_decisions
			WHERE assessment_id = $1 AND tenant_id = $2
			ORDER BY created_at DESC, id DESC`, assessmentID, rc.Tenant)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var d api.Decision
			if err := rows.Scan(
				&d.ID, &d.AssessmentID, &d.TenantID, &d.OrgUnitID, &d.Action, &d.Rationale,
				&d.OverridesFailedGate, &d.ApprovalID, &d.State, &d.DecidedBy, &d.CreatedAt,
			); err != nil {
				return err
			}
			a.Decisions = append(a.Decisions, d)
		}
		if err := rows.Err(); err != nil {
			return err
		}
		got = a
		found = true
		return nil
	})
	if err != nil {
		return nil, err
	}
	if !found {
		return nil, api.ErrNotFound
	}
	if err := s.authorizeUnit(ctx, got.OrgUnitID); err != nil {
		return nil, err
	}
	return &got, nil
}

func (s *ServiceImpl) ListAssessments(ctx context.Context, limit int) ([]api.Assessment, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	if limit <= 0 {
		limit = defaultListLimit
	}
	if limit > maxListLimit {
		limit = maxListLimit
	}

	var candidates []api.Assessment
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `
			SELECT id, tenant_id, org_unit_id, subject_id, COALESCE(signal_id, ''), COALESCE(research_case_id, ''),
			       framework_id, framework_version, hard_gates_json, rule_features_json,
			       unknown_dimensions, hard_gate_status, recommendation, status, created_by, created_at
			FROM asm_assessments
			WHERE tenant_id = $1
			ORDER BY created_at DESC, id DESC
			LIMIT $2`, rc.Tenant, limit*2)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			a, err := scanAssessment(rows)
			if err != nil {
				return err
			}
			candidates = append(candidates, a)
		}
		return rows.Err()
	})
	if err != nil {
		return nil, err
	}

	unitAuth := map[string]bool{}
	out := make([]api.Assessment, 0, len(candidates))
	for _, item := range candidates {
		allowed, checked := unitAuth[item.OrgUnitID]
		if !checked {
			authErr := s.authorizeUnit(ctx, item.OrgUnitID)
			if errors.Is(authErr, api.ErrAccessDenied) {
				allowed = false
			} else if authErr != nil {
				return nil, authErr
			} else {
				allowed = true
			}
			unitAuth[item.OrgUnitID] = allowed
		}
		if !allowed {
			continue
		}
		out = append(out, item)
		if len(out) >= limit {
			break
		}
	}
	return out, nil
}

func (s *ServiceImpl) RecordDecision(ctx context.Context, req api.RecordDecisionRequest) (*api.Decision, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	rationale := strings.TrimSpace(req.Rationale)
	if !assessmentIDRe.MatchString(req.AssessmentID) || rationale == "" ||
		(req.Action != "pursue" && req.Action != "hold" && req.Action != "drop") {
		return nil, api.ErrInvalidRequest
	}

	// 1. Load target assessment under tenant RLS.
	var orgUnitID, subjectID, hardGateStatus string
	var found bool
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		err := tx.QueryRow(ctx, `
			SELECT org_unit_id, subject_id, hard_gate_status
			FROM asm_assessments
			WHERE id = $1 AND tenant_id = $2`, req.AssessmentID, rc.Tenant).Scan(&orgUnitID, &subjectID, &hardGateStatus)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		found = true
		return nil
	})
	if err != nil {
		return nil, err
	}
	if !found {
		return nil, api.ErrNotFound
	}
	if err := s.authorizeUnit(ctx, orgUnitID); err != nil {
		return nil, err
	}

	// 2. Enforce hard-gate override protection: failed hard gate + pursue can NEVER be directly "recorded".
	decisionID := ids.New("dec")
	overridesFailedGate := hardGateStatus == domain.StatusFail && req.Action == "pursue"
	state := "recorded"
	approvalID := ""

	if overridesFailedGate {
		if req.RequestApproval {
			if s.approver == nil {
				return nil, api.ErrOverrideApprovalUnavailable
			}
			aprID, err := s.approver.RequestHardGateOverride(ctx, api.OverrideApprovalRequest{
				AssessmentID: req.AssessmentID,
				OrgUnitID:    orgUnitID,
				SubjectID:    subjectID,
				Rationale:    rationale,
			}, "asm-override-"+req.AssessmentID+"-"+decisionID)
			if err != nil {
				return nil, fmt.Errorf("request override approval: %w", err)
			}
			if !approvalIDRe.MatchString(aprID) {
				return nil, api.ErrServiceUnavailable
			}
			approvalID = aprID
			state = "pending_approval"
		} else {
			state = "draft"
		}
	}

	var createdAt time.Time
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `
			INSERT INTO asm_decisions (
				id, assessment_id, tenant_id, org_unit_id, action, rationale,
				overrides_failed_gate, approval_id, state, decided_by
			) VALUES (
				$1, $2, $3, $4, $5, $6,
				$7, NULLIF($8, ''), $9, $10
			)
			RETURNING created_at`,
			decisionID, req.AssessmentID, rc.Tenant, orgUnitID, req.Action, rationale,
			overridesFailedGate, approvalID, state, rc.Principal.ID,
		).Scan(&createdAt); err != nil {
			return err
		}
		if state == "recorded" {
			if _, err := tx.Exec(ctx, `
				UPDATE asm_assessments
				SET status = 'decided'
				WHERE id = $1 AND tenant_id = $2`, req.AssessmentID, rc.Tenant); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}

	return &api.Decision{
		ID:                  decisionID,
		AssessmentID:        req.AssessmentID,
		TenantID:            rc.Tenant,
		OrgUnitID:           orgUnitID,
		Action:              req.Action,
		Rationale:           rationale,
		OverridesFailedGate: overridesFailedGate,
		ApprovalID:          approvalID,
		State:               state,
		DecidedBy:           rc.Principal.ID,
		CreatedAt:           createdAt,
	}, nil
}

type rowScanner interface {
	Scan(dest ...any) error
}

func scanAssessment(row rowScanner) (api.Assessment, error) {
	var a api.Assessment
	var hardGatesJSON, ruleFeaturesJSON []byte
	if err := row.Scan(
		&a.ID, &a.TenantID, &a.OrgUnitID, &a.SubjectID, &a.SignalID, &a.ResearchCaseID,
		&a.FrameworkID, &a.FrameworkVersion, &hardGatesJSON, &ruleFeaturesJSON,
		&a.UnknownDimensions, &a.HardGateStatus, &a.Recommendation, &a.Status, &a.CreatedBy, &a.CreatedAt,
	); err != nil {
		return api.Assessment{}, err
	}
	if err := json.Unmarshal(hardGatesJSON, &a.HardGates); err != nil {
		return api.Assessment{}, fmt.Errorf("unmarshal hard_gates_json: %w", err)
	}
	if err := json.Unmarshal(ruleFeaturesJSON, &a.RuleFeatures); err != nil {
		return api.Assessment{}, fmt.Errorf("unmarshal rule_features_json: %w", err)
	}
	if a.UnknownDimensions == nil {
		a.UnknownDimensions = []string{}
	}
	return a, nil
}

func toDomainInputs(in api.SupplyInputs) domain.SupplyInputs {
	return domain.SupplyInputs{
		WinnerIdentified:           in.WinnerIdentified,
		WinnerOrgID:                in.WinnerOrgID,
		WinnerName:                 in.WinnerName,
		WinnerEvidenceRef:          in.WinnerEvidenceRef,
		SelfOrgIDs:                 in.SelfOrgIDs,
		BlockedOrgIDs:              in.BlockedOrgIDs,
		FactCategories:             in.FactCategories,
		TargetCategories:           in.TargetCategories,
		CategoryEvidenceRef:        in.CategoryEvidenceRef,
		FactRegion:                 in.FactRegion,
		TargetRegions:              in.TargetRegions,
		RegionEvidenceRef:          in.RegionEvidenceRef,
		AmountCNY:                  in.AmountCNY,
		AmountCurrency:             in.AmountCurrency,
		LargeAmountCNY:             in.LargeAmountCNY,
		AmountEvidenceRef:          in.AmountEvidenceRef,
		CustomerOrgIDs:             in.CustomerOrgIDs,
		WinnerBuysOurCategories:    in.WinnerBuysOurCategories,
		WinnerAwardCount:           in.WinnerAwardCount,
		WinnerValueEvidenceRef:     in.WinnerValueEvidenceRef,
		EventType:                  in.EventType,
		ContactWindowOpen:          in.ContactWindowOpen,
		ContactWindowEvidenceRef:   in.ContactWindowEvidenceRef,
		WinnerCreditRiskCount:      in.WinnerCreditRiskCount,
		PaymentRiskEvidence:        in.PaymentRiskEvidence,
		WinnerUsesCompetitorBrands: in.WinnerUsesCompetitorBrands,
		CompetitorBrandEvidenceRef: in.CompetitorBrandEvidenceRef,
	}
}

func toAPIDimensions(src []domain.DimensionResult) []api.DimensionResult {
	out := make([]api.DimensionResult, len(src))
	for i, d := range src {
		out[i] = api.DimensionResult{
			ID:          d.ID,
			Kind:        d.Kind,
			Status:      d.Status,
			Reason:      d.Reason,
			EvidenceRef: d.EvidenceRef,
		}
	}
	return out
}
