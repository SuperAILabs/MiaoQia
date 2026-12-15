package canon

import (
	"slices"
	"testing"
)

func TestPolicyHelpersSMEAndNegation(t *testing.T) {
	cases := []struct {
		raw      string
		wantRes  bool
		wantSig  bool
	}{
		// R24 Customer B provenance: pp_01M9G0EDTXHZ8G1W8GJ7JDY6XC
		{raw: "采购项目未预留份额专门面向中小企业采购。", wantRes: false, wantSig: true},
		{raw: "本项目未向中小企业预留采购份额。", wantRes: false, wantSig: true},
		{raw: "非专门面向中小企业采购", wantRes: false, wantSig: true},
		{raw: "□专门面向中小企业", wantRes: false, wantSig: false},
		{raw: "☑专门面向中小企业采购", wantRes: true, wantSig: true},
		{raw: "专门面向中小企业预留采购份额", wantRes: true, wantSig: true},
	}
	for _, tc := range cases {
		gotRes, gotSig := ClassifySMEReserved(tc.raw)
		if gotRes != tc.wantRes || gotSig != tc.wantSig {
			t.Fatalf("ClassifySMEReserved(%q) = (%v, %v), want (%v, %v)", tc.raw, gotRes, gotSig, tc.wantRes, tc.wantSig)
		}
	}
}

func TestPolicyHelpersAuthJunkLotAndOwnerBrands(t *testing.T) {
	if req, ok := ExtractOEMAuthRequired([]string{"无需原厂授权，仅提供常规维保"}); ok || req {
		t.Fatalf("expected negated OEM auth ignored, got (%v, %v)", req, ok)
	}
	if req, ok := ExtractOEMAuthRequired([]string{"须提供原厂针对本项目的专项授权书"}); !ok || !req {
		t.Fatalf("expected positive OEM auth, got (%v, %v)", req, ok)
	}
	if !IsJunkLotName("□允许进口设备投标") || IsJunkLotName("一标段：MRI主机采购") {
		t.Fatalf("IsJunkLotName mismatch")
	}
	if got := OwnerBrandsExactOrBranch("上海联影医疗科技股份有限公司", false); !slices.Contains(got, "联影") {
		t.Fatalf("expected 联影 owner brand, got %v", got)
	}
}
