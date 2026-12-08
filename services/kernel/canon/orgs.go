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
	orgNonOrgLegalSuffixes  map[string]bool
	orgEsealRe              *regexp.Regexp
	orgGluedClauseRe        *regexp.Regexp
	orgGluedPhoneRe         *regexp.Regexp
	orgEntityAnchorRe       *regexp.Regexp
	orgInvalidRe            *regexp.Regexp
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
	orgSuffixSplitRe        *regexp.Regexp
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
	orgNonOrgLegalSuffixes = make(map[string]bool, len(cfg.NonOrgLegalFormSuffixes))
	for _, s := range cfg.NonOrgLegalFormSuffixes {
		orgNonOrgLegalSuffixes[s] = true
	}
	p := cfg.Patterns
	orgEsealRe = regexp.MustCompile(p["eseal_placeholder_pattern"])
	orgGluedClauseRe = regexp.MustCompile(p["glued_clause_pattern"])
	orgGluedPhoneRe = regexp.MustCompile(p["glued_phone_pattern"])
	orgEntityAnchorRe = regexp.MustCompile(p["entity_anchor_pattern"])
	orgInvalidRe = regexp.MustCompile(p["invalid_pattern"])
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
	orgSuffixSplitRe = regexp.MustCompile(p["org_suffix_split_pattern"])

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
	cleaned = trimUnbalancedBrackets(cleaned)
	cleaned = strings.TrimSpace(orgGluedClauseRe.ReplaceAllString(cleaned, ""))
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
	compact := orgSpaceColonRe.ReplaceAllString(cleaned, "")
	if orgJunkHeaders[compact] || orgNonOrgLegalSuffixes[compact] {
		return true
	}
	if utf8.RuneCountInString(cleaned) > 80 && !orgEntityEndRe.MatchString(cleaned) {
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
	s = orgCreditSuffixRe.ReplaceAllString(s, "")
	s = orgRoleSuffixRe.ReplaceAllString(s, "")
	s = orgEmptyParenSuffixRe.ReplaceAllString(s, "")
	if strings.HasSuffix(s, "联合体") {
		s = strings.TrimSpace(strings.TrimSuffix(s, "联合体"))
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
	if orgNonOrgLegalSuffixes[inner] {
		return nil, false
	}
	if outer == "" || isJunkOrgSurface(outer) {
		return nil, false
	}
	var innerParts []string
	for _, seg := range orgWinnerSplitRe.Split(inner, -1) {
		if cand := splitCleanPart(seg); cand != "" && !isJunkOrgSurface(cand) {
			innerParts = append(innerParts, cand)
		}
	}
	if len(innerParts) < 2 && len(innerParts) == 1 && innerParts[0] == inner {
		return nil, false
	}
	out := make([]string, 0, len(innerParts)+1)
	seen := make(map[string]bool, len(innerParts)+1)
	for _, cand := range append([]string{outer}, innerParts...) {
		if cand != "" && !isJunkOrgSurface(cand) && !seen[cand] {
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
		subParts := orgSuffixSplitRe.Split(cleaned, -1)
		validMulti := len(subParts) > 1
		if validMulti {
			for _, p := range subParts {
				trimmed := strings.TrimSpace(p)
				if trimmed == "" || isJunkOrgSurface(trimmed) || !orgEntityEndRe.MatchString(trimmed) {
					validMulti = false
					break
				}
			}
		}
		if validMulti {
			for _, p := range subParts {
				add(strings.TrimSpace(p))
			}
		} else {
			add(cleaned)
		}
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
