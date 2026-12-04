package detection

import (
	"context"
	"slices"
	"testing"

	"github.com/superailabs/miaoqia/services/subsystems/detection/api"
	searchapi "github.com/superailabs/miaoqia/services/subsystems/search/api"
)

type spyPercolator struct {
	facts []searchapi.Fact
}

func (s *spyPercolator) Register(context.Context, searchapi.WatchQuery) error { return nil }
func (s *spyPercolator) Remove(context.Context, string) error                 { return nil }
func (s *spyPercolator) Percolate(_ context.Context, fact searchapi.Fact) ([]string, error) {
	s.facts = append(s.facts, fact)
	return []string{"tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1"}, nil
}

func TestSearchCandidatesTenantsForProjectsRichDisplayFields(t *testing.T) {
	spy := &spyPercolator{}
	c := searchCandidates{percolator: spy}
	amt := int64(1800000)
	authReq := true
	units := []api.Unit{{
		FactType: "tendering.bid_result",
		Domain:   "INF-PROC",
		Fields:   map[string]any{"result_type": "awarded"},
		Display: api.Display{
			Title:                 "某院彩超采购中标结果",
			WinnerName:            "杭州示例医疗",
			BuyerName:             "某市第一人民医院",
			Location:              "330100",
			Categories:            []string{"medical_equipment"},
			AmountCNY:             &amt,
			NoticeType:            "award",
			Brands:                []string{"迈瑞"},
			SearchKeywords:        []string{"彩超"},
			SemanticTags:          []string{"三甲医院"},
			DecisionBrief:         "三甲医院采购迈瑞彩超",
			Candidates:            []string{"杭州示例医疗", "候选乙公司"},
			AuthorizationRequired: &authReq,
		},
	}}
	tenants, err := c.TenantsFor(context.Background(), "cell-01", api.FactRef{
		ID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1", Version: 2, ObjectType: "tendering.notice", InfoDomain: "INF-PROC",
	}, units)
	if err != nil || len(tenants) != 1 || len(spy.facts) != 1 || len(spy.facts[0].Units) != 1 {
		t.Fatalf("tenants=%v err=%v facts=%#v", tenants, err, spy.facts)
	}
	u := spy.facts[0].Units[0]
	if u.Title != "某院彩超采购中标结果" || u.NoticeType != "award" || u.BuyerName != "某市第一人民医院" ||
		u.WinnerName != "杭州示例医疗" || !slices.Equal(u.Candidates, []string{"杭州示例医疗", "候选乙公司"}) ||
		!slices.Equal(u.Brands, []string{"迈瑞"}) || !slices.Equal(u.SearchKeywords, []string{"彩超"}) ||
		!slices.Equal(u.SemanticTags, []string{"三甲医院"}) || u.DecisionBrief != "三甲医院采购迈瑞彩超" ||
		u.AmountCNY == nil || *u.AmountCNY != 1800000 || u.AuthorizationRequired == nil || !*u.AuthorizationRequired {
		t.Fatalf("projected FactUnit mismatch: %#v", u)
	}
}
