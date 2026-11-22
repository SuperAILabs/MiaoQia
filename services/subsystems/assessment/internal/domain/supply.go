// Package domain implements pure deterministic assessment framework evaluation (archtest R5: stdlib only).
package domain

import (
	"fmt"
	"sort"
	"strings"
)

const (
	FrameworkTenderSupply        = "AF-TENDER-SUPPLY"
	FrameworkTenderSupplyVersion = "0.1.0"

	KindHardGate    = "hard_gate"
	KindRuleFeature = "rule_feature"

	StatusPass    = "pass"
	StatusFail    = "fail"
	StatusUnknown = "unknown"

	RecPursue = "pursue"
	RecReview = "review"
	RecHold   = "hold"
	RecDrop   = "drop"
)

// DimensionResult captures one independently evaluated hard gate or rule feature.
type DimensionResult struct {
	ID          string `json:"id"`
	Kind        string `json:"kind"`
	Status      string `json:"status"`
	Reason      string `json:"reason"`
	EvidenceRef string `json:"evidence_ref,omitempty"`
}

// SupplyInputs holds the fixed observable inputs for AF-TENDER-SUPPLY.
// Missing or unobserved fields remain nil/empty and evaluate to "unknown", never fabricated.
type SupplyInputs struct {
	WinnerIdentified  *bool    `json:"winner_identified,omitempty"`
	WinnerOrgID       string   `json:"winner_org_id,omitempty"`
	WinnerName        string   `json:"winner_name,omitempty"`
	WinnerEvidenceRef string   `json:"winner_evidence_ref,omitempty"`
	SelfOrgIDs        []string `json:"self_org_ids"`
	BlockedOrgIDs     []string `json:"blocked_org_ids"`

	FactCategories      []string `json:"fact_categories,omitempty"`
	TargetCategories    []string `json:"target_categories,omitempty"`
	CategoryEvidenceRef string   `json:"category_evidence_ref,omitempty"`

	FactRegion        string   `json:"fact_region,omitempty"`
	TargetRegions     []string `json:"target_regions,omitempty"`
	RegionEvidenceRef string   `json:"region_evidence_ref,omitempty"`

	AmountCNY         *int64 `json:"amount_cny,omitempty"`
	AmountCurrency    string `json:"amount_currency,omitempty"`
	LargeAmountCNY    int64  `json:"large_amount_cny,omitempty"`
	AmountEvidenceRef string `json:"amount_evidence_ref,omitempty"`

	CustomerOrgIDs          []string `json:"customer_org_ids"`
	WinnerBuysOurCategories *bool    `json:"winner_buys_our_categories,omitempty"`
	WinnerAwardCount        *int64   `json:"winner_award_count,omitempty"`
	WinnerValueEvidenceRef  string   `json:"winner_value_evidence_ref,omitempty"`

	EventType                string `json:"event_type,omitempty"`
	ContactWindowOpen        *bool  `json:"contact_window_open,omitempty"`
	ContactWindowEvidenceRef string `json:"contact_window_evidence_ref,omitempty"`

	WinnerCreditRiskCount *int   `json:"winner_credit_risk_count,omitempty"`
	PaymentRiskEvidence   string `json:"payment_risk_evidence_ref,omitempty"`

	WinnerUsesCompetitorBrands *bool  `json:"winner_uses_competitor_brands,omitempty"`
	CompetitorBrandEvidenceRef string `json:"competitor_brand_evidence_ref,omitempty"`
}

// SupplyEvaluation is the deterministic per-dimension output of AF-TENDER-SUPPLY.
// Hard gates and rule features stay explicit and are never collapsed into an opaque numeric score.
type SupplyEvaluation struct {
	FrameworkID       string            `json:"framework_id"`
	FrameworkVersion  string            `json:"framework_version"`
	HardGates         []DimensionResult `json:"hard_gates"`
	RuleFeatures      []DimensionResult `json:"rule_features"`
	UnknownDimensions []string          `json:"unknown_dimensions"`
	HardGateStatus    string            `json:"hard_gate_status"`
	Recommendation    string            `json:"recommendation"`
}

// EvaluateTenderSupply evaluates all AF-TENDER-SUPPLY hard gates and rule features deterministically.
func EvaluateTenderSupply(in SupplyInputs) SupplyEvaluation {
	winnerOrg := strings.TrimSpace(in.WinnerOrgID)
	winnerName := strings.TrimSpace(in.WinnerName)
	hasWinner := winnerOrg != "" || winnerName != ""

	hardGates := []DimensionResult{
		evalWinnerIdentified(in, hasWinner),
		evalWinnerNotSelf(in, hasWinner, winnerOrg, winnerName),
		evalWinnerNotBlocked(in, hasWinner, winnerOrg, winnerName),
	}

	ruleFeatures := []DimensionResult{
		evalRelevance(in),
		evalRegion(in),
		evalScale(in),
		evalWinnerValue(in, winnerOrg, winnerName),
		evalContactWindow(in),
		evalPaymentRisk(in),
		evalCompetitorBrand(in),
	}

	hardGateStatus := StatusPass
	for _, g := range hardGates {
		if g.Status == StatusFail {
			hardGateStatus = StatusFail
			break
		}
		if g.Status == StatusUnknown {
			hardGateStatus = StatusUnknown
		}
	}

	unknowns := make([]string, 0)
	for _, g := range hardGates {
		if g.Status == StatusUnknown {
			unknowns = append(unknowns, g.ID)
		}
	}
	passFeatures := 0
	failFeatures := 0
	for _, f := range ruleFeatures {
		switch f.Status {
		case StatusPass:
			passFeatures++
		case StatusFail:
			failFeatures++
		case StatusUnknown:
			unknowns = append(unknowns, f.ID)
		}
	}
	sort.Strings(unknowns)

	var rec string
	switch {
	case hardGateStatus == StatusFail:
		rec = RecDrop
	case hardGateStatus == StatusUnknown:
		rec = RecHold
	case passFeatures >= 2 && failFeatures == 0:
		rec = RecPursue
	default:
		rec = RecReview
	}

	return SupplyEvaluation{
		FrameworkID:       FrameworkTenderSupply,
		FrameworkVersion:  FrameworkTenderSupplyVersion,
		HardGates:         hardGates,
		RuleFeatures:      ruleFeatures,
		UnknownDimensions: unknowns,
		HardGateStatus:    hardGateStatus,
		Recommendation:    rec,
	}
}

func evalWinnerIdentified(in SupplyInputs, hasWinner bool) DimensionResult {
	d := DimensionResult{ID: "winner_identified", Kind: KindHardGate, EvidenceRef: in.WinnerEvidenceRef}
	switch {
	case hasWinner:
		d.Status = StatusPass
		d.Reason = "已识别中标方或施工单位"
	case in.WinnerIdentified != nil && !*in.WinnerIdentified:
		d.Status = StatusFail
		d.Reason = "公告或核验确认尚未识别中标方或施工单位"
	default:
		d.Status = StatusUnknown
		d.Reason = "缺少中标方或施工单位观测信息"
	}
	return d
}

func evalWinnerNotSelf(in SupplyInputs, hasWinner bool, winnerOrg, winnerName string) DimensionResult {
	d := DimensionResult{ID: "winner_not_self", Kind: KindHardGate, EvidenceRef: in.WinnerEvidenceRef}
	if !hasWinner {
		d.Status = StatusUnknown
		d.Reason = "缺少中标方标识"
		return d
	}
	if matchesOrgList(winnerOrg, winnerName, in.SelfOrgIDs) {
		d.Status = StatusFail
		d.Reason = "中标方命中我方主体清单"
		return d
	}
	if in.SelfOrgIDs == nil {
		d.Status = StatusUnknown
		d.Reason = "缺少我方主体清单"
		return d
	}
	cleaned := cleanSlice(in.SelfOrgIDs)
	if len(cleaned) == 0 {
		d.Status = StatusPass
		d.Reason = "中标方不是我方主体"
		return d
	}
	if winnerOrg == "" && hasOrgIDEntry(cleaned) {
		d.Status = StatusUnknown
		d.Reason = "中标方未解析到组织标识 org_，无法证明不在我方主体清单中"
		return d
	}
	d.Status = StatusPass
	d.Reason = "中标方不是我方主体"
	return d
}

func evalWinnerNotBlocked(in SupplyInputs, hasWinner bool, winnerOrg, winnerName string) DimensionResult {
	d := DimensionResult{ID: "winner_not_blocked", Kind: KindHardGate, EvidenceRef: in.WinnerEvidenceRef}
	if !hasWinner {
		d.Status = StatusUnknown
		d.Reason = "缺少中标方标识"
		return d
	}
	if matchesOrgList(winnerOrg, winnerName, in.BlockedOrgIDs) {
		d.Status = StatusFail
		d.Reason = "中标方命中禁合作名单"
		return d
	}
	if in.BlockedOrgIDs == nil {
		d.Status = StatusUnknown
		d.Reason = "缺少禁合作名单"
		return d
	}
	cleaned := cleanSlice(in.BlockedOrgIDs)
	if len(cleaned) == 0 {
		d.Status = StatusPass
		d.Reason = "中标方不在禁合作名单中"
		return d
	}
	if winnerOrg == "" && hasOrgIDEntry(cleaned) {
		d.Status = StatusUnknown
		d.Reason = "中标方未解析到组织标识 org_，无法证明不在禁合作名单中"
		return d
	}
	d.Status = StatusPass
	d.Reason = "中标方不在禁合作名单中"
	return d
}

func evalRelevance(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "relevance", Kind: KindRuleFeature, EvidenceRef: in.CategoryEvidenceRef}
	factCats := cleanSet(in.FactCategories)
	targetCats := cleanSet(in.TargetCategories)
	if len(factCats) == 0 || len(targetCats) == 0 {
		d.Status = StatusUnknown
		d.Reason = "缺少项目品类或我方目标品类配置"
		return d
	}
	for c := range factCats {
		if targetCats[c] {
			d.Status = StatusPass
			d.Reason = "项目标的命中我方产品品类"
			return d
		}
	}
	d.Status = StatusFail
	d.Reason = "项目标的未命中我方产品品类"
	return d
}

func evalRegion(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "region", Kind: KindRuleFeature, EvidenceRef: in.RegionEvidenceRef}
	factReg := strings.TrimSpace(in.FactRegion)
	targets := cleanSlice(in.TargetRegions)
	if factReg == "" || len(targets) == 0 {
		d.Status = StatusUnknown
		d.Reason = "缺少项目区域或服务区域配置"
		return d
	}
	for _, t := range targets {
		if regionMatches(factReg, t) {
			d.Status = StatusPass
			d.Reason = "项目位于服务区域内"
			return d
		}
	}
	d.Status = StatusFail
	d.Reason = "项目不在服务区域内"
	return d
}

func evalScale(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "scale", Kind: KindRuleFeature, EvidenceRef: in.AmountEvidenceRef}
	cur := strings.ToUpper(strings.TrimSpace(in.AmountCurrency))
	if in.AmountCNY == nil || *in.AmountCNY < 0 || in.LargeAmountCNY <= 0 || (cur != "" && cur != "CNY") {
		d.Status = StatusUnknown
		d.Reason = "缺少有效人民币金额或规模门槛配置"
		return d
	}
	if *in.AmountCNY >= in.LargeAmountCNY {
		d.Status = StatusPass
		d.Reason = fmt.Sprintf("金额 %d 元不低于门槛 %d 元", *in.AmountCNY, in.LargeAmountCNY)
		return d
	}
	d.Status = StatusFail
	d.Reason = fmt.Sprintf("金额 %d 元低于门槛 %d 元", *in.AmountCNY, in.LargeAmountCNY)
	return d
}

func evalWinnerValue(in SupplyInputs, winnerOrg, winnerName string) DimensionResult {
	d := DimensionResult{ID: "winner_value", Kind: KindRuleFeature, EvidenceRef: in.WinnerValueEvidenceRef}
	if matchesOrgList(winnerOrg, winnerName, in.CustomerOrgIDs) {
		d.Status = StatusPass
		d.Reason = "中标方为我方已有客户"
		return d
	}
	if in.WinnerBuysOurCategories != nil && *in.WinnerBuysOurCategories {
		d.Status = StatusPass
		d.Reason = "中标方近三年项目中出现过我方品类"
		return d
	}
	if in.WinnerAwardCount != nil && *in.WinnerAwardCount > 0 {
		d.Status = StatusPass
		d.Reason = fmt.Sprintf("公开招投标记录显示中标方历史中标 %d 次", *in.WinnerAwardCount)
		return d
	}
	if (in.WinnerBuysOurCategories != nil && !*in.WinnerBuysOurCategories) ||
		(in.WinnerAwardCount != nil && *in.WinnerAwardCount == 0) {
		d.Status = StatusFail
		d.Reason = "中标方非已有客户且未见目标品类或历史中标支撑"
		return d
	}
	d.Status = StatusUnknown
	d.Reason = "缺少中标方客户关系与历史采购观测信息"
	return d
}

func evalContactWindow(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "contact_window", Kind: KindRuleFeature, EvidenceRef: in.ContactWindowEvidenceRef}
	ev := strings.TrimSpace(in.EventType)
	if ev == "tendering.contract.published.v1" || ev == "investment.construction_permit.issued.v1" {
		d.Status = StatusPass
		d.Reason = "合同公告或施工许可已发布，进入材料采购窗口"
		return d
	}
	if in.ContactWindowOpen != nil {
		if *in.ContactWindowOpen {
			d.Status = StatusPass
			d.Reason = "已确认进入材料采购接触窗口"
		} else {
			d.Status = StatusFail
			d.Reason = "已确认尚未进入材料采购接触窗口"
		}
		return d
	}
	d.Status = StatusUnknown
	d.Reason = "尚未观测到合同签订或施工许可事件，供货窗口未知"
	return d
}

func evalPaymentRisk(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "payment_risk", Kind: KindRuleFeature, EvidenceRef: in.PaymentRiskEvidence}
	if in.WinnerCreditRiskCount == nil || *in.WinnerCreditRiskCount < 0 {
		d.Status = StatusUnknown
		d.Reason = "缺少中标方信用风险观测信息"
		return d
	}
	if *in.WinnerCreditRiskCount < 2 {
		d.Status = StatusPass
		d.Reason = fmt.Sprintf("中标方近一年未了结较重信用风险 %d 条（低于 2 条）", *in.WinnerCreditRiskCount)
		return d
	}
	d.Status = StatusFail
	d.Reason = fmt.Sprintf("中标方近一年未了结较重信用风险 %d 条（达到或超过 2 条）", *in.WinnerCreditRiskCount)
	return d
}

func evalCompetitorBrand(in SupplyInputs) DimensionResult {
	d := DimensionResult{ID: "competitor_brand", Kind: KindRuleFeature, EvidenceRef: in.CompetitorBrandEvidenceRef}
	if in.WinnerUsesCompetitorBrands == nil {
		d.Status = StatusUnknown
		d.Reason = "缺少中标方竞品品牌使用观测信息"
		return d
	}
	if !*in.WinnerUsesCompetitorBrands {
		d.Status = StatusPass
		d.Reason = "未见中标方近三年使用竞争对手品牌"
		return d
	}
	d.Status = StatusFail
	d.Reason = "中标方近三年项目中存在竞争对手品牌使用记录"
	return d
}

func hasOrgIDEntry(items []string) bool {
	for _, item := range items {
		if strings.HasPrefix(item, "org_") {
			return true
		}
	}
	return false
}

func matchesOrgList(orgID, orgName string, list []string) bool {
	if len(list) == 0 {
		return false
	}
	for _, raw := range list {
		item := strings.TrimSpace(raw)
		if item == "" {
			continue
		}
		if (orgID != "" && item == orgID) || (orgName != "" && item == orgName) {
			return true
		}
	}
	return false
}

func cleanSet(items []string) map[string]bool {
	out := make(map[string]bool, len(items))
	for _, raw := range items {
		s := strings.TrimSpace(raw)
		if s != "" {
			out[s] = true
		}
	}
	return out
}

func cleanSlice(items []string) []string {
	out := make([]string, 0, len(items))
	for _, raw := range items {
		if s := strings.TrimSpace(raw); s != "" {
			out = append(out, s)
		}
	}
	return out
}

func regionMatches(factRegion, target string) bool {
	if target == "*" || factRegion == target {
		return true
	}
	if len(factRegion) == 6 && len(target) == 6 {
		if strings.HasSuffix(target, "0000") && factRegion[:2] == target[:2] {
			return true
		}
		if strings.HasSuffix(target, "00") && factRegion[:4] == target[:4] {
			return true
		}
	}
	return false
}
