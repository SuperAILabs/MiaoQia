package search

import (
	"strings"
	"time"
)

const (
	// MaxFuturePublishedSkew caps how far ahead of observed_at a scraped
	// published_at timestamp is trusted before being rejected as implausible.
	MaxFuturePublishedSkew = 24 * time.Hour

	PublishedAtSourceNoticeBody       = "notice_body"
	PublishedAtSourcePortalList       = "portal_list"
	PublishedAtSourceObservedFallback = "observed_fallback"
)

var (
	// MinValidPublishedAt rejects pre-2010 sentinel or corrupted timestamps.
	MinValidPublishedAt = time.Date(2010, 1, 1, 0, 0, 0, 0, time.UTC)

	// ChinaCST is the fixed UTC+8 timezone used for CST calendar-day bucketing.
	ChinaCST = time.FixedZone("CST", 8*3600)
)

// SanitizePublishedAt validates a candidate published_at timestamp against
// the historical lower bound and observed_at + 24h upper skew bound.
func SanitizePublishedAt(pub, obs *time.Time) (time.Time, bool) {
	if pub == nil || pub.IsZero() {
		return time.Time{}, false
	}
	t := pub.UTC()
	if t.Before(MinValidPublishedAt) {
		return time.Time{}, false
	}
	if obs != nil && !obs.IsZero() && t.After(obs.UTC().Add(MaxFuturePublishedSkew)) {
		return time.Time{}, false
	}
	return t, true
}

// NormalizePublishedAtSource canonicalizes published_at_source provenance strings.
func NormalizePublishedAtSource(source string) string {
	switch strings.TrimSpace(strings.ToLower(source)) {
	case PublishedAtSourceNoticeBody:
		return PublishedAtSourceNoticeBody
	case PublishedAtSourcePortalList:
		return PublishedAtSourcePortalList
	case PublishedAtSourceObservedFallback:
		return PublishedAtSourceObservedFallback
	default:
		return PublishedAtSourceNoticeBody
	}
}

// PublishedAtProvenanceRank maps provenance strings to deterministic tie-break
// ranks: notice_body=2, portal_list=1, observed_fallback=0.
func PublishedAtProvenanceRank(source string) int {
	switch source {
	case PublishedAtSourceNoticeBody:
		return 2
	case PublishedAtSourcePortalList:
		return 1
	default:
		return 0
	}
}

// DayIntCST returns the YYYYMMDD integer calendar day in CST (UTC+8).
func DayIntCST(t time.Time) int {
	if t.IsZero() {
		return 0
	}
	cst := t.In(ChinaCST)
	return cst.Year()*10000 + int(cst.Month())*100 + cst.Day()
}

// ResolveEffectivePublishedAt computes the non-null effective published timestamp
// using SanitizePublishedAt with observed_at fallback, alongside provenance,
// estimated flag, CST YYYYMMDD day bucket, and provenance rank.
func ResolveEffectivePublishedAt(pub *time.Time, source string, obs *time.Time) (effective time.Time, resolvedSource string, estimated bool, dayCST int, provRank int) {
	if sanitized, ok := SanitizePublishedAt(pub, obs); ok {
		resolved := NormalizePublishedAtSource(source)
		est := resolved == PublishedAtSourceObservedFallback
		return sanitized, resolved, est, DayIntCST(sanitized), PublishedAtProvenanceRank(resolved)
	}
	if obs != nil && !obs.IsZero() {
		eff := obs.UTC()
		return eff, PublishedAtSourceObservedFallback, true, DayIntCST(eff), 0
	}
	return time.Time{}, "", false, 0, 0
}
