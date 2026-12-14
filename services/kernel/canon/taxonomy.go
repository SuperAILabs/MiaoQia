package canon

import (
	"fmt"
	"regexp"
	"strings"
	"unicode/utf8"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
)

type compiledSubjectSpec struct {
	code         string
	positiveRes  []*regexp.Regexp
	asciiTokens  []string
	maskRes      []*regexp.Regexp
	uncondNegRes []*regexp.Regexp
	negRes       []*regexp.Regexp
	negOverride  *regexp.Regexp
	secNegRes    []*regexp.Regexp
}

var (
	taxNoticeTypes           map[string]string
	taxProcurementCategories map[string]string
	taxMethods               map[string]string
	taxMultiMethods          map[string][]string
	taxMultiCategories       map[string][]string
	taxTradingSystems        map[string]string
	taxEvaluationMethods     map[string]string
	taxProjectStages         map[string]string
	taxSubjectAliases        map[string]string
	taxSubjectSpecs          []compiledSubjectSpec
	taxSpecByCode            map[string]compiledSubjectSpec
	taxDisqReasonRe          *regexp.Regexp
	taxDisqHardCues          []string
	taxDisqProspectiveCues   []string
	taxITEligibleCats        map[string]bool
	taxITCOTSDevBlockCues    []string
	taxITTags                []contractcanon.ITSubcategoryTagSpec
)

func buildCIMap(in map[string]string) map[string]string {
	out := make(map[string]string, len(in)*2)
	for k, v := range in {
		out[k] = v
	}
	for k, v := range in {
		low := strings.ToLower(k)
		if _, exists := out[low]; !exists {
			out[low] = v
		}
	}
	return out
}

func compileRegexSlice(pats []string) []*regexp.Regexp {
	out := make([]*regexp.Regexp, len(pats))
	for i, p := range pats {
		out[i] = regexp.MustCompile("(?i)" + p)
	}
	return out
}

func initTaxonomy(b *contractcanon.Bundle) {
	t := b.Taxonomy
	taxNoticeTypes = buildCIMap(t.NoticeTypes.Aliases)
	taxProcurementCategories = buildCIMap(t.ProcurementCategories.Aliases)
	taxMethods = buildCIMap(t.Methods.Aliases)
	taxMultiMethods = t.MultiMethodAliases
	taxMultiCategories = t.MultiCategoryAliases
	taxTradingSystems = buildCIMap(t.TradingSystems.Aliases)
	taxEvaluationMethods = buildCIMap(t.EvaluationMethods.Aliases)
	taxProjectStages = buildCIMap(t.ProjectStages.Aliases)
	taxSubjectAliases = buildCIMap(t.SubjectCategories.Aliases)

	taxSubjectSpecs = make([]compiledSubjectSpec, 0, len(t.SubjectCategories.Specs))
	taxSpecByCode = make(map[string]compiledSubjectSpec, len(t.SubjectCategories.Specs))
	for _, s := range t.SubjectCategories.Specs {
		var overrideRe *regexp.Regexp
		if s.NegativeOverrideCues != "" {
			overrideRe = regexp.MustCompile("(?i)" + s.NegativeOverrideCues)
		}
		cs := compiledSubjectSpec{
			code:         s.Code,
			positiveRes:  compileRegexSlice(s.PositivePatterns),
			asciiTokens:  s.ASCIIBoundaryTokens,
			maskRes:      compileRegexSlice(s.PositiveMaskPatterns),
			uncondNegRes: compileRegexSlice(s.UnconditionalNegativeGuards),
			negRes:       compileRegexSlice(s.NegativeGuards),
			negOverride:  overrideRe,
			secNegRes:    compileRegexSlice(s.SecondaryNegativeGuards),
		}
		taxSubjectSpecs = append(taxSubjectSpecs, cs)
		taxSpecByCode[cs.code] = cs
	}

	taxDisqReasonRe = nil
	if t.DisqualificationRules.ReasonPattern != "" {
		taxDisqReasonRe = regexp.MustCompile(t.DisqualificationRules.ReasonPattern)
	}
	taxDisqHardCues = t.DisqualificationRules.HardCues
	taxDisqProspectiveCues = t.DisqualificationRules.ProspectiveCues

	taxITEligibleCats = make(map[string]bool, len(t.ITSubcategoryRules.EligibleCategories))
	for _, c := range t.ITSubcategoryRules.EligibleCategories {
		taxITEligibleCats[c] = true
	}
	taxITCOTSDevBlockCues = t.ITSubcategoryRules.COTSDevBlockCues
	taxITTags = t.ITSubcategoryRules.Tags
}

func mapScalar(raw string, table map[string]string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	if canonical, ok := table[trimmed]; ok {
		return canonical
	}
	if canonical, ok := table[strings.ToLower(trimmed)]; ok {
		return canonical
	}
	return trimmed
}

func MapNoticeType(raw string) string {
	ensureInit()
	return mapScalar(raw, taxNoticeTypes)
}

func MapProcurementCategory(raw string) string {
	ensureInit()
	return mapScalar(raw, taxProcurementCategories)
}

func MapSubjectCategory(raw string) string {
	ensureInit()
	return mapScalar(raw, taxSubjectAliases)
}

func MapMethod(raw string) string {
	ensureInit()
	return mapScalar(raw, taxMethods)
}

func MapTradingSystem(raw string) string {
	ensureInit()
	return mapScalar(raw, taxTradingSystems)
}

func MapEvaluationMethod(raw string) string {
	ensureInit()
	return mapScalar(raw, taxEvaluationMethods)
}

func MapProjectStage(raw string) string {
	ensureInit()
	return mapScalar(raw, taxProjectStages)
}

// NormalizeMethodsSlice expands macro-method aliases ("询比") and canonicalizes methods.
func NormalizeMethodsSlice(single string, list []string) (string, []string, string) {
	ensureInit()
	trimmedSingle := strings.TrimSpace(single)
	expandedSingle, isMultiSingle := taxMultiMethods[trimmedSingle]
	normSingle := ""
	if !isMultiSingle {
		normSingle = MapMethod(single)
	}
	if len(list) == 0 {
		if isMultiSingle {
			return "", append([]string(nil), expandedSingle...), ""
		}
		return normSingle, nil, ""
	}
	seen := make(map[string]bool, len(list)+2)
	out := make([]string, 0, len(list)+2)
	hasEmpty := false
	appendUnique := func(v string) {
		if v == "" {
			hasEmpty = true
			out = append(out, "")
			return
		}
		if !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	for _, item := range list {
		trimmed := strings.TrimSpace(item)
		if expanded, ok := taxMultiMethods[trimmed]; ok {
			for _, m := range expanded {
				appendUnique(m)
			}
			continue
		}
		appendUnique(MapMethod(item))
	}
	if isMultiSingle {
		if hasEmpty {
			return "", out, ""
		}
		allowed := make(map[string]bool, len(expandedSingle))
		for _, m := range expandedSingle {
			allowed[m] = true
		}
		var intersected []string
		for _, m := range out {
			if allowed[m] {
				intersected = append(intersected, m)
			}
		}
		if len(intersected) == 0 {
			return "", nil, fmt.Sprintf("query.method (%q) 与 query.methods 采购方式无交集", trimmedSingle)
		}
		return "", intersected, ""
	}
	return normSingle, out, ""
}

// NormalizeCategoriesSlice expands macro-category aliases ("医疗", "医疗卫生") and canonicalizes subject categories.
func NormalizeCategoriesSlice(single string, list []string) (string, []string, string) {
	ensureInit()
	trimmedSingle := strings.TrimSpace(single)
	expandedSingle, isMultiSingle := taxMultiCategories[trimmedSingle]
	normSingle := ""
	if !isMultiSingle {
		normSingle = MapSubjectCategory(single)
	}
	if len(list) == 0 {
		if isMultiSingle {
			return "", append([]string(nil), expandedSingle...), ""
		}
		return normSingle, nil, ""
	}
	seen := make(map[string]bool, len(list)+2)
	out := make([]string, 0, len(list)+2)
	hasEmpty := false
	appendUnique := func(v string) {
		if v == "" {
			hasEmpty = true
			out = append(out, "")
			return
		}
		if !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	for _, item := range list {
		trimmed := strings.TrimSpace(item)
		if expanded, ok := taxMultiCategories[trimmed]; ok {
			for _, c := range expanded {
				appendUnique(c)
			}
			continue
		}
		appendUnique(MapSubjectCategory(item))
	}
	if isMultiSingle {
		if hasEmpty {
			return "", out, ""
		}
		allowed := make(map[string]bool, len(expandedSingle))
		for _, c := range expandedSingle {
			allowed[c] = true
		}
		var intersected []string
		for _, c := range out {
			if allowed[c] {
				intersected = append(intersected, c)
			}
		}
		if len(intersected) == 0 {
			return "", nil, fmt.Sprintf("query.category (%q) 与 query.categories 标的品类无交集", trimmedSingle)
		}
		return "", intersected, ""
	}
	return normSingle, out, ""
}

func matchesPositiveSubject(spec compiledSubjectSpec, text string) bool {
	if text == "" || (len(spec.positiveRes) == 0 && len(spec.asciiTokens) == 0) {
		return false
	}
	masked := text
	for _, mr := range spec.maskRes {
		if mr.MatchString(masked) {
			masked = mr.ReplaceAllStringFunc(masked, func(m string) string {
				return strings.Repeat(" ", utf8.RuneCountInString(m))
			})
		}
	}
	for _, pr := range spec.positiveRes {
		if pr.MatchString(masked) {
			return true
		}
	}
	if len(spec.asciiTokens) > 0 {
		hayLow := strings.ToLower(masked)
		for _, tok := range spec.asciiTokens {
			if aliasMatchesWithBoundaries(masked, hayLow, tok) {
				return true
			}
		}
	}
	return false
}

// IsNonMedicalEquipmentNotice detects titles disqualified from medical_equipment.
func IsNonMedicalEquipmentNotice(title string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode["medical_equipment"]
	if !ok {
		return false
	}
	for _, r := range spec.uncondNegRes {
		if r.MatchString(title) {
			return true
		}
	}
	for _, r := range spec.negRes {
		if r.MatchString(title) {
			if spec.negOverride != nil && spec.negOverride.MatchString(title) {
				return false
			}
			return true
		}
	}
	return false
}

// IsBlockedMedicalTitle checks full medical_equipment blocking (including pharma/checkup/civil works).
func IsBlockedMedicalTitle(title, quote string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	if IsNonMedicalEquipmentNotice(title) {
		return true
	}
	spec, ok := taxSpecByCode["medical_equipment"]
	if !ok {
		return false
	}
	if matchesPositiveSubject(spec, title) {
		return false
	}
	if quote != "" && !strings.Contains(title, quote) && (strings.Contains(title, "配套采购") || strings.Contains(title, "设备采购")) && matchesPositiveSubject(spec, quote) && !IsNonMedicalEquipmentNotice(quote) {
		quoteBlocked := false
		for _, r := range spec.secNegRes {
			if r.MatchString(quote) {
				quoteBlocked = true
				break
			}
		}
		if !quoteBlocked {
			return false
		}
	}
	for _, r := range spec.secNegRes {
		if r.MatchString(title) {
			return true
		}
	}
	return false
}

func isSpecBlockedTitle(code, title, quote string) bool {
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode[code]
	if !ok {
		return false
	}
	for _, r := range spec.uncondNegRes {
		if r.MatchString(title) {
			return true
		}
	}
	negHit := false
	for _, r := range spec.negRes {
		if r.MatchString(title) {
			negHit = true
			break
		}
	}
	if !negHit {
		return false
	}
	if spec.negOverride != nil {
		if spec.negOverride.MatchString(title) || (quote != "" && spec.negOverride.MatchString(quote)) {
			return false
		}
	}
	return true
}

// IsBlockedITSoftwareTitle reports whether title/quote is disqualified from it_software.
func IsBlockedITSoftwareTitle(title, quote string) bool {
	ensureInit()
	return isSpecBlockedTitle("it_software", title, quote)
}

// IsBlockedSecurityWeakCurrentTitle reports whether title/quote is disqualified from physical security_weak_current.
func IsBlockedSecurityWeakCurrentTitle(title, quote string) bool {
	ensureInit()
	return isSpecBlockedTitle("security_weak_current", title, quote)
}

// IsPureGuardNotice detects pure guard/escort/uniform/property or non-IT primary-subject titles.
func IsPureGuardNotice(title, quote string) bool {
	ensureInit()
	return isSpecBlockedTitle("it_software", title, quote) && isSpecBlockedTitle("security_weak_current", title, quote)
}

// IsBlockedOfficeSuppliesTitle detects titles disqualified from office_supplies (e.g. uniforms/construction).
func IsBlockedOfficeSuppliesTitle(title string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode["office_supplies"]
	if !ok || len(spec.negRes) == 0 {
		return false
	}
	negHit := false
	for _, r := range spec.negRes {
		if r.MatchString(title) {
			negHit = true
			break
		}
	}
	if !negHit {
		return false
	}
	if spec.negOverride != nil && spec.negOverride.MatchString(title) {
		return false
	}
	return true
}

// MatchesPositiveMedicalTitle reports whether the masked title explicitly matches medical_equipment cues.
func MatchesPositiveMedicalTitle(title string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode["medical_equipment"]
	if !ok {
		return false
	}
	return matchesPositiveSubject(spec, title)
}

func hasMedicalSpecMaskCue(text string) bool {
	spec, ok := taxSpecByCode["medical_equipment"]
	if !ok || text == "" {
		return false
	}
	for _, mr := range spec.maskRes {
		if mr.MatchString(text) {
			return true
		}
	}
	return matchesPositiveSubject(spec, text)
}

var (
	taxAgencyAboutPrefixRe = regexp.MustCompile(`^[^。；;，,\n]{2,48}?(?:招标代理|工程咨询|造价咨询|项目管理|设备招标|工程招标|招投标|招标|咨询|代理|建设工程(?:咨询|项目管理|监理|招标)?)(?:有限)?(?:责任)?公司(?:[（(][^）)]{1,12}[）)])?(?:受[^。；;，,\n]{1,30}?委托)?关于`)
	itWorksAllowRe         = regexp.MustCompile(`数据中心|智算|算力|信息化|软件|智慧校园|智慧医院|智慧城市|智慧政务|智慧园区|智慧交通|弱电|智能化|机房建设|机房工程`)
	itExplicitSoftHWRe     = regexp.MustCompile(`软件|系统开发|算力设备|服务器|GPU|超节点|集群设备|信息化平台|数据平台|云平台|网络设备|网络安全|等保|信创`)
	itCivilHardRe          = regexp.MustCompile(`土建|房建|主体工程|机电安装`)
	civilEPCNonITRe        = regexp.MustCompile(`(?:高速公路|公路|市政道路|道路|桥梁|隧道|住宅|安置房|保障房|小区|产业园|工业园|厂房|水库|海堤|海塘|河道|航道|热力|供热|植物园|生态园|农业基地|科普基地|数据中心|智算中心|算力中心|云计算中心|大数据中心|学校|校区|校园|学院|大学|医院|场馆|大楼|大厦|园区|片区|基础设施|配套工程|土建|房建|机电安装).{0,48}(?:EPC|EPCO|工程总承包|施工总承包|总承包|施工|土建|机电安装|养护)|(?:学校|中学|小学|学院|大学|医院|校区).{0,12}(?:迁建|整体搬迁|新建校区)`)
	nonITPrimaryTitleCats  = map[string]bool{
		"medical_equipment":             true,
		"medical_consumables":           true,
		"consulting_design":             true,
		"financial_legal_admin":         true,
		"industrial_equipment":          true,
		"education_research":            true,
		"electrical_power":              true,
		"transport_logistics":           true,
		"construction_engineering":      true,
		"municipal_infrastructure":      true,
		"water_conservancy_agriculture": true,
		"environmental_protection":      true,
		"office_supplies":               true,
		"food_catering":                 true,
		"vehicles_fuel":                 true,
		"building_materials":            true,
		"property_service":              true,
		"security_weak_current":         true,
	}
)

// StripAgencyAboutPrefix removes a leading procurement-agency '...有限公司关于' prefix without erasing the core title.
func StripAgencyAboutPrefix(title string) string {
	t := strings.TrimSpace(title)
	if t == "" {
		return ""
	}
	if loc := taxAgencyAboutPrefixRe.FindStringIndex(t); loc != nil && loc[0] == 0 {
		if rest := strings.TrimSpace(t[loc[1]:]); rest != "" {
			return rest
		}
	}
	return t
}

// MatchesPositiveSubject reports whether text matches the positive patterns/tokens of the given subject category code.
func MatchesPositiveSubject(code, text string) bool {
	ensureInit()
	if text == "" {
		return false
	}
	spec, ok := taxSpecByCode[code]
	if !ok {
		return false
	}
	return matchesPositiveSubject(spec, text)
}

func isAllowedSecurityCategory(title, stripped, procCat string) bool {
	if isSpecBlockedTitle("security_weak_current", title, "") {
		return false
	}
	spec, hasSpec := taxSpecByCode["security_weak_current"]
	if procCat == "works" {
		if civilEPCNonITRe.MatchString(stripped) {
			return false
		}
		return hasSpec && matchesPositiveSubject(spec, stripped)
	}
	if stripped != "" && (!hasSpec || !matchesPositiveSubject(spec, stripped)) {
		return false
	}
	return true
}

func isAllowedITSoftwareCategory(title, stripped, procCat string, survivingOther []string, titleCats *[]string) bool {
	if isSpecBlockedTitle("it_software", title, "") {
		return false
	}
	spec, hasSpec := taxSpecByCode["it_software"]
	if procCat == "works" {
		if civilEPCNonITRe.MatchString(stripped) {
			if !(itExplicitSoftHWRe.MatchString(stripped) && !itCivilHardRe.MatchString(stripped)) {
				return false
			}
		}
		masked := stripped
		if hasSpec {
			for _, mr := range spec.maskRes {
				if mr.MatchString(masked) {
					masked = mr.ReplaceAllStringFunc(masked, func(m string) string {
						return strings.Repeat(" ", utf8.RuneCountInString(m))
					})
				}
			}
		}
		return itWorksAllowRe.MatchString(masked)
	}
	if civilEPCNonITRe.MatchString(stripped) && !itExplicitSoftHWRe.MatchString(stripped) {
		return false
	}
	if !hasSpec || !matchesPositiveSubject(spec, stripped) {
		if (hasMedicalSpecMaskCue(stripped) || hasMedicalSpecMaskCue(title)) && (IsBlockedMedicalTitle(title, "") || IsBlockedMedicalTitle(stripped, "")) {
			return false
		}
		if stripped != "" {
			for _, sc := range survivingOther {
				if nonITPrimaryTitleCats[sc] {
					return false
				}
			}
			if *titleCats == nil {
				*titleCats = ClassifyTitleSubjectCategories(stripped)
			}
			for _, tc := range *titleCats {
				if nonITPrimaryTitleCats[tc] {
					return false
				}
			}
		}
	}
	return true
}

// IsBlockedMedicalConsumablesTitle detects notices disqualified from standalone medical_consumables (SPD/industrial/office/bundled equipment).
func IsBlockedMedicalConsumablesTitle(title, quote string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode["medical_consumables"]
	if !ok {
		return false
	}
	for _, r := range spec.uncondNegRes {
		if r.MatchString(title) {
			return true
		}
	}
	if len(spec.negRes) > 0 {
		negHit := false
		for _, r := range spec.negRes {
			if r.MatchString(title) {
				negHit = true
				break
			}
		}
		if negHit {
			if spec.negOverride == nil || (!spec.negOverride.MatchString(title) && (quote == "" || !spec.negOverride.MatchString(quote))) {
				return true
			}
		}
	}
	if matchesPositiveSubject(spec, title) {
		return false
	}
	if quote != "" && matchesPositiveSubject(spec, quote) {
		qUncond := false
		for _, r := range spec.uncondNegRes {
			if r.MatchString(quote) {
				qUncond = true
				break
			}
		}
		if !qUncond {
			return false
		}
	}
	for _, r := range spec.secNegRes {
		if r.MatchString(title) {
			return true
		}
	}
	return false
}

// IsCategoryAllowedForNotice reports whether category code survives all title/prefix/procurement_category guards.
func IsCategoryAllowedForNotice(code, title, procCat string) bool {
	ensureInit()
	stripped := StripAgencyAboutPrefix(title)
	switch code {
	case "consulting_design":
		if stripped != strings.TrimSpace(title) && !MatchesPositiveSubject("consulting_design", stripped) {
			return false
		}
	case "it_software":
		var cachedTitleCats []string
		return isAllowedITSoftwareCategory(title, stripped, procCat, nil, &cachedTitleCats)
	case "security_weak_current":
		return isAllowedSecurityCategory(title, stripped, procCat)
	case "medical_equipment":
		if IsBlockedMedicalTitle(title, "") || procCat == "works" || procCat == "services" {
			return false
		}
	case "medical_consumables":
		if IsBlockedMedicalConsumablesTitle(title, "") || procCat == "works" || procCat == "services" {
			return false
		}
	case "office_supplies":
		if IsBlockedOfficeSuppliesTitle(title) {
			return false
		}
	}
	return true
}

// FilterBlockedCategories filters out blocked categories using title guards.
func FilterBlockedCategories(categories []string, title string) []string {
	return FilterBlockedCategoriesWithProcCat(categories, title, "")
}

// FilterBlockedCategoriesWithProcCat filters out blocked categories using two-pass title guards and normalized procurement_category.
func FilterBlockedCategoriesWithProcCat(categories []string, title, procCat string) []string {
	ensureInit()
	stripped := StripAgencyAboutPrefix(title)
	rawTrimmed := strings.TrimSpace(title)
	// Pass 1: filter non-IT categories first so Pass 2 sees surviving primary non-IT categories.
	var pass1 []string
	var survivingOther []string
	hasIT := false
	for _, c := range categories {
		switch c {
		case "consulting_design":
			if stripped != rawTrimmed && !MatchesPositiveSubject("consulting_design", stripped) {
				continue
			}
		case "security_weak_current":
			if !isAllowedSecurityCategory(title, stripped, procCat) {
				continue
			}
		case "medical_equipment":
			if IsBlockedMedicalTitle(title, "") || procCat == "works" || procCat == "services" {
				continue
			}
		case "medical_consumables":
			if IsBlockedMedicalConsumablesTitle(title, "") || procCat == "works" || procCat == "services" {
				continue
			}
		case "office_supplies":
			if IsBlockedOfficeSuppliesTitle(title) {
				continue
			}
		case "it_software":
			hasIT = true
		}
		pass1 = append(pass1, c)
		if c != "it_software" {
			survivingOther = append(survivingOther, c)
		}
	}
	if !hasIT {
		return pass1
	}
	var cachedTitleCats []string
	if isAllowedITSoftwareCategory(title, stripped, procCat, survivingOther, &cachedTitleCats) {
		return pass1
	}
	var out []string
	for _, c := range pass1 {
		if c != "it_software" {
			out = append(out, c)
		}
	}
	return out
}

// ClassifyTitleSubjectCategories classifies unambiguous procurement titles into up to 3 subject codes.
func ClassifyTitleSubjectCategories(title string) []string {
	ensureInit()
	text := StripAgencyAboutPrefix(title)
	if text == "" {
		return nil
	}
	var codes []string
	for _, spec := range taxSubjectSpecs {
		if !matchesPositiveSubject(spec, text) {
			continue
		}
		if spec.code == "medical_equipment" && IsBlockedMedicalTitle(text, "") {
			continue
		}
		if spec.code == "medical_consumables" && IsBlockedMedicalConsumablesTitle(text, "") {
			continue
		}
		if spec.code == "it_software" && IsBlockedITSoftwareTitle(text, "") {
			continue
		}
		if spec.code == "security_weak_current" && IsBlockedSecurityWeakCurrentTitle(text, "") {
			continue
		}
		if spec.code == "office_supplies" && IsBlockedOfficeSuppliesTitle(text) {
			continue
		}
		codes = append(codes, spec.code)
		if len(codes) >= 3 {
			break
		}
	}
	return codes
}

// IsDisqualificationReasonText reports whether raw describes bidder disqualification rather than prospective eligibility.
func IsDisqualificationReasonText(raw string) bool {
	ensureInit()
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	for _, k := range taxDisqHardCues {
		if strings.Contains(trimmed, k) {
			return true
		}
	}
	if taxDisqReasonRe == nil || !taxDisqReasonRe.MatchString(trimmed) {
		return false
	}
	for _, k := range taxDisqProspectiveCues {
		if strings.Contains(trimmed, k) {
			return false
		}
	}
	return true
}

func containsAnyCanonSubstr(s string, subs []string) bool {
	for _, sub := range subs {
		if strings.Contains(s, sub) {
			return true
		}
	}
	return false
}

func containsAnyCanonASCIIToken(hay, hayLow string, toks []string) bool {
	for _, tok := range toks {
		if aliasMatchesWithBoundaries(hay, hayLow, tok) {
			return true
		}
	}
	return false
}

// DeriveITSubcategoryTags derives deterministic IT subcategory tags from canonical canon_bundle rules.
func DeriveITSubcategoryTags(title string, itemNames, categories []string, procurementCategory string) []string {
	ensureInit()
	eligible := false
	for _, c := range categories {
		if taxITEligibleCats[c] {
			eligible = true
			break
		}
	}
	if !eligible {
		return nil
	}
	nItems := min(len(itemNames), 8)
	hayRaw := strings.TrimSpace(strings.TrimSpace(title) + " " + strings.Join(itemNames[:nItems], " "))
	if hayRaw == "" {
		return nil
	}
	hayLow := strings.ToLower(hayRaw)
	hasDevCue := containsAnyCanonSubstr(hayRaw, taxITCOTSDevBlockCues)
	var tags []string
	for _, spec := range taxITTags {
		matched := containsAnyCanonSubstr(hayLow, spec.Cues) || containsAnyCanonASCIIToken(hayRaw, hayLow, spec.ASCIITokens)
		if spec.BlockOnDevCue {
			if (matched && !hasDevCue) || (spec.GoodsSoftwareFallback && procurementCategory == "goods" && strings.Contains(hayRaw, "软件") && !hasDevCue) {
				tags = append(tags, spec.Tag)
			}
		} else if matched {
			tags = append(tags, spec.Tag)
		}
	}
	return tags
}
