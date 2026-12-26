package canon

import (
	"cmp"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
)

var (
	smeNegatedMarkers     []string
	smeNonReservedMarkers []string
	smePositiveCues       []string
	smeOnlyLimitPrefixes  []string
	smeOnlyLimitTargets   []string
	smeOnlyLimitMaxGap    int
	smeCheckedBoxChars    string
	smeUncheckedBoxChars  string
	smeStripGlyphChars    string
	smeStandaloneRTargets []string
	smeTitleSuffixRe      *regexp.Regexp
	smePolicyCueRe        *regexp.Regexp
	smeUncheckedClauseRe  *regexp.Regexp

	oemAuthReqPosRe  *regexp.Regexp
	oemAuthReqNegRe  *regexp.Regexp
	nonOEMAuthMaskRe = regexp.MustCompile(`(?:总公司|上级公司|上级单位|母公司|集团公司|总院|法定代表人|法人|负责人|分支机构|分公司|委托人|委托代理人)[^。；;，,\n]{0,20}(?:合法有效的)?授权(?:委托)?(?:书|函|文件|证明)?|(?:合法有效的)?授权(?:委托)?(?:书|函|文件|证明)?[^。；;，,\n]{0,16}(?:总公司|上级公司|上级单位|母公司|法定代表人|委托人|委托代理人|分支机构|分公司)`)

	nonEligibilityLabelPrefixRe   = regexp.MustCompile(`^(?:(?:\d+[.．、]?|[（(][一二三四五六七八九十\d]+[）)])?)?(?:其他(?:资格)?要求|特定资格要求|资格要求|备注|说明)[：:]`)
	nonEligibilityURLRe           = regexp.MustCompile(`(?i)^(?:https?://|www\.)\S+$`)
	nonEligibilityAnyURLRe        = regexp.MustCompile(`(?i)(?:https?://|www\.[A-Za-z0-9.-]+\.[A-Za-z]{2,})`)
	nonEligibilityProcURLCueRe    = regexp.MustCompile(`(?:下载|获取|递交|上传|交易平台网站|交易中心网站|文件地址|网络地址)`)
	nonEligibilityCreditGuardRe   = regexp.MustCompile(`(?i)(?:creditchina|ccgp\.gov|gsxt\.gov|zxgk\.court|失信|信用|资质|许可|经营范围|业绩|纳税|社保|违法|违规|注册登记)`)
	nonEligibilityDateTimeRangeRe = regexp.MustCompile(`^\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?(?:\s*(?:至|到|~|～|-|—)\s*(?:\d{4}\s*[-/年]\s*)?\d{1,2}\s*[-/月]\s*\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?)?[。；;\s]*$`)
	nonEligibilityTimeRangeRe     = regexp.MustCompile(`^(?:每天|每日|上午|下午)?\s*\d{1,2}:\d{2}\s*(?:至|到|~|～|-|—)\s*(?:每天|每日|上午|下午)?\s*\d{1,2}:\d{2}[。；;\s]*$`)
	nonEligibilityEmptyXrefRe     = regexp.MustCompile(`^(?:具体(?:内容|要求)|资格要求|其他要求)?详?见(?:本(?:项目|次))?(?:招标|采购|磋商|谈判|询价|资格预审|竞价)?(?:公告|文件|附件|正文|相关规定|有关规定)(?:[（(][^）)]{1,24}[）)])?[。；;\s]*$`)
	nonEligibilitySubmissionRe    = regexp.MustCompile(`^(?:电子)?(?:投标|响应|磋商|谈判|询价|资格预审)?(?:文件)?(?:的)?(?:递交|上传|解密|提交|获取|下载|发售)(?:方式|时间|期限|截止时间|地点|网址|网络地址|平台)[：:]|^(?:下载|获取|查阅|购买)[^。；;\n]{0,24}(?:网络地址|网址|网站|地址|链接|平台)[：:]|^(?:投标人|供应商|申请人)应在(?:投标|响应)?截止时间前通过[^。；;\n]{0,60}(?:递交|上传|提交)电子(?:投标|响应|申请)文件[。；;\s]*$|^(?:在线递交|网上递交|电子递交|线上获取|网上下载|免费下载|在线获取|现场递交)[。；;\s]*$`)

	junkLotPrefixChars    string
	junkLotClausePrefixes []string
	junkLotClauseSubstrs  []string

	smeSpaceRe          = regexp.MustCompile(`\s+`)
	branchOrgSuffixRe   = regexp.MustCompile(`(公司|集团|院|所)(?:[（(]?[\p{Han}A-Za-z0-9]{1,10}[）)]?)?(?:分公司|办事处|营业部|代表处)$`)
	reqJunkHeaderRe          = regexp.MustCompile(`^(?:(?:\d+[.．、]?|[（(][一二三四五六七八九十\d]+[）)])\s*)?(?:投标人|申请人|供应商)?(?:基本|特定|一般|通用|专用)?(?:资格|资质|业绩|信誉|信用|财务|项目经理|项目负责人|人员|设备|其他|落实政府采购政策需满足的资格|本项目的特定资格)(?:要求|条件|审查)?[：:。；;]*$`)
	reqPureNumRe             = regexp.MustCompile(`^\d+(?:\.\d+)*$`)
	consortiumReqQARe        = regexp.MustCompile(`是否接受联合体(?:投标|响应|参与)?[：:]\s*(是|否|接受|不接受|允许|不允许)(?:$|[（(，,。；;、])`)
	consortiumReqClauseRe    = regexp.MustCompile(`(?:^|[。；;、.．：:①②③④⑤⑥⑦⑧⑨⑩\d])(?:本项目|本次招标|本次采购|本标段)?(?:是否)?(不接受|不允许|接受|允许)联合体(?:投标|响应|参与)?(?:$|[（(，,。；;、\s])`)
	canonChinaTZ             = time.FixedZone("CST", 8*3600)
)

func initPolicy(b *contractcanon.Bundle) {
	sme := b.Taxonomy.SMEPolicyRules
	oem := b.Taxonomy.OEMAuthRules
	junk := b.Taxonomy.JunkLotNameRules

	smeNegatedMarkers = append([]string(nil), sme.NegatedMarkers...)
	smeNonReservedMarkers = append([]string(nil), sme.NonReservedMarkers...)
	smePositiveCues = append([]string(nil), sme.PositiveCues...)
	if len(smePositiveCues) == 0 {
		smePositiveCues = []string{"专门面向", "预留"}
	}
	smeOnlyLimitPrefixes = append([]string(nil), sme.OnlyLimitPrefixes...)
	if len(smeOnlyLimitPrefixes) == 0 {
		smeOnlyLimitPrefixes = []string{"仅限", "仅面向"}
	}
	smeOnlyLimitTargets = append([]string(nil), sme.OnlyLimitTargets...)
	if len(smeOnlyLimitTargets) == 0 {
		smeOnlyLimitTargets = []string{"中小", "小微", "小型", "微型"}
	}
	smeOnlyLimitMaxGap = sme.OnlyLimitMaxGap
	if smeOnlyLimitMaxGap <= 0 {
		smeOnlyLimitMaxGap = 6
	}
	smeCheckedBoxChars = sme.CheckedBoxChars
	if smeCheckedBoxChars == "" {
		smeCheckedBoxChars = "■☑✓√þ"
	}
	smeUncheckedBoxChars = sme.UncheckedBoxChars
	if smeUncheckedBoxChars == "" {
		smeUncheckedBoxChars = "□¨£￡"
	}
	smeStripGlyphChars = sme.StripGlyphChars
	if smeStripGlyphChars == "" {
		smeStripGlyphChars = "￡£■□☑√✓●◆▪·þ¨▇"
	}
	smeStandaloneRTargets = append([]string(nil), sme.StandaloneRTargets...)
	slices.SortFunc(smeStandaloneRTargets, func(a, b string) int {
		return cmp.Compare(utf8.RuneCountInString(b), utf8.RuneCountInString(a))
	})

	sfxQuoted := make([]string, 0, len(sme.TitleSuffixes))
	for _, s := range sme.TitleSuffixes {
		sfxQuoted = append(sfxQuoted, regexp.QuoteMeta(s))
	}
	if len(sfxQuoted) == 0 {
		sfxQuoted = []string{"项目", "公告", "公示"}
	}
	smeTitleSuffixRe = regexp.MustCompile(`(?:` + strings.Join(sfxQuoted, "|") + `)[。；，,！!]*$`)

	cueQuoted := make([]string, 0, len(sme.PolicyCues))
	for _, c := range sme.PolicyCues {
		cueQuoted = append(cueQuoted, regexp.QuoteMeta(c))
	}
	if len(cueQuoted) > 0 {
		smePolicyCueRe = regexp.MustCompile(strings.Join(cueQuoted, "|"))
	} else {
		smePolicyCueRe = regexp.MustCompile(`专门面向`)
	}
	smeUncheckedClauseRe = regexp.MustCompile(
		`[` + regexp.QuoteMeta(smeUncheckedBoxChars) + `]\s*[^` + regexp.QuoteMeta(smeCheckedBoxChars+smeUncheckedBoxChars) + `。；;，,\n]+`,
	)

	actorParts := make([]string, 0, len(oem.ActorCues))
	for _, a := range oem.ActorCues {
		actorParts = append(actorParts, regexp.QuoteMeta(a))
	}
	var modPat strings.Builder
	for _, m := range oem.ScopeModifiers {
		modPat.WriteString(`(?:`)
		modPat.WriteString(regexp.QuoteMeta(m))
		modPat.WriteString(`)?`)
	}
	nounParts := make([]string, 0, len(oem.AuthNouns))
	for _, n := range oem.AuthNouns {
		nounParts = append(nounParts, regexp.QuoteMeta(n))
	}
	standaloneParts := make([]string, 0, len(oem.StandaloneAuthCues))
	for _, s := range oem.StandaloneAuthCues {
		switch s {
		case "授权书", "授权函", "授权文件", "售后服务承诺函":
			nounParts = append(nounParts, regexp.QuoteMeta(s))
		default:
			standaloneParts = append(standaloneParts, regexp.QuoteMeta(s))
		}
	}
	oemPosPat := `(?:` + strings.Join(actorParts, "|") + `)[^。；;\n]{0,18}` + modPat.String() + `(?:` + strings.Join(nounParts, "|") + `)`
	if len(standaloneParts) > 0 {
		oemPosPat += `|` + strings.Join(standaloneParts, "|")
	}
	oemAuthReqPosRe = regexp.MustCompile(oemPosPat)

	negParts := make([]string, 0, len(oem.NegCues))
	for _, n := range oem.NegCues {
		negParts = append(negParts, regexp.QuoteMeta(n))
	}
	if len(negParts) > 0 {
		oemAuthReqNegRe = regexp.MustCompile(strings.Join(negParts, "|"))
	} else {
		oemAuthReqNegRe = regexp.MustCompile(`无需提供`)
	}

	junkLotPrefixChars = junk.PrefixGlyphs
	if junkLotPrefixChars == "" {
		junkLotPrefixChars = "□■☑✓√¨£￡"
	}
	junkLotClausePrefixes = append([]string(nil), junk.ClausePrefixes...)
	junkLotClauseSubstrs = append([]string(nil), junk.ClauseSubstrings...)
}

func isStandaloneRBoundary(r rune) bool {
	return r == ' ' || r == '\t' || r == '\n' || r == '\r' || r == '：' || r == ':' || r == '，' || r == ','
}

func hasCheckedSMEMarker(text string) bool {
	for _, r := range text {
		if strings.ContainsRune(smeCheckedBoxChars, r) {
			return true
		}
	}
	for i := 0; i < len(text); i++ {
		if text[i] != 'R' {
			continue
		}
		if i > 0 {
			prev, _ := utf8.DecodeLastRuneInString(text[:i])
			if !isStandaloneRBoundary(prev) {
				continue
			}
		}
		after := text[i+1:]
		for _, tgt := range smeStandaloneRTargets {
			if strings.HasPrefix(after, tgt) {
				return true
			}
		}
	}
	return false
}

func stripStandaloneR(text string) string {
	var out strings.Builder
	out.Grow(len(text))
	for i := 0; i < len(text); {
		if text[i] == 'R' {
			okPrev := i == 0
			if !okPrev {
				prev, _ := utf8.DecodeLastRuneInString(text[:i])
				okPrev = isStandaloneRBoundary(prev)
			}
			if okPrev {
				after := text[i+1:]
				matched := false
				for _, tgt := range smeStandaloneRTargets {
					if strings.HasPrefix(after, tgt) {
						matched = true
						break
					}
				}
				if matched {
					out.WriteByte(' ')
					i++
					continue
				}
			}
		}
		r, w := utf8.DecodeRuneInString(text[i:])
		out.WriteRune(r)
		i += w
	}
	return out.String()
}

var (
	smeTemplateVarRe = regexp.MustCompile(`\$\{([^{}]{1,200})\}`)
	smeHanCharRe     = regexp.MustCompile(`\p{Han}`)
)

func unwrapTemplateVars(s string) string {
	if !strings.Contains(s, "${") {
		return s
	}
	return smeTemplateVarRe.ReplaceAllStringFunc(s, func(match string) string {
		inner := match[2 : len(match)-1]
		if smeHanCharRe.MatchString(inner) {
			return inner
		}
		return ""
	})
}

// CleanCheckboxPolicy strips checkbox glyphs, unchecked clauses, and inline CMS ${...} placeholders from condition strings.
func CleanCheckboxPolicy(s string) string {
	ensureInit()
	cleaned := strings.TrimSpace(unwrapTemplateVars(s))
	if cleaned == "" {
		return ""
	}
	hasChecked := false
	for _, r := range cleaned {
		if strings.ContainsRune(smeCheckedBoxChars, r) {
			hasChecked = true
			break
		}
	}
	if (strings.ContainsRune(cleaned, '□') || strings.ContainsRune(cleaned, '\uf06f')) && !hasChecked && !strings.ContainsRune(cleaned, '￡') {
		return ""
	}
	if hasChecked {
		hasUnchecked := false
		for _, r := range cleaned {
			if strings.ContainsRune(smeUncheckedBoxChars, r) {
				hasUnchecked = true
				break
			}
		}
		if hasUnchecked {
			cleaned = smeUncheckedClauseRe.ReplaceAllString(cleaned, " ")
		}
	}
	cleaned = strings.Map(func(r rune) rune {
		if strings.ContainsRune(smeStripGlyphChars, r) {
			return ' '
		}
		return r
	}, cleaned)
	cleaned = smeSpaceRe.ReplaceAllString(cleaned, " ")
	cleaned = strings.ReplaceAll(cleaned, " ：", "：")
	cleaned = strings.ReplaceAll(cleaned, "： ", "：")
	cleaned = strings.ReplaceAll(cleaned, " 。", "。")
	return strings.TrimSpace(cleaned)
}

// IsJunkRequirementText returns true if a requirement clause is a bare header, pure section code, empty colon stub, or <=4-rune fragment.
func IsJunkRequirementText(raw string) bool {
	s := strings.TrimSpace(raw)
	if s == "" {
		return true
	}
	compact := smeSpaceRe.ReplaceAllString(s, "")
	if utf8.RuneCountInString(compact) <= 4 {
		return true
	}
	if reqPureNumRe.MatchString(compact) {
		return true
	}
	if strings.HasSuffix(compact, "：") || strings.HasSuffix(compact, ":") {
		return true
	}
	return reqJunkHeaderRe.MatchString(compact)
}

// DeriveConsortiumFromText extracts consortium allowance (allowed, ok) from requirement or condition clauses.
func DeriveConsortiumFromText(raw string) (bool, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false, false
	}
	compact := smeSpaceRe.ReplaceAllString(trimmed, "")
	if compact == "" || strings.HasPrefix(compact, "□") || strings.HasPrefix(compact, "\uf06f") {
		return false, false
	}
	if m := consortiumReqQARe.FindStringSubmatch(compact); len(m) == 2 {
		return m[1] == "是" || m[1] == "接受" || m[1] == "允许", true
	}
	if m := consortiumReqClauseRe.FindStringSubmatch(compact); len(m) == 2 {
		return m[1] == "接受" || m[1] == "允许", true
	}
	return false, false
}

// NormalizeDayPrecisionDocObtainEnd promotes midnight-CST day-precision doc_obtain_end instants to 23:59:59+08:00 UTC.
func NormalizeDayPrecisionDocObtainEnd(t time.Time, precision string) time.Time {
	if t.IsZero() {
		return t
	}
	if precision != "" && precision != "day" {
		return t
	}
	local := t.In(canonChinaTZ)
	if local.Hour() == 0 && local.Minute() == 0 && local.Second() == 0 && local.Nanosecond() == 0 {
		return time.Date(local.Year(), local.Month(), local.Day(), 23, 59, 59, 0, canonChinaTZ).UTC()
	}
	return t
}

// CleanSMEPolicy strips checkbox glyphs and unchecked boilerplate from an SME policy snippet.
func CleanSMEPolicy(s string) string {
	ensureInit()
	cleaned := strings.TrimSpace(s)
	if cleaned == "" {
		return ""
	}
	hasChecked := hasCheckedSMEMarker(cleaned)
	if (strings.ContainsRune(cleaned, '□') || strings.ContainsRune(cleaned, '\uf06f')) && !hasChecked && !strings.ContainsRune(cleaned, '￡') {
		return ""
	}
	if hasChecked {
		hasUnchecked := false
		for _, r := range cleaned {
			if strings.ContainsRune(smeUncheckedBoxChars, r) {
				hasUnchecked = true
				break
			}
		}
		if hasUnchecked {
			cleaned = smeUncheckedClauseRe.ReplaceAllString(cleaned, " ")
		}
	}
	cleaned = strings.Map(func(r rune) rune {
		if strings.ContainsRune(smeStripGlyphChars, r) {
			return ' '
		}
		return r
	}, cleaned)
	cleaned = stripStandaloneR(cleaned)
	cleaned = strings.TrimLeft(cleaned, "R ")
	cleaned = smeSpaceRe.ReplaceAllString(cleaned, " ")
	cleaned = strings.ReplaceAll(cleaned, " ：", "：")
	cleaned = strings.ReplaceAll(cleaned, "： ", "：")
	cleaned = strings.ReplaceAll(cleaned, " 。", "。")
	return strings.TrimSpace(cleaned)
}

// IsNegatedSMEPolicy returns true when an SME policy snippet negates or excludes SME reservation.
func IsNegatedSMEPolicy(s string) bool {
	ensureInit()
	compact := strings.Join(strings.Fields(s), "")
	if compact == "" {
		return false
	}
	norm := strings.ReplaceAll(strings.ReplaceAll(compact, "中小微企业", "中小企业"), "小微企业", "中小企业")
	if smeTitleSuffixRe.MatchString(compact) && !smePolicyCueRe.MatchString(compact) {
		return true
	}
	for _, marker := range smeNegatedMarkers {
		if strings.Contains(compact, marker) || strings.Contains(norm, marker) {
			return true
		}
	}
	if !strings.Contains(compact, "专门面向") {
		for _, marker := range smeNonReservedMarkers {
			if strings.Contains(compact, marker) || strings.Contains(norm, marker) {
				return true
			}
		}
	}
	return false
}

// ClassifySMEReserved returns (isReserved, hasSignal) for a raw SME policy text.
func ClassifySMEReserved(raw string) (bool, bool) {
	ensureInit()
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
	for _, cue := range smePositiveCues {
		if strings.Contains(compact, cue) {
			return true, true
		}
	}
	for _, pref := range smeOnlyLimitPrefixes {
		pos := 0
		for {
			idx := strings.Index(compact[pos:], pref)
			if idx < 0 {
				break
			}
			absEnd := pos + idx + len(pref)
			after := sliceRunes(compact[absEnd:], 0, smeOnlyLimitMaxGap+4)
			for _, tgt := range smeOnlyLimitTargets {
				if tIdx := strings.Index(after, tgt); tIdx >= 0 && utf8.RuneCountInString(after[:tIdx]) <= smeOnlyLimitMaxGap {
					return true, true
				}
			}
			pos = absEnd
		}
	}
	return false, false
}

// IsNonEligibilitySlotText rejects pure/procedural URLs, timestamp ranges, empty cross-references, and bid-submission boilerplate.
func IsNonEligibilitySlotText(raw string) bool {
	s := strings.TrimSpace(raw)
	if s == "" || IsJunkRequirementText(s) {
		return true
	}
	compact := smeSpaceRe.ReplaceAllString(s, "")
	body := nonEligibilityLabelPrefixRe.ReplaceAllString(compact, "")
	if body == "" {
		return true
	}
	if nonEligibilityAnyURLRe.MatchString(body) &&
		nonEligibilityProcURLCueRe.MatchString(body) &&
		!nonEligibilityCreditGuardRe.MatchString(body) {
		return true
	}
	return nonEligibilityURLRe.MatchString(body) ||
		nonEligibilityDateTimeRangeRe.MatchString(body) ||
		nonEligibilityTimeRangeRe.MatchString(body) ||
		nonEligibilityEmptyXrefRe.MatchString(body) ||
		nonEligibilitySubmissionRe.MatchString(body) ||
		nonEligibilitySubmissionRe.MatchString(compact)
}

// ExtractOEMAuthRequired inspects authorization requirement strings and returns (required, hasSignal).
func ExtractOEMAuthRequired(texts []string) (bool, bool) {
	ensureInit()
	for _, raw := range texts {
		t := strings.TrimSpace(raw)
		if t == "" || oemAuthReqNegRe.MatchString(t) {
			continue
		}
		masked := nonOEMAuthMaskRe.ReplaceAllString(t, " ")
		if oemAuthReqPosRe.MatchString(masked) {
			return true, true
		}
	}
	return false, false
}

// IsJunkLotName returns true when a parsed lot name is a checkbox glyph or clause fragment.
func IsJunkLotName(name string) bool {
	ensureInit()
	s := strings.TrimSpace(name)
	if s == "" {
		return false
	}
	firstRune, _ := utf8.DecodeRuneInString(s)
	if strings.ContainsRune(junkLotPrefixChars, firstRune) {
		return true
	}
	for _, pref := range junkLotClausePrefixes {
		if strings.HasPrefix(s, pref) {
			return true
		}
	}
	for _, sub := range junkLotClauseSubstrs {
		if strings.Contains(s, sub) {
			return true
		}
	}
	return false
}

// OwnerBrandsExactOrBranch returns canonical owned brands for an org name (optionally stripping branch suffixes).
func OwnerBrandsExactOrBranch(orgName string, allowBranchStrip bool) []string {
	ensureInit()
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

// ResolveSoleOEMBrands returns the shared OEM brand slice iff every winning bidder maps to the same non-empty OEM brand set.
func ResolveSoleOEMBrands(winnerNames []string) []string {
	ensureInit()
	var cleanWinners []string
	for _, w := range winnerNames {
		if trimmed := strings.TrimSpace(w); trimmed != "" {
			cleanWinners = append(cleanWinners, trimmed)
		}
	}
	if len(cleanWinners) == 0 {
		return nil
	}
	var firstSet map[string]bool
	var orderedFirst []string
	for _, w := range cleanWinners {
		ob := OwnerBrandsExactOrBranch(w, true)
		if len(ob) == 0 {
			return nil
		}
		cur := make(map[string]bool, len(ob))
		for _, b := range ob {
			cur[b] = true
		}
		if firstSet == nil {
			firstSet = cur
			orderedFirst = ob
			continue
		}
		if len(cur) != len(firstSet) {
			return nil
		}
		for b := range cur {
			if !firstSet[b] {
				return nil
			}
		}
	}
	return orderedFirst
}

// FilterOEMSingleWinnerBrands isolates single-OEM winner notices from unrelated competitor brands bundled in titles.
// Non-OEM dealers/integrators and mixed multi-brand awards are left untouched.
func FilterOEMSingleWinnerBrands(brands, winnerNames, awardedItemBrands []string, isMaintenance bool) []string {
	ensureInit()
	soleOEM := ResolveSoleOEMBrands(winnerNames)
	if len(soleOEM) == 0 {
		out := make([]string, 0, len(brands))
		for _, b := range brands {
			if strings.TrimSpace(b) != "" {
				out = append(out, b)
			}
		}
		return out
	}
	oemSet := make(map[string]bool, len(soleOEM))
	for _, b := range soleOEM {
		oemSet[b] = true
	}
	itemSet := make(map[string]bool, len(awardedItemBrands))
	for _, b := range awardedItemBrands {
		if trimmed := strings.TrimSpace(b); trimmed != "" {
			itemSet[trimmed] = true
		}
	}
	if len(itemSet) > 0 {
		var filtered []string
		for _, b := range brands {
			if itemSet[b] || oemSet[b] {
				filtered = append(filtered, b)
			}
		}
		if len(filtered) > 0 {
			return filtered
		}
		sorted := make([]string, 0, len(itemSet))
		for b := range itemSet {
			sorted = append(sorted, b)
		}
		slices.Sort(sorted)
		return sorted
	}
	var filtered []string
	for _, b := range brands {
		if oemSet[b] {
			filtered = append(filtered, b)
		}
	}
	if isMaintenance || len(filtered) > 0 {
		return filtered
	}
	return append([]string(nil), soleOEM...)
}

var (
	nonAwardRejectionCues = []string{
		"未入围",
		"未中标",
		"未成交",
		"否决投标",
		"被否决",
		"无效投标",
		"无效标",
		"不合格投标",
		"资格审查未通过",
		"评审未通过",
	}
	combinedAwardAndRejectionCues = []string{
		"中标结果及未中标",
		"中标及未中标",
		"入围及未入围",
		"中标候选人及未入围",
		"成交及未成交",
	}
)

// IsNonAwardRejectionTitle returns true when a notice title reports only rejected/disqualified/unshortlisted bidders.
func IsNonAwardRejectionTitle(title string) bool {
	t := strings.TrimSpace(title)
	if t == "" {
		return false
	}
	for _, cue := range combinedAwardAndRejectionCues {
		if strings.Contains(t, cue) {
			return false
		}
	}
	for _, cue := range nonAwardRejectionCues {
		if strings.Contains(t, cue) {
			return true
		}
	}
	return strings.Contains(t, "淘汰") && (strings.Contains(t, "公示") || strings.Contains(t, "公告"))
}

func sliceRunes(s string, start, maxRunes int) string {
	if start > 0 {
		i := 0
		for n := 0; n < start && i < len(s); n++ {
			_, w := utf8.DecodeRuneInString(s[i:])
			i += w
		}
		s = s[i:]
	}
	if maxRunes <= 0 {
		return ""
	}
	i := 0
	for n := 0; n < maxRunes && i < len(s); n++ {
		_, w := utf8.DecodeRuneInString(s[i:])
		i += w
	}
	return s[:i]
}
