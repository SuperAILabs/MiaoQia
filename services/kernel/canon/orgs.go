package canon

import (
	"regexp"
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
	orgCreditSuffixRe       *regexp.Regexp
	orgRoleSuffixRe         *regexp.Regexp
	orgEmptyParenSuffixRe   *regexp.Regexp
	orgNoConsortiumSuffixRe *regexp.Regexp
	orgBidForProjectRe      *regexp.Regexp
	orgPunctSplitRe         *regexp.Regexp
	orgSuffixSplitRe        *regexp.Regexp
	orgDashSplitRe          *regexp.Regexp
	orgSpaceColonRe         = regexp.MustCompile(`[\s：:]+`)
	orgAliasGroupsByKey     map[string][]string
)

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
	orgCreditSuffixRe = regexp.MustCompile(p["credit_suffix_pattern"])
	orgRoleSuffixRe = regexp.MustCompile(p["role_suffix_pattern"])
	orgEmptyParenSuffixRe = regexp.MustCompile(p["empty_paren_suffix_pattern"])
	orgNoConsortiumSuffixRe = regexp.MustCompile(p["no_consortium_suffix_pattern"])
	orgBidForProjectRe = regexp.MustCompile(p["bid_for_project_suffix_pattern"])
	orgPunctSplitRe = regexp.MustCompile(p["org_punct_split_pattern"])
	orgSuffixSplitRe = regexp.MustCompile(p["org_suffix_split_pattern"])
	orgDashSplitRe = regexp.MustCompile(p["org_dash_split_pattern"])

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
}

func trimUnbalancedBrackets(text string) string {
	s := strings.TrimSpace(text)
	for _, pair := range [][2]string{{"<", ">"}, {"＜", "＞"}} {
		o, c := pair[0], pair[1]
		for len(s) >= len(o)+len(c) && strings.HasPrefix(s, o) && strings.HasSuffix(s, c) {
			s = strings.TrimSpace(s[len(o) : len(s)-len(c)])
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
	cleaned := orgEsealRe.ReplaceAllString(raw, "")
	cleaned = strings.TrimSpace(orgGluedMetaTailRe.ReplaceAllString(cleaned, ""))
	cleaned = trimUnbalancedBrackets(cleaned)
	cleaned = strings.TrimSpace(orgGluedClauseRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(orgGluedUnspacedMetaTailRe.ReplaceAllString(cleaned, "$1"))
	if orgGluedPhoneRe.MatchString(cleaned) {
		if loc := orgEntityAnchorRe.FindStringIndex(cleaned); loc != nil {
			_, w := utf8.DecodeLastRuneInString(cleaned[:loc[1]])
			if w <= 0 {
				w = 1
			}
			cleaned = strings.TrimRight(cleaned[:loc[1]-w], " \t\n\r\u3000")
		}
	}
	cleaned = strings.TrimSpace(orgNoConsortiumSuffixRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(orgCreditSuffixRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(orgRoleSuffixRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(orgEmptyParenSuffixRe.ReplaceAllString(cleaned, ""))
	cleaned = strings.TrimSpace(orgBidForProjectRe.ReplaceAllString(cleaned, ""))
	cleaned = trimUnbalancedBrackets(cleaned)
	return StripCJKInnerSpaces(cleaned)
}

func isJunkOrgSurface(cleaned string) bool {
	if utf8.RuneCountInString(cleaned) < 2 || len(cleaned) > MaxOrgNameBytes {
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
	if runeCount > 80 && !orgEntityEndRe.MatchString(cleaned) {
		return true
	}
	return false
}

// IsJunkOrg returns true iff raw is a header, placeholder, prose fragment, or malformed org string.
func IsJunkOrg(raw string) bool {
	ensureInit()
	if strings.ContainsAny(raw, "\n\r") {
		return true
	}
	return isJunkOrgSurface(cleanOrgSurface(raw))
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
	if strings.ContainsAny(raw, "\n\r") {
		return ""
	}
	cleaned := cleanOrgSurface(raw)
	if cleaned == "" || isJunkOrgSurface(cleaned) {
		return ""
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
		if strings.HasSuffix(only, "分公司") || strings.HasSuffix(only, "办事处") || strings.HasSuffix(only, "项目部") {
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
	if strings.ContainsAny(raw, "\n\r") {
		return nil
	}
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
	for _, seg := range orgWinnerSplitRe.Split(strings.TrimSpace(raw), -1) {
		cleaned := splitCleanPart(seg)
		if cleaned == "" {
			continue
		}
		if nested, ok := splitParentheticalConsortium(cleaned); ok {
			for _, p := range nested {
				add(p)
			}
			continue
		}
		matchedSplit := false
		for _, splitRe := range []*regexp.Regexp{orgPunctSplitRe, orgSuffixSplitRe, orgDashSplitRe} {
			if !splitRe.MatchString(cleaned) {
				continue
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
				if utf8.RuneCountInString(sc) < 4 || !orgEntityEndRe.MatchString(sc) || isJunkOrgSurface(sc) {
					validMulti = false
					break
				}
				cleanSubs = append(cleanSubs, sc)
			}
			if validMulti && nonEmpty > 1 {
				for _, sc := range cleanSubs {
					add(sc)
				}
				matchedSplit = true
				break
			}
		}
		if matchedSplit {
			continue
		}
		add(cleaned)
	}
	return out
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
		return append([]string(nil), group...)
	}
	if cleaned := CleanOrgName(raw); cleaned != "" {
		return []string{cleaned}
	}
	return []string{surface}
}
