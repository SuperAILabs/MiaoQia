package canon

import (
	"cmp"
	"fmt"
	"regexp"
	"slices"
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
	taxSubjectLabels         map[string]string
	taxSubjectSpecs          []compiledSubjectSpec
	taxSpecByCode            map[string]compiledSubjectSpec
	taxDisqReasonRe          *regexp.Regexp
	taxDisqHardCues        []string
	taxDisqProspectiveCues []string
	taxITEligibleCats      map[string]bool
	taxITCOTSDevBlockCues  []string
	taxITTags              []contractcanon.ITSubcategoryTagSpec
	taxCatalogMappings     []contractcanon.CatalogCodeRule
	taxPCat                compiledPCatRules
	taxTSRules             compiledTradingSystemRules
)

type compiledTradingSystemRules struct {
	gpSourceSubstrings             []string
	constructionSourceSubstrings   []string
	soeSourceIDs                   map[string]bool
	publicResourceSourceSubstrings []string
	gpProjectCodePrefixes          []string
	gpMethods                      map[string]bool
	gpTitleCues                    []string
	soeBuyerCues                   []string
	constructionTitleCuesLow       []string
}

type compiledBareTail struct {
	stem     string
	suffixes []string
}

type compiledPCatRules struct {
	nonITPrimaryTitleCats      map[string]bool
	itWorksAllowTerms          []string
	itExplicitSoftHWTerms      []string
	itCivilHardTerms           []string
	civilEPCScopeTerms         []string
	civilEPCRoleTerms          []string
	civilRelocateOrgTerms      []string
	civilRelocateActionTerms   []string
	agencySuffixRoles          []string
	portalTitlePrefixes        []string
	institutionalStripTerms    []string
	constructionAgencySuffixes []string
	goodsSubjectCats           map[string]bool
	pureEngServiceTermsLow     []string
	pureEngActionCombosLow     []string
	pureEngMaintCombosLow      []string
	pureEngDesignPrefixes      []string
	pureEngBarePrefixTails     []compiledBareTail
	pureEngSewagePrefixes      []string
	pureEngSewageSuffixes      []string
	worksConstructionExempt    []string
	epcTailAnchors             []string
	epcTailServiceTerms        []string
	epcTailDisqualifyTerms     []string
	jointWorksSupTerms         []string
	pureMaterialGoodsTerms     []string
	materialPurchaseActionTerms []string
	worksMaterialExemptTerms   []string
	epcMaterialGoodsTerms      []string
	epcMaterialVerbPrefixes    []string
	epcMaterialDisqualifyTails []string
	civilWorksSafeguardTerms   []string
	worksInferTerms            []string
	worksInferConstructTargets []string
	worksInferRepairTargets    []string
	explicitGoodsPurchaseTerms []string
	packagedSoftwareLow        []string
	customSoftwareDevLow       []string
	servicesInferLow           []string
	goodsInferLow              []string
	goodsExcludeTerms          []string
	serviceBudgetCues          []string
}

func sortByRuneLenDesc(in []string) []string {
	out := append([]string(nil), in...)
	slices.SortFunc(out, func(a, b string) int {
		return cmp.Compare(utf8.RuneCountInString(b), utf8.RuneCountInString(a))
	})
	return out
}

func toLowerSlice(in []string) []string {
	out := make([]string, 0, len(in))
	for _, s := range in {
		if s != "" {
			out = append(out, strings.ToLower(s))
		}
	}
	return out
}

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
	taxSubjectLabels = t.SubjectCategories.Labels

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

	taxCatalogMappings = make([]contractcanon.CatalogCodeRule, 0, len(t.CatalogCodeMappings))
	for _, rule := range t.CatalogCodeMappings {
		pref := strings.ToUpper(strings.TrimSpace(rule.Prefix))
		if pref == "" {
			continue
		}
		taxCatalogMappings = append(taxCatalogMappings, contractcanon.CatalogCodeRule{
			Prefix:              pref,
			ProcurementCategory: strings.TrimSpace(rule.ProcurementCategory),
			SubjectCategories:   append([]string(nil), rule.SubjectCategories...),
		})
	}
	slices.SortFunc(taxCatalogMappings, func(a, b contractcanon.CatalogCodeRule) int {
		return cmp.Compare(len(b.Prefix), len(a.Prefix))
	})

	pr := t.ProcurementCategoryRules
	nonIT := make(map[string]bool, len(pr.NonITPrimaryTitleCats))
	for _, c := range pr.NonITPrimaryTitleCats {
		nonIT[c] = true
	}
	goodsCats := make(map[string]bool, len(pr.GoodsSubjectCats))
	for _, c := range pr.GoodsSubjectCats {
		goodsCats[c] = true
	}
	instAll := make([]string, 0, len(pr.InstitutionalServiceCenters)+len(pr.InstitutionalOrgTails))
	instAll = append(instAll, pr.InstitutionalServiceCenters...)
	instAll = append(instAll, pr.InstitutionalOrgTails...)

	actionCombos := make([]string, 0, len(pr.PureEngActionPrefixes)*len(pr.PureEngActionSuffixes))
	for _, p := range pr.PureEngActionPrefixes {
		for _, s := range pr.PureEngActionSuffixes {
			actionCombos = append(actionCombos, strings.ToLower(p+s))
		}
	}
	maintCombos := make([]string, 0, len(pr.PureEngMaintPrefixes)*len(pr.PureEngMaintSuffixes))
	for _, p := range pr.PureEngMaintPrefixes {
		for _, s := range pr.PureEngMaintSuffixes {
			maintCombos = append(maintCombos, strings.ToLower(p+s))
		}
	}
	bareTails := make([]compiledBareTail, 0, len(pr.PureEngBarePrefixTails))
	for _, entry := range pr.PureEngBarePrefixTails {
		if entry.Stem != "" {
			bareTails = append(bareTails, compiledBareTail{stem: entry.Stem, suffixes: append([]string(nil), entry.Suffixes...)})
		}
	}
	taxPCat = compiledPCatRules{
		nonITPrimaryTitleCats:       nonIT,
		itWorksAllowTerms:           append([]string(nil), pr.ITWorksAllowTerms...),
		itExplicitSoftHWTerms:       append([]string(nil), pr.ITExplicitSoftHWTerms...),
		itCivilHardTerms:            append([]string(nil), pr.ITCivilHardTerms...),
		civilEPCScopeTerms:          append([]string(nil), pr.CivilEPCScopeTerms...),
		civilEPCRoleTerms:           append([]string(nil), pr.CivilEPCRoleTerms...),
		civilRelocateOrgTerms:       append([]string(nil), pr.CivilRelocateOrgTerms...),
		civilRelocateActionTerms:    append([]string(nil), pr.CivilRelocateActionTerms...),
		agencySuffixRoles:           sortByRuneLenDesc(pr.AgencySuffixRoles),
		portalTitlePrefixes:         append([]string(nil), pr.PortalTitlePrefixes...),
		institutionalStripTerms:     sortByRuneLenDesc(instAll),
		constructionAgencySuffixes:  append([]string(nil), pr.ConstructionAgencySuffixes...),
		goodsSubjectCats:            goodsCats,
		pureEngServiceTermsLow:      toLowerSlice(pr.PureEngServiceTerms),
		pureEngActionCombosLow:      actionCombos,
		pureEngMaintCombosLow:       maintCombos,
		pureEngDesignPrefixes:       append([]string(nil), pr.PureEngDesignPrefixes...),
		pureEngBarePrefixTails:      bareTails,
		pureEngSewagePrefixes:       append([]string(nil), pr.PureEngSewagePrefixes...),
		pureEngSewageSuffixes:       append([]string(nil), pr.PureEngSewageSuffixes...),
		worksConstructionExempt:     append([]string(nil), pr.WorksConstructionExemptTerms...),
		epcTailAnchors:              append([]string(nil), pr.EPCTailAnchors...),
		epcTailServiceTerms:         append([]string(nil), pr.EPCTailServiceTerms...),
		epcTailDisqualifyTerms:      append([]string(nil), pr.EPCTailDisqualifyTerms...),
		jointWorksSupTerms:          append([]string(nil), pr.JointWorksSupTerms...),
		pureMaterialGoodsTerms:      sortByRuneLenDesc(pr.PureMaterialGoodsTerms),
		materialPurchaseActionTerms: append([]string(nil), pr.MaterialPurchaseActionTerms...),
		worksMaterialExemptTerms:    append([]string(nil), pr.WorksMaterialExemptTerms...),
		epcMaterialGoodsTerms:       sortByRuneLenDesc(pr.EPCMaterialGoodsTerms),
		epcMaterialVerbPrefixes:     sortByRuneLenDesc(pr.EPCMaterialVerbPrefixes),
		epcMaterialDisqualifyTails:  append([]string(nil), pr.EPCMaterialDisqualifyTails...),
		civilWorksSafeguardTerms:    append([]string(nil), pr.CivilWorksSafeguardTerms...),
		worksInferTerms:             append([]string(nil), pr.WorksInferTerms...),
		worksInferConstructTargets:  append([]string(nil), pr.WorksInferConstructTargets...),
		worksInferRepairTargets:     append([]string(nil), pr.WorksInferRepairTargets...),
		explicitGoodsPurchaseTerms:  append([]string(nil), pr.ExplicitGoodsPurchaseTerms...),
		packagedSoftwareLow:         toLowerSlice(pr.PackagedSoftwareGoodsTerms),
		customSoftwareDevLow:        toLowerSlice(pr.CustomSoftwareDevTerms),
		servicesInferLow:            toLowerSlice(pr.ServicesInferTerms),
		goodsInferLow:               toLowerSlice(pr.GoodsInferTerms),
		goodsExcludeTerms:           append([]string(nil), pr.GoodsExcludeTerms...),
		serviceBudgetCues:           append([]string(nil), pr.RawLabelCues.ServiceBudgetCues...),
	}
	tsd := t.TradingSystemDerivation
	soeMap := make(map[string]bool, len(tsd.SOESourceIDs))
	for _, s := range tsd.SOESourceIDs {
		if t := strings.ToLower(strings.TrimSpace(s)); t != "" {
			soeMap[t] = true
		}
	}
	gpMethMap := make(map[string]bool, len(tsd.GPMethods))
	for _, s := range tsd.GPMethods {
		if t := strings.ToLower(strings.TrimSpace(s)); t != "" {
			gpMethMap[t] = true
		}
	}
	gpPrefs := make([]string, 0, len(tsd.GPProjectCodePrefixes))
	for _, s := range tsd.GPProjectCodePrefixes {
		if t := strings.ToUpper(strings.TrimSpace(s)); t != "" {
			gpPrefs = append(gpPrefs, t)
		}
	}
	taxTSRules = compiledTradingSystemRules{
		gpSourceSubstrings:             toLowerSlice(tsd.GPSourceSubstrings),
		constructionSourceSubstrings:   toLowerSlice(tsd.ConstructionSourceSubstrings),
		soeSourceIDs:                   soeMap,
		publicResourceSourceSubstrings: toLowerSlice(tsd.PublicResourceSourceSubstrings),
		gpProjectCodePrefixes:          gpPrefs,
		gpMethods:                      gpMethMap,
		gpTitleCues:                    append([]string(nil), tsd.GPTitleCues...),
		soeBuyerCues:                   append([]string(nil), tsd.SOEBuyerCues...),
		constructionTitleCuesLow:       toLowerSlice(tsd.ConstructionTitleCues),
	}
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

func SubjectCategoryCodeLabel(code string) string {
	ensureInit()
	return taxSubjectLabels[strings.TrimSpace(code)]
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

var (
	heritageNonMedicalCues     = []string{"博物馆", "博物院", "文物", "考古", "石窟", "遗址", "古籍", "非遗"}
	explicitMedicalSubjectCues = []string{"医用", "医疗", "临床", "医院", "病床", "诊所", "体检", "卫生院"}
)

func containsAnySubstr(s string, subs []string) bool {
	for _, sub := range subs {
		if strings.Contains(s, sub) {
			return true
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
	if containsAnySubstr(title, heritageNonMedicalCues) && !containsAnySubstr(title, explicitMedicalSubjectCues) {
		return true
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

var propertyServiceExplicitCues = []string{
	"物业管理",
	"物业服务",
	"物业综合服务",
	"保洁服务",
	"环卫保洁",
	"垃圾清运",
	"绿化保洁",
	"园区物业",
}

// IsBlockedPropertyServiceTitle detects titles disqualified from property_service (e.g. cybersec/infosec).
func IsBlockedPropertyServiceTitle(title string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	spec, ok := taxSpecByCode["property_service"]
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
	if containsAnyCanonSubstr(title, propertyServiceExplicitCues) {
		return false
	}
	if spec.negOverride != nil && spec.negOverride.MatchString(title) {
		return false
	}
	return true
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

func hasPairWithin(text string, anchors, follows []string, maxGapRunes int) bool {
	if text == "" {
		return false
	}
	for _, a := range anchors {
		pos := 0
		for {
			idx := strings.Index(text[pos:], a)
			if idx < 0 {
				break
			}
			absEnd := pos + idx + len(a)
			after := sliceRunes(text[absEnd:], 0, maxGapRunes+20)
			if nl := strings.IndexByte(after, '\n'); nl >= 0 {
				after = after[:nl]
			}
			for _, f := range follows {
				if fIdx := strings.Index(after, f); fIdx >= 0 && utf8.RuneCountInString(after[:fIdx]) <= maxGapRunes {
					return true
				}
			}
			pos = absEnd
		}
	}
	return false
}

func matchesCivilEPCNonIT(text string) bool {
	return hasPairWithin(text, taxPCat.civilEPCScopeTerms, taxPCat.civilEPCRoleTerms, 48) ||
		hasPairWithin(text, taxPCat.civilRelocateOrgTerms, taxPCat.civilRelocateActionTerms, 12)
}

func stripInstitutionalSuffixes(text string) string {
	out := text
	for _, term := range taxPCat.institutionalStripTerms {
		if strings.Contains(out, term) {
			out = strings.ReplaceAll(out, term, "")
		}
	}
	return out
}

func cleanWorkTitleCore(tCore string) string {
	w := strings.ReplaceAll(tCore, "检验检测设备", "设备")
	w = strings.ReplaceAll(w, "检验检测仪器", "仪器")
	w = stripInstitutionalSuffixes(w)
	if w == "" {
		return tCore
	}
	return w
}

// StripAgencyAboutPrefix removes portal AI prefixes and a leading procurement-agency '...有限公司关于' prefix without erasing the core title.
func StripAgencyAboutPrefix(title string) string {
	ensureInit()
	t := strings.TrimSpace(title)
	if t == "" {
		return ""
	}
	changed := true
	for changed && t != "" {
		changed = false
		for _, pref := range taxPCat.portalTitlePrefixes {
			if strings.HasPrefix(t, pref) {
				t = strings.TrimSpace(strings.TrimPrefix(t, pref))
				changed = true
				break
			}
		}
	}
	pos := 0
	for {
		idx := strings.Index(t[pos:], "关于")
		if idx < 0 {
			break
		}
		sepPos := pos + idx
		left := t[:sepPos]
		runeSep := utf8.RuneCountInString(left)
		pos = sepPos + len("关于")
		if runeSep < 4 || runeSep > 110 {
			continue
		}
		if strings.ContainsAny(left, "。；;\n") {
			continue
		}
		companyPart := left
		if strings.HasSuffix(left, "委托") {
			eIdx := strings.LastIndex(left, "受")
			if eIdx <= 0 || strings.Contains(left[eIdx:], "，") || strings.Contains(left[eIdx:], ",") {
				continue
			}
			mid := left[eIdx+len("受") : len(left)-len("委托")]
			midRunes := utf8.RuneCountInString(mid)
			if midRunes < 1 || midRunes > 30 {
				continue
			}
			companyPart = left[:eIdx]
		}
		if strings.ContainsAny(companyPart, "，,") {
			continue
		}
		if strings.HasSuffix(companyPart, ")") || strings.HasSuffix(companyPart, "）") {
			openIdx := max(strings.LastIndex(companyPart, "（"), strings.LastIndex(companyPart, "("))
			if openIdx <= 0 {
				continue
			}
			closeLen := len("）")
			if strings.HasSuffix(companyPart, ")") {
				closeLen = 1
			}
			openLen := 1
			if companyPart[openIdx] != '(' {
				openLen = len("（")
			}
			innerRunes := utf8.RuneCountInString(companyPart[openIdx+openLen : len(companyPart)-closeLen])
			if innerRunes < 1 || innerRunes > 12 {
				continue
			}
			companyPart = companyPart[:openIdx]
		}
		if !strings.HasSuffix(companyPart, "公司") {
			continue
		}
		stem := strings.TrimSuffix(companyPart, "公司")
		stem = strings.TrimSuffix(stem, "责任")
		stem = strings.TrimSuffix(stem, "有限")
		matchedRole := ""
		for _, role := range taxPCat.agencySuffixRoles {
			if strings.HasSuffix(stem, role) {
				matchedRole = role
				break
			}
		}
		if matchedRole == "" {
			continue
		}
		orgHeadRunes := utf8.RuneCountInString(strings.TrimSuffix(stem, matchedRole))
		if orgHeadRunes >= 2 && orgHeadRunes <= 48 {
			if rest := strings.TrimSpace(t[sepPos+len("关于"):]); rest != "" {
				return rest
			}
			return t
		}
	}
	return t
}

var (
	buyerAboutInstSuffixes = []string{
		"局", "厅", "委", "委员会", "院", "研究院", "检验院", "医院", "中心", "总站", "监督站",
		"站", "办", "办公室", "所", "研究所", "学校", "大学", "学院", "馆", "公司", "集团",
		"银行", "联合会", "协会", "政府", "镇", "街道", "支队", "大队",
	}
	nonSubjectBuyerPrefixRe = regexp.MustCompile(`^.{2,24}?(?:医疗器械检验(?:研究)?院|食品药品检验(?:研究)?院|药品检验(?:研究)?院|建设工程[\p{Han}]{0,12}(?:总站|监督站|管理站|中心|局))`)
	nonSubjectITAdminCueRe  = regexp.MustCompile(`(?:院务|政务|应用|软件|系统|国产适配|信创|办公软件|网上超市|电子卖场|信息化|网站|物业|保洁|保安|食堂|餐饮|法律|审计|档案)`)
	nonSubjectDomainGuardRe = regexp.MustCompile(`(?:医疗器械|检测试剂|检验设备|施工|工程总承包)`)
	hostProjectMaterialRe    = regexp.MustCompile(`^.{6,80}?(?:工程|项目)(?:[（(][^）)]{1,24}[）)])?(?:施工|总承包|EPC)(?:第?[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十]+(?:标段?|包)(?:[、，,及与和\s]*第?[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十]+(?:标段?|包))*|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十、，,\s]*(?:标段?|包))(.{4,40}?(?:采购|招标|供应|供货)(?:[（(][^）)]{1,24}[）)])?(?:项目)?(?:(?:公开|邀请|竞争性)?(?:招标|采购|磋商|谈判|询价|询比|中标|成交|候选人|结果|更正|变更|澄清|终止|废标|流标|合同)(?:结果)?(?:公告|公示|通知书|信息)?)?)$`)
	portalTailTagRe          = regexp.MustCompile(`(?:\s*(?:【(?:电子标|网上招标|全流程电子标)】|\[(?:电子标|网上招标|全流程电子标)\]))+$`)
	echoTailSplitRe          = regexp.MustCompile(`(?:\s*(?:--+|—+|–+|-)\s*)([^\-—–]{8,})$`)
	hostWorksSubcontractCues = []string{"劳务分包", "专业分包", "工程分包"}
	emallGoodsCues           = []string{"网上超市", "电子卖场"}
)

// StripBuyerOrAgencyAboutPrefix strips agency prefix plus generic '<BuyerInstitution>关于<Subject>' prefixes for subject/category classification.
func StripBuyerOrAgencyAboutPrefix(title string) string {
	ensureInit()
	t := StripAgencyAboutPrefix(title)
	if t == "" {
		return ""
	}
	pos := 0
	for {
		idx := strings.Index(t[pos:], "关于")
		if idx < 0 {
			break
		}
		sepPos := pos + idx
		left := t[:sepPos]
		runeSep := utf8.RuneCountInString(left)
		pos = sepPos + len("关于")
		if runeSep < 4 || runeSep > 48 {
			continue
		}
		if strings.ContainsAny(left, "。；;\n，,") {
			continue
		}
		if strings.HasSuffix(left, ")") || strings.HasSuffix(left, "）") {
			openIdx := max(strings.LastIndex(left, "（"), strings.LastIndex(left, "("))
			if openIdx > 0 {
				closeLen := len("）")
				if strings.HasSuffix(left, ")") {
					closeLen = 1
				}
				openLen := 1
				if left[openIdx] != '(' {
					openLen = len("（")
				}
				innerRunes := utf8.RuneCountInString(left[openIdx+openLen : len(left)-closeLen])
				if innerRunes >= 1 && innerRunes <= 12 {
					left = left[:openIdx]
				}
			}
		}
		isInst := false
		for _, suf := range buyerAboutInstSuffixes {
			if strings.HasSuffix(left, suf) {
				isInst = true
				break
			}
		}
		if !isInst {
			continue
		}
		rest := strings.TrimSpace(t[sepPos+len("关于"):])
		if utf8.RuneCountInString(rest) >= 6 {
			return rest
		}
	}
	return t
}

func maskNonSubjectBuyerPrefix(text string) string {
	loc := nonSubjectBuyerPrefixRe.FindStringIndex(text)
	if loc == nil {
		return text
	}
	after := strings.TrimSpace(text[loc[1]:])
	if utf8.RuneCountInString(after) >= 6 &&
		nonSubjectITAdminCueRe.MatchString(after) &&
		!nonSubjectDomainGuardRe.MatchString(after) {
		return after
	}
	return text
}

func stripPortalEchoTail(title string) string {
	t := strings.TrimSpace(portalTailTagRe.ReplaceAllString(strings.TrimSpace(title), ""))
	for range 2 {
		loc := echoTailSplitRe.FindStringSubmatchIndex(t)
		if len(loc) < 4 {
			break
		}
		tail := strings.TrimSpace(t[loc[2]:loc[3]])
		prefixPart := strings.TrimSpace(t[:loc[0]])
		if utf8.RuneCountInString(tail) >= 8 && len(prefixPart) > len(tail) && strings.HasPrefix(prefixPart, tail) {
			t = prefixPart
			continue
		}
		break
	}
	return t
}

func extractCoreSubjectTitleWithMeta(title string) (string, bool) {
	t := stripPortalEchoTail(title)
	if t == "" {
		return "", false
	}
	if m := hostProjectMaterialRe.FindStringSubmatch(t); len(m) == 2 {
		if trimmed := strings.TrimSpace(m[1]); trimmed != "" {
			return trimmed, true
		}
	}
	return t, false
}

func extractCoreSubjectTitle(title string) string {
	core, _ := extractCoreSubjectTitleWithMeta(title)
	return core
}

func classificationSubjectTitleWithMeta(title string) (buyerStripped, masked, core string, hostIsolated bool) {
	buyerStripped = StripBuyerOrAgencyAboutPrefix(title)
	if buyerStripped == "" {
		return "", "", "", false
	}
	masked = maskNonSubjectBuyerPrefix(buyerStripped)
	core, hostIsolated = extractCoreSubjectTitleWithMeta(masked)
	return buyerStripped, masked, core, hostIsolated
}

// CleanWorkTitle returns the prefix-stripped core title and the institutional-suffix-cleaned working title.
func CleanWorkTitle(title string) (string, string) {
	ensureInit()
	strippedCore := StripAgencyAboutPrefix(title)
	return strippedCore, cleanWorkTitleCore(strippedCore)
}

func isAllowedSecurityCategory(title, stripped, procCat string) bool {
	if isSpecBlockedTitle("security_weak_current", title, "") {
		return false
	}
	spec, hasSpec := taxSpecByCode["security_weak_current"]
	if procCat == "works" {
		if matchesCivilEPCNonIT(stripped) {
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
		if matchesCivilEPCNonIT(stripped) {
			if !(containsAnyCanonSubstr(stripped, taxPCat.itExplicitSoftHWTerms) && !containsAnyCanonSubstr(stripped, taxPCat.itCivilHardTerms)) {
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
		return containsAnyCanonSubstr(masked, taxPCat.itWorksAllowTerms)
	}
	if matchesCivilEPCNonIT(stripped) && !containsAnyCanonSubstr(stripped, taxPCat.itExplicitSoftHWTerms) {
		return false
	}
	if !hasSpec || !matchesPositiveSubject(spec, stripped) {
		if (hasMedicalSpecMaskCue(stripped) || hasMedicalSpecMaskCue(title)) && (IsBlockedMedicalTitle(title, "") || IsBlockedMedicalTitle(stripped, "")) {
			return false
		}
		if stripped != "" {
			for _, sc := range survivingOther {
				if taxPCat.nonITPrimaryTitleCats[sc] {
					return false
				}
			}
			if *titleCats == nil {
				*titleCats = ClassifyTitleSubjectCategories(stripped)
			}
			for _, tc := range *titleCats {
				if taxPCat.nonITPrimaryTitleCats[tc] {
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
	buyerStripped, masked, stripped, _ := classificationSubjectTitleWithMeta(title)
	rawTrimmed := strings.TrimSpace(title)
	strippedPrefix := ""
	if buyerStripped != "" && len(rawTrimmed) > len(buyerStripped) && strings.HasSuffix(rawTrimmed, buyerStripped) {
		strippedPrefix = rawTrimmed[:len(rawTrimmed)-len(buyerStripped)]
	}
	strippedWork := cleanWorkTitleCore(stripped)
	switch code {
	case "consulting_design":
		if procCat == "works" {
			return false
		}
		if strippedWork != rawTrimmed && !MatchesPositiveSubject("consulting_design", strippedWork) {
			return false
		}
	case "construction_engineering":
		if IsPureAncillaryTitle(stripped) || IsEPCMaterialGoodsTitle(stripped) {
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
		if (masked != buyerStripped || (strippedPrefix != "" && MatchesPositiveSubject("medical_equipment", strippedPrefix))) &&
			!MatchesPositiveSubject("medical_equipment", masked) {
			return false
		}
	case "medical_consumables":
		if IsBlockedMedicalConsumablesTitle(title, "") || procCat == "works" {
			return false
		}
		if procCat == "services" && !taxMedicalConsumablesServicesAllowRe.MatchString(title) {
			return false
		}
	case "office_supplies":
		if IsBlockedOfficeSuppliesTitle(title) || procCat == "works" {
			return false
		}
	case "property_service":
		if IsBlockedPropertyServiceTitle(masked) || procCat == "works" {
			return false
		}
	case "building_materials", "food_catering":
		if procCat == "works" {
			return false
		}
	}
	return true
}

var (
	taxMedicalConsumablesServicesAllowRe = regexp.MustCompile(`体外诊断|检[测验]试剂|医用试剂|医用耗材|血液透析`)
	epcMaterialResultTails               = []string{"中标结果", "中标候选人", "中标公告", "中标公示", "成交结果", "成交公告", "结果公告", "结果公示"}
)

// FilterBlockedCategories filters out blocked categories using title guards.
func FilterBlockedCategories(categories []string, title string) []string {
	return FilterBlockedCategoriesWithProcCat(categories, title, "")
}

// FilterBlockedCategoriesWithProcCat filters out blocked categories using two-pass title guards and normalized procurement_category.
func FilterBlockedCategoriesWithProcCat(categories []string, title, procCat string) []string {
	ensureInit()
	buyerStripped, masked, stripped, hostIsolated := classificationSubjectTitleWithMeta(title)
	hostIsolatedNonWorks := hostIsolated && !containsAnyCanonSubstr(stripped, hostWorksSubcontractCues)
	strippedWork := cleanWorkTitleCore(stripped)
	rawTrimmed := strings.TrimSpace(title)
	strippedPrefix := ""
	if buyerStripped != "" && len(rawTrimmed) > len(buyerStripped) && strings.HasSuffix(rawTrimmed, buyerStripped) {
		strippedPrefix = rawTrimmed[:len(rawTrimmed)-len(buyerStripped)]
	}
	// Pass 1: filter non-IT categories first so Pass 2 sees surviving primary non-IT categories.
	var pass1 []string
	var survivingOther []string
	hasIT := false
	for _, c := range categories {
		switch c {
		case "consulting_design":
			if procCat == "works" {
				continue
			}
			if strippedWork != rawTrimmed && !MatchesPositiveSubject("consulting_design", strippedWork) {
				continue
			}
		case "construction_engineering":
			if IsPureAncillaryTitle(stripped) || IsEPCMaterialGoodsTitle(stripped) || hostIsolatedNonWorks {
				continue
			}
		case "water_conservancy_agriculture", "municipal_infrastructure":
			if spec, ok := taxSpecByCode[c]; ok && hasRegexMatch(spec.uncondNegRes, title) {
				continue
			}
			if hostIsolatedNonWorks && !MatchesPositiveSubject(c, stripped) {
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
			if (masked != buyerStripped || (strippedPrefix != "" && MatchesPositiveSubject("medical_equipment", strippedPrefix))) &&
				!MatchesPositiveSubject("medical_equipment", masked) {
				continue
			}
		case "medical_consumables":
			if IsBlockedMedicalConsumablesTitle(title, "") || procCat == "works" {
				continue
			}
			if procCat == "services" && !taxMedicalConsumablesServicesAllowRe.MatchString(title) {
				continue
			}
		case "office_supplies":
			if IsBlockedOfficeSuppliesTitle(title) || procCat == "works" {
				continue
			}
		case "property_service":
			if IsBlockedPropertyServiceTitle(masked) || procCat == "works" {
				continue
			}
		case "building_materials", "food_catering":
			if procCat == "works" {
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
	// Pass 2: capital-equipment precedence over accessory/catalog consumables bleed when title explicitly
	// signals medical_equipment without naming medical_consumables.
	hasMedEq := false
	hasMedCon := false
	for _, c := range pass1 {
		if c == "medical_equipment" {
			hasMedEq = true
		} else if c == "medical_consumables" {
			hasMedCon = true
		}
	}
	if hasMedEq && hasMedCon && !IsBlockedMedicalTitle(title, "") &&
		MatchesPositiveSubject("medical_equipment", masked) &&
		!MatchesPositiveSubject("medical_consumables", masked) {
		filtered := make([]string, 0, len(pass1)-1)
		surv := make([]string, 0, len(survivingOther))
		for _, c := range pass1 {
			if c != "medical_consumables" {
				filtered = append(filtered, c)
				if c != "it_software" {
					surv = append(surv, c)
				}
			}
		}
		pass1 = filtered
		survivingOther = surv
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
	_, _, text, _ := classificationSubjectTitleWithMeta(title)
	if text == "" {
		return nil
	}
	tWork := cleanWorkTitleCore(text)
	var codes []string
	for _, spec := range taxSubjectSpecs {
		target := text
		if spec.code == "consulting_design" {
			target = tWork
		}
		if !matchesPositiveSubject(spec, target) {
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
		if spec.code == "property_service" && IsBlockedPropertyServiceTitle(text) {
			continue
		}
		if spec.code == "water_conservancy_agriculture" && hasRegexMatch(spec.uncondNegRes, text) {
			continue
		}
		if spec.code == "construction_engineering" && (IsPureAncillaryTitle(tWork) || IsEPCMaterialGoodsTitle(tWork)) {
			continue
		}
		codes = append(codes, spec.code)
		if len(codes) >= 3 {
			break
		}
	}
	return codes
}

// ReconcileNoticeCategories merges filtered persisted categories with title-derived canonical categories.
func ReconcileNoticeCategories(rawCats []string, title, procCat, maskedTitle string, maxCats int) []string {
	merged := FilterBlockedCategoriesWithProcCat(rawCats, title, procCat)
	seen := make(map[string]struct{}, len(merged)+3)
	for _, c := range merged {
		seen[c] = struct{}{}
	}
	subjTitle := title
	if maskedTitle != "" {
		subjTitle = maskedTitle
	}
	if len(merged) == 0 {
		for _, tc := range ClassifyTitleSubjectCategories(subjTitle) {
			if _, ok := seen[tc]; !ok {
				merged = append(merged, tc)
				seen[tc] = struct{}{}
			}
		}
	} else {
		for _, tc := range ClassifyTitleSubjectCategories(subjTitle) {
			if (tc == "it_software" || tc == "security_weak_current") {
				if _, ok := seen[tc]; !ok {
					merged = append(merged, tc)
					seen[tc] = struct{}{}
				}
			}
		}
	}
	out := FilterBlockedCategoriesWithProcCat(merged, title, procCat)
	if maxCats > 0 && len(out) > maxCats {
		out = out[:maxCats]
	}
	return out
}

func hasRegexMatch(res []*regexp.Regexp, s string) bool {
	for _, r := range res {
		if r.MatchString(s) {
			return true
		}
	}
	return false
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
			haySWFallback := strings.ReplaceAll(hayRaw, "软件无线电", "")
			if (matched && !hasDevCue) || (spec.GoodsSoftwareFallback && procurementCategory == "goods" && strings.Contains(haySWFallback, "软件") && !hasDevCue) {
				tags = append(tags, spec.Tag)
			}
		} else if matched {
			tags = append(tags, spec.Tag)
		}
	}
	return tags
}

func hasDesignAndConstructionJoint(text string) bool {
	for _, sep := range []string{"及", "、", "与", "+"} {
		pat := "设计" + sep + "施工"
		pos := 0
		for {
			idx := strings.Index(text[pos:], pat)
			if idx < 0 {
				break
			}
			nxt := pos + idx + len(pat)
			if nxt >= len(text) || !strings.HasPrefix(text[nxt:], "图") {
				return true
			}
			pos = nxt
		}
	}
	return false
}

func hasWorksConstructionExempt(text string) bool {
	return containsAnyCanonSubstr(text, taxPCat.worksConstructionExempt) || hasDesignAndConstructionJoint(text)
}

func hasEPCTailService(text string) bool {
	if containsAnyCanonSubstr(text, taxPCat.jointWorksSupTerms) {
		return false
	}
	for _, anchor := range taxPCat.epcTailAnchors {
		pos := 0
		for {
			idx := strings.Index(text[pos:], anchor)
			if idx < 0 {
				break
			}
			absEnd := pos + idx + len(anchor)
			tail := sliceRunes(text[absEnd:], 0, 80)
			if stop := strings.Index(tail, "。"); stop >= 0 {
				tail = tail[:stop]
			}
			for _, svc := range taxPCat.epcTailServiceTerms {
				sPos := 0
				for {
					sIdx := strings.Index(tail[sPos:], svc)
					if sIdx < 0 {
						break
					}
					if utf8.RuneCountInString(tail[:sPos+sIdx]) <= 64 {
						after := tail[sPos+sIdx+len(svc):]
						disq := false
						for _, d := range taxPCat.epcTailDisqualifyTerms {
							if strings.HasPrefix(after, d) {
								disq = true
								break
							}
						}
						if !disq {
							return true
						}
					}
					sPos += sIdx + len(svc)
				}
			}
			pos = absEnd
		}
	}
	return false
}

func hasPureEngServiceTitle(text string) bool {
	if text == "" {
		return false
	}
	low := strings.ToLower(text)
	if containsAnyCanonSubstr(low, taxPCat.pureEngServiceTermsLow) ||
		containsAnyCanonSubstr(low, taxPCat.pureEngActionCombosLow) ||
		containsAnyCanonSubstr(low, taxPCat.pureEngMaintCombosLow) {
		return true
	}
	if hasPairWithin(text, taxPCat.pureEngSewagePrefixes, taxPCat.pureEngSewageSuffixes, 8) {
		return true
	}
	for _, pref := range taxPCat.pureEngDesignPrefixes {
		if strings.Contains(text, pref+"设计") {
			return true
		}
	}
	if strings.Contains(text, "设计") {
		if strings.Contains(text, "（设计）") || strings.Contains(text, "(设计)") {
			return true
		}
		designFollows := []string{"招标", "采购", "中标", "成交", "结果", "候选人", "合同", "比选", "竞争性", "公开", "邀请", "询价", "服务", "标段", "标包"}
		designDirect := []string{"招标", "采购", "标段", "标包", "项目", "合同"}
		pos := 0
		for {
			idx := strings.Index(text[pos:], "设计")
			if idx < 0 {
				break
			}
			absIdx := pos + idx
			after := text[absIdx+len("设计"):]
			for _, d := range designDirect {
				if strings.HasPrefix(after, d) {
					return true
				}
			}
			before := strings.TrimRight(text[:absIdx], " \t\n\r")
			inOpenParen := strings.HasSuffix(before, "(") || strings.HasSuffix(before, "（")
			before = strings.TrimSuffix(before, "）")
			before = strings.TrimSuffix(before, ")")
			before = strings.TrimSuffix(before, "（")
			before = strings.TrimSuffix(before, "(")
			for _, bHead := range []string{"工程", "项目", "标段", "一期", "二期", "三期"} {
				if strings.HasSuffix(before, bHead) {
					if inOpenParen {
						closeRel := -1
						for _, parenChar := range []string{")", "）"} {
							if c := strings.Index(after, parenChar); c >= 0 && (closeRel < 0 || c < closeRel) {
								closeRel = c
							}
						}
						if closeRel >= 0 && utf8.RuneCountInString(after[:closeRel]) <= 12 && !hasWorksConstructionExempt(after[:closeRel]) {
							return true
						}
					} else {
						if after == "" || strings.HasPrefix(after, "/") || strings.HasPrefix(after, "／") ||
							strings.HasPrefix(after, "、") || strings.HasPrefix(after, "，") || strings.HasPrefix(after, ",") ||
							strings.HasPrefix(after, " ") || strings.HasPrefix(after, "\t") ||
							strings.HasPrefix(after, "（") || strings.HasPrefix(after, "(") {
							return true
						}
						for _, flw := range designFollows {
							if strings.HasPrefix(after, flw) {
								return true
							}
						}
					}
				}
			}
			pos = absIdx + len("设计")
		}
	}
	for _, bt := range taxPCat.pureEngBarePrefixTails {
		pos := 0
		for {
			idx := strings.Index(text[pos:], bt.stem)
			if idx < 0 {
				break
			}
			after := text[pos+idx+len(bt.stem):]
			if (bt.stem == "勘察" || bt.stem == "化粪池") && after == "" {
				return true
			}
			for _, suf := range bt.suffixes {
				if strings.HasPrefix(after, suf) {
					return true
				}
			}
			pos += idx + len(bt.stem)
		}
	}
	return false
}

func hasLeadingParenSpec(s string) bool {
	trimmed := strings.TrimSpace(s)
	if !strings.HasPrefix(trimmed, "（") && !strings.HasPrefix(trimmed, "(") {
		return false
	}
	return trimLeadingParenSpec(trimmed) != trimmed
}

func trimLeadingParenSpec(s string) string {
	trimmed := strings.TrimSpace(s)
	var closeCh rune
	var startLen int
	if strings.HasPrefix(trimmed, "（") {
		closeCh = '）'
		startLen = len("（")
	} else if strings.HasPrefix(trimmed, "(") {
		closeCh = ')'
		startLen = 1
	} else {
		return s
	}
	rest := trimmed[startLen:]
	endIdx := strings.IndexRune(rest, closeCh)
	if endIdx < 0 || utf8.RuneCountInString(rest[:endIdx]) > 20 || strings.ContainsRune(rest[:endIdx], '\n') {
		return s
	}
	return strings.TrimSpace(rest[endIdx+utf8.RuneLen(closeCh):])
}

// IsEPCMaterialGoodsTitle reports whether title describes material/equipment procurement under a construction/EPC envelope.
func IsEPCMaterialGoodsTitle(title string) bool {
	ensureInit()
	tCore, tWork := CleanWorkTitle(title)
	if tCore == "" {
		return false
	}
	if hasPairWithin(tWork, []string{"含"}, []string{"设备", "材料", "物资"}, 8) {
		return false
	}
	for _, mat := range taxPCat.epcMaterialGoodsTerms {
		pos := 0
		for {
			idx := strings.Index(tWork[pos:], mat)
			if idx < 0 {
				break
			}
			absStart := pos + idx
			absEnd := absStart + len(mat)
			if mat == "物资" || mat == "材料" {
				prefix := tWork[:absStart]
				if r := []rune(prefix); len(r) > 12 {
					prefix = string(r[len(r)-12:])
				}
				if containsAnyCanonSubstr(prefix, []string{"施工总承包", "工程总承包", "总承包", "EPC", "EPCO"}) {
					pos = absEnd
					continue
				}
			}
			after := sliceRunes(tWork[absEnd:], 0, 24)
			if nl := strings.IndexByte(after, '\n'); nl >= 0 {
				after = after[:nl]
			}
			afterNoParen := trimLeadingParenSpec(after)
			if (mat == "物资" || mat == "材料") && hasLeadingParenSpec(after) {
				tail := tWork[absEnd:]
				if !containsAnyCanonSubstr(tail, taxPCat.epcMaterialDisqualifyTails) && !containsAnyCanonSubstr(afterNoParen, []string{"施工", "安装", "工程", "维保", "维修"}) {
					return true
				}
			}
			for _, act := range taxPCat.materialPurchaseActionTerms {
				if aIdx := strings.Index(afterNoParen, act); aIdx >= 0 && utf8.RuneCountInString(afterNoParen[:aIdx]) <= 16 {
					tail := tWork[absEnd:]
					if !containsAnyCanonSubstr(tail, taxPCat.epcMaterialDisqualifyTails) {
						return true
					}
				}
			}
			for _, rtail := range epcMaterialResultTails {
				if rIdx := strings.Index(afterNoParen, rtail); rIdx >= 0 && utf8.RuneCountInString(afterNoParen[:rIdx]) <= 4 {
					tail := tWork[absEnd:]
					if !containsAnyCanonSubstr(tail, taxPCat.epcMaterialDisqualifyTails) && !containsAnyCanonSubstr(afterNoParen[:rIdx], []string{"施工", "安装", "工程", "维保", "维修"}) {
						return true
					}
				}
			}
			pos = absEnd
		}
	}
	for _, verb := range taxPCat.epcMaterialVerbPrefixes {
		pos := 0
		for {
			idx := strings.Index(tWork[pos:], verb)
			if idx < 0 {
				break
			}
			vEnd := pos + idx + len(verb)
			after := tWork[vEnd:]
			if nl := strings.IndexByte(after, '\n'); nl >= 0 {
				after = after[:nl]
			}
			for _, mat := range taxPCat.epcMaterialGoodsTerms {
				if mIdx := strings.Index(after, mat); mIdx >= 0 && utf8.RuneCountInString(after[:mIdx]) <= 8 {
					tail := tWork[vEnd+mIdx+len(mat):]
					if !containsAnyCanonSubstr(tail, taxPCat.epcMaterialDisqualifyTails) {
						return true
					}
				}
			}
			pos = vEnd
		}
	}
	return false
}

func hasPureMaterialGoods(tWork string) bool {
	if !hasPairWithin(tWork, taxPCat.pureMaterialGoodsTerms, []string{"采购", "招标", "供应", "供货"}, 16) {
		return false
	}
	if hasWorksConstructionExempt(tWork) {
		return false
	}
	if containsAnyCanonSubstr(tWork, taxPCat.worksMaterialExemptTerms) {
		return false
	}
	if hasPairWithin(tWork, []string{"含"}, []string{"设备", "材料", "物资"}, 8) {
		return false
	}
	return true
}

var (
	buildingAgencySuffixes     = []string{"有限公司", "有限责任公司", "集团", "公司", "咨询", "监理", "代理", "设计", "学院", "项目管理", "管理", "事务所", "中心"}
	goodsExcStripTerms         = []string{"服务器", "检测试剂", "检测系统", "服务能力提升", "强基工程", "诊疗服务能力", "综合服务能力"}
	goodsAcquireVerbs          = []string{"购置"}
	goodsAcquireTargets        = []string{"设备", "仪器", "物资", "货物", "车辆"}
	servicesFallbackCats       = map[string]bool{"it_software": true, "property_service": true, "financial_legal_admin": true}
	servicesFallbackBlockCues  = []string{"用具", "装备", "器材", "修缮", "工作餐", "蓄电池"}
	worksFallbackBlockCues     = []string{"采购项目", "招标采购", "波纹管", "涂料"}
	civilProjectNonWorksCues   = []string{"信息化", "信息系统", "软件", "平台", "数据", "能力建设", "品牌", "文化", "课程", "学科", "物资", "材料", "设备", "装备", "仪器", "器械", "备件", "耗材", "联合采购"}
)

func matchesWorksInferCore(tWork string) bool {
	if containsAnyCanonSubstr(tWork, taxPCat.worksInferTerms) || hasDesignAndConstructionJoint(tWork) {
		return true
	}
	for _, tgt := range taxPCat.worksInferConstructTargets {
		if strings.Contains(tWork, tgt+"建设") {
			return true
		}
	}
	for _, tgt := range taxPCat.worksInferRepairTargets {
		if strings.Contains(tWork, tgt+"维修") {
			return true
		}
	}
	pos := 0
	for {
		idx := strings.Index(tWork[pos:], "建设工程")
		if idx < 0 {
			break
		}
		after := tWork[pos+idx+len("建设工程"):]
		isAgency := false
		for _, suf := range taxPCat.constructionAgencySuffixes {
			if strings.HasPrefix(after, suf) {
				isAgency = true
				break
			}
		}
		if !isAgency {
			return true
		}
		pos += idx + len("建设工程")
	}
	pos = 0
	for {
		idx := strings.Index(tWork[pos:], "建筑工程")
		if idx < 0 {
			break
		}
		after := tWork[pos+idx+len("建筑工程"):]
		isAgency := false
		for _, suf := range buildingAgencySuffixes {
			if strings.HasPrefix(after, suf) {
				isAgency = true
				break
			}
		}
		if !isAgency {
			return true
		}
		pos += idx + len("建筑工程")
	}
	return false
}

// MatchesWorksInferTitle reports whether a title implies construction works scope.
func MatchesWorksInferTitle(title string) bool {
	ensureInit()
	_, tWork := CleanWorkTitle(title)
	return matchesWorksInferCore(tWork)
}

// IsPureAncillaryTitle reports whether a procurement title represents pure ancillary/consulting/O&M/support services rather than works.
func IsPureAncillaryTitle(title string) bool {
	ensureInit()
	_, _, coreTitle, _ := classificationSubjectTitleWithMeta(title)
	stripped := cleanWorkTitleCore(coreTitle)
	return hasPureEngServiceTitle(stripped) && (!hasWorksConstructionExempt(stripped) || hasEPCTailService(stripped))
}

// IsServiceBudgetTitle mirrors Python is_service_budget_title with works/EPC exemption.
func IsServiceBudgetTitle(title string) bool {
	ensureInit()
	if !containsAnyCanonSubstr(title, taxPCat.serviceBudgetCues) {
		return false
	}
	_, _, coreTitle, _ := classificationSubjectTitleWithMeta(title)
	stripped := cleanWorkTitleCore(coreTitle)
	return !hasWorksConstructionExempt(stripped) || hasEPCTailService(stripped)
}

// NormalizeProcurementCategory normalizes explicit procurement_category and infers unambiguous missing categories symmetrically.
var explicitEPCWorksRe = regexp.MustCompile(`(?i)(?:EPC|EPCO)总承包|设计[-—/、]?施工总承包|设计[-—/、]?采购[-—/、]?施工总承包|工程总承包[（(]?EPC`)

func NormalizeProcurementCategory(rawCat, title string, subjectCats []string) string {
	ensureInit()
	cat := strings.TrimSpace(rawCat)
	_, _, coreTitle, hostIsolated := classificationSubjectTitleWithMeta(title)
	strippedWork := cleanWorkTitleCore(coreTitle)
	pureEngSvc := IsPureAncillaryTitle(title)
	consultingOnlySvc := slices.Contains(subjectCats, "consulting_design") &&
		!containsAnyCanonSubstr(strippedWork, taxPCat.civilWorksSafeguardTerms) &&
		(strippedWork == strings.TrimSpace(title) || MatchesPositiveSubject("consulting_design", strippedWork))
	worksInfer := matchesWorksInferCore(strippedWork)
	tLow := strings.ToLower(coreTitle)
	tWorkLow := strings.ToLower(strippedWork)
	isPackagedSW := containsAnyCanonSubstr(tLow, taxPCat.packagedSoftwareLow) &&
		!containsAnyCanonSubstr(tLow, taxPCat.customSoftwareDevLow) &&
		!worksInfer
	isPureMaterialGoods := hasPureMaterialGoods(strippedWork)
	isEPCMaterialGoods := IsEPCMaterialGoodsTitle(title)
	isEmallGoods := containsAnyCanonSubstr(strippedWork, emallGoodsCues) &&
		!hasWorksConstructionExempt(strippedWork) &&
		!containsAnyCanonSubstr(strippedWork, taxPCat.civilWorksSafeguardTerms)
	isHostWorksSubcontract := hostIsolated && containsAnyCanonSubstr(strippedWork, hostWorksSubcontractCues)
	isHostStrippedSvc := hostIsolated &&
		!isHostWorksSubcontract &&
		(pureEngSvc || containsAnyCanonSubstr(tLow, taxPCat.servicesInferLow))
	isHostStrippedGoods := hostIsolated &&
		!isHostStrippedSvc &&
		!isHostWorksSubcontract &&
		!hasWorksConstructionExempt(strippedWork)
	isExplicitGoodsNoCivil := containsAnyCanonSubstr(strippedWork, taxPCat.explicitGoodsPurchaseTerms) &&
		!hasWorksConstructionExempt(strippedWork) &&
		!containsAnyCanonSubstr(strippedWork, taxPCat.civilWorksSafeguardTerms) &&
		!containsAnyCanonSubstr(tWorkLow, taxPCat.customSoftwareDevLow)

	if cat == "works" && (pureEngSvc || isHostStrippedSvc || (consultingOnlySvc && !isPackagedSW)) {
		return "services"
	}
	if cat == "works" && (isPureMaterialGoods || isExplicitGoodsNoCivil || isEPCMaterialGoods || isPackagedSW || isEmallGoods || isHostStrippedGoods) {
		return "goods"
	}
	if cat == "services" && isPackagedSW && !pureEngSvc {
		return "goods"
	}
	if cat == "goods" && pureEngSvc && !containsAnyCanonSubstr(strippedWork, taxPCat.explicitGoodsPurchaseTerms) {
		return "services"
	}
	titleGoodsLow := strings.ToLower(strings.ReplaceAll(coreTitle, "无服务器", ""))
	if cat == "goods" && !pureEngSvc && !isHostStrippedSvc && !consultingOnlySvc && !isPackagedSW && !isPureMaterialGoods && !isEPCMaterialGoods && !isEmallGoods && !isHostStrippedGoods && worksInfer &&
		!containsAnyCanonSubstr(strippedWork, taxPCat.explicitGoodsPurchaseTerms) &&
		!containsAnyCanonSubstr(titleGoodsLow, taxPCat.goodsInferLow) {
		return "works"
	}
	if cat != "works" && explicitEPCWorksRe.MatchString(strippedWork) &&
		!pureEngSvc && !isEPCMaterialGoods && !isPureMaterialGoods && !isHostStrippedSvc && !isHostStrippedGoods {
		return "works"
	}
	if cat == "goods" || cat == "works" || cat == "services" {
		return cat
	}
	if pureEngSvc || isHostStrippedSvc || (consultingOnlySvc && !isPackagedSW) {
		return "services"
	}
	if isPureMaterialGoods || isExplicitGoodsNoCivil || isEPCMaterialGoods || isEmallGoods || isHostStrippedGoods {
		return "goods"
	}
	if worksInfer {
		return "works"
	}
	if isPackagedSW {
		return "goods"
	}
	cleanedExc := coreTitle
	for _, term := range goodsExcStripTerms {
		cleanedExc = strings.ReplaceAll(cleanedExc, term, "")
	}
	cleanedExc = cleanWorkTitleCore(cleanedExc)
	goodsExcluded := containsAnyCanonSubstr(cleanedExc, taxPCat.goodsExcludeTerms)
	if (containsAnyCanonSubstr(titleGoodsLow, taxPCat.goodsInferLow) ||
		hasPairWithin(coreTitle, goodsAcquireVerbs, goodsAcquireTargets, 10)) && !goodsExcluded {
		return "goods"
	}
	if containsAnyCanonSubstr(tLow, taxPCat.servicesInferLow) {
		return "services"
	}
	for _, sc := range subjectCats {
		if taxPCat.goodsSubjectCats[sc] && !goodsExcluded {
			return "goods"
		}
	}
	if !containsAnyCanonSubstr(coreTitle, servicesFallbackBlockCues) {
		for _, sc := range subjectCats {
			if servicesFallbackCats[sc] {
				return "services"
			}
		}
	}
	if slices.Contains(subjectCats, "construction_engineering") && !containsAnyCanonSubstr(strippedWork, worksFallbackBlockCues) {
		return "works"
	}
	if strings.Contains(strippedWork, "建设项目") && !containsAnyCanonSubstr(strippedWork, civilProjectNonWorksCues) {
		return "works"
	}
	return ""
}

// ClassifyCatalogCode maps an official CGP catalog prefix (e.g. A0201, B02, C16, GC) to (procurementCategory, subjectCategories).
func ClassifyCatalogCode(rawCode string) (string, []string) {
	ensureInit()
	code := strings.ToUpper(strings.TrimSpace(rawCode))
	if code == "" {
		return "", nil
	}
	for _, entry := range taxCatalogMappings {
		if strings.HasPrefix(code, entry.Prefix) {
			return entry.ProcurementCategory, append([]string(nil), entry.SubjectCategories...)
		}
	}
	return "", nil
}

// DeriveTradingSystem deterministically derives trading_system from Canon rules (zero-fabrication).
func DeriveTradingSystem(rawTradingSystem, sourceID, projectCode, method, procurementCategory, title, buyerName string) string {
	ensureInit()
	raw := strings.TrimSpace(rawTradingSystem)
	if raw == "government_procurement" || raw == "construction_bidding" || raw == "soe_procurement" {
		return raw
	}
	sid := strings.ToLower(strings.TrimSpace(sourceID))
	if sid != "" {
		if containsAnyCanonSubstr(sid, taxTSRules.gpSourceSubstrings) {
			return "government_procurement"
		}
		if containsAnyCanonSubstr(sid, taxTSRules.constructionSourceSubstrings) {
			return "construction_bidding"
		}
		if taxTSRules.soeSourceIDs[sid] {
			return "soe_procurement"
		}
	}
	pcode := strings.ToUpper(strings.TrimSpace(projectCode))
	if pcode != "" {
		for _, pref := range taxTSRules.gpProjectCodePrefixes {
			if strings.HasPrefix(pcode, pref) {
				return "government_procurement"
			}
		}
	}
	buyer := strings.TrimSpace(buyerName)
	if buyer != "" && containsAnyCanonSubstr(buyer, taxTSRules.soeBuyerCues) {
		return "soe_procurement"
	}
	meth := strings.ToLower(strings.TrimSpace(method))
	if meth != "" && taxTSRules.gpMethods[meth] {
		return "government_procurement"
	}
	t := strings.TrimSpace(title)
	if t != "" && containsAnyCanonSubstr(t, taxTSRules.gpTitleCues) {
		return "government_procurement"
	}
	if sid == "" || containsAnyCanonSubstr(sid, taxTSRules.publicResourceSourceSubstrings) {
		pcat := strings.ToLower(strings.TrimSpace(procurementCategory))
		tLow := strings.ToLower(t)
		if pcat == "works" || (tLow != "" && containsAnyCanonSubstr(tLow, taxTSRules.constructionTitleCuesLow)) {
			return "construction_bidding"
		}
	}
	return ""
}
