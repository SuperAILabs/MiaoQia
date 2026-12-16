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
	if IsNegatedSMEPolicy("") {
		t.Fatalf("IsNegatedSMEPolicy(\"\") = true, want false")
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
	if req, ok := ExtractOEMAuthRequired([]string{"分支机构投标的，须提供总公司授权文件且授权书载明其民事责任由总公司承担"}); ok || req {
		t.Fatalf("expected parent/branch company auth ignored, got (%v, %v)", req, ok)
	}
	if req, ok := ExtractOEMAuthRequired([]string{"须提供原厂针对本项目的专项授权书"}); !ok || !req {
		t.Fatalf("expected positive OEM auth, got (%v, %v)", req, ok)
	}
	if !IsNonEligibilitySlotText("https://ggzy.gz.gov.cn/jyyw/index.html") ||
		!IsNonEligibilitySlotText("2026-12-01 09:00至2026-12-10 17:00") ||
		!IsNonEligibilitySlotText("投标文件递交截止时间：2026年12月15日 09:30") ||
		IsNonEligibilitySlotText("具有有效的医疗器械经营许可证") {
		t.Fatalf("IsNonEligibilitySlotText mismatch")
	}
	if !IsJunkLotName("□允许进口设备投标") || IsJunkLotName("一标段：MRI主机采购") {
		t.Fatalf("IsJunkLotName mismatch")
	}
	if got := OwnerBrandsExactOrBranch("上海联影医疗科技股份有限公司", false); !slices.Contains(got, "联影") {
		t.Fatalf("expected 联影 owner brand, got %v", got)
	}
	if sole := ResolveSoleOEMBrands([]string{"飞利浦(中国)投资有限公司"}); !slices.Equal(sole, []string{"飞利浦"}) {
		t.Fatalf("expected sole OEM 飞利浦, got %v", sole)
	}
	if filtered := FilterOEMSingleWinnerBrands([]string{"GE", "西门子", "飞利浦", "迈瑞"}, []string{"飞利浦(中国)投资有限公司"}, nil, false); !slices.Equal(filtered, []string{"飞利浦"}) {
		t.Fatalf("expected sole OEM filter [飞利浦], got %v", filtered)
	}
	if dealer := FilterOEMSingleWinnerBrands([]string{"GE", "迈瑞"}, []string{"代理商甲有限公司"}, nil, false); !slices.Equal(dealer, []string{"GE", "迈瑞"}) {
		t.Fatalf("expected non-OEM dealer passthrough, got %v", dealer)
	}
}

func TestTaxonomyM21Helpers(t *testing.T) {
	pcat, scs := ClassifyCatalogCode("A020808")
	if pcat != "goods" || !slices.Equal(scs, []string{"security_weak_current"}) {
		t.Fatalf("ClassifyCatalogCode(A020808) = (%q, %v)", pcat, scs)
	}
	if !IsEPCMaterialGoodsTitle("某EPC工程总承包项目商品混凝土框架采购公告") {
		t.Fatalf("expected EPC concrete purchase true")
	}
	if !IsEPCMaterialGoodsTitle("某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名") {
		t.Fatalf("expected verb-object EPC concrete pipe purchase true")
	}
	if !IsEPCMaterialGoodsTitle("某工业园(PC总承包)集采混凝土预制品任务 去报名") {
		t.Fatalf("expected verb-object PC concrete precast purchase true")
	}
	if IsEPCMaterialGoodsTitle("某EPC项目钢筋采购及安装工程") {
		t.Fatalf("expected EPC purchase + installation false")
	}
	for _, negTitle := range []string{"某项目集采混凝土管及安装工程招标公告", "某项目集采钢筋工程施工招标"} {
		if IsEPCMaterialGoodsTitle(negTitle) {
			t.Fatalf("expected %q IsEPCMaterialGoodsTitle false", negTitle)
		}
		if got := NormalizeProcurementCategory("works", negTitle, []string{"building_materials"}); got != "works" {
			t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want works", negTitle, got)
		}
	}
	for _, posTitle := range []string{
		"某EPC工程总承包项目商品混凝土框架采购公告",
		"某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名",
		"某工业园(PC总承包)集采混凝土预制品任务 去报名",
	} {
		for _, rawCat := range []string{"works", "goods", ""} {
			if got := NormalizeProcurementCategory(rawCat, posTitle, []string{"building_materials"}); got != "goods" {
				t.Fatalf("NormalizeProcurementCategory(%q, %q) = %q, want goods", rawCat, posTitle, got)
			}
		}
	}
	worksTitle := "某高速公路EPC设计施工总承包工程招标公告"
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"construction_engineering", "building_materials", "office_supplies", "food_catering", "consulting_design"},
		worksTitle,
		"works",
	); !slices.Equal(got, []string{"construction_engineering"}) {
		t.Fatalf("FilterBlockedCategoriesWithProcCat(works) = %v, want [construction_engineering]", got)
	}
	for _, suppressed := range []string{"building_materials", "office_supplies", "food_catering", "consulting_design"} {
		if IsCategoryAllowedForNotice(suppressed, worksTitle, "works") {
			t.Fatalf("IsCategoryAllowedForNotice(%q, works) = true, want false", suppressed)
		}
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"building_materials", "construction_engineering"},
		"某市政道路提升改造项目一期(EPC)集采混凝土管任务 去报名",
		"goods",
	); !slices.Equal(got, []string{"building_materials"}) {
		t.Fatalf("FilterBlockedCategoriesWithProcCat(epc verb-obj goods) = %v, want [building_materials]", got)
	}
	if got := StripAgencyAboutPrefix("【人工智能辅助招投标】某某招标代理有限公司关于XX采购公告"); got != "XX采购公告" {
		t.Fatalf("StripAgencyAboutPrefix = %q", got)
	}
	if cats := ClassifyTitleSubjectCategories("某EPC总承包工程商品混凝土框架采购公告"); len(cats) != 0 && slices.Contains(cats, "construction_engineering") {
		t.Fatalf("expected construction_engineering suppressed on EPC material purchase, got %v", cats)
	}
}
