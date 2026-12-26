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
	countryBrandOrigins     map[string]bool
	badOrgPrefixes          []string
	asciiOrgSuffixTokens    map[string]bool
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
	orgWinnerSplitRe          *regexp.Regexp
	orgWinnerPrefixRe         *regexp.Regexp
	orgRolePrefixStripRe      *regexp.Regexp
	orgOuterContractRoleRe    *regexp.Regexp
	orgSuffixAnchoredKVRe     *regexp.Regexp
	orgColonRateTailRe        *regexp.Regexp
	orgScoreTailRe            *regexp.Regexp
	orgJointProseGuardRe      *regexp.Regexp
	orgDirtyCircledOrKVRe     *regexp.Regexp
	orgHospitalDualPlaqueRe   *regexp.Regexp
	orgHospitalCampusEndRe    *regexp.Regexp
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
	orgHTMLTagRe              = regexp.MustCompile(`</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]{0,200})?/?>`)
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
	orgUmbrellaQueryByKey   map[string]orgUmbrellaQueryEntry
	orgWriteAliasMap        map[string]string
	orgWritePrefixRules     []orgPrefixAliasRule
	orgRegionExactNames     map[string]bool
	orgRegionPrefixes       []string
	orgRegionBranchTokens   []string
	orgHeRegionPrefixes     []string
	orgBareGeoZoneEndRe     = regexp.MustCompile(`(?:湖|山|河|江|海|湾|岛|港|镇|区|县|市|洲|城|园|谷|岭|坡|坝|桥|路|街|道|片区|新区|开发区|高新区|经开区|示范区|合作区|自贸区|度假区|风景名胜区|风景区|旅游区)$`)
	orgValidShortPublicRe   = regexp.MustCompile(`(?:[一二三四五六七八九十\d]+中|附中|附小|实小|职高|技校|幼|党校|体校|卫校|农校|商校|军区|战区|武警|海关|边检|海事|消防|公安|法院|检察院|纪委|监委|人大|政协|党委|市委|区委|县委|省委|团委|妇联|残联|科协|文联|侨联|工商联|总工会|红十字|社保|医保|公积金)$`)
	orgAdminStemStripRe     = regexp.MustCompile(`(?:蒙古自治县|自治县|自治州|自治旗|自治区|地区|特别行政区|林区|矿区|特区|新区|省|市|县|区|盟|旗)$`)
	orgBareBranchEndRe      = regexp.MustCompile(`(?:中心支公司|支公司|分公司|营业部|办事处|中心支行|分行|支行|营销部|经营部|分中心|营业厅)$`)
	orgBareBranchOrdinalRe  = regexp.MustCompile(`^(?:\d+团|第?[一二三四五六七八九十0-9]+)$`)
	orgBareBranchAdminTailRe = regexp.MustCompile(`^(?:\p{Han}?(?:自治州|自治区|自治县|特别行政区|地区|省|市|区|县)|直属|本部|本级|路桥|政采)$`)
	orgConjBranchTailRe     = regexp.MustCompile(`(?:中心支公司|支公司|分公司|营业部|办事处|中心支行|分行|支行|营销部|经营部|分中心|分院|分校|管理处|营业厅)(?:[（(][^（()）]{1,24}[）)])?$`)
	orgCorpAnchorRe         = regexp.MustCompile(`(?:公司|集团|银行|医院|大学|学院|研究院|设计院|研究所|事务所|中心|局|厂|院|所|校|政府|合作社)`)
	orgFacilityStationJunkRe  *regexp.Regexp
	orgFacilityStationAllowRe *regexp.Regexp
	orgRankGluedCJKRe         = regexp.MustCompile(`^\d{1,2}\p{Han}`)
	orgDigitPrefixAllowRe   = regexp.MustCompile(`^(?:3M|360|21世纪|58同城|301医院|701研究所|3501工厂)`)
	orgLegalEntitySuffixRe  = regexp.MustCompile(`(?:公司|集团|企业|合伙|分公司|支行|分行|营业部|管理处|运营中心|研究院|设计院|研究所|医院|大学|学院|学校|银行|事务所|局|委员会|人民政府|政府|合作社)(?:[（(][^（()）]{1,24}[）)])?$`)
)

type orgPrefixAliasRule struct {
	canonicalPrefix string
	aliasPrefixes   []string
}

type orgUmbrellaQueryEntry struct {
	expandsTo []string
	excludes  []string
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
	vr := cfg.ValidationRules
	countryBrandOrigins = make(map[string]bool, len(vr.CountryBrandOrigins))
	for _, s := range vr.CountryBrandOrigins {
		countryBrandOrigins[s] = true
	}
	badOrgPrefixes = append([]string(nil), vr.BadOrgPrefixes...)
	asciiOrgSuffixTokens = make(map[string]bool, len(vr.ASCIIOrgSuffixTokens))
	for _, s := range vr.ASCIIOrgSuffixTokens {
		asciiOrgSuffixTokens[s] = true
	}
	p := cfg.Patterns
	orgEsealRe = regexp.MustCompile(p["eseal_placeholder_pattern"])
	orgGluedMetaTailRe = regexp.MustCompile(p["glued_meta_tail_pattern"])
	orgGluedUnspacedMetaTailRe = regexp.MustCompile(p["glued_unspaced_meta_tail_pattern"])
	orgGluedUnspacedPhoneTailRe = regexp.MustCompile(p["glued_unspaced_phone_tail_pattern"])
	orgGluedClauseRe = regexp.MustCompile(p["glued_clause_pattern"])
	orgGluedPhoneRe = regexp.MustCompile(p["glued_phone_pattern"])
	orgFacilityStationJunkRe = regexp.MustCompile(p["facility_station_junk_pattern"])
	orgFacilityStationAllowRe = regexp.MustCompile(p["facility_station_allow_pattern"])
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
	orgRolePrefixStripRe = regexp.MustCompile(p["role_prefix_strip_pattern"])
	orgOuterContractRoleRe = regexp.MustCompile(p["outer_contract_role_pattern"])
	orgSuffixAnchoredKVRe = regexp.MustCompile(p["suffix_anchored_kv_pattern"])
	orgColonRateTailRe = regexp.MustCompile(p["colon_rate_tail_pattern"])
	orgScoreTailRe = regexp.MustCompile(p["score_tail_pattern"])
	orgJointProseGuardRe = regexp.MustCompile(p["joint_prose_guard_pattern"])
	orgDirtyCircledOrKVRe = regexp.MustCompile(p["dirty_circled_or_kv_pattern"])
	orgHospitalDualPlaqueRe = regexp.MustCompile(p["hospital_dual_plaque_pattern"])
	orgHospitalCampusEndRe = regexp.MustCompile(p["hospital_campus_end_pattern"])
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
	orgUmbrellaQueryByKey = make(map[string]orgUmbrellaQueryEntry, len(cfg.UmbrellaOrgQueryAliases)*3)
	for _, entry := range cfg.UmbrellaOrgQueryAliases {
		expList := make([]string, 0, len(entry.ExpandsTo))
		for _, e := range entry.ExpandsTo {
			if s := StripCJKInnerSpaces(e); s != "" && !slices.Contains(expList, s) {
				expList = append(expList, s)
			}
		}
		excList := make([]string, 0, len(entry.Excludes))
		for _, ex := range entry.Excludes {
			if s := StripCJKInnerSpaces(ex); s != "" && !slices.Contains(excList, s) {
				excList = append(excList, s)
			}
		}
		if len(expList) == 0 {
			continue
		}
		spec := orgUmbrellaQueryEntry{expandsTo: expList, excludes: excList}
		for _, trig := range entry.Triggers {
			if tk := strings.ToLower(StripCJKInnerSpaces(trig)); tk != "" {
				orgUmbrellaQueryByKey[tk] = spec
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
	orgRegionExactNames = make(map[string]bool, len(b.Regions.Provinces)+len(b.Regions.Cities)+len(b.Regions.Counties)+len(b.Regions.AmbiguousCounties))
	regPrefSet := make(map[string]bool, len(b.Regions.Provinces)+len(b.Regions.Cities))
	regBranchSet := make(map[string]bool, len(b.Regions.Provinces)+len(b.Regions.Cities)+len(b.Regions.Counties)+len(b.Regions.AmbiguousCounties))
	addBranchToken := func(name string) {
		if utf8.RuneCountInString(name) >= 2 {
			regBranchSet[name] = true
		}
		if stem := orgAdminStemStripRe.ReplaceAllString(name, ""); utf8.RuneCountInString(stem) >= 2 {
			regBranchSet[stem] = true
		}
	}
	for k := range b.Regions.Provinces {
		orgRegionExactNames[k] = true
		addBranchToken(k)
		if utf8.RuneCountInString(k) >= 2 {
			regPrefSet[k] = true
		}
	}
	for k := range b.Regions.Cities {
		orgRegionExactNames[k] = true
		addBranchToken(k)
		if utf8.RuneCountInString(k) >= 2 {
			regPrefSet[k] = true
		}
	}
	for k := range b.Regions.Counties {
		orgRegionExactNames[k] = true
		addBranchToken(k)
	}
	for k := range b.Regions.AmbiguousCounties {
		orgRegionExactNames[k] = true
		addBranchToken(k)
	}
	for k := range b.Regions.MacroRegions {
		if utf8.RuneCountInString(k) >= 2 {
			regBranchSet[k] = true
		}
	}
	orgRegionBranchTokens = make([]string, 0, len(regBranchSet))
	orgHeRegionPrefixes = make([]string, 0, 24)
	for k := range regBranchSet {
		orgRegionBranchTokens = append(orgRegionBranchTokens, k)
		if strings.HasPrefix(k, "和") {
			orgHeRegionPrefixes = append(orgHeRegionPrefixes, k)
		}
	}
	slices.SortFunc(orgRegionBranchTokens, func(a, b string) int {
		if len(a) != len(b) {
			return len(b) - len(a)
		}
		return strings.Compare(a, b)
	})
	slices.SortFunc(orgHeRegionPrefixes, func(a, b string) int {
		if len(a) != len(b) {
			return len(b) - len(a)
		}
		return strings.Compare(a, b)
	})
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
	for _, pair := range [][2]string{{"【", "】"}} {
		o, c := pair[0], pair[1]
		for strings.HasSuffix(s, c) && strings.Count(s, c) > strings.Count(s, o) {
			s = strings.TrimSpace(strings.TrimSuffix(s, c))
		}
		for strings.HasPrefix(s, o) && strings.Count(s, o) > strings.Count(s, c) {
			s = strings.TrimSpace(strings.TrimPrefix(s, o))
		}
	}
	for (strings.HasSuffix(s, ")") || strings.HasSuffix(s, "）")) &&
		(strings.Count(s, ")")+strings.Count(s, "）")) > (strings.Count(s, "(")+strings.Count(s, "（")) {
		if strings.HasSuffix(s, "）") {
			s = strings.TrimSpace(strings.TrimSuffix(s, "）"))
		} else {
			s = strings.TrimSpace(strings.TrimSuffix(s, ")"))
		}
	}
	for (strings.HasPrefix(s, "(") || strings.HasPrefix(s, "（")) &&
		(strings.Count(s, "(")+strings.Count(s, "（")) > (strings.Count(s, ")")+strings.Count(s, "）")) {
		if strings.HasPrefix(s, "（") {
			s = strings.TrimSpace(strings.TrimPrefix(s, "（"))
		} else {
			s = strings.TrimSpace(strings.TrimPrefix(s, "("))
		}
	}
	var openStack []int
	for idx, r := range s {
		if r == '(' || r == '（' {
			openStack = append(openStack, idx)
		} else if (r == ')' || r == '）') && len(openStack) > 0 {
			openStack = openStack[:len(openStack)-1]
		}
	}
	for _, idx := range openStack {
		prefix := strings.TrimSpace(s[:idx])
		if utf8.RuneCountInString(prefix) >= 2 {
			s = prefix
			break
		}
	}
	return strings.TrimSpace(s)
}

func cleanOrgSurface(raw string) string {
	cleaned := raw
	for i := 0; i < 3; i++ {
		prev := cleaned
		if strings.ContainsRune(cleaned, '<') {
			cleaned = orgHTMLTagRe.ReplaceAllString(cleaned, "")
		}
		cleaned = strings.TrimRight(strings.TrimLeft(strings.TrimSpace(cleaned), "#>＞·•:：、，,;；/／ "), "#、，,;；/／:： ")
		cleaned = orgEsealRe.ReplaceAllString(cleaned, "")
		if m := orgOuterContractRoleRe.FindStringSubmatch(cleaned); len(m) == 2 {
			cleaned = strings.TrimSpace(m[1])
		}
		cleaned = strings.TrimSpace(orgGluedMetaTailRe.ReplaceAllString(cleaned, ""))
		cleaned = trimUnbalancedBrackets(cleaned)
		cleaned = strings.TrimSpace(orgRolePrefixStripRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgWinnerPrefixRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgGluedClauseRe.ReplaceAllString(cleaned, ""))
		cleaned = strings.TrimSpace(orgGluedUnspacedMetaTailRe.ReplaceAllString(cleaned, "$1"))
		cleaned = strings.TrimSpace(orgGluedUnspacedPhoneTailRe.ReplaceAllString(cleaned, "$1"))
		if !orgJointProseGuardRe.MatchString(cleaned) {
			cleaned = strings.TrimSpace(orgSuffixAnchoredKVRe.ReplaceAllString(cleaned, "$1"))
		}
		cleaned = strings.TrimSpace(orgScoreTailRe.ReplaceAllString(cleaned, "$1"))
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
		if !hasAnySuffix(cleaned, sentenceFragSuffixes) {
			cleaned = strings.TrimSpace(orgConsortiumTailGlueRe.ReplaceAllString(cleaned, ""))
		}
		cleaned = strings.TrimRight(strings.TrimLeft(trimUnbalancedBrackets(cleaned), ">＞·•:：、，,;；/／ "), "、，,;；/／:： ")
		if utf8.RuneCountInString(cleaned) >= 6 && (strings.HasPrefix(cleaned, "与") || strings.HasPrefix(cleaned, "及")) {
			_, w := utf8.DecodeRuneInString(cleaned)
			tailOrg := strings.TrimSpace(cleaned[w:])
			if utf8.RuneCountInString(tailOrg) >= 5 && (orgCorpEntityEndRe.MatchString(tailOrg) || orgPublicInstitutionEndRe.MatchString(tailOrg)) {
				cleaned = tailOrg
			}
		}
		cleaned = StripCJKInnerSpaces(cleaned)
		if cleaned == prev {
			break
		}
	}
	return cleaned
}

func isBareRegionBranchStub(cleaned string) bool {
	loc := orgBareBranchEndRe.FindStringIndex(cleaned)
	if loc == nil {
		return false
	}
	stem := strings.TrimSpace(cleaned[:loc[0]])
	if stem == "" {
		return true
	}
	if orgBareBranchOrdinalRe.MatchString(stem) || orgBareBranchAdminTailRe.MatchString(stem) {
		return true
	}
	rem := stem
	strippedAny := false
	for range 3 {
		matched := ""
		for _, tok := range orgRegionBranchTokens {
			if strings.HasPrefix(rem, tok) {
				matched = tok
				break
			}
		}
		if matched == "" {
			break
		}
		strippedAny = true
		rem = strings.TrimSpace(rem[len(matched):])
		for _, suf := range []string{"省", "市", "自治区", "自治州", "地区", "盟", "县", "区", "旗"} {
			if strings.HasPrefix(rem, suf) {
				rem = strings.TrimSpace(rem[len(suf):])
				break
			}
		}
		if rem == "" {
			return true
		}
	}
	return strippedAny && (rem == "" || orgBareBranchAdminTailRe.MatchString(rem))
}

func stripTrailingParen(s string) string {
	if utf8.RuneCountInString(s) < 4 {
		return s
	}
	if !strings.HasSuffix(s, ")") && !strings.HasSuffix(s, "）") {
		return s
	}
	idx := strings.LastIndex(s, "(")
	if idx2 := strings.LastIndex(s, "（"); idx2 > idx {
		idx = idx2
	}
	if idx <= 0 {
		return s
	}
	openSize := len("(")
	if strings.HasPrefix(s[idx:], "（") {
		openSize = len("（")
	}
	closeSize := len(")")
	if strings.HasSuffix(s, "）") {
		closeSize = len("）")
	}
	inner := s[idx+openSize : len(s)-closeSize]
	innerRunes := utf8.RuneCountInString(inner)
	if innerRunes >= 1 && innerRunes <= 16 {
		return s[:idx]
	}
	return s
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
	if isBareRegionBranchStub(cleaned) {
		return true
	}
	if orgPersonContactRe.MatchString(cleaned) {
		return true
	}
	compact := orgSpaceColonRe.ReplaceAllString(cleaned, "")
	compactBase := stripTrailingParen(compact)
	if orgJunkHeaders[compact] || orgNonOrgLegalSuffixes[compact] || orgJunkHeaders[compactBase] || orgNonOrgLegalSuffixes[compactBase] {
		return true
	}
	runeCount := utf8.RuneCountInString(cleaned)
	if runeCount <= 16 && !orgRealOrgSuffixRe.MatchString(cleaned) && orgFieldLabelSuffixRe.MatchString(cleaned) {
		return true
	}
	if orgFacilityStationJunkRe.MatchString(cleaned) && !orgFacilityStationAllowRe.MatchString(cleaned) {
		return true
	}
	if orgRankGluedCJKRe.MatchString(cleaned) && !orgDigitPrefixAllowRe.MatchString(cleaned) && !orgLegalEntitySuffixRe.MatchString(cleaned) {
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
	hasEntityEnd := orgEntityEndRe.MatchString(cleaned)
	if !hasEntityEnd && !orgRealOrgSuffixRe.MatchString(cleaned) {
		for _, pfx := range badOrgPrefixes {
			if strings.HasPrefix(cleaned, pfx) {
				return true
			}
		}
	}
	if isSentenceFragmentOrg(cleaned, hasEntityEnd) {
		return true
	}
	if runeCount > 80 && !hasEntityEnd {
		return true
	}
	return false
}

var (
	sentenceFragSuffixes = []string{
		"联合体投标", "联合体参与投标", "联合体响应", "参加投标", "参与投标",
		"参与本项目", "参加本项目", "的招标", "的采购", "的施工", "的监理",
		"的投标", "的中标", "的成交", "的公告", "的公示", "的候选人",
		"的投标人", "的供应商", "招标项目", "采购项目", "投标文件", "响应文件",
	}
	sentenceEntityMarkers = []string{
		"有限公司", "有限责任公司", "股份有限公司", "研究院", "设计院", "研究所", "医院", "大学", "事务所",
	}
	sentenceTailTokens = []string{
		"联合体投标", "参加", "参与", "负责", "承建", "组织", "进行", "组成",
		"的招标", "的采购", "的施工", "招标", "投标", "中标", "成交", "报价", "对项目",
	}
	sentenceLongTokens = []string{
		"的招标", "的采购", "的施工", "联合体投标", "参加投标", "参与投标", "组成的", "关于", "以及",
	}
)

func hasAnySuffix(s string, suffixes []string) bool {
	for _, suf := range suffixes {
		if strings.HasSuffix(s, suf) {
			return true
		}
	}
	return false
}

func isSentenceFragmentOrg(cleaned string, hasEntityEnd bool) bool {
	if hasAnySuffix(cleaned, sentenceFragSuffixes) {
		return true
	}
	if !hasEntityEnd {
		for _, mk := range sentenceEntityMarkers {
			if idx := strings.Index(cleaned, mk); idx >= 0 {
				tail := strings.TrimLeft(cleaned[idx+len(mk):], " ）)]】")
				if utf8.RuneCountInString(tail) >= 4 {
					for _, tok := range sentenceTailTokens {
						if strings.Contains(tail, tok) {
							return true
						}
					}
				}
			}
		}
	}
	if utf8.RuneCountInString(cleaned) > 28 {
		for _, tok := range sentenceLongTokens {
			if strings.Contains(cleaned, tok) {
				return true
			}
		}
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

const (
	gb32100Alphabet = "0123456789ABCDEFGHJKLMNPQRTUWXY"
)

var (
	gb32100Weights = [17]int{1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28}
	gb32100AuthPfx = map[string]bool{
		"11": true, "12": true, "13": true, "19": true,
		"21": true, "29": true,
		"31": true, "32": true, "33": true, "34": true, "35": true, "39": true,
		"41": true, "49": true,
		"51": true, "52": true, "53": true, "54": true, "55": true, "59": true,
		"61": true, "62": true, "69": true,
		"71": true, "72": true, "79": true,
		"81": true, "89": true,
		"91": true, "92": true, "93": true,
		"A1": true, "A9": true,
		"G1": true,
		"J1": true,
		"N1": true, "N2": true, "N3": true, "N9": true,
		"Y1": true,
	}
	gb2260Provs = map[string]bool{
		"00": true, "10": true,
		"11": true, "12": true, "13": true, "14": true, "15": true,
		"21": true, "22": true, "23": true,
		"31": true, "32": true, "33": true, "34": true, "35": true, "36": true, "37": true,
		"41": true, "42": true, "43": true, "44": true, "45": true, "46": true,
		"50": true, "51": true, "52": true, "53": true, "54": true,
		"61": true, "62": true, "63": true, "64": true, "65": true,
		"71": true, "81": true, "82": true,
	}
)

func isUSCCKeyChar(b byte) bool {
	return (b >= '0' && b <= '9') ||
		(b >= 'A' && b <= 'H') ||
		b == 'J' ||
		(b >= 'K' && b <= 'N') ||
		(b >= 'P' && b <= 'R') ||
		(b >= 'T' && b <= 'U') ||
		(b >= 'W' && b <= 'Y')
}

func isUSCCKeyFormat(u string) bool {
	if len(u) != 18 {
		return false
	}
	for i := 0; i < 18; i++ {
		b := u[i]
		if i >= 2 && i < 8 {
			if b < '0' || b > '9' {
				return false
			}
		} else if !isUSCCKeyChar(b) {
			return false
		}
	}
	return true
}

// IsValidGB32100Checksum verifies the 18th check character per GB 32100-2015 MOD-31 weighted sum.
func IsValidGB32100Checksum(code string) bool {
	u := strings.ToUpper(strings.TrimSpace(code))
	if !isUSCCKeyFormat(u) {
		return false
	}
	total := 0
	for i := 0; i < 17; i++ {
		idx := strings.IndexByte(gb32100Alphabet, u[i])
		if idx < 0 {
			return false
		}
		total += idx * gb32100Weights[i]
	}
	expected := gb32100Alphabet[(31-(total%31))%31]
	return u[17] == expected
}

// IsPlausibleUSCC validates 18-char USCC structure, authority prefix, province digits, and optional check digit.
func IsPlausibleUSCC(code string, requireChecksum bool) bool {
	u := strings.ToUpper(strings.TrimSpace(code))
	if !isUSCCKeyFormat(u) {
		return false
	}
	if !gb32100AuthPfx[u[:2]] || !gb2260Provs[u[2:4]] {
		return false
	}
	if u[:2] == "62" {
		allDigits := true
		for i := 0; i < 18; i++ {
			if u[i] < '0' || u[i] > '9' {
				allDigits = false
				break
			}
		}
		if allDigits {
			return false
		}
	}
	if requireChecksum && !IsValidGB32100Checksum(u) {
		return false
	}
	return true
}

// HasRealOrgSuffix returns true iff text ends with a canonical real organization suffix.
func HasRealOrgSuffix(text string) bool {
	ensureInit()
	trimmed := strings.TrimSpace(text)
	if trimmed == "" {
		return false
	}
	return orgRealOrgSuffixRe.MatchString(trimmed) || orgEntityEndRe.MatchString(trimmed)
}

func isASCIIAlpha(b byte) bool {
	return (b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z')
}

func isASCIIAlnumDashUnder(b byte) bool {
	return isASCIIAlpha(b) || (b >= '0' && b <= '9') || b == '-' || b == '_'
}

func isCountryBrandSlash(s string) bool {
	sep := ""
	if strings.ContainsRune(s, '/') {
		sep = "/"
	} else if strings.ContainsRune(s, '／') {
		sep = "／"
	} else {
		return false
	}
	parts := strings.Split(s, sep)
	if len(parts) != 2 {
		return false
	}
	left := strings.TrimSpace(parts[0])
	right := strings.TrimSpace(parts[1])
	if !countryBrandOrigins[left] {
		return false
	}
	rc := utf8.RuneCountInString(right)
	if rc < 2 || rc > 12 {
		return false
	}
	for _, r := range right {
		if !isCJK(r) && !((r >= '0' && r <= '9') || (r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z')) {
			return false
		}
	}
	return true
}

func hasEmbeddedCode(s string) bool {
	n := len(s)
	i := 0
	for i < n {
		if s[i] < 0x80 && isASCIIAlnumDashUnder(s[i]) {
			j := i
			hasDigit := false
			for j < n && s[j] < 0x80 && isASCIIAlnumDashUnder(s[j]) {
				if s[j] >= '0' && s[j] <= '9' {
					hasDigit = true
				}
				j++
			}
			if isASCIIAlpha(s[i]) && (j-i) >= 8 && hasDigit {
				return true
			}
			i = j
		} else {
			i++
		}
	}
	return false
}

func hasASCIIOrgSuffixToken(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= 0x80 {
			return false
		}
	}
	for _, rawTok := range strings.Fields(strings.ToLower(s)) {
		tok := strings.Trim(rawTok, ".,;:()[]{}\"'")
		if asciiOrgSuffixTokens[tok] {
			return true
		}
	}
	return false
}

// IsValidOrg performs positive structural organization validation (zero new regexes; parity with Python is_valid_org).
func IsValidOrg(name, uscc string) bool {
	ensureInit()
	raw := strings.TrimSpace(name)
	if raw == "" {
		return false
	}
	if isCountryBrandSlash(raw) {
		return false
	}
	cleaned := cleanOrgSurface(raw)
	if cleaned == "" || isCountryBrandSlash(cleaned) {
		return false
	}
	hasSuffix := HasRealOrgSuffix(cleaned)
	if !hasSuffix {
		for _, pfx := range badOrgPrefixes {
			if strings.HasPrefix(cleaned, pfx) {
				return false
			}
		}
		if hasEmbeddedCode(cleaned) {
			return false
		}
		if strings.ContainsRune(cleaned, '/') || strings.ContainsRune(cleaned, '／') {
			return false
		}
	}
	if isJunkOrgSurface(cleaned) {
		return false
	}
	if uscc != "" && IsPlausibleUSCC(uscc, true) {
		return true
	}
	if hasSuffix {
		return true
	}
	if orgValidShortPublicRe.MatchString(cleaned) {
		return true
	}
	low := strings.ToLower(cleaned)
	if _, ok := orgAliasGroupsByKey[low]; ok {
		return true
	}
	if _, ok := orgWriteAliasMap[low]; ok {
		return true
	}
	return hasASCIIOrgSuffixToken(cleaned)
}

// IsBareGenericOrgSuffix returns true iff raw is a standalone generic org suffix (e.g. 人民医院, 公安局(本级)).
func IsBareGenericOrgSuffix(raw string) bool {
	ensureInit()
	cleaned := strings.TrimSpace(strings.TrimSuffix(strings.TrimPrefix(StripCJKInnerSpaces(raw), "【"), "】"))
	compact := orgSpaceColonRe.ReplaceAllString(cleaned, "")
	if orgBareGenericSuffixes[compact] {
		return true
	}
	base := compact
	for _, suf := range []string{"(本级)", "(本部)", "（本级）", "（本部）"} {
		if strings.HasSuffix(base, suf) {
			base = strings.TrimSuffix(base, suf)
			break
		}
	}
	return orgBareGenericSuffixes[base]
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

func splitTopLevel(text string, re *regexp.Regexp, requireEntityBeforeConj bool) []string {
	depths := make([]int, len(text))
	depth := 0
	for idx, r := range text {
		depths[idx] = depth
		if r == '(' || r == '（' {
			depth++
		} else if (r == ')' || r == '）') && depth > 0 {
			depth--
		}
	}
	locs := re.FindAllStringIndex(text, -1)
	if len(locs) == 0 {
		return []string{text}
	}
	parts := make([]string, 0, len(locs)+1)
	last := 0
	for _, loc := range locs {
		start, end := loc[0], loc[1]
		if start == end || depths[start] != 0 {
			continue
		}
		sep := text[start:end]
		if requireEntityBeforeConj && strings.ContainsAny(sep, "和与及") {
			segBefore := strings.TrimSpace(text[last:start])
			if segBefore == "" || !orgEntityEndRe.MatchString(segBefore) {
				continue
			}
			if strings.TrimSpace(sep) == "和" {
				tailFromConj := strings.TrimSpace(text[start:])
				isHePlace := false
				for _, pref := range orgHeRegionPrefixes {
					if strings.HasPrefix(tailFromConj, pref) {
						isHePlace = true
						break
					}
				}
				if isHePlace {
					continue
				}
				rhs := strings.TrimSpace(text[end:])
				if mBr := orgConjBranchTailRe.FindStringIndex(rhs); mBr != nil {
					preBranch := strings.TrimSpace(rhs[:mBr[0]])
					if utf8.RuneCountInString(preBranch) <= 6 && !orgCorpAnchorRe.MatchString(preBranch) {
						continue
					}
				}
			}
		}
		parts = append(parts, text[last:start])
		last = end
	}
	parts = append(parts, text[last:])
	return parts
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
	rawInners := splitTopLevel(inner, orgSuffixSplitRe, true)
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
	}
	if !HasExplicitConsortiumCue(cleaned) &&
		orgPublicInstitutionEndRe.MatchString(outer) &&
		!orgCorpEntityEndRe.MatchString(outer) &&
		(len(cleanInners) >= 2 || !(strings.HasSuffix(outer, "医院") && strings.HasSuffix(cleanInners[0], "总院"))) {
		allPub := true
		for _, p := range cleanInners {
			if !orgPublicInstitutionEndRe.MatchString(p) || orgCorpEntityEndRe.MatchString(p) {
				allPub = false
				break
			}
		}
		if allPub {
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

func isMultiEntityDunhaoList(s string) bool {
	if !strings.Contains(s, "、") {
		return false
	}
	rawParts := strings.Split(s, "、")
	nonEmpty := 0
	entityParts := 0
	for _, p := range rawParts {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		nonEmpty++
		for _, m := range []string{"有限", "公司", "集团", "股份", "医院", "大学", "学院", "研究院", "设计院", "研究所", "事务所"} {
			if strings.Contains(p, m) {
				entityParts++
				break
			}
		}
	}
	return nonEmpty >= 2 && entityParts >= 2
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
				subParts := splitTopLevel(cleaned, splitRe, splitRe == orgSuffixSplitRe)
				var validSubs []string
				validMulti := true
				nonEmpty := 0
				for _, p := range subParts {
					if strings.TrimSpace(p) == "" {
						continue
					}
					nonEmpty++
					sc := splitCleanPart(p)
					if splitRe == orgPunctSplitRe && utf8.RuneCountInString(sc) >= 4 && strings.HasSuffix(sc, "有限公") {
						sc += "司"
					}
					if utf8.RuneCountInString(sc) < 4 || !endRe.MatchString(sc) || isJunkOrgSurface(sc) {
						validMulti = false
						continue
					}
					validSubs = append(validSubs, sc)
				}
				if nonEmpty > 1 && (validMulti || (splitRe == orgPunctSplitRe && len(validSubs) > 0 && isMultiEntityDunhaoList(cleaned))) {
					for _, sc := range validSubs {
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
		out := make([]string, 0, len(group))
		for _, a := range group {
			isASCII := true
			for _, r := range a {
				if r > 0x7f {
					isASCII = false
					break
				}
			}
			// Suppress ambiguous <=2-rune non-ASCII aliases when expanding a longer org name
			// (e.g. "海康" would hit "上海康厦" via substring/CJK bigrams), except "国网" (oc_034).
			if !isASCII && utf8.RuneCountInString(a) <= 2 && strings.ToLower(a) != key && a != "国网" {
				continue
			}
			out = append(out, a)
		}
		return out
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

func isFullLegalEntityName(s string) bool {
	for _, suf := range []string{
		"股份有限公司", "有限责任公司", "集团有限公司", "有限公司", "总公司", "研究院", "设计院", "医院",
	} {
		if strings.HasSuffix(s, suf) {
			return true
		}
	}
	return false
}

// ExpandOrgQuery expands an organization query term unidirectionally (umbrella group or curated aliases) and returns excludes.
func ExpandOrgQuery(raw string) ([]string, []string) {
	ensureInit()
	surface := StripCJKInnerSpaces(raw)
	if surface == "" {
		return nil, nil
	}
	key := strings.ToLower(surface)
	if entry, ok := orgUmbrellaQueryByKey[key]; ok {
		return append([]string(nil), entry.expandsTo...), append([]string(nil), entry.excludes...)
	}
	expanded := ExpandOrgAliases(raw)
	if isFullLegalEntityName(surface) && len(expanded) > 1 {
		isHospitalQuery := strings.HasSuffix(surface, "医院")
		filtered := make([]string, 0, len(expanded))
		for _, a := range expanded {
			na := StripCJKInnerSpaces(a)
			if strings.EqualFold(na, surface) || isFullLegalEntityName(a) ||
				(isHospitalQuery && len([]rune(na)) >= 3 && strings.HasSuffix(na, "院")) {
				filtered = append(filtered, a)
			}
		}
		if len(filtered) > 0 {
			return filtered, nil
		}
	}
	return expanded, nil
}
