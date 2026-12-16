package canon

import (
	"slices"
	"strings"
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
		!IsNonEligibilitySlotText("2026-11-05 00:00:00") ||
		!IsNonEligibilitySlotText("投标文件递交截止时间：2026年12月15日 09:30") ||
		!IsNonEligibilitySlotText("下载资格预审/招标文件的网络地址：广州交易集团有限公司网站（www.gzggzy.cn）") ||
		!IsNonEligibilitySlotText("投标人应在截止时间前通过广州交易集团有限公司（广州公共资源交易中心）交易平台网站递交电子投标文件") ||
		!IsNonEligibilitySlotText("其他要求：详见本项目招标公告") ||
		IsNonEligibilitySlotText("未被列入信用中国网站(www.creditchina.gov.cn)失信被执行人及中国政府采购网(www.ccgp.gov.cn)严重违法失信行为记录名单") ||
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
	// Commit C P1-2: host-lot material isolation & non-subject buyer prefix masking while preserving region extraction
	hostPipe := "广西南宁市邕北灌区工程施工Ⅰ标、Ⅱ标盾构管片采购"
	if got := extractCoreSubjectTitle(hostPipe); got != "盾构管片采购" {
		t.Fatalf("extractCoreSubjectTitle(%q) = %q, want 盾构管片采购", hostPipe, got)
	}
	if cats := ClassifyTitleSubjectCategories(hostPipe); slices.Contains(cats, "water_conservancy_agriculture") || slices.Contains(cats, "construction_engineering") {
		t.Fatalf("ClassifyTitleSubjectCategories(%q) unexpected engineering cats: %v", hostPipe, cats)
	}
	if got := NormalizeProcurementCategory("works", hostPipe, []string{"building_materials"}); got != "goods" {
		t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want goods", hostPipe, got)
	}
	emallSW := "上海市建设工程安全质量监督总站关于办公软件的网上超市采购项目成交公告"
	if got := StripAgencyAboutPrefix(emallSW); !strings.HasPrefix(got, "上海市") {
		t.Fatalf("StripAgencyAboutPrefix must preserve buyer province/city: got %q", got)
	}
	if got := NormalizeProcurementCategory("works", emallSW, []string{"it_software"}); got != "goods" {
		t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want goods", emallSW, got)
	}
	medIT := "浙江国际招投标有限公司关于浙江省医疗器械检验研究院院务治理应用国产适配采购项目中标(成交)结果公告"
	if cats := ClassifyTitleSubjectCategories(medIT); slices.Contains(cats, "medical_equipment") {
		t.Fatalf("ClassifyTitleSubjectCategories(%q) falsely triggered medical_equipment: %v", medIT, cats)
	}
	if cats := ClassifyTitleSubjectCategories("浙江省医疗器械检验研究院医用超声诊断仪采购项目"); !slices.Contains(cats, "medical_equipment") {
		t.Fatalf("expected real medical purchase at 医疗器械检验研究院 to keep medical_equipment, got %v", cats)
	}
	// Commit E: echo/portal tags must not falsely trigger hostIsolated on works;
	// genuine host-lot isolation handles services and keeps subcontracting as works.
	echoWorks := "汇长大厦地基基础及主体结构加固工程中标信息-汇长大厦地基基础及主体结构加固工程"
	ebiaoWorks := "新建长沙至赣州高速铁路云贵厦联络线等工程长沙西站公寓综合楼工程施工总价承包招标公告【电子标】"
	for _, wt := range []string{echoWorks, ebiaoWorks} {
		if got := NormalizeProcurementCategory("works", wt, []string{"construction_engineering"}); got != "works" {
			t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want works", wt, got)
		}
		if cats := FilterBlockedCategoriesWithProcCat([]string{"construction_engineering"}, wt, "works"); !slices.Contains(cats, "construction_engineering") {
			t.Fatalf("FilterBlockedCategoriesWithProcCat(%q) = %v, want construction_engineering kept", wt, cats)
		}
	}
	hostSvc := "中国安能一局老鹰岩二级水电站零星工程施工1标机械租赁服务采购项目招标公告"
	if got := NormalizeProcurementCategory("works", hostSvc, []string{"construction_engineering"}); got != "services" {
		t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want services", hostSvc, got)
	}
	hostSub := "中国安能一局阿坝州茂县赤沙较（二期）150MW光伏发电项目施工Ⅱ标光伏场区建安工程劳务分包采购招标公告"
	if got := NormalizeProcurementCategory("works", hostSub, []string{"construction_engineering"}); got != "works" {
		t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want works", hostSub, got)
	}
	if cats := FilterBlockedCategoriesWithProcCat([]string{"construction_engineering"}, hostSub, "works"); !slices.Contains(cats, "construction_engineering") {
		t.Fatalf("FilterBlockedCategoriesWithProcCat(%q) = %v, want construction_engineering kept", hostSub, cats)
	}
	for _, gt := range []string{
		"达州南站站区配套工程施工一标段项目（专业工程暂估价）电梯安装工程设备采购",
		"嘉兴至枫南市域铁路强电工程施工标段第一批物资采购招标公告",
		"中铁十六局集团地铁工程有限公司科尔沁左翼后旗 2025 年高标准农田建设项目施工第三标段项目经理部软管及农用滴灌带采购",
	} {
		if got := NormalizeProcurementCategory("works", gt, []string{"construction_engineering"}); got != "goods" {
			t.Fatalf("NormalizeProcurementCategory(works, %q) = %q, want goods", gt, got)
		}
	}
}
