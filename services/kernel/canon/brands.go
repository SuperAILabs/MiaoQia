package canon

import (
	"slices"
	"strings"
	"unicode/utf8"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
	"regexp"
)

// BrandClassification categorizes a brand candidate strictly into Tier A, B, or C.
type BrandClassification struct {
	Tier      string
	Canonical string
	Raw       string
}

type compiledBrandAlias struct {
	low       string
	needLeft  bool
	needRight bool
}

type compiledBrandSpec struct {
	canonical             string
	aliases               []compiledBrandAlias
	strongAliases         []compiledBrandAlias
	excludeRes            []*regexp.Regexp
	medicalContextAliases []compiledBrandAlias
}

var (
	brandTierAExact         map[string]string
	brandTierAMedicalExact  map[string]string
	brandTierAAliasesByCan  map[string][]string
	brandOwnerOrgsByCan     map[string][]string
	brandOwnersByOrgKey     map[string][]string
	brandSpecs              []compiledBrandSpec
	brandNoiseExactFolded   map[string]bool
	brandNoiseSubstrings    []string
	brandNoisePatterns      []*regexp.Regexp
	brandPaiExempt          map[string]bool
	brandMinRunes           int
	brandMaxRunes           int
	brandMaxBytes           int
)

func cleanBrandSurface(raw string) string {
	cleaned := strings.Join(strings.Fields(ToHalfwidthASCII(raw)), " ")
	if utf8.RuneCountInString(cleaned) >= 3 && strings.HasSuffix(cleaned, "牌") &&
		!strings.HasSuffix(cleaned, "品牌") && !brandPaiExempt[cleaned] {
		cleaned = strings.Join(strings.Fields(strings.TrimSuffix(cleaned, "牌")), " ")
	}
	return cleaned
}

func sortAliasesLongestFirst(in []string) []string {
	out := append([]string(nil), in...)
	slices.SortFunc(out, func(a, b string) int {
		if len(a) != len(b) {
			return len(b) - len(a)
		}
		return strings.Compare(a, b)
	})
	return out
}

func compileBrandAliases(in []string) []compiledBrandAlias {
	sorted := sortAliasesLongestFirst(in)
	out := make([]compiledBrandAlias, 0, len(sorted))
	for _, a := range sorted {
		if a == "" {
			continue
		}
		low := strings.ToLower(a)
		out = append(out, compiledBrandAlias{
			low:       low,
			needLeft:  isASCIIAlnum(low[0]),
			needRight: isASCIIAlnum(low[len(low)-1]),
		})
	}
	return out
}

func initBrands(b *contractcanon.Bundle) {
	cfg := b.Brands
	brandPaiExempt = make(map[string]bool, len(cfg.StripTrailingPaiExemp))
	for _, x := range cfg.StripTrailingPaiExemp {
		brandPaiExempt[x] = true
	}
	brandTierAExact = make(map[string]string, len(cfg.TierABrands)*4)
	brandTierAMedicalExact = make(map[string]string, 8)
	brandTierAAliasesByCan = make(map[string][]string, len(cfg.TierABrands))
	brandOwnerOrgsByCan = make(map[string][]string, len(cfg.TierABrands))
	brandOwnersByOrgKey = make(map[string][]string, len(cfg.TierABrands))
	brandSpecs = make([]compiledBrandSpec, 0, len(cfg.TierABrands))

	for _, item := range cfg.TierABrands {
		if len(item.OwnerOrgs) > 0 {
			owners := make([]string, 0, len(item.OwnerOrgs))
			for _, o := range item.OwnerOrgs {
				trimmed := strings.TrimSpace(o)
				if trimmed == "" {
					continue
				}
				owners = append(owners, trimmed)
				ok := strings.ToLower(StripCJKInnerSpaces(trimmed))
				if ok != "" && !slices.Contains(brandOwnersByOrgKey[ok], item.Canonical) {
					brandOwnersByOrgKey[ok] = append(brandOwnersByOrgKey[ok], item.Canonical)
				}
			}
			if len(owners) > 0 {
				brandOwnerOrgsByCan[item.Canonical] = owners
			}
		}
		ordered := make([]string, 0, len(item.Aliases)+1)
		seen := make(map[string]bool, len(item.Aliases)+1)
		for _, a := range append([]string{item.Canonical}, item.Aliases...) {
			if !seen[a] {
				seen[a] = true
				ordered = append(ordered, a)
			}
		}
		brandTierAAliasesByCan[item.Canonical] = ordered
		canFolded := strings.ToLower(strings.Join(strings.Fields(ToHalfwidthASCII(item.Canonical)), " "))
		brandTierAExact[canFolded] = item.Canonical

		for _, a := range item.Aliases {
			folded := strings.ToLower(strings.Join(strings.Fields(ToHalfwidthASCII(a)), " "))
			brandTierAExact[folded] = item.Canonical
		}
		medCtx := item.ContextAliases["medical"]
		for _, ma := range medCtx {
			folded := strings.ToLower(strings.Join(strings.Fields(ToHalfwidthASCII(ma)), " "))
			brandTierAMedicalExact[folded] = item.Canonical
		}
		excludes := make([]*regexp.Regexp, len(item.ExcludePatterns))
		for i, pat := range item.ExcludePatterns {
			excludes[i] = regexp.MustCompile("(?i)" + pat)
		}
		brandSpecs = append(brandSpecs, compiledBrandSpec{
			canonical:             item.Canonical,
			aliases:               compileBrandAliases(item.Aliases),
			strongAliases:         compileBrandAliases(item.StrongTextAliases),
			excludeRes:            excludes,
			medicalContextAliases: compileBrandAliases(medCtx),
		})
	}

	brandNoiseExactFolded = make(map[string]bool, len(cfg.TierBNoiseExact))
	for _, x := range cfg.TierBNoiseExact {
		folded := strings.ToLower(strings.Join(strings.Fields(ToHalfwidthASCII(x)), " "))
		brandNoiseExactFolded[folded] = true
	}
	brandNoiseSubstrings = make([]string, len(cfg.TierBNoiseSubstrings))
	for i, s := range cfg.TierBNoiseSubstrings {
		brandNoiseSubstrings[i] = strings.ToLower(s)
	}
	brandNoisePatterns = make([]*regexp.Regexp, len(cfg.TierBNoisePatterns))
	for i, p := range cfg.TierBNoisePatterns {
		brandNoisePatterns[i] = regexp.MustCompile("(?i)" + p)
	}
	brandMinRunes = cfg.TierCPolicy.MinRunes
	brandMaxRunes = cfg.TierCPolicy.MaxRunes
	brandMaxBytes = cfg.TierCPolicy.MaxBytes
}

// NormalizeBrand canonicalizes a brand string to its Tier A canonical name when known.
func NormalizeBrand(raw string) string {
	return NormalizeBrandWithContext(raw, false)
}

// NormalizeBrandWithContext canonicalizes a brand string with optional medical context.
func NormalizeBrandWithContext(raw string, isMedical bool) string {
	ensureInit()
	cleaned := cleanBrandSurface(raw)
	if cleaned == "" {
		return ""
	}
	low := strings.ToLower(cleaned)
	if can, ok := brandTierAExact[low]; ok {
		return can
	}
	if isMedical {
		if can, ok := brandTierAMedicalExact[low]; ok {
			return can
		}
	}
	return cleaned
}

// ClassifyBrand classifies a raw brand string strictly into Tier A, B, or C.
func ClassifyBrand(raw string, isMedical bool) BrandClassification {
	ensureInit()
	cleaned := cleanBrandSurface(raw)
	if cleaned == "" {
		return BrandClassification{Tier: "B", Raw: raw}
	}
	low := strings.ToLower(cleaned)
	if can, ok := brandTierAExact[low]; ok {
		return BrandClassification{Tier: "A", Canonical: can, Raw: raw}
	}
	if isMedical {
		if can, ok := brandTierAMedicalExact[low]; ok {
			return BrandClassification{Tier: "A", Canonical: can, Raw: raw}
		}
	}
	runes := utf8.RuneCountInString(cleaned)
	if runes < brandMinRunes || runes > brandMaxRunes || len(cleaned) > brandMaxBytes || brandNoiseExactFolded[low] {
		return BrandClassification{Tier: "B", Raw: raw}
	}
	for _, sub := range brandNoiseSubstrings {
		if strings.Contains(low, sub) {
			return BrandClassification{Tier: "B", Raw: raw}
		}
	}
	for _, pat := range brandNoisePatterns {
		if pat.MatchString(cleaned) {
			return BrandClassification{Tier: "B", Raw: raw}
		}
	}
	return BrandClassification{Tier: "C", Raw: raw}
}

// IsJunkBrand returns true iff raw is classified as Tier B noise.
func IsJunkBrand(raw string, isMedical bool) bool {
	return ClassifyBrand(raw, isMedical).Tier == "B"
}

func aliasMatchesWithBoundaries(hay, hayLow, alias string) bool {
	if alias == "" {
		return false
	}
	aliasLow := strings.ToLower(alias)
	return compiledAliasMatchesWithBoundaries(hayLow, compiledBrandAlias{
		low:       aliasLow,
		needLeft:  isASCIIAlnum(aliasLow[0]),
		needRight: isASCIIAlnum(aliasLow[len(aliasLow)-1]),
	})
}

func compiledAliasMatchesWithBoundaries(hayLow string, alias compiledBrandAlias) bool {
	aliasLow := alias.low
	alen := len(aliasLow)
	if alen == 0 || alen > len(hayLow) {
		return false
	}
	pos := 0
	for pos <= len(hayLow)-alen {
		rel := strings.Index(hayLow[pos:], aliasLow)
		if rel < 0 {
			return false
		}
		idx := pos + rel
		okLeft := !alias.needLeft || idx == 0 || !isASCIIAlnum(hayLow[idx-1])
		okRight := !alias.needRight || idx+alen == len(hayLow) || !isASCIIAlnum(hayLow[idx+alen])
		if okLeft && okRight {
			return true
		}
		_, w := utf8.DecodeRuneInString(hayLow[idx:])
		if w <= 0 {
			w = 1
		}
		pos = idx + w
	}
	return false
}

// ExtractBrandsFromText extracts deduplicated Tier A canonical brand names from text.
func ExtractBrandsFromText(text string, strongOnly, isMedical bool) []string {
	ensureInit()
	if text == "" {
		return nil
	}
	normText := ToHalfwidthASCII(text)
	normLow := strings.ToLower(normText)
	var out []string
	seen := make(map[string]bool)
	matchAny := func(hayLow string, spec compiledBrandSpec) bool {
		candidates := spec.aliases
		if strongOnly {
			candidates = spec.strongAliases
		}
		for _, alias := range candidates {
			if compiledAliasMatchesWithBoundaries(hayLow, alias) {
				return true
			}
		}
		if isMedical {
			for _, alias := range spec.medicalContextAliases {
				if compiledAliasMatchesWithBoundaries(hayLow, alias) {
					return true
				}
			}
		}
		return false
	}
	for _, spec := range brandSpecs {
		if !matchAny(normLow, spec) {
			continue
		}
		if len(spec.excludeRes) > 0 {
			hay := normText
			excludedChanged := false
			for _, exRe := range spec.excludeRes {
				if exRe.MatchString(hay) {
					excludedChanged = true
					hay = exRe.ReplaceAllStringFunc(hay, func(m string) string {
						return strings.Repeat(" ", utf8.RuneCountInString(m))
					})
				}
			}
			if excludedChanged && !matchAny(strings.ToLower(hay), spec) {
				continue
			}
		}
		if !seen[spec.canonical] {
			seen[spec.canonical] = true
			out = append(out, spec.canonical)
		}
	}
	return out
}

// ExpandBrandAliases expands a brand term into canonical + all Tier A aliases for bidirectional search.
func ExpandBrandAliases(raw string, isMedical bool) []string {
	ensureInit()
	cleaned := cleanBrandSurface(raw)
	if cleaned == "" {
		return nil
	}
	canonical := NormalizeBrandWithContext(cleaned, isMedical)
	if aliases, ok := brandTierAAliasesByCan[canonical]; ok {
		return append([]string(nil), aliases...)
	}
	return []string{cleaned}
}

// BrandOwnerOrgs returns curated OEM legal entity names owning a Tier A brand.
func BrandOwnerOrgs(brandName string) []string {
	ensureInit()
	cleaned := cleanBrandSurface(brandName)
	if cleaned == "" {
		return nil
	}
	canonical := NormalizeBrandWithContext(cleaned, true)
	if owners, ok := brandOwnerOrgsByCan[canonical]; ok {
		return append([]string(nil), owners...)
	}
	return nil
}

// OwnerBrandsForOrg returns canonical Tier A brands owned by the given organization name.
func OwnerBrandsForOrg(orgName string) []string {
	ensureInit()
	key := strings.ToLower(StripCJKInnerSpaces(orgName))
	if key == "" {
		return nil
	}
	if brands, ok := brandOwnersByOrgKey[key]; ok {
		return append([]string(nil), brands...)
	}
	return nil
}
