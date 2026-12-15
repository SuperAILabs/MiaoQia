package dataplane

import (
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/canon"
)

func ownerBrandsExactOrBranchFromMap(org map[string]any, allowBranchStrip bool) []string {
	if org == nil {
		return nil
	}
	raw, _ := org["name_raw"].(string)
	return canon.OwnerBrandsExactOrBranch(raw, allowBranchStrip)
}

func isMedicalContext(lot map[string]any, ppRaw map[string]any, lotName, projTitle string) bool {
	for _, src := range []any{lot["subject_categories"], ppRaw["subject_categories"]} {
		cats, _ := src.([]any)
		for _, c := range cats {
			cm, _ := c.(map[string]any)
			catObj, _ := cm["category"].(map[string]any)
			code, _ := catObj["code"].(string)
			if dpMedicalCategorySet[code] {
				return true
			}
		}
	}
	return strings.Contains(lotName, "医") || strings.Contains(lotName, "彩超") || strings.Contains(lotName, "CT") ||
		strings.Contains(projTitle, "医院") || strings.Contains(projTitle, "医疗") || strings.Contains(projTitle, "卫健")
}

func attachLotBrands(lot map[string]any, ppRaw map[string]any, members []*fact, isSingleLot bool) map[string]any {
	if existing, ok := lot["brands"].([]any); ok && len(existing) > 0 {
		return lot
	}
	if existingStr, ok := lot["brands"].([]string); ok && len(existingStr) > 0 {
		return lot
	}
	lotName := extractLotNameText(lot["name"])
	projTitle := extractLotNameText(ppRaw["title"])
	isMedical := isMedicalContext(lot, ppRaw, lotName, projTitle)
	seen := map[string]bool{}
	var brands []string
	seenAward := map[string]bool{}
	var awardedItemBrands []string
	var winnerNames []string
	seenWinner := map[string]bool{}
	addWinnerOrg := func(org map[string]any) {
		if org == nil {
			return
		}
		if raw, _ := org["name_raw"].(string); strings.TrimSpace(raw) != "" {
			trimmed := strings.TrimSpace(raw)
			if !seenWinner[trimmed] {
				seenWinner[trimmed] = true
				winnerNames = append(winnerNames, trimmed)
			}
		}
		for _, ob := range ownerBrandsExactOrBranchFromMap(org, true) {
			if !seen[ob] {
				seen[ob] = true
				brands = append(brands, ob)
			}
		}
	}
	addBrandTo := func(target *[]string, seenTarget map[string]bool, raw string, strongOnly bool) {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			return
		}
		extracted := canon.ExtractBrandsFromText(trimmed, strongOnly, isMedical)
		if !strongOnly {
			if cls := canon.ClassifyBrand(trimmed, isMedical); cls.Canonical != "" {
				if !seenTarget[cls.Canonical] {
					seenTarget[cls.Canonical] = true
					*target = append(*target, cls.Canonical)
				}
				return
			}
			for _, b := range extracted {
				if b != "" && !seenTarget[b] {
					seenTarget[b] = true
					*target = append(*target, b)
				}
			}
			if len(extracted) == 0 {
				if norm := canon.NormalizeBrandWithContext(trimmed, isMedical); norm != "" && !canon.IsJunkBrand(norm, isMedical) {
					if !seenTarget[norm] {
						seenTarget[norm] = true
						*target = append(*target, norm)
					}
				}
			}
			return
		}
		for _, b := range extracted {
			if b != "" && !seenTarget[b] {
				seenTarget[b] = true
				*target = append(*target, b)
			}
		}
	}
	addBrand := func(raw string, strongOnly bool) {
		addBrandTo(&brands, seen, raw, strongOnly)
	}
	addAwardBrand := func(raw string, strongOnly bool) {
		addBrandTo(&awardedItemBrands, seenAward, raw, strongOnly)
	}
	if items, ok := lot["items"].([]any); ok {
		for _, itRaw := range items {
			it, okIt := itRaw.(map[string]any)
			if !okIt {
				continue
			}
			if br := extractLotNameText(it["brand_required"]); br != "" {
				addBrand(br, false)
			}
			if nm := extractLotNameText(it["name"]); nm != "" {
				addBrand(nm, true)
			}
			if sp := extractLotNameText(it["spec"]); sp != "" {
				addBrand(sp, true)
			}
		}
	}
	for _, listKey := range []string{"winners", "candidates"} {
		rows, _ := lot[listKey].([]any)
		for _, rowRaw := range rows {
			rm, okR := rowRaw.(map[string]any)
			if !okR {
				continue
			}
			ai, _ := rm["awarded_items"].([]any)
			for _, itRaw := range ai {
				it, okIt := itRaw.(map[string]any)
				if !okIt {
					continue
				}
				if b := extractLotNameText(it["brand"]); b != "" {
					addBrand(b, false)
					addAwardBrand(b, false)
				}
				if nm := extractLotNameText(it["name"]); nm != "" {
					addBrand(nm, true)
					addAwardBrand(nm, true)
				}
				if md := extractLotNameText(it["model"]); md != "" {
					addBrand(md, true)
					addAwardBrand(md, true)
				}
			}
			if listKey == "winners" {
				if bidder, _ := rm["bidder"].(map[string]any); bidder != nil {
					addWinnerOrg(bidder)
				}
			}
		}
	}
	if sss, _ := ppRaw["single_source_supplier"].(map[string]any); sss != nil {
		for _, ob := range ownerBrandsExactOrBranchFromMap(sss, true) {
			if !seen[ob] {
				seen[ob] = true
				brands = append(brands, ob)
			}
		}
	}
	if lotName != "" {
		addBrand(lotName, true)
	}
	if isSingleLot {
		if projTitle != "" {
			addBrand(projTitle, true)
		}
		for _, m := range activeRoundMembers(members) {
			if m != nil {
				addBrand(extractLotNameText(m.raw["title"]), true)
				if sss, _ := m.raw["single_source_supplier"].(map[string]any); sss != nil {
					nt, _ := m.raw["notice_type"].(string)
					if nt == "single_source" {
						addWinnerOrg(sss)
					} else {
						for _, ob := range ownerBrandsExactOrBranchFromMap(sss, true) {
							if !seen[ob] {
								seen[ob] = true
								brands = append(brands, ob)
							}
						}
					}
				}
				if ctr, _ := m.raw["contract"].(map[string]any); ctr != nil {
					if sup, _ := ctr["supplier"].(map[string]any); sup != nil {
						addWinnerOrg(sup)
					}
					if citems, _ := ctr["items"].([]any); len(citems) > 0 {
						for _, citRaw := range citems {
							if cit, _ := citRaw.(map[string]any); cit != nil {
								if b := extractLotNameText(cit["brand"]); b != "" {
									addBrand(b, false)
									addAwardBrand(b, false)
								}
								if nm := extractLotNameText(cit["name"]); nm != "" {
									addBrand(nm, true)
									addAwardBrand(nm, true)
								}
								if md := extractLotNameText(cit["model"]); md != "" {
									addBrand(md, true)
									addAwardBrand(md, true)
								}
							}
						}
					}
				}
				if mlots, _ := m.raw["lots"].([]any); len(mlots) <= 1 {
					for _, mlr := range mlots {
						mlm, _ := mlr.(map[string]any)
						if mlm == nil {
							continue
						}
						if brs, _ := mlm["bid_results"].([]any); len(brs) > 0 {
							for _, brRaw := range brs {
								br, _ := brRaw.(map[string]any)
								if br == nil {
									continue
								}
								stage, _ := br["stage"].(string)
								isW, hasW := br["is_winner"].(bool)
								if stage == "award" && (!hasW || isW) {
									if bidder, _ := br["bidder"].(map[string]any); bidder != nil {
										addWinnerOrg(bidder)
									}
								}
							}
						}
					}
				}
			}
		}
	}
	titleForMaint := projTitle
	if lotName != "" && !strings.Contains(titleForMaint, lotName) {
		titleForMaint = titleForMaint + " " + lotName
	}
	isMaintenance := strings.Contains(titleForMaint, "维保") || strings.Contains(titleForMaint, "维修") ||
		strings.Contains(titleForMaint, "保养") || strings.Contains(titleForMaint, "保修") ||
		strings.Contains(titleForMaint, "运维") || strings.Contains(titleForMaint, "维护")
	brands = canon.FilterOEMSingleWinnerBrands(brands, winnerNames, awardedItemBrands, isMaintenance)
	if len(brands) == 0 {
		return lot
	}
	out := make(map[string]any, len(lot)+1)
	for k, v := range lot {
		out[k] = v
	}
	out["brands"] = brands
	return out
}
