package dataplane

import (
	"fmt"
	"math/big"
	"strings"

	"github.com/superailabs/miaoqia/services/kernel/canon"
)

func orgBriefDisplayName(v any) string {
	mp, ok := v.(map[string]any)
	if !ok {
		return ""
	}
	raw, _ := mp["name_raw"].(string)
	if cleaned := canon.CleanOrgName(raw); cleaned != "" {
		return cleaned
	}
	return strings.TrimSpace(raw)
}

func fmtCNYBriefAmount(m any) string {
	mp, ok := m.(map[string]any)
	if !ok {
		return ""
	}
	cur, _ := mp["currency"].(string)
	if cur != "" && cur != "CNY" {
		return ""
	}
	raw := strings.TrimSpace(fmt.Sprint(mp["value"]))
	if raw == "" || raw == "<nil>" {
		return ""
	}
	r, okRat := new(big.Rat).SetString(raw)
	if !okRat || r.Sign() <= 0 {
		return ""
	}
	yi := new(big.Rat).SetInt64(100000000)
	wan := new(big.Rat).SetInt64(10000)
	if r.Cmp(yi) >= 0 {
		q := new(big.Rat).Quo(r, yi)
		s := strings.TrimRight(strings.TrimRight(q.FloatString(2), "0"), ".")
		return s + "亿元"
	}
	if r.Cmp(wan) >= 0 {
		q := new(big.Rat).Quo(r, wan)
		s := strings.TrimRight(strings.TrimRight(q.FloatString(2), "0"), ".")
		return s + "万元"
	}
	s := strings.TrimRight(strings.TrimRight(r.FloatString(2), "0"), ".")
	return s + "元"
}

// synthesizeDeterministicDecisionBrief builds a concise summary strictly from already-verified structured fields.
func synthesizeDeterministicDecisionBrief(f *fact, members []*fact) string {
	if f == nil || f.raw == nil {
		return ""
	}
	parts := make([]string, 0, 8)
	if buyer := orgBriefDisplayName(f.raw["buyer"]); buyer != "" {
		parts = append(parts, "采购人："+buyer)
	}
	if loc, ok := f.raw["location"].(map[string]any); ok {
		if locName, _ := loc["name_raw"].(string); strings.TrimSpace(locName) != "" {
			parts = append(parts, "地区："+strings.TrimSpace(locName))
		}
	}
	lots, _ := f.raw["lots"].([]any)
	if len(lots) > 1 {
		parts = append(parts, fmt.Sprintf("共%d个标包", len(lots)))
	}
	budget := fmtCNYBriefAmount(f.raw["budget"])
	maxPrice := fmtCNYBriefAmount(f.raw["max_price"])
	if budget == "" && len(lots) == 1 {
		if lot0, ok := lots[0].(map[string]any); ok {
			budget = fmtCNYBriefAmount(lot0["budget"])
			if maxPrice == "" {
				maxPrice = fmtCNYBriefAmount(lot0["max_price"])
			}
		}
	}
	if budget != "" {
		parts = append(parts, "预算"+budget)
	} else if maxPrice != "" {
		parts = append(parts, "最高限价"+maxPrice)
	}

	awardAmt := fmtCNYBriefAmount(f.raw["award_amount"])
	if awardAmt == "" {
		if ctr, ok := f.raw["contract"].(map[string]any); ok {
			awardAmt = fmtCNYBriefAmount(ctr["amount"])
		}
	}
	const maxDecisionBriefWinners = 6
	var prioritizedWins []string
	var fallbackWins []string
	seenWin := map[string]bool{}
	collectWinner := func(br map[string]any) {
		if st, _ := br["stage"].(string); st != "award" {
			return
		}
		if iw, hasIW := br["is_winner"].(bool); hasIW && !iw {
			return
		}
		bName := orgBriefDisplayName(br["bidder"])
		if bName == "" {
			return
		}
		cms, _ := br["consortium_members"].([]any)
		label := bName
		if len(cms) > 0 {
			label = fmt.Sprintf("%s等%d家联合体", bName, len(cms)+1)
		}
		if !seenWin[label] {
			seenWin[label] = true
			if items, ok := br["awarded_items"].([]any); ok && len(items) > 0 {
				prioritizedWins = append(prioritizedWins, label)
			} else {
				fallbackWins = append(fallbackWins, label)
			}
		}
		if awardAmt == "" && len(lots) == 1 {
			awardAmt = fmtCNYBriefAmount(br["price"])
		}
	}
	for _, l := range lots {
		lot, ok := l.(map[string]any)
		if !ok {
			continue
		}
		ws, _ := lot["winners"].([]any)
		for _, wRaw := range ws {
			if w, okW := wRaw.(map[string]any); okW {
				collectWinner(w)
			}
		}
		brs, _ := lot["bid_results"].([]any)
		for _, brRaw := range brs {
			if br, okB := brRaw.(map[string]any); okB {
				collectWinner(br)
			}
		}
	}
	if len(prioritizedWins)+len(fallbackWins) == 0 {
		for _, m := range members {
			if m == nil || m.raw == nil {
				continue
			}
			if awardAmt == "" {
				awardAmt = fmtCNYBriefAmount(m.raw["award_amount"])
			}
			mLots, _ := m.raw["lots"].([]any)
			for _, l := range mLots {
				lot, ok := l.(map[string]any)
				if !ok {
					continue
				}
				brs, _ := lot["bid_results"].([]any)
				for _, brRaw := range brs {
					if br, okB := brRaw.(map[string]any); okB {
						collectWinner(br)
					}
				}
			}
			if len(prioritizedWins)+len(fallbackWins) > maxDecisionBriefWinners {
				break
			}
		}
	}
	winNames := append(prioritizedWins, fallbackWins...)
	if len(winNames) > 0 {
		if len(winNames) > maxDecisionBriefWinners {
			parts = append(parts, fmt.Sprintf("中标人：%s等%d家", strings.Join(winNames[:maxDecisionBriefWinners], "、"), len(winNames)))
		} else {
			parts = append(parts, "中标人："+strings.Join(winNames, "、"))
		}
	}
	if awardAmt != "" {
		parts = append(parts, "成交金额"+awardAmt)
	}
	if len(parts) == 0 {
		return ""
	}
	title := strings.TrimSpace(dpTextVal(f.raw["title"]))
	body := strings.Join(parts, "；") + "。"
	if title != "" {
		return title + "：" + body
	}
	return body
}
