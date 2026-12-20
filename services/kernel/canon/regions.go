package canon

import (
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
)

var (
	regProjectCodeERe      = regexp.MustCompile(`^[Ee]([1-6]\d{5})[0-9A-Za-z]{8,}`)
	regProjectCodeHyRe     = regexp.MustCompile(`^([1-6]\d{5})-202\d-`)
	regProjectCodeInvRe    = regexp.MustCompile(`^(?:20[1-3]\d|[1-3]\d(?:0[1-9]|1[0-2]))-([1-6]\d{5})-\d{2}-\d{2}-\d{6}(?:$|[^0-9])`)
	regNationalSourceKeyRe = regexp.MustCompile(`^notice:00([1-6]\d)[0-9a-fA-F]{16,}$`)
)

type regionLiteralMatcher struct {
	keys     map[string]string
	maxRunes map[rune]int
	minRunes map[rune]int
}

func newRegionLiteralMatcher[V any](keys map[string]V) regionLiteralMatcher {
	m := regionLiteralMatcher{
		keys:     make(map[string]string, len(keys)),
		maxRunes: make(map[rune]int, 512),
		minRunes: make(map[rune]int, 512),
	}
	for k := range keys {
		m.keys[k] = ""
		first, _ := utf8.DecodeRuneInString(k)
		if first == utf8.RuneError && len(k) == 0 {
			continue
		}
		rc := utf8.RuneCountInString(k)
		if rc > m.maxRunes[first] {
			m.maxRunes[first] = rc
		}
		if prev, ok := m.minRunes[first]; !ok || rc < prev {
			m.minRunes[first] = rc
		}
	}
	return m
}

// findAllMatches returns leftmost-longest non-overlapping [startByte, endByte] spans,
// identical to buildAltRegex(keys).FindAllStringIndex(text, -1).
func (m regionLiteralMatcher) findAllMatches(text string) [][2]int {
	if len(text) == 0 || len(m.keys) == 0 {
		return nil
	}
	// Stack-friendly buffer for byte offsets at rune boundaries.
	var bytePosBuf [128]int
	bytePos := bytePosBuf[:0]
	for idx := range text {
		bytePos = append(bytePos, idx)
	}
	bytePos = append(bytePos, len(text))
	totalRunes := len(bytePos) - 1
	var out [][2]int
	ri := 0
	for ri < totalRunes {
		first, _ := utf8.DecodeRuneInString(text[bytePos[ri]:])
		maxR, ok := m.maxRunes[first]
		if !ok {
			ri++
			continue
		}
		minR := m.minRunes[first]
		if ri+minR > totalRunes {
			ri++
			continue
		}
		hi := min(totalRunes-ri, maxR)
		matched := false
		for length := hi; length >= minR; length-- {
			cand := text[bytePos[ri]:bytePos[ri+length]]
			if _, exists := m.keys[cand]; exists {
				out = append(out, [2]int{bytePos[ri], bytePos[ri+length]})
				ri += length
				matched = true
				break
			}
		}
		if !matched {
			ri++
		}
	}
	return out
}

var (
	regExtractCodes     map[string]string
	regNameToCode       map[string]string
	regCodeToName       map[string]string
	regMacro               map[string][]string
	regProvinces           map[string]string
	regCities              map[string]string
	regCounties            map[string]string
	regAmbiguousCounties   map[string][]string
	regSourceFallback      map[string]string
	regSourceDefault       map[string]string
	regAdminSuffixes       []string
	regPrefixBoundary      map[rune]bool
	regCountyMatcher       regionLiteralMatcher
	regAmbigCountyMatcher  regionLiteralMatcher
	regCityMatcher         regionLiteralMatcher
	regProvinceMatcher     regionLiteralMatcher
	regExtractMatcher      regionLiteralMatcher
	regCountyRe            *regexp.Regexp
	regCityRe              *regexp.Regexp
	regProvinceRe          *regexp.Regexp
	regCobrandPrefixEndRe  *regexp.Regexp
	regCobrandSuffixStartRe *regexp.Regexp
	regRoadSuffixRe        *regexp.Regexp
	regDirLandmarkSuffixRe *regexp.Regexp
	regCorridorRe          *regexp.Regexp
	regCentralSOERe        *regexp.Regexp
	regCentralMinOrHQRe    *regexp.Regexp
)

func buildAltRegex(keys map[string]string) *regexp.Regexp {
	list := make([]string, 0, len(keys))
	for k := range keys {
		list = append(list, k)
	}
	slices.SortFunc(list, func(a, b string) int {
		ra, rb := utf8.RuneCountInString(a), utf8.RuneCountInString(b)
		if ra != rb {
			return rb - ra
		}
		return strings.Compare(a, b)
	})
	quoted := make([]string, len(list))
	for i, k := range list {
		quoted[i] = regexp.QuoteMeta(k)
	}
	return regexp.MustCompile(strings.Join(quoted, "|"))
}

func initRegions(b *contractcanon.Bundle) {
	r := b.Regions
	regProvinces = r.Provinces
	regCities = r.Cities
	regCounties = r.Counties
	regAmbiguousCounties = r.AmbiguousCounties
	regNameToCode = r.NameToCode
	regCodeToName = r.CodeToName
	regMacro = r.MacroRegions
	regSourceFallback = r.SourceFallbackRegions
	regSourceDefault = r.SourceDefaultRegions
	regAdminSuffixes = r.AdminUnitSuffixes

	regExtractCodes = make(map[string]string, len(r.Provinces)+len(r.Cities)+len(r.Counties))
	for k, v := range r.Provinces {
		regExtractCodes[k] = v
	}
	for k, v := range r.Cities {
		regExtractCodes[k] = v
	}
	for k, v := range r.Counties {
		regExtractCodes[k] = v
	}

	regPrefixBoundary = make(map[rune]bool, len(r.AdminPrefixBoundary))
	for _, s := range r.AdminPrefixBoundary {
		for _, rn := range s {
			regPrefixBoundary[rn] = true
		}
	}

	regCountyMatcher = newRegionLiteralMatcher(r.Counties)
	regAmbigCountyMatcher = newRegionLiteralMatcher(r.AmbiguousCounties)
	regCityMatcher = newRegionLiteralMatcher(r.Cities)
	regProvinceMatcher = newRegionLiteralMatcher(r.Provinces)
	regExtractMatcher = newRegionLiteralMatcher(regExtractCodes)
	regCountyRe = buildAltRegex(r.Counties)
	regCityRe = buildAltRegex(r.Cities)
	regProvinceRe = buildAltRegex(r.Provinces)

	regCobrandPrefixEndRe = regexp.MustCompile(r.CobrandPrefixPat + "$")
	regCobrandSuffixStartRe = regexp.MustCompile("^(?:" + r.CobrandSuffixPat + ")")
	regRoadSuffixRe = regexp.MustCompile(r.RoadLandmarkSuffixPat)
	regDirLandmarkSuffixRe = regexp.MustCompile(r.DirectionalLandmarkSuffixPat)
	if r.CorridorPat != "" {
		regCorridorRe = regexp.MustCompile(r.CorridorPat)
	} else {
		regCorridorRe = nil
	}
	regCentralSOERe = regexp.MustCompile("^" + strings.TrimPrefix(strings.TrimSuffix(r.CentralSOEHQPat, "$"), "^") + "$")
	regCentralMinOrHQRe = regexp.MustCompile(r.CentralMinistryOrHQPat)
}

// IsSixDigits returns true iff v is exactly 6 ASCII digits.
func IsSixDigits(v string) bool {
	if len(v) != 6 {
		return false
	}
	for i := 0; i < 6; i++ {
		if v[i] < '0' || v[i] > '9' {
			return false
		}
	}
	return true
}

func endsWithAdminSuffix(key string) bool {
	for _, suf := range regAdminSuffixes {
		if strings.HasSuffix(key, suf) {
			return true
		}
	}
	return false
}

func startsWithAdminSuffix(tail string) bool {
	for _, suf := range regAdminSuffixes {
		if strings.HasPrefix(tail, suf) {
			return true
		}
	}
	return false
}

func isTownOrSubdistrictCounty(key string) bool {
	if !strings.HasSuffix(key, "镇") && !strings.HasSuffix(key, "街道") {
		return false
	}
	if _, ok := regCounties[key]; ok {
		return true
	}
	_, ok := regAmbiguousCounties[key]
	return ok
}

func validNonRoadSpan(text string, start, end int) bool {
	key := text[start:end]
	tail := text[end:]
	if !endsWithAdminSuffix(key) && !isTownOrSubdistrictCounty(key) {
		if startsWithAdminSuffix(tail) || regRoadSuffixRe.MatchString(tail) {
			return false
		}
	}
	runes := []rune(key)
	if !endsWithAdminSuffix(key) && len(runes) > 0 && (runes[len(runes)-1] == '东' || runes[len(runes)-1] == '西' || runes[len(runes)-1] == '南' || runes[len(runes)-1] == '北') && regDirLandmarkSuffixRe.MatchString(tail) {
		return false
	}
	if len(runes) == 2 && (runes[1] == '县' || runes[1] == '区' || runes[1] == '市') && start > 0 {
		prev, _ := utf8.DecodeLastRuneInString(text[:start])
		if isCJK(prev) && !regPrefixBoundary[prev] {
			return false
		}
	}
	if !endsWithAdminSuffix(key) && start > 0 && (runes[0] == '镇' || runes[0] == '乡' || runes[0] == '村' || runes[0] == '县' || runes[0] == '区' || runes[0] == '市') {
		prev, _ := utf8.DecodeLastRuneInString(text[:start])
		if isCJK(prev) && !regPrefixBoundary[prev] {
			return false
		}
	}
	return true
}

func firstNonRoadMatch(matcher regionLiteralMatcher, text string) (int, int, bool) {
	locs := matcher.findAllMatches(text)
	for _, loc := range locs {
		if validNonRoadSpan(text, loc[0], loc[1]) {
			return loc[0], loc[1], true
		}
	}
	return 0, 0, false
}

func disambiguateCountyCode(key string, candidates []string, cityPrefix4, provPrefix2 string) string {
	if cityPrefix4 != "" {
		match := ""
		count := 0
		for _, code := range candidates {
			if strings.HasPrefix(code, cityPrefix4) {
				match = code
				count++
			}
		}
		if count == 1 {
			return match
		}
	}
	// Generic 2-rune *区 names (e.g. 东区/西区/矿区) require explicit prefecture city context.
	runes := []rune(key)
	if len(runes) == 2 && runes[1] == '区' {
		return ""
	}
	if provPrefix2 != "" {
		match := ""
		count := 0
		for _, code := range candidates {
			if strings.HasPrefix(code, provPrefix2) {
				match = code
				count++
			}
		}
		if count == 1 {
			return match
		}
	}
	return ""
}

func maskCorridors(text string) string {
	if regCorridorRe == nil || text == "" {
		return text
	}
	locs := regCorridorRe.FindAllStringIndex(text, -1)
	if len(locs) == 0 {
		return text
	}
	buf := []byte(text)
	for _, loc := range locs {
		for i := loc[0]; i < loc[1]; i++ {
			buf[i] = ' '
		}
	}
	return string(buf)
}

// FindRegionMatchSpanWithParent resolves the best sub-span (code, startByte, endByte, ok), optionally constrained by parentCode.
func FindRegionMatchSpanWithParent(text, parentCode string) (string, int, int, bool) {
	ensureInit()
	if text == "" {
		return "", 0, 0, false
	}
	scan := maskCorridors(text)
	var lastCode string
	var lastStart, lastEnd int
	hasLast := false
	for _, loc := range regExtractMatcher.findAllMatches(scan) {
		rStart, rEnd := loc[0], loc[1]
		winStart := rStart
		for n := 0; n < 36 && winStart > 0; n++ {
			_, sz := utf8.DecodeLastRuneInString(scan[:winStart])
			winStart -= sz
		}
		if regCobrandPrefixEndRe.MatchString(scan[winStart:rStart]) && regCobrandSuffixStartRe.MatchString(scan[rEnd:]) {
			lastCode = regExtractCodes[scan[rStart:rEnd]]
			lastStart = rStart
			lastEnd = rEnd
			hasLast = true
		}
	}
	if hasLast {
		return lastCode, lastStart, lastEnd, true
	}
	if s, e, ok := firstNonRoadMatch(regCountyMatcher, scan); ok {
		return regCounties[scan[s:e]], s, e, true
	}
	cs, ce, hasCity := firstNonRoadMatch(regCityMatcher, scan)
	ps, pe, hasProv := firstNonRoadMatch(regProvinceMatcher, scan)
	cityP4, provP2 := "", ""
	if hasCity {
		cCode := regCities[scan[cs:ce]]
		provP2 = cCode[:2]
		if !strings.HasSuffix(cCode, "0000") {
			cityP4 = cCode[:4]
		}
	} else if hasProv {
		provP2 = regProvinces[scan[ps:pe]][:2]
	} else if IsSixDigits(parentCode) && parentCode != "000000" && parentCode != "100000" {
		provP2 = parentCode[:2]
		if !strings.HasSuffix(parentCode, "0000") {
			cityP4 = parentCode[:4]
		}
	}
	if cityP4 != "" || provP2 != "" {
		for _, loc := range regAmbigCountyMatcher.findAllMatches(scan) {
			s, e := loc[0], loc[1]
			if !validNonRoadSpan(scan, s, e) {
				continue
			}
			key := scan[s:e]
			if resolved := disambiguateCountyCode(key, regAmbiguousCounties[key], cityP4, provP2); resolved != "" {
				return resolved, s, e, true
			}
		}
	}
	if hasCity {
		return regCities[scan[cs:ce]], cs, ce, true
	}
	if hasProv {
		return regProvinces[scan[ps:pe]], ps, pe, true
	}
	if loc := regCentralMinOrHQRe.FindStringIndex(scan); loc != nil {
		return "100000", loc[0], loc[1], true
	}
	return "", 0, 0, false
}

// FindRegionMatchSpan resolves the best sub-span (code, startByte, endByte, ok) inside text.
func FindRegionMatchSpan(text string) (string, int, int, bool) {
	return FindRegionMatchSpanWithParent(text, "")
}

// ResolveRegion resolves a Chinese region name or address string to a 6-digit GB/T 2260 code.
func ResolveRegion(name string) string {
	ensureInit()
	cleaned := strings.TrimSpace(name)
	if cleaned == "" {
		return ""
	}
	if code, ok := regExtractCodes[cleaned]; ok {
		return code
	}
	code, _, _, ok := FindRegionMatchSpan(cleaned)
	if !ok {
		return ""
	}
	return code
}

// IsCentralSOEHQ checks whether text matches a bare central SOE headquarters name.
func IsCentralSOEHQ(text string) bool {
	ensureInit()
	compact := strings.Join(strings.Fields(text), "")
	if compact == "" {
		return false
	}
	return regCentralSOERe.MatchString(compact)
}

// RegionMatches compares a fact GB/T 2260 code against a query code.
func RegionMatches(factCode, queryCode string) bool {
	if queryCode == "" || queryCode == "000000" {
		return true
	}
	if factCode == "" {
		return false
	}
	if factCode == queryCode {
		return true
	}
	if queryCode == "100000" {
		return false
	}
	if IsSixDigits(factCode) && IsSixDigits(queryCode) {
		if strings.HasSuffix(queryCode, "0000") {
			return factCode[:2] == queryCode[:2]
		}
		if strings.HasSuffix(queryCode, "00") {
			return factCode[:4] == queryCode[:4]
		}
	}
	return false
}

// RegionMatchesAny returns true when queryCodes is empty or any entry matches factCode.
func RegionMatchesAny(factCode string, queryCodes []string) bool {
	if len(queryCodes) == 0 {
		return true
	}
	for _, qc := range queryCodes {
		if RegionMatches(factCode, qc) {
			return true
		}
	}
	return false
}

// RegionCodeToName resolves a canonical 6-digit region code (with prefecture/province fallback) to display label.
func RegionCodeToName(code string) string {
	ensureInit()
	trimmed := strings.TrimSpace(code)
	if trimmed == "" {
		return ""
	}
	if name, ok := regCodeToName[trimmed]; ok {
		return name
	}
	if IsSixDigits(trimmed) {
		if name, ok := regCodeToName[trimmed[:4]+"00"]; ok {
			return name
		}
		if name, ok := regCodeToName[trimmed[:2]+"0000"]; ok {
			return name
		}
	}
	return ""
}

// RegionDisplayName formats county/district codes with province/prefecture hierarchy (e.g., "湖南省长沙市开福区").
func RegionDisplayName(code string) string {
	ensureInit()
	trimmed := strings.TrimSpace(code)
	if !IsSixDigits(trimmed) || trimmed == "000000" || trimmed == "100000" || strings.HasSuffix(trimmed, "00") {
		return RegionCodeToName(trimmed)
	}
	leaf := regCodeToName[trimmed]
	if leaf == "" {
		return RegionCodeToName(trimmed)
	}
	prov := regCodeToName[trimmed[:2]+"0000"]
	city := regCodeToName[trimmed[:4]+"00"]
	if city == prov || strings.Contains(city, "直辖") {
		city = ""
	}
	if prov != "" && strings.HasPrefix(leaf, prov) {
		return leaf
	}
	if city != "" && strings.HasPrefix(leaf, city) {
		if prov != "" && !strings.HasPrefix(city, prov) {
			return prov + leaf
		}
		return leaf
	}
	return prov + city + leaf
}

// NormalizeRegionsSlice normalizes search region filter inputs (macros, 100000, 000000 wildcard).
func NormalizeRegionsSlice(single string, list []string) (string, []string, string) {
	ensureInit()
	normSingle := strings.TrimSpace(single)
	macroExpanded, singleIsMacro := regMacro[normSingle]
	if !singleIsMacro && normSingle != "" {
		if code, ok := regNameToCode[normSingle]; ok {
			normSingle = code
		}
	}
	if normSingle == "000000" {
		normSingle = ""
	}

	seen := make(map[string]bool, len(list)+7)
	normList := make([]string, 0, len(list))
	hasEmptyItem := false
	hasWildcardInList := false
	appendUnique := func(code string) {
		if code == "" {
			return
		}
		if !seen[code] {
			seen[code] = true
			normList = append(normList, code)
		}
	}
	for _, item := range list {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" {
			hasEmptyItem = true
			normList = append(normList, "")
			continue
		}
		if expanded, ok := regMacro[trimmed]; ok {
			for _, c := range expanded {
				appendUnique(c)
			}
			continue
		}
		if code, ok := regNameToCode[trimmed]; ok {
			if code == "000000" {
				hasWildcardInList = true
				continue
			}
			appendUnique(code)
			continue
		}
		if trimmed == "000000" {
			hasWildcardInList = true
			continue
		}
		appendUnique(trimmed)
	}

	if hasWildcardInList && !hasEmptyItem {
		normList = nil
	}

	if singleIsMacro {
		if hasEmptyItem {
			return "", normList, ""
		}
		if len(normList) == 0 {
			return "", append([]string(nil), macroExpanded...), ""
		}
		intersected := make([]string, 0, len(normList))
		for _, code := range normList {
			if RegionMatchesAny(code, macroExpanded) {
				intersected = append(intersected, code)
			}
		}
		if len(intersected) == 0 {
			return "", nil, fmt.Sprintf("query.region (%q) 与 query.regions 行政区划无交集", normSingle)
		}
		return "", intersected, ""
	}
	if len(normList) == 0 {
		return normSingle, nil, ""
	}
	if !hasEmptyItem && normSingle != "" {
		overlap := false
		for _, code := range normList {
			if RegionMatches(normSingle, code) || RegionMatches(code, normSingle) {
				overlap = true
				break
			}
		}
		if !overlap {
			return "", nil, fmt.Sprintf("query.region (%q) 与 query.regions 行政区划无交集", normSingle)
		}
	}
	return normSingle, normList, ""
}

// NormalizeWatchRegionList normalizes watch region entries (expands macros, preserves 000000 and empty sentinels).
func NormalizeWatchRegionList(values []string) []string {
	ensureInit()
	if len(values) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(values)+7)
	out := make([]string, 0, len(values))
	appendUnique := func(code string) {
		if code == "" {
			return
		}
		if !seen[code] {
			seen[code] = true
			out = append(out, code)
		}
	}
	for _, raw := range values {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			out = append(out, "")
			continue
		}
		if expanded, ok := regMacro[trimmed]; ok {
			for _, c := range expanded {
				appendUnique(c)
			}
			continue
		}
		if code, ok := regNameToCode[trimmed]; ok {
			appendUnique(code)
			continue
		}
		appendUnique(trimmed)
	}
	return out
}

// SourceFallbackRegion returns the authoritative single-province/city portal region code if configured.
func SourceFallbackRegion(sourceID string) string {
	ensureInit()
	return regSourceFallback[strings.TrimSpace(sourceID)]
}

// SourceDefaultRegion returns the soft default region code for central/multi-region portals when no local region is found.
func SourceDefaultRegion(sourceID string) string {
	ensureInit()
	return regSourceDefault[strings.TrimSpace(sourceID)]
}

// IsValidRegionCode6 reports whether code6 is a valid 6-digit GB/T 2260 region code
// (exact code, valid prefecture prefix, or valid province prefix).
func IsValidRegionCode6(code6 string) bool {
	ensureInit()
	return normalizeCode6Hierarchy(strings.TrimSpace(code6)) != ""
}

func normalizeCode6Hierarchy(code6 string) string {
	if !IsSixDigits(code6) {
		return ""
	}
	if _, ok := regCodeToName[code6]; ok {
		return code6
	}
	pref := code6[:4] + "00"
	if _, ok := regCodeToName[pref]; ok {
		return pref
	}
	prov := code6[:2] + "0000"
	if _, ok := regCodeToName[prov]; ok {
		return prov
	}
	return ""
}

// ResolveRegionFromUSCC resolves a GB/T 2260 region code from positions 3..8 of a valid 18-char Chinese USCC.
func ResolveRegionFromUSCC(uscc string) string {
	ensureInit()
	cleaned := strings.ToUpper(strings.TrimSpace(uscc))
	if len(cleaned) != 18 {
		return ""
	}
	return normalizeCode6Hierarchy(cleaned[2:8])
}

// ResolveRegionFromProjectCode resolves a GB/T 2260 region code embedded in structured project codes.
func ResolveRegionFromProjectCode(code string) string {
	ensureInit()
	cleaned := strings.TrimSpace(code)
	if cleaned == "" {
		return ""
	}
	for _, re := range []*regexp.Regexp{regProjectCodeERe, regProjectCodeHyRe, regProjectCodeInvRe} {
		if m := re.FindStringSubmatch(cleaned); len(m) >= 2 {
			if resolved := normalizeCode6Hierarchy(m[1]); resolved != "" {
				return resolved
			}
		}
	}
	return ""
}

// ResolveRegionFromSourceKey resolves provincial GB/T 2260 region code from national-public-resources source_key.
func ResolveRegionFromSourceKey(sourceID, sourceKey string) string {
	ensureInit()
	if strings.TrimSpace(sourceID) != "national-public-resources" {
		return ""
	}
	m := regNationalSourceKeyRe.FindStringSubmatch(strings.TrimSpace(sourceKey))
	if len(m) < 2 {
		return ""
	}
	prov := m[1] + "0000"
	if _, ok := regCodeToName[prov]; ok {
		return prov
	}
	return ""
}

func refineProvinceDistrict(code string, texts []string) string {
	if !IsSixDigits(code) || !strings.HasSuffix(code, "00") {
		return code
	}
	ensureInit()
	prefix4 := ""
	if !strings.HasSuffix(code, "0000") {
		prefix4 = code[:4]
	}
	prefix2 := code[:2]
	for _, txt := range texts {
		if txt == "" {
			continue
		}
		scan := maskCorridors(txt)
		for _, loc := range regAmbigCountyMatcher.findAllMatches(scan) {
			s, e := loc[0], loc[1]
			if !validNonRoadSpan(scan, s, e) {
				continue
			}
			key := scan[s:e]
			if resolved := disambiguateCountyCode(key, regAmbiguousCounties[key], prefix4, prefix2); resolved != "" {
				return resolved
			}
		}
	}
	return code
}

func isDirectMuniProv(code string) bool {
	return code == "110000" || code == "120000" || code == "310000" || code == "500000"
}

func hasCorridorCodeHit(code string, texts []string) bool {
	if regCorridorRe == nil || !IsSixDigits(code) || code == "000000" || code == "100000" {
		return false
	}
	isMuni := isDirectMuniProv(code)
	if strings.HasSuffix(code, "0000") && !isMuni {
		return false
	}
	pref := code[:4]
	if isMuni {
		pref = code[:2]
	}
	matchHit := func(hit string) bool {
		if !IsSixDigits(hit) {
			return false
		}
		if isMuni {
			return hit[:2] == pref
		}
		return !strings.HasSuffix(hit, "0000") && hit[:4] == pref
	}
	for _, t := range texts {
		if t == "" {
			continue
		}
		for _, seg := range regCorridorRe.FindAllString(t, -1) {
			for _, loc := range regCountyMatcher.findAllMatches(seg) {
				if matchHit(regCounties[seg[loc[0]:loc[1]]]) {
					return true
				}
			}
			for _, loc := range regCityMatcher.findAllMatches(seg) {
				if matchHit(regCities[seg[loc[0]:loc[1]]]) {
					return true
				}
			}
			for _, loc := range regProvinceMatcher.findAllMatches(seg) {
				if matchHit(regProvinces[seg[loc[0]:loc[1]]]) {
					return true
				}
			}
		}
	}
	return false
}

func cleanRegionHint(text string) string {
	if strings.TrimSpace(text) == "" {
		return ""
	}
	res := ResolveRegion(text)
	if res == "100000" {
		return ""
	}
	return res
}

// RegionHints carries optional document text/USCC/code hints used when raw location code is missing or incomplete.
type RegionHints struct {
	LocationRaw        string
	ConditionLocations []string
	BuyerName          string
	BuyerUSCC          string
	ProjectOwnerName   string
	ProjectOwnerUSCC   string
	Title              string
	Brief              string
	ProjectCode        string
	NoticeCode         string
	ApprovalCode       string
	SourceKey          string
}

// EffectiveRegionCodeWithHints resolves the authoritative GB/T 2260 region code with single-portal cross-check, text/code/source_key hints, and central defaults.
func EffectiveRegionCodeWithHints(rawCode, sourceID string, rightsTags []string, hints RegionHints) string {
	ensureInit()
	soleSource := strings.TrimSpace(sourceID)
	var pubSources []string
	if soleSource == "" {
		for _, tag := range rightsTags {
			if sid, ok := strings.CutPrefix(tag, "public:"); ok && sid != "" {
				pubSources = append(pubSources, sid)
			}
		}
		if len(pubSources) == 1 {
			soleSource = pubSources[0]
		}
	}
	fallback := SourceFallbackRegion(soleSource)
	if fallback == "" && len(pubSources) > 1 {
		agreed := ""
		conflict := false
		for _, sid := range pubSources {
			fb := SourceFallbackRegion(sid)
			if fb == "" {
				continue
			}
			if agreed == "" {
				agreed = fb
			} else if agreed != fb {
				conflict = true
				break
			}
		}
		if !conflict && agreed != "" {
			fallback = agreed
		}
	}
	skProv := ResolveRegionFromSourceKey(soleSource, hints.SourceKey)

	titleCore := ""
	if strings.TrimSpace(hints.Title) != "" {
		titleCore = StripAgencyAboutPrefix(hints.Title)
	}
	agencyPrefixCode := ""
	if titleCore != "" && titleCore != strings.TrimSpace(hints.Title) {
		if pos := strings.Index(hints.Title, titleCore); pos > 0 {
			if ap := ResolveRegion(hints.Title[:pos]); ap != "" && ap != "100000" {
				agencyPrefixCode = ap
			}
		}
	}

	pcodeRegion := ResolveRegionFromProjectCode(hints.ProjectCode)
	if pcodeRegion == "" {
		pcodeRegion = ResolveRegionFromProjectCode(hints.NoticeCode)
	}
	if pcodeRegion == "" {
		pcodeRegion = ResolveRegionFromProjectCode(hints.ApprovalCode)
	}

	refineTexts := make([]string, 0, 4+len(hints.ConditionLocations))
	refineTexts = append(refineTexts, hints.LocationRaw)
	refineTexts = append(refineTexts, hints.ConditionLocations...)
	refineTexts = append(refineTexts, hints.BuyerName, hints.ProjectOwnerName, titleCore)

	if code := strings.TrimSpace(rawCode); code != "" {
		if fallback != "" && IsSixDigits(code) && IsSixDigits(fallback) && code[:2] != fallback[:2] {
			return refineProvinceDistrict(fallback, refineTexts)
		}
		if skProv != "" && IsSixDigits(code) && IsSixDigits(skProv) && code[:2] != skProv[:2] {
			code = skProv
		}
		if IsSixDigits(code) {
			locCode := cleanRegionHint(hints.LocationRaw)
			titleCode := cleanRegionHint(titleCore)
			buyerComputed := false
			buyerCode := ""
			getBuyerCode := func() string {
				if !buyerComputed {
					buyerComputed = true
					if strings.TrimSpace(hints.BuyerName) != "" && !IsCentralSOEHQ(hints.BuyerName) {
						buyerCode = cleanRegionHint(hints.BuyerName)
					}
				}
				return buyerCode
			}
			ownerComputed := false
			ownerCode := ""
			getOwnerCode := func() string {
				if !ownerComputed {
					ownerComputed = true
					if strings.TrimSpace(hints.ProjectOwnerName) != "" && !IsCentralSOEHQ(hints.ProjectOwnerName) {
						ownerCode = cleanRegionHint(hints.ProjectOwnerName)
					}
				}
				return ownerCode
			}
			corridorTexts := make([]string, 0, 2+len(hints.ConditionLocations))
			corridorTexts = append(corridorTexts, titleCore, hints.LocationRaw)
			corridorTexts = append(corridorTexts, hints.ConditionLocations...)
			if hasCorridorCodeHit(code, corridorTexts) {
				condCodes := make([]string, 0, len(hints.ConditionLocations))
				isMuni := isDirectMuniProv(code)
				sameTarget := func(sig string) bool {
					if !IsSixDigits(sig) {
						return false
					}
					if isMuni {
						return sig[:2] == code[:2]
					}
					return !strings.HasSuffix(sig, "0000") && sig[:4] == code[:4]
				}
				diffTarget := func(sig string) bool {
					if !IsSixDigits(sig) || sig == "000000" || sig == "100000" {
						return false
					}
					if isMuni {
						return sig[:2] != code[:2]
					}
					return sig[:4] != code[:4]
				}
				nonCorridorMatch := sameTarget(locCode) ||
					sameTarget(titleCode) ||
					sameTarget(getBuyerCode()) ||
					sameTarget(getOwnerCode()) ||
					sameTarget(pcodeRegion)
				for _, cl := range hints.ConditionLocations {
					cc := cleanRegionHint(cl)
					if cc != "" {
						condCodes = append(condCodes, cc)
						if sameTarget(cc) {
							nonCorridorMatch = true
						}
					}
				}
				if !nonCorridorMatch {
					candidates := make([]string, 0, 7+len(condCodes))
					candidates = append(candidates, titleCode, locCode)
					candidates = append(candidates, condCodes...)
					candidates = append(candidates, pcodeRegion, getBuyerCode(), getOwnerCode(), fallback, skProv)
					for _, repl := range candidates {
						if diffTarget(repl) {
							return refineProvinceDistrict(repl, refineTexts)
						}
					}
				}
			}
			if IsSixDigits(locCode) && locCode[:2] == code[:2] && !strings.HasSuffix(locCode, "0000") && locCode[:4] != code[:4] {
				return refineProvinceDistrict(locCode, refineTexts)
			}
			if fallback == "" && skProv == "" && IsSixDigits(titleCode) && titleCode[:2] != code[:2] {
				bc := getBuyerCode()
				oc := getOwnerCode()
				codeCorroborated := (IsSixDigits(bc) && bc[:2] == code[:2]) ||
					(IsSixDigits(oc) && oc[:2] == code[:2])
				if !codeCorroborated {
					if IsSixDigits(bc) && bc[:2] == titleCode[:2] &&
						!strings.HasSuffix(bc, "0000") && strings.HasSuffix(titleCode, "0000") {
						return refineProvinceDistrict(bc, refineTexts)
					}
					return refineProvinceDistrict(titleCode, refineTexts)
				}
			}
			agencyContaminated := IsSixDigits(agencyPrefixCode) && agencyPrefixCode[:4] == code[:4]
			if IsSixDigits(titleCode) && titleCode[:2] == code[:2] && !strings.HasSuffix(titleCode, "0000") && titleCode[:4] != code[:4] {
				prefCorroborated := (!strings.HasSuffix(code, "0000") && !agencyContaminated && IsSixDigits(locCode) && locCode[:4] == code[:4]) ||
					(IsSixDigits(getBuyerCode()) && !strings.HasSuffix(getBuyerCode(), "0000") && getBuyerCode()[:4] == code[:4]) ||
					(IsSixDigits(getOwnerCode()) && !strings.HasSuffix(getOwnerCode(), "0000") && getOwnerCode()[:4] == code[:4])
				if agencyContaminated || !prefCorroborated {
					return refineProvinceDistrict(titleCode, refineTexts)
				}
			}
			if agencyContaminated || (skProv != "" && code == skProv) {
				for _, sameProv := range []string{locCode, pcodeRegion, titleCode, getBuyerCode(), getOwnerCode()} {
					if IsSixDigits(sameProv) && sameProv[:2] == code[:2] && !strings.HasSuffix(sameProv, "0000") &&
						(sameProv[:4] != code[:4] || strings.HasSuffix(code, "0000")) {
						return refineProvinceDistrict(sameProv, refineTexts)
					}
				}
			}
			if fallback != "" && code == fallback && IsSixDigits(pcodeRegion) &&
				pcodeRegion[:2] == code[:2] && !strings.HasSuffix(pcodeRegion, "0000") && pcodeRegion[:4] != code[:4] &&
				!(IsSixDigits(getBuyerCode()) && getBuyerCode()[:4] == code[:4]) &&
				!(IsSixDigits(titleCode) && titleCode[:4] == code[:4]) {
				return refineProvinceDistrict(pcodeRegion, refineTexts)
			}
		}
		return refineProvinceDistrict(code, refineTexts)
	}
	if fallback != "" {
		fbCandidates := make([]string, 0, 5+len(hints.ConditionLocations))
		fbCandidates = append(fbCandidates, hints.LocationRaw)
		fbCandidates = append(fbCandidates, hints.ConditionLocations...)
		if !IsCentralSOEHQ(hints.BuyerName) {
			fbCandidates = append(fbCandidates, hints.BuyerName)
		} else {
			fbCandidates = append(fbCandidates, "")
		}
		if !IsCentralSOEHQ(hints.ProjectOwnerName) {
			fbCandidates = append(fbCandidates, hints.ProjectOwnerName)
		} else {
			fbCandidates = append(fbCandidates, "")
		}
		fbCandidates = append(fbCandidates, titleCore, hints.Brief)
		for _, txt := range fbCandidates {
			if resolved := cleanRegionHint(txt); resolved != "" && resolved[:2] == fallback[:2] && !strings.HasSuffix(resolved, "0000") {
				return refineProvinceDistrict(resolved, refineTexts)
			}
		}
		if pcodeRegion != "" && pcodeRegion[:2] == fallback[:2] && !strings.HasSuffix(pcodeRegion, "0000") {
			return refineProvinceDistrict(pcodeRegion, refineTexts)
		}
		for _, pair := range [2][2]string{{hints.BuyerUSCC, hints.BuyerName}, {hints.ProjectOwnerUSCC, hints.ProjectOwnerName}} {
			if pair[0] != "" && !IsCentralSOEHQ(pair[1]) {
				if uc := ResolveRegionFromUSCC(pair[0]); uc != "" && uc[:2] == fallback[:2] && !strings.HasSuffix(uc, "0000") {
					return refineProvinceDistrict(uc, refineTexts)
				}
			}
		}
		return refineProvinceDistrict(fallback, refineTexts)
	}
	if skProv != "" {
		skCandidates := make([]string, 0, 5+len(hints.ConditionLocations))
		skCandidates = append(skCandidates, hints.LocationRaw)
		skCandidates = append(skCandidates, hints.ConditionLocations...)
		skCandidates = append(skCandidates, hints.BuyerName, hints.ProjectOwnerName, titleCore, hints.Brief)
		for _, txt := range skCandidates {
			if resolved := cleanRegionHint(txt); resolved != "" && resolved[:2] == skProv[:2] && !strings.HasSuffix(resolved, "0000") {
				return refineProvinceDistrict(resolved, refineTexts)
			}
		}
		if pcodeRegion != "" && pcodeRegion[:2] == skProv[:2] && !strings.HasSuffix(pcodeRegion, "0000") {
			return refineProvinceDistrict(pcodeRegion, refineTexts)
		}
		for _, pair := range [2][2]string{{hints.BuyerUSCC, hints.BuyerName}, {hints.ProjectOwnerUSCC, hints.ProjectOwnerName}} {
			if pair[0] != "" && !IsCentralSOEHQ(pair[1]) {
				if uc := ResolveRegionFromUSCC(pair[0]); uc != "" && uc[:2] == skProv[:2] && !strings.HasSuffix(uc, "0000") {
					return refineProvinceDistrict(uc, refineTexts)
				}
			}
		}
		return refineProvinceDistrict(skProv, refineTexts)
	}
	centralHit := ""
	type candidateSpec struct {
		structured bool
		text       string
	}
	candidates := make([]candidateSpec, 0, 5+len(hints.ConditionLocations))
	candidates = append(candidates, candidateSpec{true, hints.LocationRaw})
	for _, cloc := range hints.ConditionLocations {
		candidates = append(candidates, candidateSpec{true, cloc})
	}
	candidates = append(candidates,
		candidateSpec{true, hints.BuyerName},
		candidateSpec{true, hints.ProjectOwnerName},
		candidateSpec{false, titleCore},
		candidateSpec{false, hints.Brief},
	)
	for _, c := range candidates {
		if strings.TrimSpace(c.text) == "" {
			continue
		}
		resolved := ResolveRegion(c.text)
		if resolved == "100000" {
			// Only trust "100000" from structured location/buyer/owner fields, not generic free-text titles.
			if c.structured && centralHit == "" {
				centralHit = "100000"
			}
		} else if resolved != "" {
			return refineProvinceDistrict(resolved, refineTexts)
		}
	}
	if pcodeRegion != "" {
		return refineProvinceDistrict(pcodeRegion, refineTexts)
	}
	if centralHit == "" && (IsCentralSOEHQ(hints.BuyerName) || IsCentralSOEHQ(hints.ProjectOwnerName)) {
		centralHit = "100000"
	}
	if hints.BuyerUSCC != "" && !IsCentralSOEHQ(hints.BuyerName) {
		if usccCode := ResolveRegionFromUSCC(hints.BuyerUSCC); usccCode != "" {
			return refineProvinceDistrict(usccCode, refineTexts)
		}
	}
	if hints.ProjectOwnerUSCC != "" && !IsCentralSOEHQ(hints.ProjectOwnerName) {
		if usccCode := ResolveRegionFromUSCC(hints.ProjectOwnerUSCC); usccCode != "" {
			return refineProvinceDistrict(usccCode, refineTexts)
		}
	}
	if centralHit != "" {
		return centralHit
	}
	return SourceDefaultRegion(soleSource)
}

// EffectiveRegionCode resolves the authoritative GB/T 2260 region code with single-portal cross-check.
func EffectiveRegionCode(rawCode, sourceID string, rightsTags []string) string {
	return EffectiveRegionCodeWithHints(rawCode, sourceID, rightsTags, RegionHints{})
}
