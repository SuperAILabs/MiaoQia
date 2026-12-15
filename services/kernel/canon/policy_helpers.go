package canon

import (
	"regexp"
	"slices"
	"strings"
)

var (
	negatedSMEMarkers = []string{
		"非专门面向",
		"不属于专门面向",
		"不专门面向",
		"不是专门面向",
		"未专门面向",
		"未预留",
		"未向中小企业预留",
		"未给中小企业预留",
		"没有预留",
		"不预留",
		"非面向中小企业",
		"不面向中小企业",
		"未面向中小企业",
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

	nonReservedSMEMarkers = []string{
		"预留采购份额或价格折扣",
		"或价格折扣",
		"价格评审优惠",
		"评审价格扣除",
		"享受价格扣除",
	}

	smeHasCheckedRe      = regexp.MustCompile(`[■☑✓√þ]|(?:^|[\s：:，,])R(?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利)`)
	smeHasUncheckedRe    = regexp.MustCompile(`[□¨£￡]`)
	smeUncheckedClauseRe = regexp.MustCompile(`[□¨£￡]\s*[^■☑✓√þ□¨£￡。；;，,\n]+`)
	smeStandaloneRRe     = regexp.MustCompile(`(^|[\s：:，,])R((?:专门)?(?:中小|小微|中型|小型|微型|监狱|福利))`)
	smeSpaceRe           = regexp.MustCompile(`\s+`)
	smeTitleSuffixRe     = regexp.MustCompile(`(?:项目|公告|公示)[。；，,！!]*$`)
	smePolicyCueRe       = regexp.MustCompile(`专门面向|预留|价格扣除|价格评审|评审优惠|监狱企业|残疾人福利|政策|扶持|中小企业声明函`)
	smeReservedPosRe     = regexp.MustCompile(`专门面向|预留|仅限.{0,6}(?:中小|小微|小型|微型)|仅面向.{0,6}(?:中小|小微|小型|微型)`)

	oemAuthReqPosRe = regexp.MustCompile(`(?:原厂|制造商|生产厂家|生产厂商|生产企业|品牌|产品|代理商|经销|总代理|厂商)\s*(?:项目)?(?:专项)?(?:授权|售后服务承诺)|授权书|授权函|售后服务承诺函`)
	oemAuthReqNegRe = regexp.MustCompile(`无需提供|不要求提供|不得要求提供|不须提供|无需原厂授权`)

	junkLotNamePrefixRe = regexp.MustCompile(`^[□■☑✓√¨£￡]`)
	junkLotNameClauseRe = regexp.MustCompile(`^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)`)

	branchOrgSuffixRe = regexp.MustCompile(`(公司|集团|院|所)(?:[（(]?[\p{Han}A-Za-z0-9]{1,10}[）)]?)?(?:分公司|办事处|营业部|代表处)$`)
)

// CleanSMEPolicy strips checkbox glyphs and unchecked boilerplate from an SME policy snippet.
func CleanSMEPolicy(s string) string {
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

// IsNegatedSMEPolicy returns true when an SME policy snippet negates or excludes SME reservation.
func IsNegatedSMEPolicy(s string) bool {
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

// ClassifySMEReserved returns (isReserved, hasSignal) for a raw SME policy text.
func ClassifySMEReserved(raw string) (bool, bool) {
	cleaned := CleanSMEPolicy(raw)
	if cleaned == "" {
		return false, false
	}
	compact := strings.Join(strings.Fields(cleaned), "")
	if smeTitleSuffixRe.MatchString(compact) && !smePolicyCueRe.MatchString(compact) {
		return false, false
	}
	if IsNegatedSMEPolicy(cleaned) {
		return false, true
	}
	if smeReservedPosRe.MatchString(compact) {
		return true, true
	}
	return false, false
}

// ExtractOEMAuthRequired inspects authorization requirement strings and returns (required, hasSignal).
func ExtractOEMAuthRequired(texts []string) (bool, bool) {
	for _, raw := range texts {
		t := strings.TrimSpace(raw)
		if t != "" && oemAuthReqPosRe.MatchString(t) && !oemAuthReqNegRe.MatchString(t) {
			return true, true
		}
	}
	return false, false
}

// IsJunkLotName returns true when a parsed lot name is a checkbox glyph or clause fragment.
func IsJunkLotName(name string) bool {
	s := strings.TrimSpace(name)
	return s != "" && (junkLotNamePrefixRe.MatchString(s) || junkLotNameClauseRe.MatchString(s))
}

// OwnerBrandsExactOrBranch returns canonical owned brands for an org name (optionally stripping branch suffixes).
func OwnerBrandsExactOrBranch(orgName string, allowBranchStrip bool) []string {
	raw := strings.TrimSpace(orgName)
	if raw == "" {
		return nil
	}
	cands := []string{raw}
	if cleaned := strings.TrimSpace(CleanOrgName(raw)); cleaned != "" && !slices.Contains(cands, cleaned) {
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
		for _, ob := range OwnerBrandsForOrg(c) {
			if ob != "" && !slices.Contains(out, ob) {
				out = append(out, ob)
			}
		}
	}
	return out
}
