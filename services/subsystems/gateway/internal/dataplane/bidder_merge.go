package dataplane

import (
	"encoding/json"
	"fmt"
	"math/big"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/canon"
)

func splitConsortiumOrgNames(raw string) []string {
	return canon.SplitConsortiumOrgs(raw)
}

func cloneBidderWithCleanedName(src map[string]any, cleanName string, stripOrgID bool) map[string]any {
	cloned := make(map[string]any, len(src)+1)
	for k, v := range src {
		if stripOrgID && k == "org_id" {
			continue
		}
		cloned[k] = v
	}
	cloned["name_raw"] = cleanName
	return cloned
}

// normalizeBidRow normalizes a bid_result into a single consortium row so lead price/rank is never duplicated across members.
func normalizeBidRow(entry map[string]any) (string, map[string]any, bool) {
	bidder, _ := entry["bidder"].(map[string]any)
	nameRaw, _ := bidder["name_raw"].(string)
	trimmed := strings.TrimSpace(nameRaw)

	rawMembers, _ := entry["consortium_members"].([]any)
	var memberItems []map[string]any
	var firstMemberName string
	for _, rm := range rawMembers {
		mm, ok := rm.(map[string]any)
		if !ok {
			continue
		}
		mn, _ := mm["name_raw"].(string)
		if strings.TrimSpace(mn) == "" {
			continue
		}
		splitNames := splitConsortiumOrgNames(mn)
		if len(splitNames) == 0 {
			if c := canon.CleanOrgName(mn); c != "" {
				splitNames = []string{c}
			}
		}
		multi := len(splitNames) > 1
		for _, sn := range splitNames {
			if sn == "" {
				continue
			}
			if firstMemberName == "" {
				firstMemberName = sn
			}
			memberItems = append(memberItems, cloneBidderWithCleanedName(mm, sn, multi))
		}
	}

	var leadName string
	var leadBidder map[string]any
	var extraMembers []map[string]any
	if trimmed != "" {
		names := splitConsortiumOrgNames(trimmed)
		if len(names) == 0 {
			if c := canon.CleanOrgName(trimmed); c != "" {
				names = []string{c}
			}
		}
		useMemberLead := false
		if len(names) == 1 && len(memberItems) > 0 {
			cand := names[0]
			if cand == "" || (cand == trimmed && (strings.Contains(trimmed, "联合体") || (firstMemberName != "" && trimmed != firstMemberName && strings.Contains(trimmed, firstMemberName)))) {
				useMemberLead = true
			}
		}
		if useMemberLead {
			leadName = firstMemberName
			leadBidder = memberItems[0]
			memberItems = memberItems[1:]
		} else {
			leadName = names[0]
			multi := len(names) > 1
			leadBidder = cloneBidderWithCleanedName(bidder, leadName, multi)
			for _, extra := range names[1:] {
				if extra != "" {
					extraMembers = append(extraMembers, cloneBidderWithCleanedName(bidder, extra, true))
				}
			}
		}
	} else if len(memberItems) > 0 {
		leadName = firstMemberName
		leadBidder = memberItems[0]
		memberItems = memberItems[1:]
	}

	if leadName == "" {
		return "", entry, false
	}

	seenMembers := map[string]bool{leadName: true}
	var cleanMembers []any
	for _, mm := range append(extraMembers, memberItems...) {
		mn, _ := mm["name_raw"].(string)
		if mn == "" || seenMembers[mn] {
			continue
		}
		seenMembers[mn] = true
		cleanMembers = append(cleanMembers, mm)
	}

	cloned := make(map[string]any, len(entry)+1)
	for k, v := range entry {
		cloned[k] = v
	}
	cloned["bidder"] = leadBidder
	if len(cleanMembers) > 0 {
		cloned["consortium_members"] = cleanMembers
	} else {
		delete(cloned, "consortium_members")
	}
	if cleanedItems, changed := scrubAwardedItemJunkBrands(entry["awarded_items"]); changed {
		if len(cleanedItems) > 0 {
			cloned["awarded_items"] = cleanedItems
		} else {
			delete(cloned, "awarded_items")
		}
	}
	return leadName, cloned, true
}

func usableTotalPrice(entry map[string]any) (map[string]any, bool) {
	pk, _ := entry["price_kind"].(string)
	if pk != "" && pk != "total" {
		return nil, false
	}
	pr, ok := entry["price"].(map[string]any)
	if !ok {
		return nil, false
	}
	val, _ := pr["value"].(string)
	if strings.TrimSpace(val) == "" {
		return nil, false
	}
	return pr, true
}

func expandNonConsortiumMultiWinners(entry map[string]any) ([]map[string]any, bool) {
	bidder, _ := entry["bidder"].(map[string]any)
	nameRaw, _ := bidder["name_raw"].(string)
	trimmed := strings.TrimSpace(nameRaw)
	rawMembers, _ := entry["consortium_members"].([]any)
	if len(rawMembers) > 0 || trimmed == "" || canon.HasExplicitConsortiumCue(trimmed) {
		return nil, false
	}
	names := splitConsortiumOrgNames(trimmed)
	if len(names) <= 1 {
		return nil, false
	}
	var out []map[string]any
	for _, name := range names {
		if name == "" {
			continue
		}
		cloned := make(map[string]any, len(entry))
		for k, v := range entry {
			if k == "consortium_members" || k == "price" || k == "price_kind" || k == "price_kind_prov" {
				continue
			}
			cloned[k] = v
		}
		cloned["bidder"] = cloneBidderWithCleanedName(bidder, name, true)
		out = append(out, cloned)
	}
	return out, len(out) > 0
}

func mergeBidRowFields(prev, normalized map[string]any, leadName string, sumTotalPrices, mergeRank bool) (map[string]any, bool) {
	cloned := make(map[string]any, len(prev))
	for k, v := range prev {
		cloned[k] = v
	}
	changed := false
	if mergeRank {
		prevRank := dpIntValue(cloned["rank"])
		incRank := dpIntValue(normalized["rank"])
		if incRank >= 1 && (prevRank <= 0 || incRank < prevRank) {
			cloned["rank"] = incRank
			changed = true
		}
	}
	incLK, _ := normalized["lot_key"].(string)
	incLK = strings.TrimSpace(incLK)
	if incLK != "" {
		prevLK, _ := cloned["lot_key"].(string)
		prevLK = strings.TrimSpace(prevLK)
		if prevLK == "" {
			cloned["lot_key"] = incLK
			if incLN, _ := normalized["lot_name"].(string); strings.TrimSpace(incLN) != "" {
				cloned["lot_name"] = strings.TrimSpace(incLN)
			}
			changed = true
		} else if prevLK != incLK {
			lkSet := map[string]bool{prevLK: true}
			var lkSlice []string
			switch existing := cloned["lot_keys"].(type) {
			case []string:
				for _, k := range existing {
					if kt := strings.TrimSpace(k); kt != "" {
						lkSet[kt] = true
					}
				}
			case []any:
				for _, raw := range existing {
					if ks, ok := raw.(string); ok && strings.TrimSpace(ks) != "" {
						lkSet[strings.TrimSpace(ks)] = true
					}
				}
			}
			beforeCnt := len(lkSet)
			lkSet[incLK] = true
			if prevLKs, hasLKs := cloned["lot_keys"]; !hasLKs || prevLKs == nil || len(lkSet) > beforeCnt {
				for k := range lkSet {
					lkSlice = append(lkSlice, k)
				}
				sort.Strings(lkSlice)
				cloned["lot_keys"] = lkSlice
				changed = true
			}
		}
	}
	if newPrice, okNew := usableTotalPrice(normalized); okNew {
		if oldPrice, okOld := usableTotalPrice(prev); okOld {
			if sumTotalPrices {
				if summed, okSum := sumSameCurrencyMoney([]map[string]any{oldPrice, newPrice}); okSum {
					cloned["price"] = summed
					changed = true
				}
			}
		} else {
			// Replace missing OR non-total (e.g., stale unit price) when a total price arrives.
			cloned["price"] = newPrice
			if pk, okPK := normalized["price_kind"].(string); okPK && pk != "" {
				cloned["price_kind"] = pk
				if pkp, hasPKP := normalized["price_kind_prov"].(map[string]any); hasPKP {
					cloned["price_kind_prov"] = pkp
				} else {
					delete(cloned, "price_kind_prov")
				}
			} else {
				delete(cloned, "price_kind")
				delete(cloned, "price_kind_prov")
			}
			changed = true
		}
	} else if _, hasAny := cloned["price"]; !hasAny {
		if pr, ok := normalized["price"].(map[string]any); ok {
			cloned["price"] = pr
			if pk, okPK := normalized["price_kind"].(string); okPK && pk != "" {
				cloned["price_kind"] = pk
				if pkp, hasPKP := normalized["price_kind_prov"].(map[string]any); hasPKP {
					cloned["price_kind_prov"] = pkp
				}
			}
			changed = true
		}
	}
	if prevBidder, okPB := cloned["bidder"].(map[string]any); okPB {
		if incBidder, okIB := normalized["bidder"].(map[string]any); okIB {
			if pbUSCC, _ := prevBidder["uscc"].(string); strings.TrimSpace(pbUSCC) == "" {
				if ibUSCC, _ := incBidder["uscc"].(string); strings.TrimSpace(ibUSCC) != "" {
					bc := make(map[string]any, len(prevBidder)+1)
					for k, v := range prevBidder {
						bc[k] = v
					}
					bc["uscc"] = ibUSCC
					cloned["bidder"] = bc
					changed = true
				}
			}
		}
	}
	if prevAI, _ := prev["awarded_items"].([]any); len(prevAI) == 0 {
		if newAI, ok := normalized["awarded_items"].([]any); ok && len(newAI) > 0 {
			cloned["awarded_items"] = newAI
			changed = true
		}
	}
	if mergedMembers, added := mergeNormalizedConsortiumMembers(leadName, prev["consortium_members"], normalized["consortium_members"]); added {
		cloned["consortium_members"] = mergedMembers
		changed = true
	}
	return cloned, changed
}

func mergeBidRowMissingFields(prev, normalized map[string]any, leadName string, sumTotalPrices bool) (map[string]any, bool) {
	return mergeBidRowFields(prev, normalized, leadName, sumTotalPrices, false)
}

func usablePriceVal(entry map[string]any) string {
	pr, ok := usableTotalPrice(entry)
	if !ok {
		return ""
	}
	val, _ := pr["value"].(string)
	return strings.TrimSpace(val)
}

func candidateLotKeysCompatible(a, b map[string]any) bool {
	lkA, _ := a["lot_key"].(string)
	lkB, _ := b["lot_key"].(string)
	lkA = strings.TrimSpace(lkA)
	lkB = strings.TrimSpace(lkB)
	return lkA == "" || lkB == "" || lkA == lkB
}

// findMatchingCandidateIdx finds an existing candidate row for leadName that should merge with normalized.
// Two rows for the same bidder with different non-empty total prices or different lot_keys are preserved separately;
// missing-price or matching-price rows in the same lot merge cleanly (upgrading price and taking min positive rank).
func findMatchingCandidateIdx(entries []any, idxs []int, normalized map[string]any) (int, bool) {
	if len(idxs) == 0 {
		return -1, false
	}
	incVal := usablePriceVal(normalized)
	if incVal == "" {
		for _, idx := range idxs {
			ex, ok := entries[idx].(map[string]any)
			if ok && candidateLotKeysCompatible(ex, normalized) {
				return idx, true
			}
		}
		return -1, false
	}
	unpricedIdx := -1
	for _, idx := range idxs {
		ex, ok := entries[idx].(map[string]any)
		if !ok || !candidateLotKeysCompatible(ex, normalized) {
			continue
		}
		exVal := usablePriceVal(ex)
		if exVal == incVal {
			return idx, true
		}
		if exVal == "" && unpricedIdx < 0 {
			unpricedIdx = idx
		}
	}
	if unpricedIdx >= 0 {
		return unpricedIdx, true
	}
	return -1, false
}

func appendExpandedBidders(dst []any, seen map[string]bool, rawEntries []any, keyByRankPrice bool) []any {
	idxByKey := map[string]int{}
	candIdxsByName := map[string][]int{}
	for idx, existingRaw := range dst {
		if ex, ok := existingRaw.(map[string]any); ok {
			if ln, _, hasN := normalizeBidRow(ex); hasN {
				candIdxsByName[ln] = append(candIdxsByName[ln], idx)
				if _, exists := idxByKey[ln]; !exists {
					idxByKey[ln] = idx
				}
			}
		}
	}
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if !keyByRankPrice {
			if expanded, okExp := expandNonConsortiumMultiWinners(entry); okExp {
				for _, cloned := range expanded {
					leadName, _, hasNamed := normalizeBidRow(cloned)
					if !hasNamed || seen[leadName] {
						continue
					}
					seen[leadName] = true
					idxByKey[leadName] = len(dst)
					dst = append(dst, cloned)
				}
				continue
			}
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			dst = append(dst, entry)
			continue
		}
		if keyByRankPrice {
			if matchIdx, okMatch := findMatchingCandidateIdx(dst, candIdxsByName[leadName], normalized); okMatch {
				if prev, okP := dst[matchIdx].(map[string]any); okP {
					if merged, changed := mergeBidRowFields(prev, normalized, leadName, false, true); changed {
						dst[matchIdx] = merged
					}
				}
				continue
			}
			candIdxsByName[leadName] = append(candIdxsByName[leadName], len(dst))
			dst = append(dst, normalized)
			continue
		}
		key := leadName
		if seen[key] {
			if prevIdx, exists := idxByKey[key]; exists {
				if prev, okP := dst[prevIdx].(map[string]any); okP {
					if merged, changed := mergeBidRowFields(prev, normalized, leadName, false, false); changed {
						dst[prevIdx] = merged
					}
				}
			}
			continue
		}
		seen[key] = true
		idxByKey[key] = len(dst)
		dst = append(dst, normalized)
	}
	return dst
}

func mergeNormalizedConsortiumMembers(leadName string, existingRaw any, incomingRaw any) ([]any, bool) {
	seen := map[string]bool{leadName: true}
	var merged []any
	addSlice := func(raw any) {
		items, _ := raw.([]any)
		for _, item := range items {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			mn, _ := m["name_raw"].(string)
			if mn == "" || seen[mn] {
				continue
			}
			seen[mn] = true
			merged = append(merged, m)
		}
	}
	addSlice(existingRaw)
	before := len(merged)
	addSlice(incomingRaw)
	return merged, len(merged) > before
}

func dedupeSingleLotWinners(rawEntries []any) []any {
	var out []any
	idxByName := map[string]int{}
	seenIDs := map[string]bool{}
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if idStr, _ := entry["id"].(string); idStr != "" {
			if seenIDs[idStr] {
				continue
			}
			seenIDs[idStr] = true
		}
		if expanded, okExp := expandNonConsortiumMultiWinners(entry); okExp {
			for _, cloned := range expanded {
				ln, _, hasN := normalizeBidRow(cloned)
				if !hasN {
					continue
				}
				if _, exists := idxByName[ln]; exists {
					continue
				}
				idxByName[ln] = len(out)
				out = append(out, cloned)
			}
			continue
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			out = append(out, entry)
			continue
		}
		if prevIdx, exists := idxByName[leadName]; exists {
			prev, _ := out[prevIdx].(map[string]any)
			if prev == nil {
				continue
			}
			if merged, changed := mergeBidRowMissingFields(prev, normalized, leadName, false); changed {
				out[prevIdx] = merged
			}
			continue
		}
		idxByName[leadName] = len(out)
		out = append(out, normalized)
	}
	return out
}

func hasDistinctExplicitLotKeys(prev, incoming map[string]any) bool {
	incLK, _ := incoming["lot_key"].(string)
	incLK = strings.TrimSpace(incLK)
	if incLK == "" || incLK == "all" {
		return false
	}
	prevHasExplicit := false
	if rawLKs, ok := prev["lot_keys"].([]string); ok {
		for _, k := range rawLKs {
			kk := strings.TrimSpace(k)
			if kk != "" && kk != "all" {
				if kk == incLK {
					return false
				}
				prevHasExplicit = true
			}
		}
	}
	if prevLK, ok := prev["lot_key"].(string); ok {
		pk := strings.TrimSpace(prevLK)
		if pk != "" && pk != "all" {
			if pk == incLK {
				return false
			}
			prevHasExplicit = true
		}
	}
	return prevHasExplicit
}

func appendAggregatedWinnersWithStage(
	dst []any,
	idxByName map[string]int,
	seenIDs map[string]bool,
	winnerStages map[string]string,
	rawEntries []any,
	sourceStage string,
	allowDistinctLotSum bool,
) []any {
	for _, entryRaw := range rawEntries {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		if idStr, _ := entry["id"].(string); idStr != "" {
			if seenIDs[idStr] {
				continue
			}
			seenIDs[idStr] = true
		}
		leadName, normalized, hasNamed := normalizeBidRow(entry)
		if !hasNamed {
			dst = append(dst, entry)
			continue
		}
		if prevIdx, exists := idxByName[leadName]; exists {
			prev, _ := dst[prevIdx].(map[string]any)
			if prev == nil {
				continue
			}
			prevStage := ""
			if winnerStages != nil {
				prevStage = winnerStages[leadName]
			}
			// Never sum across different lifecycle stages (contract vs award) even when lot_key strings differ.
			sameStage := sourceStage == "" || prevStage == "" || prevStage == sourceStage
			sumPrices := allowDistinctLotSum && sameStage && hasDistinctExplicitLotKeys(prev, normalized)
			if merged, changed := mergeBidRowMissingFields(prev, normalized, leadName, sumPrices); changed {
				dst[prevIdx] = merged
			}
			continue
		}
		idxByName[leadName] = len(dst)
		if winnerStages != nil && sourceStage != "" {
			winnerStages[leadName] = sourceStage
		}
		dst = append(dst, normalized)
	}
	return dst
}

func appendAggregatedWinners(dst []any, idxByName map[string]int, seenIDs map[string]bool, rawEntries []any) []any {
	return appendAggregatedWinnersWithStage(dst, idxByName, seenIDs, nil, rawEntries, "", true)
}

func foldSameRankCandidateConsortiums(cands []any) []any {
	if len(cands) < 2 {
		return cands
	}
	byRank := map[int][]int{}
	for idx, raw := range cands {
		m, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		st, _ := m["stage"].(string)
		if st != "" && st != "candidate" {
			continue
		}
		r := dpIntValue(m["rank"])
		if r >= 1 {
			byRank[r] = append(byRank[r], idx)
		}
	}
	foldedLead := map[int]map[string]any{}
	skipIdx := map[int]bool{}
	for _, idxs := range byRank {
		if len(idxs) < 2 {
			continue
		}
		allNoPrice := true
		allHavePrice := true
		hasConsortiumCue := false
		prices := map[string]bool{}
		for _, idx := range idxs {
			m := cands[idx].(map[string]any)
			hasThisPrice := false
			if m["price"] != nil {
				allNoPrice = false
				if pr, ok := m["price"].(map[string]any); ok {
					if val := strings.TrimSpace(fmt.Sprint(pr["value"])); val != "" && val != "<nil>" {
						hasThisPrice = true
						if r, okRat := new(big.Rat).SetString(val); okRat {
							s := r.FloatString(6)
							s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
							prices[s] = true
						} else {
							prices[val] = true
						}
					}
				}
			}
			if !hasThisPrice {
				allHavePrice = false
			}
			if cms, _ := m["consortium_members"].([]any); len(cms) > 0 {
				hasConsortiumCue = true
			}
		}
		sharedSamePrice := len(prices) == 1 && allHavePrice
		if (!allNoPrice && !hasConsortiumCue && !sharedSamePrice) || len(prices) > 1 {
			continue
		}
		leadIdx := idxs[0]
		src := cands[leadIdx].(map[string]any)
		lead := make(map[string]any, len(src)+1)
		for k, v := range src {
			lead[k] = v
		}
		leadName := ""
		if bd, ok := lead["bidder"].(map[string]any); ok {
			leadName, _ = bd["name_raw"].(string)
		}
		members, _ := lead["consortium_members"].([]any)
		merged := append([]any(nil), members...)
		for _, extraIdx := range idxs[1:] {
			skipIdx[extraIdx] = true
			em := cands[extraIdx].(map[string]any)
			if eb, ok := em["bidder"].(map[string]any); ok {
				merged, _ = mergeNormalizedConsortiumMembers(leadName, merged, []any{eb})
			}
			if ecm, ok := em["consortium_members"].([]any); ok && len(ecm) > 0 {
				merged, _ = mergeNormalizedConsortiumMembers(leadName, merged, ecm)
			}
			if _, okUsable := usableTotalPrice(lead); !okUsable {
				if newPr, okNew := usableTotalPrice(em); okNew {
					lead["price"] = newPr
					if pk, ok := em["price_kind"]; ok {
						lead["price_kind"] = pk
					}
					if pkp, ok := em["price_kind_prov"]; ok {
						lead["price_kind_prov"] = pkp
					}
				} else if lead["price"] == nil && em["price"] != nil {
					lead["price"] = em["price"]
					if pk, ok := em["price_kind"]; ok {
						lead["price_kind"] = pk
					}
					if pkp, ok := em["price_kind_prov"]; ok {
						lead["price_kind_prov"] = pkp
					}
				}
			}
		}
		if len(merged) > 0 {
			lead["consortium_members"] = merged
		}
		foldedLead[leadIdx] = lead
	}
	if len(skipIdx) == 0 {
		return cands
	}
	out := make([]any, 0, len(cands)-len(skipIdx))
	for idx, raw := range cands {
		if skipIdx[idx] {
			continue
		}
		if rep, ok := foldedLead[idx]; ok {
			out = append(out, rep)
		} else {
			out = append(out, raw)
		}
	}
	return out
}

func dpIntValue(v any) int {
	switch x := v.(type) {
	case int:
		return x
	case int64:
		return int(x)
	case float64:
		return int(x)
	case json.Number:
		n, _ := x.Int64()
		return int(n)
	case string:
		n, _ := strconv.Atoi(strings.TrimSpace(x))
		return n
	default:
		return 0
	}
}

func dpTextVal(v any) string {
	if tx, ok := v.(map[string]any); ok {
		if s, _ := tx["value"].(string); s != "" {
			return s
		}
	} else if ts, ok := v.(string); ok {
		return ts
	}
	return ""
}

func dpFilterLotRequirements(lot map[string]any) ([]any, bool) {
	reqs, hasReqs := lot["requirements"].([]any)
	if !hasReqs || len(reqs) == 0 {
		return reqs, false
	}
	filtered := make([]any, 0, len(reqs))
	changed := false
	for _, rr := range reqs {
		req, ok := rr.(map[string]any)
		if !ok {
			filtered = append(filtered, rr)
			continue
		}
		if tv := strings.TrimSpace(dpTextVal(req["text"])); tv != "" && (canon.IsDisqualificationReasonText(tv) || canon.IsJunkRequirementText(tv) || canon.IsNonEligibilitySlotText(tv)) {
			changed = true
			continue
		}
		filtered = append(filtered, rr)
	}
	if !changed {
		return reqs, false
	}
	return filtered, true
}

func dpLotAuthRequired(lot map[string]any) (bool, bool) {
	reqs, _ := lot["requirements"].([]any)
	texts := make([]string, 0, len(reqs))
	for _, rr := range reqs {
		req, ok := rr.(map[string]any)
		if !ok {
			continue
		}
		if kind, _ := req["kind"].(string); kind == "authorization" {
			if txt, ok := req["text"].(map[string]any); ok {
				if val, _ := txt["value"].(string); strings.TrimSpace(val) != "" {
					texts = append(texts, val)
				}
			}
		}
	}
	return canon.ExtractOEMAuthRequired(texts)
}

var multiWinnerOrFrameworkTitleRe = regexp.MustCompile("框架|入围|框采|多名|多家|份额|备选|名录|供应商库|短名单|集采|集中采购|分包确定|按比例分配")

func normMoneyKey(pr map[string]any) string {
	cur, _ := pr["currency"].(string)
	val, _ := pr["value"].(string)
	trimmedVal := strings.TrimSpace(val)
	if r, okRat := new(big.Rat).SetString(trimmedVal); okRat {
		s := r.FloatString(6)
		s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
		if s == "" {
			s = "0"
		}
		trimmedVal = s
	}
	return strings.TrimSpace(cur) + "|" + trimmedVal
}

func hasPositiveMoneyMap(m map[string]any) bool {
	if m == nil {
		return false
	}
	raw := strings.TrimSpace(fmt.Sprint(m["value"]))
	if raw == "" || raw == "<nil>" {
		return false
	}
	r, ok := new(big.Rat).SetString(raw)
	return ok && r.Sign() > 0
}

func lotHasContractPricing(lot map[string]any) bool {
	cond, _ := lot["conditions"].(map[string]any)
	_, ok := cond["contract_pricing"].(map[string]any)
	return ok
}

func foldSingleLotAwardConsortiums(
	winners []any,
	title, procCat string,
	totalLots int,
	lotOrNoticeAward map[string]any,
	hasContractPricing bool,
) []any {
	if totalLots != 1 || len(winners) < 2 || len(winners) > 10 || hasContractPricing {
		return winners
	}
	if multiWinnerOrFrameworkTitleRe.MatchString(title) {
		return winners
	}
	prices := map[string]bool{}
	for _, wRaw := range winners {
		w, ok := wRaw.(map[string]any)
		if !ok {
			return winners
		}
		if st, _ := w["stage"].(string); st != "" && st != "award" {
			return winners
		}
		if isWin, hasWin := w["is_winner"].(bool); hasWin && !isWin {
			return winners
		}
		if rk, _ := w["result_kind"].(string); rk == "framework_shortlist" {
			return winners
		}
		if cms, _ := w["consortium_members"].([]any); len(cms) > 0 {
			return winners
		}
		if items, _ := w["awarded_items"].([]any); len(items) > 0 {
			return winners
		}
		if pr, okPr := w["price"].(map[string]any); okPr {
			if val := strings.TrimSpace(fmt.Sprint(pr["value"])); val != "" && val != "<nil>" {
				prices[normMoneyKey(pr)] = true
			}
		}
	}
	if len(prices) > 1 {
		return winners
	}
	isWorks := canon.NormalizeProcurementCategory(procCat, title, nil) == "works"
	hasSingleMonetaryAward := len(prices) == 1 || hasPositiveMoneyMap(lotOrNoticeAward)
	if !(isWorks && hasSingleMonetaryAward) {
		return winners
	}
	src := winners[0].(map[string]any)
	lead := make(map[string]any, len(src)+2)
	for k, v := range src {
		lead[k] = v
	}
	leadName := ""
	if bd, ok := lead["bidder"].(map[string]any); ok {
		leadName, _ = bd["name_raw"].(string)
	}
	var merged []any
	for _, extraRaw := range winners[1:] {
		em := extraRaw.(map[string]any)
		if eb, ok := em["bidder"].(map[string]any); ok {
			merged, _ = mergeNormalizedConsortiumMembers(leadName, merged, []any{eb})
		}
		if lead["price"] == nil {
			if pr, ok := em["price"].(map[string]any); ok {
				lead["price"] = pr
				if pk, ok := em["price_kind"]; ok {
					lead["price_kind"] = pk
				}
				if pkp, ok := em["price_kind_prov"]; ok {
					lead["price_kind_prov"] = pkp
				}
			}
		}
	}
	if len(merged) == 0 {
		return winners
	}
	lead["consortium_members"] = merged
	if lead["price"] == nil && hasPositiveMoneyMap(lotOrNoticeAward) {
		lead["price"] = lotOrNoticeAward
		lead["price_kind"] = "total"
		if pkp, ok := lotOrNoticeAward["prov"]; ok {
			lead["price_kind_prov"] = pkp
		}
	}
	return []any{lead}
}

func foldNoticeBidResultsForLot(rawBR []any, title, procCat string, totalLots int, lotAw map[string]any, hasCP bool) ([]any, bool) {
	if len(rawBR) < 2 {
		return rawBR, false
	}
	var candIdxs, winIdxs []int
	var rawCands, rawWins []any
	for i, brRaw := range rawBR {
		br, ok := brRaw.(map[string]any)
		if !ok {
			continue
		}
		st, _ := br["stage"].(string)
		if st == "candidate" {
			candIdxs = append(candIdxs, i)
			rawCands = append(rawCands, br)
		} else if rk, _ := br["result_kind"].(string); rk != "framework_shortlist" {
			isWin, hasWin := br["is_winner"].(bool)
			if (st == "award" || (hasWin && isWin)) && !(hasWin && !isWin) {
				winIdxs = append(winIdxs, i)
				rawWins = append(rawWins, br)
			}
		}
	}
	var foldedCands, foldedWins []any
	candFolded, winFolded := false, false
	if len(rawCands) >= 2 {
		foldedCands = foldSameRankCandidateConsortiums(appendExpandedBidders(nil, map[string]bool{}, rawCands, true))
		candFolded = len(foldedCands) > 0 && len(foldedCands) < len(rawCands)
	}
	if totalLots == 1 && len(rawWins) >= 2 && !hasCP {
		expandedWins := appendExpandedBidders(nil, map[string]bool{}, rawWins, false)
		foldedWins = foldSingleLotAwardConsortiums(expandedWins, title, procCat, totalLots, lotAw, hasCP)
		winFolded = len(foldedWins) > 0 && len(foldedWins) < len(rawWins)
	}
	if !candFolded && !winFolded {
		return rawBR, false
	}
	candSkip := map[int]bool{}
	candFirst := -1
	if candFolded && len(candIdxs) > 0 {
		candFirst = candIdxs[0]
		for _, idx := range candIdxs[1:] {
			candSkip[idx] = true
		}
	}
	winSkip := map[int]bool{}
	winFirst := -1
	if winFolded && len(winIdxs) > 0 {
		winFirst = winIdxs[0]
		for _, idx := range winIdxs[1:] {
			winSkip[idx] = true
		}
	}
	out := make([]any, 0, len(rawBR))
	for i, brRaw := range rawBR {
		if candSkip[i] || winSkip[i] {
			continue
		}
		if i == candFirst {
			out = append(out, foldedCands...)
			continue
		}
		if i == winFirst {
			out = append(out, foldedWins...)
			continue
		}
		out = append(out, brRaw)
	}
	return out, true
}

func collectNoticeLotWinnersForSummary(
	nRaw, lot map[string]any,
	totalLots int,
	awardPrices *[]map[string]any,
	seenWinnerPriceKeys map[string]bool,
) ([]any, []any) {
	var lotCands, rawWins []any
	lotSeen := map[string]bool{}
	brs, _ := lot["bid_results"].([]any)
	for _, brRaw := range brs {
		br, ok := brRaw.(map[string]any)
		if !ok {
			continue
		}
		brStage, _ := br["stage"].(string)
		if brStage == "candidate" {
			lotCands = appendExpandedBidders(lotCands, lotSeen, []any{br}, true)
			continue
		}
		rk, _ := br["result_kind"].(string)
		if rk == "framework_shortlist" {
			continue
		}
		isWin, hasWin := br["is_winner"].(bool)
		if brStage != "award" && !(hasWin && isWin) {
			continue
		}
		if hasWin && !isWin {
			continue
		}
		rawWins = append(rawWins, br)
	}
	if totalLots == 1 && len(rawWins) >= 2 && !lotHasContractPricing(lot) {
		title := dpTextVal(nRaw["title"])
		procCat, _ := nRaw["procurement_category"].(string)
		lotAw, _ := lot["award_amount"].(map[string]any)
		if !hasPositiveMoneyMap(lotAw) {
			lotAw, _ = nRaw["award_amount"].(map[string]any)
		}
		expanded := appendExpandedBidders(nil, map[string]bool{}, rawWins, false)
		folded := foldSingleLotAwardConsortiums(expanded, title, procCat, totalLots, lotAw, false)
		if len(folded) < len(rawWins) {
			rawWins = folded
		}
	}
	lotWins := make([]any, 0, len(rawWins))
	for _, wRaw := range rawWins {
		br, ok := wRaw.(map[string]any)
		if !ok {
			continue
		}
		winEntry := br
		if pr, ok := br["price"].(map[string]any); ok {
			if pk, _ := br["price_kind"].(string); pk == "total" || pk == "" {
				if isUnitRateOrTinyNonEmallMoney(pr, dpTextVal(nRaw["title"])) {
					lotWins = append(lotWins, winEntry)
					continue
				}
				lead, _, hasLead := normalizeBidRow(br)
				if val, ok := pr["value"].(string); ok && strings.TrimSpace(val) != "" {
					wKey := lead + "|" + normMoneyKey(pr)
					if hasLead && seenWinnerPriceKeys[wKey] {
						cloned := make(map[string]any, len(br))
						for k, v := range br {
							if k != "price" {
								cloned[k] = v
							}
						}
						winEntry = cloned
					} else {
						if hasLead {
							seenWinnerPriceKeys[wKey] = true
						}
						*awardPrices = append(*awardPrices, pr)
					}
				}
			}
		}
		lotWins = append(lotWins, winEntry)
	}
	return lotWins, lotCands
}

func normalizeLotBidders(lot map[string]any) map[string]any {
	return normalizeLotBiddersWithContext(lot, "", "", 0, nil)
}

func normalizeLotBiddersWithContext(lot map[string]any, title, procCat string, totalLots int, noticeAward map[string]any) map[string]any {
	rawW, hasW := lot["winners"].([]any)
	rawC, hasC := lot["candidates"].([]any)
	rawBR, hasBR := lot["bid_results"].([]any)
	hasCP := lotHasContractPricing(lot)
	lotAw, _ := lot["award_amount"].(map[string]any)
	if !hasPositiveMoneyMap(lotAw) {
		lotAw = noticeAward
	}
	var foldedBR []any
	brChanged := false
	if hasBR {
		foldedBR, brChanged = foldNoticeBidResultsForLot(rawBR, title, procCat, totalLots, lotAw, hasCP)
	}
	filteredReqs, reqsChanged := dpFilterLotRequirements(lot)
	dropLotName := canon.IsJunkLotName(dpTextVal(lot["name"]))
	_, hasSME := lot["sme_reserved"]
	var smeVal bool
	var deriveSME bool
	if !hasSME {
		if cond, ok := lot["conditions"].(map[string]any); ok {
			if pol, ok := cond["sme_policy"].(map[string]any); ok {
				if rawPol, _ := pol["value"].(string); rawPol != "" {
					smeVal, deriveSME = canon.ClassifySMEReserved(rawPol)
				}
			}
		}
		if !deriveSME {
			if reqs, ok := lot["requirements"].([]any); ok {
				for _, rRaw := range reqs {
					if rm, ok := rRaw.(map[string]any); ok {
						rt := dpTextVal(rm["text"])
						if rt == "" {
							rt, _ = rm["value"].(string)
						}
						if rt != "" && (strings.Contains(rt, "中小企业") || strings.Contains(rt, "小微企业")) {
							if v, okC := canon.ClassifySMEReserved(rt); okC {
								smeVal, deriveSME = v, true
								break
							}
						}
					}
				}
			}
		}
	}
	rawAuth, hasAuth := lot["authorization_required"].(bool)
	var authVal, deriveAuth bool
	if !hasAuth || !rawAuth {
		if reqAuth, ok := dpLotAuthRequired(lot); ok && reqAuth {
			authVal, deriveAuth = true, true
		}
	}
	if !hasW && !hasC && !brChanged && !deriveSME && !deriveAuth && !reqsChanged && !dropLotName {
		return lot
	}
	copied := make(map[string]any, len(lot)+2)
	for k, v := range lot {
		copied[k] = v
	}
	if dropLotName {
		delete(copied, "name")
	}
	if reqsChanged {
		copied["requirements"] = filteredReqs
	}
	if brChanged {
		copied["bid_results"] = foldedBR
	}
	if hasW {
		if expanded := appendExpandedBidders(nil, map[string]bool{}, rawW, false); len(expanded) > 0 {
			copied["winners"] = foldSingleLotAwardConsortiums(expanded, title, procCat, totalLots, lotAw, hasCP)
		}
	}
	if hasC {
		if expanded := foldSameRankCandidateConsortiums(appendExpandedBidders(nil, map[string]bool{}, rawC, true)); len(expanded) > 0 {
			copied["candidates"] = expanded
		}
	}
	if deriveSME {
		copied["sme_reserved"] = smeVal
	}
	if deriveAuth {
		copied["authorization_required"] = authVal
	}
	return copied
}

func multiWinnerTableSignature(winners []any) (string, bool) {
	if len(winners) < 2 {
		return "", false
	}
	pairs := make([]string, 0, len(winners))
	seen := make(map[string]bool, len(winners))
	for _, entryRaw := range winners {
		entry, ok := entryRaw.(map[string]any)
		if !ok {
			continue
		}
		leadName, _, hasNamed := normalizeBidRow(entry)
		priceMap, okPrice := usableTotalPrice(entry)
		valStr, _ := priceMap["value"].(string)
		valStr = strings.TrimSpace(valStr)
		if !hasNamed || !okPrice || valStr == "" {
			continue
		}
		pair := leadName + "\x00" + valStr
		if !seen[pair] {
			seen[pair] = true
			pairs = append(pairs, pair)
		}
	}
	if len(pairs) < 2 {
		return "", false
	}
	sort.Strings(pairs)
	return strings.Join(pairs, "\x01"), true
}
