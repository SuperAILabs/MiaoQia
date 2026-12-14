package canon

import (
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
)

// MaxOrgNameBytes caps canonical organization string byte length.
const MaxOrgNameBytes = 1024

var (
	orgJunkHeaders          map[string]bool
	orgBareGenericSuffixes  map[string]bool
	orgNonOrgLegalSuffixes  map[string]bool
	orgEsealRe                *regexp.Regexp
	orgGluedMetaTailRe        *regexp.Regexp
	orgGluedUnspacedMetaTailRe *regexp.Regexp
	orgGluedUnspacedPhoneTailRe *regexp.Regexp
	orgGluedClauseRe          *regexp.Regexp
	orgGluedPhoneRe         *regexp.Regexp
	orgEntityAnchorRe       *regexp.Regexp
	orgInvalidRe            *regexp.Regexp
	orgRealOrgSuffixRe      *regexp.Regexp
	orgFieldLabelSuffixRe   *regexp.Regexp
	orgPersonContactRe      *regexp.Regexp
	orgClauseRe             *regexp.Regexp
	orgProseRe              *regexp.Regexp
	orgEntityEndRe          *regexp.Regexp
	orgWinnerSplitRe        *regexp.Regexp
	orgWinnerPrefixRe       *regexp.Regexp
	orgConsortiumTailGlueRe   *regexp.Regexp
	orgCreditSuffixRe         *regexp.Regexp
	orgGluedBracketNoteTailRe *regexp.Regexp
	orgGluedPriceScoreTailRe  *regexp.Regexp
	orgSealSuffixRe           *regexp.Regexp
	orgBareUSCCSuffixRe       *regexp.Regexp
	orgInlineCJKBracketRe     *regexp.Regexp
	orgRoleSuffixRe           *regexp.Regexp
	orgEmptyParenSuffixRe   *regexp.Regexp
	orgNoConsortiumSuffixRe *regexp.Regexp
	orgBidForProjectRe      *regexp.Regexp
	orgPunctSplitRe           *regexp.Regexp
	orgSuffixSplitRe          *regexp.Regexp
	orgDashSplitRe            *regexp.Regexp
	orgDashSplitEntityEndRe   *regexp.Regexp
	orgPublicInstitutionEndRe *regexp.Regexp
	orgCorpEntityEndRe        *regexp.Regexp
	orgSpaceColonRe         = regexp.MustCompile(`[\s：:]+`)
	orgUnwrapPunctRe        = regexp.MustCompile(`[。；;！？：:]`)
	orgUnwrapCueRe          = regexp.MustCompile(`(?:联合体|牵头|成员|联系人|电话|地址|信用代码|报价|金额|标段)`)
	orgNewlineSplitRe       = regexp.MustCompile(`\r?\n`)
	orgAliasGroupsByKey     map[string][]string
	orgWriteAliasMap        map[string]string
	orgWritePrefixRules     []orgPrefixAliasRule
	orgRegionExactNames     map[string]bool
	orgRegionPrefixes       []string
	orgBareGeoZoneEndRe     = regexp.MustCompile(`(?:湖|山|河|江|海|湾|岛|港|镇|区|县|市|洲|城|园|谷|岭|坡|坝|桥|路|街|道|片区|新区|开发区|高新区|经开区|示范区|合作区|自贸区|度假区|风景名胜区|风景区|旅游区)$`)
	orgValidShortPublicRe   = regexp.MustCompile(`(?:[一二三四五六七八九十\d]+中|附中|附小|实小|职高|技校|幼|党校|体校|卫校|农校|商校|军区|战区|武警|海关|边检|海事|消防|公安|法院|检察院|纪委|监委|人大|政协|党委|市委|区委|县委|省委|团委|妇联|残联|科协|文联|侨联|工商联|总工会|红十字|社保|医保|公积金)$`)
	orgRolePrefixStripRe    = regexp.MustCompile(`^\s*(?:[①②③④⑤⑥⑦⑧⑨⑩]\s*|\d+[、.．]\s*)?(?:合同(?:签约)?主体|采购(?:人|单位)(?:名称)?|招标(?:人|单位)(?:名称)?|投标人(?:名称)?|中标(?:人|单位)名称|成交(?:人|单位)名称|供应商名称|招标代理机构(?:名称)?|采购代理机构(?:名称)?|代理机构(?:名称)?|建设单位(?:名称)?|项目业主(?:名称)?)\s*[：:]\s*`)
	orgOuterContractRoleRe  = regexp.MustCompile(`^\s*[（(]\s*(?:合同(?:签约)?主体|采购(?:人|单位)|招标(?:人|单位)|招标代理机构|采购代理机构)\s*[：:]\s*([^()（）]{2,}?)\s*[）)]\s*$`)
	orgParensKVTailRe       = regexp.MustCompile(`\s*[（(]\s*(?:合同(?:签约)?主体|成交价|中标价|投标报价|报价|金额|(?:评标|评审)(?:综合|总)?得分|(?:综合|总)得分|费率部分|下浮率?|让利|税率)\s*[：:][^()（）]*(?:[）)]|$)`)
	orgColonRateTailRe      = regexp.MustCompile(`[:：]\s*(?:费率部分|让利|下浮率?|折扣|(?:评标|评审)(?:综合|总)?得分|(?:综合|总)得分|投标总价|中标价|成交价).*$`)
	orgSuffixAnchoredKVRe   = regexp.MustCompile(`^(.{2,}?(?:公司|集团|企业|厂|院|校|学|局|厅|部|委|办|处|科|所|站|中心|馆|队|社|会|行|政府|街道|镇|乡|村|社区|学院|大学|中学|小学|银行|事务所|医院|分公司|支行|分行|营业部|分中心|管理处|项目部)(?:[（(][^（()）]{1,24}[）)])?(?:本级|机关)?[】\]]?)(?:\s*\d+[、.．]\s*|\s+|[、，,;；]+)?(?:招标代理机构|采购代理机构|代理机构|建设地点|综合监管部门|监管部门|证明材料|第二名称|曾用名|简称|又名|(?:评标|评审)(?:综合|总)?得分|(?:综合|总)得分|与评审有关的时间)\s*[：:].*$`)
	orgScoreTailRe          = regexp.MustCompile(`^(.{2,}?(?:公司|集团|企业|厂|院|校|学|局|厅|部|委|办|处|科|所|站|中心|馆|队|社|会|行|政府|街道|镇|乡|村|社区|学院|大学|中学|小学|银行|事务所|医院|分公司|支行|分行|营业部|分中心|管理处|项目部)(?:[（(][^（()）]{1,24}[）)])?(?:本级|机关)?[】\]]?)(?:\s*[,，、；;]?\s*|\s+)(?:评标|评审|综合|技术|商务)?得分\s*[:：=]?\s*\d.*$`)
	orgUnclosedParenKVRe    = regexp.MustCompile(`^(.{2,}?(?:公司|集团|企业|厂|院|校|学|局|厅|部|委|办|处|科|所|站|中心|馆|队|社|会|行|政府|街道|镇|乡|村|社区|学院|大学|中学|小学|银行|事务所|医院|分公司|支行|分行|营业部|分中心|管理处|项目部)(?:[（(][^（()）]{1,24}[）)])?(?:本级|机关)?)\s*[（(]\s*(?:合同(?:签约)?主体|成交价|中标价|投标报价|报价|金额|(?:评标|评审)(?:综合|总)?得分|(?:综合|总)得分|费率|下浮|让利|地址|电话|联系人|信用代码|统一社会).*$`)
	orgDirtyCircledOrKVRe   = regexp.MustCompile(`^[①②③④⑤⑥⑦⑧⑨⑩]|[:：=]|(?:评标|评审|综合|技术|商务)?得分\s*\d`)
	orgHospitalDualPlaqueRe = regexp.MustCompile(`^(.{2,}医院)[（(]([^()（）]{2,})[）)]$`)
	orgHospitalCampusEndRe  = regexp.MustCompile(`(?:院区|分院|东院|西院|南院|北院|总部|新区|门诊部?)$`)
)

type orgPrefixAliasRule struct {
	canonicalPrefix string
	aliasPrefixes   []string
}

// ToHalfwidthASCII converts fullwidth ASCII variants (FF01..FF5E) and ideographic spaces (3000) to ASCII.
func ToHalfwidthASCII(s string) string {
	if s == "" {
		return ""
	}
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		switch {
		case r >= 0xFF01 && r <= 0xFF5E:
			b.WriteRune(r - 0xFEE0)
		case r == 0x3000:
			b.WriteByte(' ')
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

// StripCJKInnerSpaces collapses whitespace and strips spaces between CJK runes and around parentheses.
func StripCJKInnerSpaces(s string) string {
	if s == "" {
		return ""
	}
	collapsed := strings.Join(strings.Fields(ToHalfwidthASCII(s)), " ")
	runes := []rune(collapsed)
	out := make([]rune, 0, len(runes))
	n := len(runes)
	for i, ch := range runes {
		if ch == ' ' {
			var prevCh, nextCh rune
			if len(out) > 0 {
				prevCh = out[len(out)-1]
			}
			if i+1 < n {
				nextCh = runes[i+1]
			}
			if (isCJK(prevCh) && isCJK(nextCh)) ||
				(isCJK(prevCh) && (nextCh == '(' || nextCh == ')')) ||
				((prevCh == '(' || prevCh == ')') && isCJK(nextCh)) ||
				prevCh == '(' ||
				nextCh == ')' {
				continue
			}
		}
		out = append(out, ch)
	}
	return strings.TrimSpace(string(out))
}

func initOrgs(b *contractcanon.Bundle) {
	cfg := b.Orgs
	orgJunkHeaders = make(map[string]bool, len(cfg.JunkHeaders))
	for _, h := range cfg.JunkHeaders {
		orgJunkHeaders[h] = true
	}
	orgBareGenericSuffixes = make(map[string]bool, len(cfg.BareGenericSuffixes))
	for _, s := range cfg.BareGenericSuffixes {
		orgBareGenericSuffixes[s] = true
	}
	orgNonOrgLegalSuffixes = make(map[string]bool, len(cfg.NonOrgLegalFormSuffixes))
	for _, s := range cfg.NonOrgLegalFormSuffixes {
		orgNonOrgLegalSuffixes[s] = true
	}
	p := cfg.Patterns
	orgEsealRe = regexp.MustCompile(p["eseal_placeholder_pattern"])
	orgGluedMetaTailRe = regexp.MustCompile(p["glued_meta_tail_pattern"])
	orgGluedUnspacedMetaTailRe = regexp.MustCompile(p["glued_unspaced_meta_tail_pattern"])
	orgGluedUnspacedPhoneTailRe = regexp.MustCompile(p["glued_unspaced_phone_tail_pattern"])
	orgGluedClauseRe = regexp.MustCompile(p["glued_clause_pattern"])
	orgGluedPhoneRe = regexp.MustCompile(p["glued_phone_pattern"])
	orgEntityAnchorRe = regexp.MustCompile(p["entity_anchor_pattern"])
	orgInvalidRe = regexp.MustCompile(p["invalid_pattern"])
	orgRealOrgSuffixRe = regexp.MustCompile(p["real_org_suffix_pattern"])
	orgFieldLabelSuffixRe = regexp.MustCompile(p["field_label_suffix_pattern"])
	orgPersonContactRe = regexp.MustCompile(p["person_contact_pattern"])
	orgClauseRe = regexp.MustCompile(p["clause_pattern"])
	orgProseRe = regexp.MustCompile(p["prose_pattern"])
	orgEntityEndRe = regexp.MustCompile(p["entity_end_pattern"])
	orgWinnerSplitRe = regexp.MustCompile(p["winner_split_pattern"])
	orgWinnerPrefixRe = regexp.MustCompile(p["winner_prefix_pattern"])
	orgConsortiumTailGlueRe = regexp.MustCompile(p["consortium_tail_glue_pattern"])
	orgCreditSuffixRe = regexp.MustCompile(p["credit_suffix_pattern"])
	orgGluedBracketNoteTailRe = regexp.MustCompile(p["glued_bracket_note_tail_pattern"])
	orgGluedPriceScoreTailRe = regexp.MustCompile(p["glued_price_score_tail_pattern"])
	orgSealSuffixRe = regexp.MustCompile(p["seal_suffix_pattern"])
	orgBareUSCCSuffixRe = regexp.MustCompile(p["bare_uscc_suffix_pattern"])
	orgInlineCJKBracketRe = regexp.MustCompile(p["inline_cjk_bracket_pattern"])
	orgRoleSuffixRe = regexp.MustCompile(p["role_suffix_pattern"])
	orgEmptyParenSuffixRe = regexp.MustCompile(p["empty_paren_suffix_pattern"])
	orgNoConsortiumSuffixRe = regexp.MustCompile(p["no_consortium_suffix_pattern"])
	orgBidForProjectRe = regexp.MustCompile(p["bid_for_project_suffix_pattern"])
	orgPunctSplitRe = regexp.MustCompile(p["org_punct_split_pattern"])
	orgSuffixSplitRe = regexp.MustCompile(p["org_suffix_split_pattern"])
	orgDashSplitRe = regexp.MustCompile(p["org_dash_split_pattern"])
	orgDashSplitEntityEndRe = regexp.MustCompile(p["dash_split_entity_end_pattern"])
	orgPublicInstitutionEndRe = regexp.MustCompile(p["public_institution_end_pattern"])
	orgCorpEntityEndRe = regexp.MustCompile(p["corp_entity_end_pattern"])

	orgAliasGroupsByKey = make(map[string][]string, len(cfg.CanonicalOrgAliases)*3)
	for _, entry := range cfg.CanonicalOrgAliases {
		group := make([]string, 0, len(entry.Aliases)+1)
		seen := make(map[string]bool, len(entry.Aliases)+1)
		for _, a := range append([]string{entry.Canonical}, entry.Aliases...) {
			if !seen[a] {
				seen[a] = true
				group = append(group, a)
			}
		}
		for _, a := range group {
			k := strings.ToLower(StripCJKInnerSpaces(a))
			if k != "" {
				orgAliasGroupsByKey[k] = group
			}
		}
	}
	orgWriteAliasMap = make(map[string]string, len(cfg.CanonicalWriteAliases)*2)
	for _, entry := range cfg.CanonicalWriteAliases {
		canonical := StripCJKInnerSpaces(entry.Canonical)
		if canonical == "" {
			continue
		}
		for _, a := range entry.Aliases {
			k := strings.ToLower(StripCJKInnerSpaces(a))
			if k != "" {
				orgWriteAliasMap[k] = canonical
			}
		}
	}
	orgWritePrefixRules = nil
	for _, entry := range cfg.CanonicalWritePrefixAliases {
		cpref := StripCJKInnerSpaces(entry.CanonicalPrefix)
		if cpref == "" {
			continue
		}
		var aps []string
		for _, a := range entry.AliasPrefixes {
			ap := StripCJKInnerSpaces(a)
			if ap != "" && ap != cpref {
				aps = append(aps, ap)
			}
		}
		if len(aps) > 0 {
			orgWritePrefixRules = append(orgWritePrefixRules, orgPrefixAliasRule{
				canonicalPrefix: cpref,
				aliasPrefixes:   aps,
			})
		}
	}
	orgRegionExactNames = make(map[string]bool, len(b.Regions.Provinces)+len(b.Regions.Cities)+len(b.Regions.Counties))
	regPrefSet := make(map[string]bool, len(b.Regions.Provinces)+len(b.Regions.Cities))
	for k := range b.Regions.Provinces {
		orgRegionExactNames[k] = true
		if utf8.RuneCountInString(k) >= 2 {
			regPrefSet[k] = true
		}
	}
	for k := range b.Regions.Cities {
		orgRegionExactNames[k] = true
		if utf8.RuneCountInString(k) >= 2 {
			regPrefSet[k] = true
		}
	}
	for k := range b.Regions.Counties {
		orgRegionExactNames[k] = true
	}
	orgRegionPrefixes = make([]string, 0, len(regPrefSet))
	for k := range regPrefSet {
		orgRegionPrefixes = append(orgRegionPrefixes, k)
	}
	slices.SortFunc(orgRegionPrefixes, func(a, b string) int {
		if len(a) != len(b) {
			return len(b) - len(a)
		}
		return strings.Compare(a, b)
	})
}

func matchingCloseByteIdx(s string, openCh, closeCh rune) int {
	depth := 0
	for i, r := range s {
		if r == openCh {
			depth++
		} else if r == closeCh {
			depth--
			if depth == 0 {
				return i
			}
		}
	}
	return -1
}

func trimUnbalancedBrackets(text string) string {
	s := strings.TrimSpace(text)
	for _, pair := range []struct {
		o, c   string
		or, cr rune
	}{
		{"<", ">", '<', '>'},
		{"＜", "＞", '＜', '＞'},
		{"【", "】", '【', '】'},
		{"[", "]", '[', ']'},
	} {
		for len(s) >= len(pair.o)+len(pair.c) && strings.HasPrefix(s, pair.o) && strings.HasSuffix(s, pair.c) &&
			matchingCloseByteIdx(s, pair.or, pair.cr) == len(s)-len(pair.c) {
			inner := strings.TrimSpace(s[len(pair.o) : len(s)-len(pair.c)])
			if utf8.RuneCountInString(inner) < 2 {
				break
			}
			s = inner
		}
	}
	for _, pair := range [][2]string{{"【", "】"}, {"（", "）"}, {"(", ")"}} {
		o, c := pair[0], pair[1]
		for strings.HasSuffix(s, c) && strings.Count(s, c) > strings.Count(s, o) {
			s = strings.TrimSpace(strings.TrimSuffix(s, c))
		}
		for strings.HasPrefix(s, o) && strings.Count(s, o) > strings.Count(s, c) {
			s = strings.TrimSpace(strings.TrimPrefix(s, o))
		}
	}
	return strings.TrimSpace(s)
}

func cleanOrgSurface(raw string) string {
	cleaned := raw
	for i := 0; i < 3; i++ {
		prev := cleaned
		cleaned = strings.TrimRight(strings.TrimLeft(strings.TrimSpace(cleaned), ">＞·•:：、，,;；/／ "), "、，,;；/／:： ")
		cleaned = orgEsealRe.ReplaceAllString(cleaned, "")
		if m := orgOuterContractRoleRe.FindStringSubmatch(cleaned); len(m) == 2 {
			cleaned = strings.TrimSpace(m[1])
		}
		cleaned = strings.TrimSpace(orgGluedMetaTailRe.ReplaceAllString(cleaned, ""))
		cleaned = trimUnbalancedBrackets(cleaned)
		cleaned = strings.TrimSpace(orgRolePrefixStripRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgWinnerPrefixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgGluedClauseRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgSuffixAnchoredKVRe.ReplaceAllString(cleaned, "$1"))
		cleaned = strings.TrimSpace(orgScoreTailRe.ReplaceAllString(cleaned, "$1"))
		cleaned = strings.TrimSpace(orgUnclosedParenKVRe.ReplaceAllString(cleaned, "$1"))
		cleaned = strings.TrimSpace(orgGluedUnspacedMetaTailRe.ReplaceAllString(cleaned, "$1"))
		cleaned = strings.TrimSpace(orgGluedUnspacedPhoneTailRe.ReplaceAllString(cleaned, "$1"))
		if orgGluedPhoneRe.MatchString(cleaned) {
			if loc := orgEntityAnchorRe.FindStringIndex(cleaned); loc != nil {
				_, w := utf8.DecodeLastRuneInString(cleaned[:loc[1]])
				if w <= 0 {
					w = 1
				}
				cleaned = strings.TrimRight(cleaned[:loc[1]-w], " \t\n\r\u3000")
			}
		}
		cleaned = strings.TrimSpace(orgGluedBracketNoteTailRe.ReplaceAllString(cleaned, ""))
		if pStripped := strings.TrimSpace(orgGluedPriceScoreTailRe.ReplaceAllString(cleaned, "")); utf8.RuneCountInString(pStripped) >= 4 {
			cleaned = pStripped
		}
		if pTail := strings.TrimSpace(orgParensKVTailRe.ReplaceAllString(cleaned, "")); utf8.RuneCountInString(pTail) >= 2 {
			cleaned = pTail
		}
		if cTail := strings.TrimSpace(orgColonRateTailRe.ReplaceAllString(cleaned, "")); utf8.RuneCountInString(cTail) >= 2 {
			cleaned = cTail
		}
		cleaned = strings.TrimSpace(orgSealSuffixRe.ReplaceAllString(cleaned, ""))
		if uStripped := strings.TrimSpace(orgBareUSCCSuffixRe.ReplaceAllString(cleaned, "")); uStripped != "" {
			cleaned = uStripped
		}
		cleaned = strings.TrimSpace(orgInlineCJKBracketRe.ReplaceAllString(cleaned, "$1$2$3"))
		cleaned = strings.TrimSpace(orgNoConsortiumSuffixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgCreditSuffixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgRoleSuffixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgEmptyParenSuffixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgBidForProjectRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgConsortiumTailGlueRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimRight(strings.TrimLeft(trimUnbalancedBrackets(cleaned), ">＞·•:：、，,;；/／ "), "、，,;；/／:： ")
		cleaned = StripCJKInnerSpaces(cleaned)
		if cleaned == prev {
			break
		}
	}
	return cleaned
}

func isJunkOrgSurface(cleaned string) bool {
	if utf8.RuneCountInString(cleaned) < 2 || len(cleaned) > MaxOrgNameBytes {
		return true
	}
	if orgDirtyCircledOrKVRe.MatchString(cleaned) {
		return true
	}
	if orgInvalidRe.MatchString(cleaned) || orgClauseRe.MatchString(cleaned) || orgProseRe.MatchString(cleaned) {
		return true
	}
	if orgPersonContactRe.MatchString(cleaned) {
		return true
	}
	compact := orgSpaceColonRe.ReplaceAllString(cleaned, "")
	if orgJunkHeaders[compact] || orgNonOrgLegalSuffixes[compact] {
		return true
	}
	runeCount := utf8.RuneCountInString(cleaned)
	if runeCount <= 16 && !orgRealOrgSuffixRe.MatchString(cleaned) && orgFieldLabelSuffixRe.MatchString(cleaned) {
		return true
	}
	if runeCount <= 6 && !orgRealOrgSuffixRe.MatchString(cleaned) && !orgValidShortPublicRe.MatchString(cleaned) {
		if orgRegionExactNames[cleaned] {
			return true
		}
		if orgBareGeoZoneEndRe.MatchString(cleaned) {
			for _, pref := range orgRegionPrefixes {
				if strings.HasPrefix(cleaned, pref) && len(cleaned) > len(pref) {
					return true
				}
			}
		}
	}
	if runeCount > 80 && !orgEntityEndRe.MatchString(cleaned) {
		return true
	}
	return false
}

func unwrapSingleOrgNewlines(raw string) (string, bool) {
	if !strings.ContainsAny(raw, "\n\r") {
		return raw, true
	}
	parts := orgNewlineSplitRe.Split(raw, -1)
	lines := make([]string, 0, len(parts))
	for _, p := range parts {
		if t := strings.TrimSpace(p); t != "" {
			lines = append(lines, t)
		}
	}
	if len(lines) < 2 || len(lines) > 3 {
		return "", false
	}
	for _, ln := range lines {
		if utf8.RuneCountInString(ln) > 40 || orgUnwrapPunctRe.MatchString(ln) || orgUnwrapCueRe.MatchString(ln) {
			return "", false
		}
	}
	if orgEntityEndRe.MatchString(lines[0]) {
		return "", false
	}
	joined := strings.Join(lines, "")
	if utf8.RuneCountInString(joined) > 64 || !orgEntityEndRe.MatchString(joined) {
		return "", false
	}
	return joined, true
}

// IsJunkOrg returns true iff raw is a header, placeholder, prose fragment, or malformed org string.
func IsJunkOrg(raw string) bool {
	ensureInit()
	unwrapped, ok := unwrapSingleOrgNewlines(raw)
	if !ok {
		return true
	}
	return isJunkOrgSurface(cleanOrgSurface(unwrapped))
}

// IsBareGenericOrgSuffix returns true iff raw is a standalone generic org suffix (e.g. 人民医院).
func IsBareGenericOrgSuffix(raw string) bool {
	ensureInit()
	cleaned := strings.TrimSpace(strings.TrimSuffix(strings.TrimPrefix(StripCJKInnerSpaces(raw), "【"), "】"))
	compact := orgSpaceColonRe.ReplaceAllString(cleaned, "")
	return orgBareGenericSuffixes[compact]
}

// CleanOrgName cleans and normalizes an organization name; returns "" if junk.
func CleanOrgName(raw string) string {
	ensureInit()
	unwrapped, ok := unwrapSingleOrgNewlines(raw)
	if !ok {
		return ""
	}
	cleaned := cleanOrgSurface(unwrapped)
	if cleaned == "" || isJunkOrgSurface(cleaned) {
		return ""
	}
	if m := orgHospitalDualPlaqueRe.FindStringSubmatch(cleaned); len(m) == 3 {
		head, inner := strings.TrimSpace(m[1]), strings.TrimSpace(m[2])
		if !orgHospitalCampusEndRe.MatchString(inner) {
			gHead := orgAliasGroupsByKey[strings.ToLower(head)]
			gInner := orgAliasGroupsByKey[strings.ToLower(inner)]
			if len(gHead) > 0 && len(gInner) > 0 && gHead[0] == gInner[0] {
				cleaned = gHead[0]
			}
		}
	}
	if mapped, ok := orgWriteAliasMap[strings.ToLower(cleaned)]; ok && mapped != "" {
		return mapped
	}
	for _, rule := range orgWritePrefixRules {
		if strings.HasPrefix(cleaned, rule.canonicalPrefix) {
			return cleaned
		}
		for _, ap := range rule.aliasPrefixes {
			if strings.HasPrefix(cleaned, ap) && len(cleaned) > len(ap) {
				return rule.canonicalPrefix + cleaned[len(ap):]
			}
		}
	}
	return cleaned
}

// OrgMatchKey returns the lowercase canonical match key for organization equality, or "" if junk.
func OrgMatchKey(raw string) string {
	cleaned := CleanOrgName(raw)
	if cleaned == "" {
		return ""
	}
	return strings.ToLower(cleaned)
}

func splitCleanPart(raw string) string {
	s := orgWinnerPrefixRe.ReplaceAllString(strings.TrimSpace(raw), "")
	s = trimUnbalancedBrackets(cleanOrgSurface(s))
	s = orgWinnerPrefixRe.ReplaceAllString(s, "")
	s = orgBidForProjectRe.ReplaceAllString(s, "")
	s = orgCreditSuffixRe.ReplaceAllString(s, "")
	s = orgRoleSuffixRe.ReplaceAllString(s, "")
	s = orgEmptyParenSuffixRe.ReplaceAllString(s, "")
	s = orgNoConsortiumSuffixRe.ReplaceAllString(s, "")
	s = trimUnbalancedBrackets(cleanOrgSurface(s))
	for _, tail := range []string{"联合体单位", "联合体成员", "联合体方", "联合体"} {
		if strings.HasSuffix(s, tail) {
			s = strings.TrimSpace(strings.TrimSuffix(s, tail))
			break
		}
	}
	s = orgRoleSuffixRe.ReplaceAllString(s, "")
	s = orgEmptyParenSuffixRe.ReplaceAllString(s, "")
	return cleanOrgSurface(s)
}

func splitParentheticalConsortium(cleaned string) ([]string, bool) {
	runes := []rune(cleaned)
	n := len(runes)
	if n < 10 {
		return nil, false
	}
	closeCh := runes[n-1]
	var openCh rune
	switch closeCh {
	case '）':
		openCh = '（'
	case ')':
		openCh = '('
	default:
		return nil, false
	}
	depth := 0
	openIdx := -1
	for i := n - 1; i >= 0; i-- {
		if runes[i] == closeCh {
			depth++
		} else if runes[i] == openCh {
			depth--
			if depth == 0 {
				openIdx = i
				break
			}
		}
	}
	if openIdx <= 3 {
		return nil, false
	}
	outer := splitCleanPart(string(runes[:openIdx]))
	inner := strings.TrimSpace(string(runes[openIdx+1 : n-1]))
	if outer == "" || inner == "" || orgNonOrgLegalSuffixes[inner] {
		return nil, false
	}
	if utf8.RuneCountInString(outer) < 4 || !orgEntityEndRe.MatchString(outer) || isJunkOrgSurface(outer) {
		return nil, false
	}
	rawInners := []string{inner}
	if orgSuffixSplitRe.MatchString(inner) {
		rawInners = orgSuffixSplitRe.Split(inner, -1)
	}
	var cleanInners []string
	for _, seg := range rawInners {
		if strings.TrimSpace(seg) == "" {
			continue
		}
		cand := splitCleanPart(seg)
		if utf8.RuneCountInString(cand) < 4 || orgNonOrgLegalSuffixes[cand] || !orgEntityEndRe.MatchString(cand) || isJunkOrgSurface(cand) {
			return nil, false
		}
		cleanInners = append(cleanInners, cand)
	}
	if len(cleanInners) == 0 {
		return nil, false
	}
	if len(cleanInners) == 1 {
		only := cleanInners[0]
		for _, suf := range []string{"分公司", "办事处", "项目部", "营业部", "支行", "分行", "分院", "分中心", "管理处", "指挥部"} {
			if strings.HasSuffix(only, suf) {
				return nil, false
			}
		}
		if orgPublicInstitutionEndRe.MatchString(outer) &&
			orgPublicInstitutionEndRe.MatchString(only) &&
			!orgCorpEntityEndRe.MatchString(outer) &&
			!orgCorpEntityEndRe.MatchString(only) {
			return nil, false
		}
	}
	out := make([]string, 0, len(cleanInners)+1)
	seen := make(map[string]bool, len(cleanInners)+1)
	for _, cand := range append([]string{outer}, cleanInners...) {
		if cand != "" && !seen[cand] {
			seen[cand] = true
			out = append(out, cand)
		}
	}
	return out, len(out) >= 2
}

// SplitConsortiumOrgs splits joint consortium strings into unique cleaned organization names.
func SplitConsortiumOrgs(raw string) []string {
	ensureInit()
	unwrapped, ok := unwrapSingleOrgNewlines(raw)
	if !ok {
		return nil
	}
	raw = unwrapped
	var out []string
	seen := make(map[string]bool)
	add := func(cand string) {
		cleaned := CleanOrgName(cand)
		if cleaned == "" {
			return
		}
		k := strings.ToLower(cleaned)
		if !seen[k] {
			seen[k] = true
			out = append(out, cleaned)
		}
	}
	var emit func(seg string, depth int)
	emit = func(seg string, depth int) {
		cleaned := splitCleanPart(seg)
		if cleaned == "" {
			return
		}
		cleaned = strings.TrimSpace(orgConsortiumTailGlueRe.ReplaceAllString(cleaned, ""))
		if cleaned == "" {
			return
		}
		if depth < 4 {
			if nested, ok := splitParentheticalConsortium(cleaned); ok {
				for _, p := range nested {
					emit(p, depth+1)
				}
				return
			}
			for _, splitRe := range []*regexp.Regexp{orgPunctSplitRe, orgSuffixSplitRe, orgDashSplitRe} {
				if !splitRe.MatchString(cleaned) {
					continue
				}
				endRe := orgEntityEndRe
				if splitRe == orgDashSplitRe {
					endRe = orgDashSplitEntityEndRe
				}
				subParts := splitRe.Split(cleaned, -1)
				var cleanSubs []string
				validMulti := true
				nonEmpty := 0
				for _, p := range subParts {
					if strings.TrimSpace(p) == "" {
						continue
					}
					nonEmpty++
					sc := splitCleanPart(p)
					if utf8.RuneCountInString(sc) < 4 || !endRe.MatchString(sc) || isJunkOrgSurface(sc) {
						validMulti = false
						break
					}
					cleanSubs = append(cleanSubs, sc)
				}
				if validMulti && nonEmpty > 1 {
					for _, sc := range cleanSubs {
						emit(sc, depth+1)
					}
					return
				}
			}
		}
		add(cleaned)
	}
	for _, seg := range orgWinnerSplitRe.Split(strings.TrimSpace(raw), -1) {
		emit(seg, 0)
	}
	return out
}

var explicitConsortiumCueRe = regexp.MustCompile(`联合体|牵头|成员|组成的|主办方|主标人|共同投标|[（(]\s*(?:主|成)\s*[）)]|联合(?:投标|中标|承包)`)

// HasExplicitConsortiumCue reports whether raw explicitly signals a consortium rather than independent multi-winners.
func HasExplicitConsortiumCue(raw string) bool {
	if strings.TrimSpace(raw) == "" {
		return false
	}
	return explicitConsortiumCueRe.MatchString(raw)
}

// ExpandOrgAliases expands an organization name into curated aliases for bidirectional search.
func ExpandOrgAliases(raw string) []string {
	ensureInit()
	surface := StripCJKInnerSpaces(raw)
	if surface == "" {
		return nil
	}
	key := strings.ToLower(surface)
	if group, ok := orgAliasGroupsByKey[key]; ok {
		if len(group) > 0 && strings.HasSuffix(group[0], "医院") {
			out := make([]string, 0, len(group))
			for _, a := range group {
				isASCII := true
				for _, r := range a {
					if r > 0x7f {
						isASCII = false
						break
					}
				}
				if !isASCII && utf8.RuneCountInString(a) <= 2 && strings.ToLower(a) != key {
					continue
				}
				out = append(out, a)
			}
			return out
		}
		return append([]string(nil), group...)
	}
	if cleaned := CleanOrgName(raw); cleaned != "" {
		out := []string{cleaned}
		for _, rule := range orgWritePrefixRules {
			if strings.HasPrefix(cleaned, rule.canonicalPrefix) && len(cleaned) > len(rule.canonicalPrefix) {
				suffix := cleaned[len(rule.canonicalPrefix):]
				for _, ap := range rule.aliasPrefixes {
					cand := ap + suffix
					if !slices.Contains(out, cand) {
						out = append(out, cand)
					}
				}
			}
		}
		return out
	}
	return []string{surface}
}
