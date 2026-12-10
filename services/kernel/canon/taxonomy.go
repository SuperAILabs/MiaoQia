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
	taxTradingSystems        map[string]string
	taxEvaluationMethods     map[string]string
	taxProjectStages         map[string]string
	taxSubjectAliases        map[string]string
	taxSubjectSpecs          []compiledSubjectSpec
	taxSpecByCode            map[string]compiledSubjectSpec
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

func isITOrSecUncondBlocked(title string) bool {
	if title == "" {
		return false
	}
	for _, code := range []string{"security_weak_current", "it_software"} {
		if spec, ok := taxSpecByCode[code]; ok {
			for _, r := range spec.uncondNegRes {
				if r.MatchString(title) {
					return true
				}
			}
		}
	}
	return false
}

// IsPureGuardNotice detects pure guard/escort/uniform/property or non-IT primary-subject titles.
func IsPureGuardNotice(title, quote string) bool {
	ensureInit()
	if title == "" {
		return false
	}
	if isITOrSecUncondBlocked(title) {
		return true
	}
	spec, ok := taxSpecByCode["security_weak_current"]
	if !ok {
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
	if spec.negOverride != nil {
		if spec.negOverride.MatchString(title) || (quote != "" && spec.negOverride.MatchString(quote)) {
			return false
		}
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

// FilterBlockedCategories filters out blocked categories using title guards.
func FilterBlockedCategories(categories []string, title string) []string {
	ensureInit()
	out := append([]string(nil), categories...)
	if IsPureGuardNotice(title, "") {
		filtered := out[:0]
		for _, c := range out {
			if c != "security_weak_current" && c != "it_software" {
				filtered = append(filtered, c)
			}
		}
		out = filtered
	}
	if IsBlockedMedicalTitle(title, "") {
		filtered := out[:0]
		for _, c := range out {
			if c != "medical_equipment" {
				filtered = append(filtered, c)
			}
		}
		out = filtered
	}
	if IsBlockedOfficeSuppliesTitle(title) {
		filtered := out[:0]
		for _, c := range out {
			if c != "office_supplies" {
				filtered = append(filtered, c)
			}
		}
		out = filtered
	}
	return out
}

// ClassifyTitleSubjectCategories classifies unambiguous procurement titles into up to 3 subject codes.
func ClassifyTitleSubjectCategories(title string) []string {
	ensureInit()
	text := strings.TrimSpace(title)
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
		if (spec.code == "security_weak_current" || spec.code == "it_software") && IsPureGuardNotice(text, "") {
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
