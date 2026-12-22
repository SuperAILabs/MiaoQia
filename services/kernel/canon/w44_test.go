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
