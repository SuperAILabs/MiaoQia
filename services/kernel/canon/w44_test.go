package canon

import "testing"

func TestW44InferBrandFromModel(t *testing.T) {
	cases := []struct {
		text      string
		isMedical bool
		want      string
	}{
		{"YSIO X.pree", true, "西门子"},
		{"NeuViz Spire CL", true, "东软医疗"},
		{"PLD7600XD系列", true, "普爱医疗"},
		{"新东方 1000ND", true, "万东"},
		{"HERA XW12", true, "三星"},
		{"SpectralisHRA", true, "海德堡"},
		{"Optima -XE100", true, "贝克曼"},
		{"Optima CT680", true, "GE"},
		{"PLD7600XD", false, ""}, // medical-only guard
	}
	for _, tc := range cases {
		if got := InferBrandFromModel(tc.text, tc.isMedical); got != tc.want {
			t.Fatalf("InferBrandFromModel(%q, %v) = %q, want %q", tc.text, tc.isMedical, got, tc.want)
		}
	}
}

func TestW45MultiPlaqueGovBuyerPreserved(t *testing.T) {
	kept := []string{
		"上海市临港新片区城市建设交通运输事务中心(上海市临港新片区住房保障事务中心、上海市临港新片区建设工程质量安全监督站)",
		"上海市普陀区城市运行管理中心(上海市普陀区城市网格化综合管理中心、上海市普陀区政务服务中心、上海市普陀区大数据中心)",
		"中国建筑第八工程局有限公司",
	}
	for _, s := range kept {
		if IsJunkOrg(s) {
			t.Fatalf("expected valid multi-plaque gov buyer to be preserved, got junk: %q", s)
		}
	}
	rejected := []string{
		"中国建筑第八工程局有限公司和北京市丰房建筑工程有限公司的招标",
		"中国建筑第八工程局有限公司联合体投标",
	}
	for _, s := range rejected {
		if !IsJunkOrg(s) {
			t.Fatalf("expected sentence fragment to be rejected: %q", s)
		}
	}
}
