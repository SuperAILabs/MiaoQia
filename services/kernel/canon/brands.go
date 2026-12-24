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
	low          string
	needLeft     bool
	needRight    bool
	isTwoCharCJK bool
}

type compiledModelPrefix struct {
	low         string
	canonical   string
	medicalOnly bool
	runeLen     int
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
	brandConglomerateShared map[string]bool
	brandSpecs              []compiledBrandSpec
	brandModelPrefixes      []compiledModelPrefix
	brandNoiseExactFolded   map[string]bool
	brandNoiseSubstrings    []string
	brandNoisePatterns      []*regexp.Regexp
	brandPaiExempt          map[string]bool
	brandMinRunes           int
	brandMaxRunes           int
	brandMaxBytes           int
	brandGeoPrefixSet       map[string]bool
	brandDengExemptStems    = map[string]bool{
		"一": true, "二": true, "三": true, "四": true, "五": true,
		"六": true, "七": true, "八": true, "九": true, "十": true,
		"特": true, "优": true, "同": true, "平": true, "中": true,
		"初": true, "高": true, "上": true, "下": true, "低": true,
	}
	brandGenericGeoRemNouns = map[string]bool{
		"公司": true, "医疗": true, "器械": true, "设备": true, "仪器": true, "科技": true,
		"生物": true, "系统": true, "电子": true, "产品": true, "品牌": true, "国产品牌": true,
	}
	brandGeoSepRe = regexp.MustCompile(`^([^\s/／·\-—]{2,8})[\s/／·\-—]+(.+)$`)
)

func stripBrandDengAndPai(raw string) string {
	s := strings.TrimSpace(raw)
	for i := 0; i < 2; i++ {
		prev := s
		if strings.HasSuffix(s, "等品牌") && utf8.RuneCountInString(s) >= 5 {
			s = strings.TrimSpace(strings.TrimSuffix(s, "等品牌"))
		} else if strings.HasSuffix(s, "等") && utf8.RuneCountInString(s) >= 3 {
			stem := strings.TrimSpace(strings.TrimSuffix(s, "等"))
			if utf8.RuneCountInString(stem) >= 2 && !brandDengExemptStems[stem] {
				s = stem
			}
		}
		if utf8.RuneCountInString(s) >= 3 && strings.HasSuffix(s, "牌") &&
			!strings.HasSuffix(s, "品牌") && !brandPaiExempt[s] {
			s = strings.TrimSpace(strings.TrimSuffix(s, "牌"))
		}
		if s == prev {
			break
		}
	}
	return s
}

func cleanBrandSurface(raw string) string {
	spaced := strings.Join(strings.Fields(ToHalfwidthASCII(raw)), " ")
	base := stripBrandDengAndPai(spaced)
	if base == "" {
		return ""
	}
	compact := StripCJKInnerSpaces(base)
	if _, ok := brandTierAExact[strings.ToLower(compact)]; ok {
		return compact
	}
	if m := brandGeoSepRe.FindStringSubmatch(base); len(m) == 3 {
		if brandGeoPrefixSet[m[1]] {
			rem := StripCJKInnerSpaces(stripBrandDengAndPai(m[2]))
			if utf8.RuneCountInString(rem) >= 2 && !brandGenericGeoRemNouns[rem] {
				return rem
			}
		}
	}
	compactRunes := utf8.RuneCountInString(compact)
	for _, pref := range orgRegionPrefixes {
		if compactRunes > utf8.RuneCountInString(pref)+1 && strings.HasPrefix(compact, pref) {
			tail := strings.TrimPrefix(compact, pref)
			if _, ok := brandTierAExact[strings.ToLower(tail)]; ok {
				return tail
			}
		}
	}
	return compact
}

// CleanModelSurface strips trailing enumeration suffixes ('等'/'等型号') from model strings.
func CleanModelSurface(raw string) string {
	s := strings.Join(strings.Fields(raw), " ")
	if s == "" {
		return ""
	}
	if strings.HasSuffix(s, "等型号") && utf8.RuneCountInString(s) >= 5 {
		return strings.TrimSpace(strings.TrimSuffix(s, "等型号"))
	}
	if strings.HasSuffix(s, "等") && utf8.RuneCountInString(s) >= 3 {
		stem := strings.TrimSpace(strings.TrimSuffix(s, "等"))
		if stem != "" && !brandDengExemptStems[stem] {
			hasASCIIAlnum := false
			for i := 0; i < len(stem); i++ {
				if isASCIIAlnum(stem[i]) {
					hasASCIIAlnum = true
					break
				}
			}
			if hasASCIIAlnum || utf8.RuneCountInString(stem) >= 3 {
				return stem
			}
		}
	}
	return s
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

func isTwoCharCJK(s string) bool {
	r0, w0 := utf8.DecodeRuneInString(s)
	if w0 <= 0 || !isCJK(r0) || w0 >= len(s) {
		return false
	}
	r1, w1 := utf8.DecodeRuneInString(s[w0:])
	return w1 > 0 && isCJK(r1) && w0+w1 == len(s)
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
			low:          low,
			needLeft:     isASCIIAlnum(low[0]),
			needRight:    isASCIIAlnum(low[len(low)-1]),
			isTwoCharCJK: isTwoCharCJK(low),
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
	brandModelPrefixes = brandModelPrefixes[:0]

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
		canFolded := strings.ToLower(StripCJKInnerSpaces(item.Canonical))
		brandTierAExact[canFolded] = item.Canonical

		for _, a := range item.Aliases {
			folded := strings.ToLower(StripCJKInnerSpaces(a))
			brandTierAExact[folded] = item.Canonical
		}
		medCtx := item.ContextAliases["medical"]
		for _, ma := range medCtx {
			folded := strings.ToLower(StripCJKInnerSpaces(ma))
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
		for _, mp := range item.ModelPrefixes {
			low := strings.ToLower(StripCJKInnerSpaces(ToHalfwidthASCII(mp)))
			if low != "" {
				brandModelPrefixes = append(brandModelPrefixes, compiledModelPrefix{low: low, canonical: item.Canonical, medicalOnly: false, runeLen: utf8.RuneCountInString(low)})
			}
		}
		for _, mp := range item.ContextModelPrefixes["medical"] {
			low := strings.ToLower(StripCJKInnerSpaces(ToHalfwidthASCII(mp)))
			if low != "" {
				brandModelPrefixes = append(brandModelPrefixes, compiledModelPrefix{low: low, canonical: item.Canonical, medicalOnly: true, runeLen: utf8.RuneCountInString(low)})
			}
		}
	}
	slices.SortStableFunc(brandModelPrefixes, func(a, b compiledModelPrefix) int {
		if a.runeLen != b.runeLen {
			return b.runeLen - a.runeLen
		}
		return 0
	})

	brandNoiseExactFolded = make(map[string]bool, len(cfg.TierBNoiseExact))
	for _, x := range cfg.TierBNoiseExact {
		folded := strings.ToLower(StripCJKInnerSpaces(x))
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
	brandConglomerateShared = make(map[string]bool, len(cfg.ConglomerateSharedBrands))
	for _, b := range cfg.ConglomerateSharedBrands {
		if t := strings.TrimSpace(b); t != "" {
			brandConglomerateShared[t] = true
		}
	}
	brandGeoPrefixSet = make(map[string]bool, len(orgRegionPrefixes))
	for _, p := range orgRegionPrefixes {
		brandGeoPrefixSet[p] = true
	}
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

var (
	cjkBrandValidNextChars = func() map[rune]bool {
		const s = "医疗生物医用电子科技仪器设备器械系统软件信息智能股份有限公集团中国北京上海深圳广州原装进口国产" +
			"牌等系款型全自便多多彩超监呼麻生血心除输注灯床台机镜泵车柜箱板屏线探耗试网光电声波热冷气液药检" +
			"测分析成像扫描打印复印传存算云安防摄录控服务交换路由终端显示笔记本专用通新老高低中大小重轻单双三四" +
			"五六八十数字模拟便携移动固定立卧壁挂无有配套附件主副标准及或与和的之为是在含带共约至到品名厂家商产" +
			"供应经销代理售后维修保养升级改造调培科北上深广华东南西磁" +
			"手精核空净消灭内腹胃肠眼牙口骨急护发变微激红紫投音视会办平一门停道冰烘洗锅燃厨餐家表阀管缆杆" +
			"幕墙材料剂片膜纸卡锁船具租列版类式级架桌椅垫罩头刀剪钳针枪粉胶油鲲昇脑肺肝肾免凝尿痰妇产儿软硬" +
			"设智信康"
		m := make(map[rune]bool, utf8.RuneCountInString(s))
		for _, r := range s {
			m[r] = true
		}
		return m
	}()
	cjkBrandCorpTailStarts = map[string]bool{
		"科技": true, "电子": true, "生物": true, "医疗": true, "器械": true, "有限": true,
		"股份": true, "信息": true, "智能": true, "健康": true, "设备": true, "仪器": true,
		"实业": true, "商贸": true, "贸易": true, "建设": true, "工程": true, "发展": true,
		"投资": true, "集团": true, "公司": true, "医药": true, "诊断": true, "技术": true,
	}
	cjkBrandCorpPrefixAllow = []string{
		"医疗", "生物", "医用", "电子", "科技", "仪器", "设备", "器械", "系统", "软件",
		"信息", "智能", "股份", "有限", "公司", "集团", "中国", "北京", "上海", "深圳",
		"广州", "原装", "进口", "国产", "临床", "诊断", "生命", "健康", "医学", "数字",
		"智慧", "网络", "通讯", "通信", "能源", "技术", "康复",
	}
)

func aliasMatchesWithBoundaries(hay, hayLow, alias string) bool {
	if alias == "" {
		return false
	}
	aliasLow := strings.ToLower(alias)
	return compiledAliasMatchesWithBoundaries(hayLow, compiledBrandAlias{
		low:          aliasLow,
		needLeft:     isASCIIAlnum(aliasLow[0]),
		needRight:    isASCIIAlnum(aliasLow[len(aliasLow)-1]),
		isTwoCharCJK: isTwoCharCJK(aliasLow),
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
		if okLeft && okRight && alias.isTwoCharCJK {
			end := idx + alen
			if end < len(hayLow) {
				nxt, w0 := utf8.DecodeRuneInString(hayLow[end:])
				if isCJK(nxt) {
					if !cjkBrandValidNextChars[nxt] {
						okRight = false
					} else {
						rem := hayLow[end:]
						r1, w1 := utf8.DecodeRuneInString(rem[w0:])
						r2, w2 := utf8.DecodeRuneInString(rem[w0+w1:])
						if w0 > 0 && w1 > 0 && w2 > 0 && r1 != utf8.RuneError && r2 != utf8.RuneError {
							tail := rem[w0 : w0+w1+w2]
							if cjkBrandCorpTailStarts[tail] {
								allowed := false
								for _, pfx := range cjkBrandCorpPrefixAllow {
									if strings.HasPrefix(rem, pfx) {
										allowed = true
										break
									}
								}
								if !allowed {
									okRight = false
								}
							}
						}
					}
				}
			}
		}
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
	normText := StripCJKInnerSpaces(text)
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

// InferBrandFromModel infers a canonical Tier A brand from curated model/series prefixes without polluting aliases.
func InferBrandFromModel(text string, isMedical bool) string {
	ensureInit()
	if strings.TrimSpace(text) == "" {
		return ""
	}
	hayLow := strings.ToLower(StripCJKInnerSpaces(ToHalfwidthASCII(text)))
	hlen := len(hayLow)
	for _, mp := range brandModelPrefixes {
		if mp.medicalOnly && !isMedical {
			continue
		}
		plen := len(mp.low)
		start := 0
		for start <= hlen-plen {
			rel := strings.Index(hayLow[start:], mp.low)
			if rel < 0 {
				break
			}
			idx := start + rel
			okLeft := idx == 0 || !isASCIIAlnum(hayLow[idx-1])
			end := idx + plen
			var okRight bool
			if end == hlen {
				okRight = true
			} else {
				nxt := hayLow[end]
				lastRune, _ := utf8.DecodeLastRuneInString(mp.low)
				isAlphaOrNonASCII := (lastRune >= 'a' && lastRune <= 'z') || (lastRune >= 'A' && lastRune <= 'Z') || lastRune > 127
				okRight = !isASCIIAlnum(nxt) || ((nxt >= '0' && nxt <= '9') && isAlphaOrNonASCII)
			}
			if okLeft && okRight {
				return mp.canonical
			}
			start = idx + 1
		}
	}
	return ""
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

// IsConglomerateSharedBrand reports whether canonical Tier A brand spans multiple unrelated divisions.
func IsConglomerateSharedBrand(canonical string) bool {
	ensureInit()
	return brandConglomerateShared[strings.TrimSpace(canonical)]
}
