package search

import (
	"slices"
	"strings"
	"unicode/utf8"

	canoncontracts "github.com/superailabs/miaoqia/services/contracts/canon"
	"github.com/superailabs/miaoqia/services/kernel/canon"
)

// BrandRuleSpec defines a canonical brand and its known aliases.
type BrandRuleSpec struct {
	Canonical string
	Aliases   []string
}

var (
	MacroRegionProvinces          = map[string][]string{}
	RegionNameToCode              = map[string]string{}
	CodeToRegionName              = map[string]string{}
	NoticeTypeAliases             = map[string]string{}
	ProcurementCategoryAliases    = map[string]string{}
	SubjectCategoryAliases        = map[string]string{}
	MethodAliases                 = map[string]string{}
	MultiMethodAliases            = map[string][]string{}
	MultiCategoryAliases          = map[string][]string{}
	TradingSystemAliases          = map[string]string{}
	EvaluationMethodAliases       = map[string]string{}
	ProjectStageAliases           = map[string]string{}
	ValidMethodCodes              = map[string]bool{}
	ValidTradingSystemCodes       = map[string]bool{}
	ValidEvaluationMethodCodes    = map[string]bool{}
	NoticeTypeCodeLabels          = map[string]string{}
	ProcurementCategoryCodeLabels = map[string]string{}
	SubjectCategoryCodeLabels     = map[string]string{}
	MethodCodeLabels              = map[string]string{}
	ProjectStageCodeLabels        = map[string]string{}
	CanonicalBrandSpecs           []BrandRuleSpec
	CanonicalBrandAliasMap        = map[string]string{}
)

func copyStringMap(dst, src map[string]string) {
	for k, v := range src {
		dst[k] = v
	}
}

func init() {
	b := canoncontracts.MustLoad()

	for k, v := range b.Regions.MacroRegions {
		MacroRegionProvinces[k] = append([]string(nil), v...)
	}
	copyStringMap(RegionNameToCode, b.Regions.NameToCode)
	copyStringMap(CodeToRegionName, b.Regions.CodeToName)
	for code, name := range CodeToRegionName {
		if code == "000000" || code == "100000" || name == "" {
			continue
		}
		if _, exists := RegionNameToCode[name]; !exists {
			RegionNameToCode[name] = code
		}
	}

	t := b.Taxonomy
	copyStringMap(NoticeTypeAliases, t.NoticeTypes.Aliases)
	copyStringMap(NoticeTypeCodeLabels, t.NoticeTypes.Labels)
	copyStringMap(ProcurementCategoryAliases, t.ProcurementCategories.Aliases)
	copyStringMap(ProcurementCategoryCodeLabels, t.ProcurementCategories.Labels)
	copyStringMap(SubjectCategoryAliases, t.SubjectCategories.Aliases)
	copyStringMap(SubjectCategoryCodeLabels, t.SubjectCategories.Labels)
	copyStringMap(MethodAliases, t.Methods.Aliases)
	copyStringMap(MethodCodeLabels, t.Methods.Labels)
	for code := range t.Methods.Labels {
		ValidMethodCodes[code] = true
	}
	for k, v := range t.MultiMethodAliases {
		MultiMethodAliases[k] = append([]string(nil), v...)
	}
	for k, v := range t.MultiCategoryAliases {
		MultiCategoryAliases[k] = append([]string(nil), v...)
	}
	copyStringMap(TradingSystemAliases, t.TradingSystems.Aliases)
	for code := range t.TradingSystems.Labels {
		ValidTradingSystemCodes[code] = true
	}
	copyStringMap(EvaluationMethodAliases, t.EvaluationMethods.Aliases)
	for code := range t.EvaluationMethods.Labels {
		ValidEvaluationMethodCodes[code] = true
	}
	copyStringMap(ProjectStageAliases, t.ProjectStages.Aliases)
	copyStringMap(ProjectStageCodeLabels, t.ProjectStages.Labels)

	for _, pair := range []struct {
		labels  map[string]string
		aliases map[string]string
	}{
		{NoticeTypeCodeLabels, NoticeTypeAliases},
		{ProcurementCategoryCodeLabels, ProcurementCategoryAliases},
		{SubjectCategoryCodeLabels, SubjectCategoryAliases},
		{MethodCodeLabels, MethodAliases},
		{ProjectStageCodeLabels, ProjectStageAliases},
	} {
		for code, label := range pair.labels {
			if label != "" {
				if _, exists := pair.aliases[label]; !exists {
					pair.aliases[label] = code
				}
			}
		}
	}

	CanonicalBrandSpecs = make([]BrandRuleSpec, 0, len(b.Brands.TierABrands))
	for _, spec := range b.Brands.TierABrands {
		CanonicalBrandSpecs = append(CanonicalBrandSpecs, BrandRuleSpec{
			Canonical: spec.Canonical,
			Aliases:   append([]string(nil), spec.Aliases...),
		})
		canKey := strings.ToLower(strings.Join(strings.Fields(canon.ToHalfwidthASCII(spec.Canonical)), " "))
		if canKey != "" {
			if _, exists := CanonicalBrandAliasMap[canKey]; !exists {
				CanonicalBrandAliasMap[canKey] = spec.Canonical
			}
		}
		for _, alias := range spec.Aliases {
			CanonicalBrandAliasMap[strings.ToLower(strings.Join(strings.Fields(canon.ToHalfwidthASCII(alias)), " "))] = spec.Canonical
		}
	}
}

// IsSixDigits returns true iff v is exactly 6 ASCII digits.
func IsSixDigits(v string) bool {
	return canon.IsSixDigits(v)
}

// RegionMatches returns true iff factCode matches queryCode at province (xx0000),
// city (xxxx00), or exact county/central level, treating "000000" as nationwide wildcard.
func RegionMatches(factCode, queryCode string) bool {
	return canon.RegionMatches(factCode, queryCode)
}

// RegionMatchesAny returns true iff queryCodes is empty or any entry matches factCode.
func RegionMatchesAny(factCode string, queryCodes []string) bool {
	return canon.RegionMatchesAny(factCode, queryCodes)
}

// RegionCodeToName maps a GB/T 2260 region code to its canonical Chinese display label.
func RegionCodeToName(code string) string {
	return canon.RegionCodeToName(code)
}

// RegionDisplayName formats a GB/T 2260 region code with province/prefecture hierarchy for county/district codes.
func RegionDisplayName(code string) string {
	return canon.RegionDisplayName(code)
}

// MapScalarAlias normalizes a scalar filter string through an alias map.
func MapScalarAlias(value string, aliases map[string]string) string {
	trimmed := strings.TrimSpace(value)
	if trimmed == "" {
		return ""
	}
	if aliases != nil {
		if canonical, ok := aliases[trimmed]; ok {
			return canonical
		}
		if canonical, ok := aliases[strings.ToLower(trimmed)]; ok {
			return canonical
		}
	}
	return trimmed
}

// MapSliceAliases normalizes slice items through an alias map while preserving
// explicit empty-string sentinels so callers can return 400 on [""].
func MapSliceAliases(values []string, aliases map[string]string) []string {
	if len(values) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(values))
	out := make([]string, 0, len(values))
	for _, v := range values {
		mapped := MapScalarAlias(v, aliases)
		if mapped == "" {
			out = append(out, "")
			continue
		}
		if !seen[mapped] {
			seen[mapped] = true
			out = append(out, mapped)
		}
	}
	return out
}

// ToHalfwidthASCII converts full-width ASCII variants and full-width spaces to ASCII.
func ToHalfwidthASCII(s string) string {
	return canon.ToHalfwidthASCII(s)
}

// NormalizeKeywordSlice trims and halfwidth-normalizes keyword items, deduplicating
// non-empty entries while retaining empty-string sentinels for input validation.
func NormalizeKeywordSlice(items []string) []string {
	if len(items) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(items))
	out := make([]string, 0, len(items))
	for _, raw := range items {
		norm := strings.TrimSpace(canon.ToHalfwidthASCII(raw))
		if norm == "" {
			out = append(out, "")
			continue
		}
		if !seen[norm] {
			seen[norm] = true
			out = append(out, norm)
		}
	}
	return out
}

// NormalizeBrand canonicalizes Tier A brand names/aliases and strips trailing "牌".
func NormalizeBrand(raw string) string {
	return canon.NormalizeBrand(raw)
}

// IsTierABrand reports whether raw resolves to an active Tier A canonical brand.
func IsTierABrand(raw string) bool {
	return canon.ClassifyBrand(raw, false).Tier == "A"
}

// ExpandBrandAliases expands a brand query into its canonical Tier A name and known aliases.
func ExpandBrandAliases(raw string, isMedical bool) []string {
	return canon.ExpandBrandAliases(raw, isMedical)
}

// ExpandOrgAliases expands an organization name/alias into known curated aliases and canonical form.
func ExpandOrgAliases(raw string) []string {
	return canon.ExpandOrgAliases(raw)
}

// IsAmbiguousShortASCIIAlias reports whether s is a <=2-rune pure ASCII alias (e.g. "GE", "BD", "DM", "HP")
// that must stay in explicit `brands` matching rather than expanding unfielded free-text clauses.
func IsAmbiguousShortASCIIAlias(s string) bool {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" || utf8.RuneCountInString(trimmed) > 2 {
		return false
	}
	for i := 0; i < len(trimmed); i++ {
		if trimmed[i] >= 128 {
			return false
		}
	}
	return true
}

// ExpandOrgFilterQuery expands an organization filter term into unique surface/canonical/alias forms
// plus prefix-overlap excludes for unidirectional umbrella group queries.
func ExpandOrgFilterQuery(raw string) (aliases []string, excludes []string) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, nil
	}
	aliases = make([]string, 0, 8)
	seen := make(map[string]bool, 8)
	add := func(v string) {
		v = strings.TrimSpace(v)
		if v == "" {
			return
		}
		low := strings.ToLower(canon.ToHalfwidthASCII(v))
		if !seen[low] {
			seen[low] = true
			aliases = append(aliases, v)
		}
	}
	add(trimmed)
	add(canon.ToHalfwidthASCII(trimmed))
	qAliases, qExcludes := canon.ExpandOrgQuery(trimmed)
	for _, a := range qAliases {
		add(a)
	}
	return aliases, qExcludes
}

// ExpandOrgFilterAliases expands an organization filter term into unique surface/canonical/alias forms.
func ExpandOrgFilterAliases(raw string) []string {
	aliases, _ := ExpandOrgFilterQuery(raw)
	return aliases
}

// PositiveTextQuery returns unique brand/org alias expansions for a positive search term/keyword
// along with prefix-overlap excludes and Tier A brand flag.
func PositiveTextQuery(raw string) (aliases []string, excludes []string, isBrand bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, nil, false
	}
	seen := make(map[string]bool, 8)
	add := func(v string) {
		v = strings.TrimSpace(v)
		if v == "" {
			return
		}
		low := strings.ToLower(canon.ToHalfwidthASCII(v))
		if !seen[low] {
			seen[low] = true
			aliases = append(aliases, v)
		}
	}
	add(trimmed)
	add(canon.ToHalfwidthASCII(trimmed))

	bAliases := canon.ExpandBrandAliases(trimmed, false)
	if len(bAliases) > 1 {
		isBrand = true
		for _, a := range bAliases {
			add(a)
		}
	}
	oAliases, oExcludes := canon.ExpandOrgQuery(trimmed)
	if len(oAliases) > 1 || len(oExcludes) > 0 {
		for _, a := range oAliases {
			add(a)
		}
		excludes = oExcludes
	}
	return aliases, excludes, isBrand
}

// PositiveTextAliases returns unique brand/org alias expansions for a positive search term/keyword.
// Returns isBrand=true when the input is a known Tier A brand or brand alias, plus the expanded slice.
func PositiveTextAliases(raw string) (aliases []string, isBrand bool) {
	aliases, _, isBrand = PositiveTextQuery(raw)
	return aliases, isBrand
}

// AliasPrefixExcludes returns excluded substrings that contain alias (e.g. prefix "中铁建"/"中铁建工"
// or infix "海康"/"上海康", "安恒"/"西安恒").
func AliasPrefixExcludes(alias string, excludes []string) []string {
	if len(excludes) == 0 {
		return nil
	}
	aLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(alias)))
	if aLow == "" {
		return nil
	}
	var out []string
	for _, ex := range excludes {
		exLow := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(ex)))
		if exLow != "" && exLow != aLow && strings.Contains(exLow, aLow) {
			out = append(out, ex)
		}
	}
	return out
}

// MaskExcludedSubstrings replaces excluded substrings in normalized halfwidth lowercase copies of parts
// before matching an overlapping prefix alias such as "中铁建" against "中铁建工".
func MaskExcludedSubstrings(parts []string, excludes []string) []string {
	if len(excludes) == 0 || len(parts) == 0 {
		return parts
	}
	normEx := make([]string, 0, len(excludes))
	for _, ex := range excludes {
		if e := strings.ToLower(strings.TrimSpace(canon.ToHalfwidthASCII(ex))); e != "" {
			normEx = append(normEx, e)
		}
	}
	if len(normEx) == 0 {
		return parts
	}
	out := make([]string, len(parts))
	for i, part := range parts {
		low := strings.ToLower(canon.ToHalfwidthASCII(part))
		for _, ex := range normEx {
			low = strings.ReplaceAll(low, ex, " ")
		}
		out[i] = low
	}
	return out
}

// NormalizeMethodsSlice expands macro-method aliases ("询比") and canonicalizes methods.
func NormalizeMethodsSlice(single string, list []string) (string, []string, string) {
	return canon.NormalizeMethodsSlice(single, list)
}

// NormalizeCategoriesSlice expands macro-category aliases ("医疗", "医疗卫生") and canonicalizes subject categories.
func NormalizeCategoriesSlice(single string, list []string) (string, []string, string) {
	return canon.NormalizeCategoriesSlice(single, list)
}

// NormalizeRegionsSlice normalizes search region filters (including macro-regions,
// central "100000", and nationwide "000000" wildcard stripping).
func NormalizeRegionsSlice(single string, list []string) (string, []string, string) {
	return canon.NormalizeRegionsSlice(single, list)
}

// NormalizeWatchRegionList normalizes watch region entries (expanding macro-regions
// and resolving Chinese names while retaining explicit "000000" and empty sentinels).
func NormalizeWatchRegionList(values []string) []string {
	return canon.NormalizeWatchRegionList(values)
}

// SortedMapKeys returns sorted comma-separated map keys for error messages.
func SortedMapKeys(m map[string]string) string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return strings.Join(keys, ", ")
}

// SortedBoolKeys returns sorted comma-separated set keys for error messages.
func SortedBoolKeys(m map[string]bool) string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return strings.Join(keys, ", ")
}
