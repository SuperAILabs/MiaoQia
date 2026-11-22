package api

import (
	"context"
	"errors"
	"time"

	"github.com/superailabs/miaoqia/services/kernel/binding"
)

// CaseServiceBinding 是持久化研究案例服务在绑定表中的名称。
const CaseServiceBinding = "research.CaseService"

// WinnerHistoryCoveragePublic 是公开招投标公告覆盖范围的固定声明，不得宣称覆盖全部商业成交。
const WinnerHistoryCoveragePublic = "public_procurement_notice"

var (
	ErrCaseNotFound    = errors.New("research: case not found")
	ErrCaseUnavailable = errors.New("research: case service unavailable")
)

// WinnerHistorySummary 是基于公开招投标公告汇总的中标方历史表现摘要。
type WinnerHistorySummary struct {
	WinnerName          string   `json:"winner_name"`
	USCC                string   `json:"uscc,omitempty"`
	AwardCount          int64    `json:"award_count"`
	RecentAwardCount90d int64    `json:"recent_award_count_90d"`
	TotalAwardAmountCNY string   `json:"total_award_amount_cny,omitempty"`
	RecentNoticeIDs     []string `json:"recent_notice_ids,omitempty"`
	SourceCoverage      string   `json:"source_coverage"`
}

// WinnerHistoryReader 提供中标方公开中标历史摘要读取能力（只读，不虚构未观测数据）。
type WinnerHistoryReader interface {
	SummarizeWinner(ctx context.Context, winnerName string) (*WinnerHistorySummary, error)
}

// ResearchCase 是一次可追溯、按租户隔离的持久化研究案例及其最新报告快照。
type ResearchCase struct {
	ID            string                 `json:"id"`
	TenantID      string                 `json:"tenant_id"`
	OrgUnitID     string                 `json:"org_unit_id"`
	Template      string                 `json:"template"`
	Notice        NoticeVersion          `json:"notice"`
	SignalID      string                 `json:"signal_id,omitempty"`
	Status        string                 `json:"status"`
	Reused        bool                   `json:"reused"`
	Report        A02Report              `json:"report"`
	WinnerHistory []WinnerHistorySummary `json:"winner_history,omitempty"`
	DataAsOf      time.Time              `json:"data_as_of"`
	CreatedBy     string                 `json:"created_by"`
	CreatedAt     time.Time              `json:"created_at"`
}

// CreateA02CaseRequest 创建或复用一个绑定到租户、组织单元与固定公告版本的 A02 研究案例。
type CreateA02CaseRequest struct {
	OrgUnitID    string        `json:"org_unit_id"`
	Notice       NoticeVersion `json:"notice"`
	SignalID     string        `json:"signal_id,omitempty"`
	UseModel     bool          `json:"use_model,omitempty"`
	ForceRefresh bool          `json:"force_refresh,omitempty"`
}

// CaseService 管理持久化研究案例与报告快照。
type CaseService interface {
	CreateOrReuseA02Case(ctx context.Context, req CreateA02CaseRequest) (*ResearchCase, error)
	GetCase(ctx context.Context, caseID string) (*ResearchCase, error)
	ListCases(ctx context.Context, limit int) ([]ResearchCase, error)
}

// LocalCaseService 把本地实现包装为经调用管线的接口。
func LocalCaseService(impl CaseService) CaseService { return localCaseService{impl} }

type localCaseService struct{ impl CaseService }

func (l localCaseService) CreateOrReuseA02Case(ctx context.Context, req CreateA02CaseRequest) (*ResearchCase, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "CreateOrReuseA02Case", Timeout: 45 * time.Second},
		func(ctx context.Context) (*ResearchCase, error) { return l.impl.CreateOrReuseA02Case(ctx, req) })
}

func (l localCaseService) GetCase(ctx context.Context, caseID string) (*ResearchCase, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "GetCase", Idempotent: true},
		func(ctx context.Context) (*ResearchCase, error) { return l.impl.GetCase(ctx, caseID) })
}

func (l localCaseService) ListCases(ctx context.Context, limit int) ([]ResearchCase, error) {
	return binding.Invoke(ctx, binding.Local, binding.Op{Subsystem: Name, Name: "ListCases", Idempotent: true},
		func(ctx context.Context) ([]ResearchCase, error) { return l.impl.ListCases(ctx, limit) })
}
