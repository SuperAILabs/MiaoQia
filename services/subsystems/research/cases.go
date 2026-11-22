package research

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
	"github.com/superailabs/miaoqia/services/subsystems/research/api"
)

const (
	defaultCaseListLimit = 50
	maxCaseListLimit     = 200
	defaultCaseTimeout   = 20 * time.Second
	maxHistoryWinners    = 16
)

var (
	tenantIDRe   = regexp.MustCompile(`^tnt_[0-9A-HJKMNP-TV-Z]{26}$`)
	orgUnitIDRe  = regexp.MustCompile(`^unt_[0-9A-HJKMNP-TV-Z]{26}$`)
	signalIDRe   = regexp.MustCompile(`^sig_[0-9A-HJKMNP-TV-Z]{26}$`)
	caseIDRe     = regexp.MustCompile(`^rsc_[0-9A-HJKMNP-TV-Z]{26}$`)
	evidenceIDRe = regexp.MustCompile(`^ev_[0-9A-HJKMNP-TV-Z]{26}$`)
	snapshotIDRe = regexp.MustCompile(`^snp_[0-9A-HJKMNP-TV-Z]{26}$`)
)

type researchOrgUnitKey struct{}

func withResearchOrgUnit(ctx context.Context, orgUnitID string) context.Context {
	return context.WithValue(ctx, researchOrgUnitKey{}, orgUnitID)
}

func researchOrgUnit(ctx context.Context) (string, bool) {
	v, ok := ctx.Value(researchOrgUnitKey{}).(string)
	return v, ok && validOrgUnit(v)
}

func validOrgUnit(id string) bool {
	return id == "root" || orgUnitIDRe.MatchString(id)
}

// CaseServiceImpl 提供持久化、按租户 RLS 隔离的 A02 研究案例与报告快照服务。
type CaseServiceImpl struct {
	db      *db.DB
	reads   A02OwnerReads
	decider authz.Decider
	model   A02Model
	history api.WinnerHistoryReader
}

var _ api.CaseService = (*CaseServiceImpl)(nil)

// NewCaseService 组装持久化 A02 研究案例服务。model 与 history 为可选增强能力。
func NewCaseService(
	database *db.DB,
	reads A02OwnerReads,
	decider authz.Decider,
	model A02Model,
	history api.WinnerHistoryReader,
) (*CaseServiceImpl, error) {
	if database == nil || reads == nil || decider == nil {
		return nil, errors.New("research cases: database, owner reads, and authorizer are required")
	}
	if (model.Gateway == nil) != (model.Authorize == nil) {
		return nil, errors.New("research cases: model gateway requires model-use authorization")
	}
	return &CaseServiceImpl{
		db:      database,
		reads:   reads,
		decider: decider,
		model:   model,
		history: history,
	}, nil
}

func requireInteractiveUser(ctx context.Context) (reqctx.Context, error) {
	rc, ok := reqctx.From(ctx)
	if !ok || rc.Validate() != nil || !tenantIDRe.MatchString(rc.Tenant) ||
		rc.Principal.Kind != "user" || rc.Purpose != "interactive" {
		return reqctx.Context{}, api.ErrA02AccessDenied
	}
	return rc, nil
}

func (s *CaseServiceImpl) authorizeUnit(ctx context.Context, orgUnitID string) error {
	if !validOrgUnit(orgUnitID) {
		return api.ErrA02AccessDenied
	}
	err := authz.Require(ctx, s.decider, "can_start_research", "org_unit:"+orgUnitID)
	switch {
	case errors.Is(err, authz.ErrForbidden):
		return api.ErrA02AccessDenied
	case err != nil:
		return api.ErrA02AdmissionUnavailable
	default:
		return nil
	}
}

func (s *CaseServiceImpl) CreateOrReuseA02Case(ctx context.Context, req api.CreateA02CaseRequest) (*api.ResearchCase, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	if !validOrgUnit(req.OrgUnitID) || !noticeID.MatchString(req.Notice.ID) || req.Notice.Version < 1 ||
		(req.SignalID != "" && !signalIDRe.MatchString(req.SignalID)) {
		return nil, api.ErrInvalidA02Request
	}
	if err := s.authorizeUnit(ctx, req.OrgUnitID); err != nil {
		return nil, err
	}

	// 同租户 + 同组织单元 + 同模板 + 固定公告版本复用（不跨租户复用，由查询条件与 PG RLS 双重保障）。
	// 当请求 UseModel=true 且已配置模型网关时，仅复用已有成功模型调用（InvocationID 非空）的报告，不把失败模型结果当作可复用成功结果。
	if !req.ForceRefresh {
		existing, found, err := s.findExisting(ctx, rc.Tenant, req.OrgUnitID, api.A02Template, req.Notice)
		if err != nil {
			return nil, err
		}
		if found && (!req.UseModel || existing.Report.InvocationID != "" || s.model.Gateway == nil) {
			existing.Reused = true
			return &existing, nil
		}
	}

	runner, err := NewA02(s.reads, A02Admission{
		Authz: s.decider,
		OrgUnit: func(context.Context) (string, error) {
			return req.OrgUnitID, nil
		},
	}, s.model)
	if err != nil {
		return nil, fmt.Errorf("research cases: %w", err)
	}

	deadline := time.Now().Add(defaultCaseTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	modelCalls := 0
	if req.UseModel {
		modelCalls = 1
	}

	runCtx := withResearchOrgUnit(ctx, req.OrgUnitID)
	report, err := runner.RunA02(runCtx, api.A02Request{
		Notice: req.Notice,
		Budget: api.A02Budget{
			Reads:      maxA02Reads,
			ModelCalls: modelCalls,
			Deadline:   deadline,
		},
	})
	if err != nil {
		return nil, err
	}

	var winnerHistory []api.WinnerHistorySummary
	if s.history != nil && len(report.Facts) > 0 {
		seen := map[string]bool{}
		queried := 0
		for _, fact := range report.Facts {
			name := strings.TrimSpace(fact.WinnerName)
			if name == "" || seen[name] {
				continue
			}
			seen[name] = true
			if queried >= maxHistoryWinners {
				markUnknown(&report, "winner_history", "winner_history_budget_exhausted")
				break
			}
			queried++
			summary, histErr := s.history.SummarizeWinner(ctx, name)
			if histErr != nil {
				markUnknown(&report, "winner_history", "history_unavailable")
				continue
			}
			if summary == nil {
				continue
			}
			entry := *summary
			if entry.WinnerName == "" {
				entry.WinnerName = name
			}
			entry.SourceCoverage = api.WinnerHistoryCoveragePublic
			winnerHistory = append(winnerHistory, entry)
		}
	}

	status := "completed"
	if report.Partial {
		status = "partial"
	}
	dataAsOf := time.Now().UTC()

	reportJSON, err := json.Marshal(report)
	if err != nil {
		return nil, fmt.Errorf("marshal report: %w", err)
	}
	var historyJSON []byte
	if len(winnerHistory) > 0 {
		historyJSON, err = json.Marshal(winnerHistory)
		if err != nil {
			return nil, fmt.Errorf("marshal winner history: %w", err)
		}
	}
	var modelProvider, modelName string
	if report.Model != nil {
		modelProvider = report.Model.Provider
		modelName = report.Model.Model
	}

	var persisted api.ResearchCase
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		newCaseID := ids.New("rsc")
		var caseID, createdBy string
		var createdAt time.Time
		if err := tx.QueryRow(ctx, `
			INSERT INTO res_cases (
				id, tenant_id, org_unit_id, template, notice_id, notice_version,
				signal_id, status, created_by
			) VALUES ($1, $2, $3, $4, $5, $6, NULLIF($7, ''), $8, $9)
			ON CONFLICT (tenant_id, org_unit_id, template, notice_id, notice_version)
			DO UPDATE SET
				status = EXCLUDED.status,
				signal_id = COALESCE(res_cases.signal_id, EXCLUDED.signal_id)
			RETURNING id, created_by, created_at`,
			newCaseID, rc.Tenant, req.OrgUnitID, api.A02Template, req.Notice.ID, req.Notice.Version,
			req.SignalID, status, rc.Principal.ID,
		).Scan(&caseID, &createdBy, &createdAt); err != nil {
			return err
		}

		var nextVersion int
		if err := tx.QueryRow(ctx, `
			SELECT COALESCE(MAX(version), 0) + 1
			FROM res_reports
			WHERE case_id = $1`, caseID).Scan(&nextVersion); err != nil {
			return err
		}

		if _, err := tx.Exec(ctx, `
			INSERT INTO res_reports (
				case_id, tenant_id, version, report_json, winner_history_json,
				data_as_of, model_provider, model_name, invocation_id, created_by
			) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)`,
			caseID, rc.Tenant, nextVersion, reportJSON, nullableJSON(historyJSON),
			dataAsOf, modelProvider, modelName, report.InvocationID, rc.Principal.ID,
		); err != nil {
			return err
		}

		var signalID *string
		if err := tx.QueryRow(ctx, `SELECT signal_id FROM res_cases WHERE id = $1`, caseID).Scan(&signalID); err != nil {
			return err
		}
		persisted = api.ResearchCase{
			ID:            caseID,
			TenantID:      rc.Tenant,
			OrgUnitID:     req.OrgUnitID,
			Template:      api.A02Template,
			Notice:        req.Notice,
			Status:        status,
			Reused:        false,
			Report:        report,
			WinnerHistory: winnerHistory,
			DataAsOf:      dataAsOf,
			CreatedBy:     createdBy,
			CreatedAt:     createdAt,
		}
		if signalID != nil {
			persisted.SignalID = *signalID
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return &persisted, nil
}

func (s *CaseServiceImpl) GetCase(ctx context.Context, caseID string) (*api.ResearchCase, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	if !caseIDRe.MatchString(caseID) {
		return nil, api.ErrInvalidA02Request
	}

	var got api.ResearchCase
	var found bool
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		row := tx.QueryRow(ctx, `
			SELECT c.id, c.tenant_id, c.org_unit_id, c.template, c.notice_id, c.notice_version,
			       COALESCE(c.signal_id, ''), c.status, c.created_by, c.created_at,
			       r.report_json, r.winner_history_json, r.data_as_of
			FROM res_cases c
			JOIN LATERAL (
				SELECT report_json, winner_history_json, data_as_of
				FROM res_reports
				WHERE case_id = c.id
				ORDER BY version DESC
				LIMIT 1
			) r ON true
			WHERE c.id = $1 AND c.tenant_id = $2`, caseID, rc.Tenant)
		scanned, err := scanResearchCase(row)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		got = scanned
		found = true
		return nil
	})
	if err != nil {
		return nil, err
	}
	if !found {
		return nil, api.ErrCaseNotFound
	}
	if err := s.authorizeUnit(ctx, got.OrgUnitID); err != nil {
		return nil, err
	}
	return &got, nil
}

func (s *CaseServiceImpl) ListCases(ctx context.Context, limit int) ([]api.ResearchCase, error) {
	rc, err := requireInteractiveUser(ctx)
	if err != nil {
		return nil, err
	}
	if limit <= 0 {
		limit = defaultCaseListLimit
	}
	if limit > maxCaseListLimit {
		limit = maxCaseListLimit
	}

	var candidates []api.ResearchCase
	err = s.db.Tx(ctx, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `
			SELECT c.id, c.tenant_id, c.org_unit_id, c.template, c.notice_id, c.notice_version,
			       COALESCE(c.signal_id, ''), c.status, c.created_by, c.created_at,
			       r.report_json, r.winner_history_json, r.data_as_of
			FROM res_cases c
			JOIN LATERAL (
				SELECT report_json, winner_history_json, data_as_of
				FROM res_reports
				WHERE case_id = c.id
				ORDER BY version DESC
				LIMIT 1
			) r ON true
			WHERE c.tenant_id = $1
			ORDER BY c.created_at DESC, c.id DESC
			LIMIT $2`, rc.Tenant, limit*2)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			item, err := scanResearchCase(rows)
			if err != nil {
				return err
			}
			candidates = append(candidates, item)
		}
		return rows.Err()
	})
	if err != nil {
		return nil, err
	}

	unitAuth := map[string]bool{}
	out := make([]api.ResearchCase, 0, len(candidates))
	for _, item := range candidates {
		allowed, checked := unitAuth[item.OrgUnitID]
		if !checked {
			authErr := s.authorizeUnit(ctx, item.OrgUnitID)
			if errors.Is(authErr, api.ErrA02AccessDenied) {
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

func (s *CaseServiceImpl) findExisting(
	ctx context.Context,
	tenantID, orgUnitID, template string,
	notice api.NoticeVersion,
) (api.ResearchCase, bool, error) {
	var got api.ResearchCase
	var found bool
	err := s.db.Tx(ctx, func(tx pgx.Tx) error {
		row := tx.QueryRow(ctx, `
			SELECT c.id, c.tenant_id, c.org_unit_id, c.template, c.notice_id, c.notice_version,
			       COALESCE(c.signal_id, ''), c.status, c.created_by, c.created_at,
			       r.report_json, r.winner_history_json, r.data_as_of
			FROM res_cases c
			JOIN LATERAL (
				SELECT report_json, winner_history_json, data_as_of
				FROM res_reports
				WHERE case_id = c.id
				ORDER BY version DESC
				LIMIT 1
			) r ON true
			WHERE c.tenant_id = $1
			  AND c.org_unit_id = $2
			  AND c.template = $3
			  AND c.notice_id = $4
			  AND c.notice_version = $5`,
			tenantID, orgUnitID, template, notice.ID, notice.Version,
		)
		scanned, err := scanResearchCase(row)
		if errors.Is(err, pgx.ErrNoRows) {
			return nil
		}
		if err != nil {
			return err
		}
		got = scanned
		found = true
		return nil
	})
	return got, found, err
}

type rowScanner interface {
	Scan(dest ...any) error
}

func scanResearchCase(row rowScanner) (api.ResearchCase, error) {
	var c api.ResearchCase
	var reportJSON, historyJSON []byte
	if err := row.Scan(
		&c.ID, &c.TenantID, &c.OrgUnitID, &c.Template, &c.Notice.ID, &c.Notice.Version,
		&c.SignalID, &c.Status, &c.CreatedBy, &c.CreatedAt,
		&reportJSON, &historyJSON, &c.DataAsOf,
	); err != nil {
		return api.ResearchCase{}, err
	}
	if err := json.Unmarshal(reportJSON, &c.Report); err != nil {
		return api.ResearchCase{}, fmt.Errorf("unmarshal report_json: %w", err)
	}
	if len(historyJSON) > 0 {
		if err := json.Unmarshal(historyJSON, &c.WinnerHistory); err != nil {
			return api.ResearchCase{}, fmt.Errorf("unmarshal winner_history_json: %w", err)
		}
	}
	return c, nil
}

func nullableJSON(b []byte) any {
	if len(b) == 0 {
		return nil
	}
	return b
}
