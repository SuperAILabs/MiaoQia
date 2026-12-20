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

	// Commit G: taxonomy precision guards & missing procurement_category convergence parity
	if cats := ClassifyTitleSubjectCategories("某公安局DNA实验室法医耗材及基因检测试剂采购"); slices.Contains(cats, "medical_consumables") {
		t.Fatalf("expected police DNA lab blocked from medical_consumables, got %v", cats)
	}
	if cats := ClassifyTitleSubjectCategories("某人民医院临床基因检测试剂及体外诊断耗材采购"); !slices.Contains(cats, "medical_consumables") {
		t.Fatalf("expected clinical IVD reagents in medical_consumables, got %v", cats)
	}
	medSW := "上海市医疗器械检验研究院关于杀毒软件的网上超市采购项目成交公告"
	if got := FilterBlockedCategoriesWithProcCat([]string{"medical_equipment", "it_software"}, medSW, "goods"); !slices.Equal(got, []string{"it_software"}) {
		t.Fatalf("FilterBlockedCategoriesWithProcCat(%q) = %v, want [it_software]", medSW, got)
	}
	if IsCategoryAllowedForNotice("medical_equipment", medSW, "goods") {
		t.Fatalf("IsCategoryAllowedForNotice(medical_equipment, %q) = true, want false", medSW)
	}
	if got := FilterBlockedCategoriesWithProcCat([]string{"medical_equipment"}, "某市政府采购中心关于一批设备采购项目中标公告", "goods"); !slices.Equal(got, []string{"medical_equipment"}) {
		t.Fatalf("expected generic buyer prefix preserved: got %v", got)
	}
	for _, blocked := range []struct {
		code  string
		cats  []string
		title string
		pcat  string
	}{
		{"medical_equipment", []string{"medical_equipment", "it_software"}, "浙江省中医院医疗设备管理系统多院区协同升级项目", "goods"},
		{"medical_equipment", []string{"medical_equipment"}, "2026年医疗设备采购（三十）动物专用多普勒超声成像系统公开招标公告", "goods"},
		{"medical_equipment", []string{"medical_equipment"}, "关于安吉县人民医院基于CT肿瘤AI早筛查项目的竞争性磋商公告", "goods"},
		{"medical_equipment", []string{"medical_equipment", "education_research"}, "滁州城市职业学院医学院教学设备购置（二次）更正公告", "goods"},
		{"medical_equipment", []string{"medical_equipment"}, "上海中医药大学多组学超高分辨率液质联用仪采购结果公告", "goods"},
		{"medical_consumables", []string{"medical_consumables"}, "市质检院2026年课题研究类采购项目——试剂耗材采购项目竞争性磋商公告", "goods"},
		{"medical_consumables", []string{"medical_consumables"}, "保定市动物疫病预防控制中心2026年监测试剂耗材采购结果公告", "goods"},
		{"medical_consumables", []string{"medical_consumables"}, "温岭市公安局毛发毒品检测-试剂耗材采购中标结果公告", "goods"},
		{"security_weak_current", []string{"security_weak_current"}, "新邵县大新镇三级公路弱电杆线迁移工程", "works"},
		{"security_weak_current", []string{"security_weak_current", "environmental_protection"}, "来宾市2026年大气污染防治监控平台服务采购项目比选公告", "services"},
		{"it_software", []string{"it_software"}, "中国铁塔广西分公司2026年百色政企客户网络通讯工程综合布线服务采购项目比选公告", "services"},
		{"it_software", []string{"it_software"}, "关于仙居县人工智能创新发展思路研究的竞争性磋商公告", "services"},
	} {
		if got := FilterBlockedCategoriesWithProcCat(blocked.cats, blocked.title, blocked.pcat); slices.Contains(got, blocked.code) {
			t.Fatalf("expected %q blocked on %q, got %v", blocked.code, blocked.title, got)
		}
	}
	for _, kept := range []struct {
		code  string
		title string
		pcat  string
	}{
		{"medical_consumables", "某医院检验科体外诊断试剂配送服务项目", "services"},
		{"medical_equipment", "浙江省医疗器械检验研究院高分辨质谱液相色谱质谱联用仪项目中标结果公告", "goods"},
		{"security_weak_current", "防城港市大气污染应急管控视频监控系统建设成交公告", "services"},
		{"it_software", "综合布线、安防设备及广播等信息化建设结果公告", "services"},
	} {
		if got := FilterBlockedCategoriesWithProcCat([]string{kept.code}, kept.title, kept.pcat); !slices.Contains(got, kept.code) {
			t.Fatalf("expected %q kept on %q, got %v", kept.code, kept.title, got)
		}
	}
	for _, tc := range []struct {
		raw   string
		title string
		cats  []string
		want  string
	}{
		{"", "大连市金州区第二人民医院诊疗服务能力提升项目-全自动生化分析仪采购中标结果公告", []string{"medical_equipment"}, "goods"},
		{"", "核酸检测试剂（TMA-化学发光法）合同公告", []string{"medical_consumables"}, "goods"},
		{"", "靖宇县疾病预防控制中心购置用电及取暖设备项目中标结果公告", nil, "goods"},
		{"", "三亚中央商务区地块项目精装工程（二标段）终止公告", nil, "works"},
		{"", "二矿区深部开采工程废标公示", nil, "works"},
		{"", "北京市2026年中央财政国土绿化项目中标候选人公示", nil, "works"},
		{"", "大连新机场空管工程塔台业务区建筑工程中标结果公示", []string{"construction_engineering"}, "works"},
		{"", "绥阳县公安局“三中心”建设项目合同公告", nil, "works"},
		{"", "双甸镇镇宗线、石曙线维修工程", nil, "works"},
		{"", "广西全州农村合作银行劳务外包项目流标公告", []string{"financial_legal_admin"}, "services"},
		{"", "安庆市社会治理一体化平台项目（五包）终止公告", []string{"it_software"}, "services"},
		{"", "南通技术中心分析实验室Sciex液质维修终止公告", nil, "services"},
		{"works", "G205旌德段美丽公路建设项目（补充设计）中标结果公示", nil, "services"},
		{"works", "厦门市湖里区2026P13地块及配套工程（设计“评定分离”）中标结果公示", nil, "services"},
		{"works", "坪山大道综合改造工程（北段）评估服务项目招标失败公告", nil, "services"},
		{"works", "临海市高标准农田建设工程质量和管护保险项目的公开招标公告", nil, "services"},
		{"works", "广西南方丘陵山地带历史遗留废弃矿山生态修复工程项目-贵港子项目详细勘查竞争性磋商公告", nil, "services"},
		{"works", "某市路灯节能改造能源托管服务", nil, "services"},
		{"works", "东方枢纽上海东站站场区上盖开发A2-N2地块新建工程电缆材料中标结果公示", nil, "goods"},
	} {
		if got := NormalizeProcurementCategory(tc.raw, tc.title, tc.cats); got != tc.want {
			t.Fatalf("NormalizeProcurementCategory(%q, %q) = %q, want %q", tc.raw, tc.title, got, tc.want)
		}
	}
	if got := NormalizeProcurementCategory("", "2026年第三批铁路建设项目钢轨联合采购项目招标公告", nil); got == "works" {
		t.Fatalf("expected rail goods procurement NOT works, got %q", got)
	}
	if !IsCategoryAllowedForNotice("medical_consumables", "某医院检验科体外诊断试剂配送服务项目", "services") {
		t.Fatalf("expected IVD reagent delivery service to remain allowed for medical_consumables")
	}
	if got := NormalizeProcurementCategory("", "某单位机电设备维保中标结果公示", nil); got == "goods" {
		t.Fatalf("expected equipment maintenance result NOT goods, got %q", got)
	}
	for _, tc := range []struct {
		code  string
		title string
	}{
		{"medical_equipment", "某公安医院医疗设备采购项目"},
		{"medical_consumables", "某公安医院体外诊断试剂采购项目"},
		{"medical_equipment", "深圳市宝安区空海医院自动发药系统等设备采购项目中标（成交）结果公告"},
		{"medical_equipment", "某医院X射线机采购项目"},
	} {
		if !IsCategoryAllowedForNotice(tc.code, tc.title, "goods") {
			t.Fatalf("expected %q allowed on %q", tc.code, tc.title)
		}
	}

	// M4.2 symmetric helpers: ${...} unwrap/strip, trailing 等 & geo brand/model cleaning, HTML tag strip in orgs
	gotImp := CleanCheckboxPolicy("产品应是来自中华人民共和国${或是与中华人民共和国有正常贸易与往来的国家或地区}的成熟稳定的产品。")
	wantImp := "产品应是来自中华人民共和国或是与中华人民共和国有正常贸易与往来的国家或地区的成熟稳定的产品。"
	if gotImp != wantImp {
		t.Fatalf("CleanCheckboxPolicy CJK template = %q, want %q", gotImp, wantImp)
	}
	if gotASCII := CleanCheckboxPolicy("进口产品：${isImport}不允许"); gotASCII != "进口产品：不允许" {
		t.Fatalf("CleanCheckboxPolicy ASCII template = %q", gotASCII)
	}
	if gotB := NormalizeBrand("天津 索维等"); gotB != "索维" {
		t.Fatalf("NormalizeBrand(天津 索维等) = %q, want 索维", gotB)
	}
	if gotB2 := NormalizeBrand("苏州迈瑞"); gotB2 != "迈瑞" {
		t.Fatalf("NormalizeBrand(苏州迈瑞) = %q, want 迈瑞", gotB2)
	}
	if gotB3 := NormalizeBrand("北京同仁堂"); gotB3 != "北京同仁堂" {
		t.Fatalf("NormalizeBrand(北京同仁堂) = %q, want 北京同仁堂", gotB3)
	}
	if gotM := CleanModelSurface("SW-2100等"); gotM != "SW-2100" {
		t.Fatalf("CleanModelSurface(SW-2100等) = %q, want SW-2100", gotM)
	}
	if gotOrg := CleanOrgName(`<span style="font-weight:normal">某科技有限公司</span>`); gotOrg != "某科技有限公司" {
		t.Fatalf("CleanOrgName(span) = %q", gotOrg)
	}

	// M4.3 symmetric region corridor masking & direct-governed cities (with exact UTF-8 byte offsets)
	corTitle := "广东省沈阳至海口国家高速公路湛江段改扩建工程"
	code, cs, ce, ok := FindRegionMatchSpan(corTitle)
	if !ok || code != "440800" || corTitle[cs:ce] != "湛江" {
		t.Fatalf("FindRegionMatchSpan(%q) = (%q, %d, %d, %v), want 440800 '湛江'", corTitle, code, cs, ce, ok)
	}
	if got := EffectiveRegionCodeWithHints("210100", "", nil, RegionHints{
		Title:     "G15沈阳至海口国家高速公路湛江段改扩建工程",
		BuyerName: "广东交通实业投资有限公司",
	}); got != "440800" {
		t.Fatalf("EffectiveRegionCodeWithHints corridor湛江 = %q, want 440800", got)
	}
	if got := EffectiveRegionCodeWithHints("210100", "", nil, RegionHints{
		Title:     "G15沈阳至海口国家高速公路改造工程",
		BuyerName: "广东交通实业投资有限公司",
	}); got != "440000" {
		t.Fatalf("EffectiveRegionCodeWithHints corridor广东 = %q, want 440000", got)
	}
	if got := ResolveRegion("虎门镇片区市政道路整治工程"); got != "441900" {
		t.Fatalf("ResolveRegion(虎门镇) = %q, want 441900", got)
	}
	if got := ResolveRegion("景德镇片区管网改造工程"); got != "" {
		t.Fatalf("ResolveRegion(景德镇片区) = %q, want empty", got)
	}
	for _, bad := range []string{"3抚松县枫林电站", "抚松县枫林电站", "某220千伏变电站", "2某某工程标段"} {
		if !IsJunkOrg(bad) {
			t.Fatalf("expected IsJunkOrg(%q) == true", bad)
		}
	}
	for _, good := range []string{
		"抚松县枫林电站有限责任公司",
		"南京市公路事业发展中心宁马收费站",
		"湖南安化抽水蓄能电站",
		"3M中国有限公司",
		"360数科科技有限公司",
		"301医院",
		"701研究所",
		"3501工厂",
		"21世纪教育集团",
		"58同城",
	} {
		if IsJunkOrg(good) {
			t.Fatalf("expected IsJunkOrg(%q) == false", good)
		}
	}

	// Batch F: symmetric conglomerate_shared_brands + DeriveTradingSystem
	for _, shared := range []string{"GE", "西门子", "飞利浦", "富士", "东芝", "佳能", "三星", "日立"} {
		if !IsConglomerateSharedBrand(shared) {
			t.Fatalf("expected IsConglomerateSharedBrand(%q) == true", shared)
		}
	}
	for _, focused := range []string{"迈瑞", "联影", "奥林巴斯", "大疆"} {
		if IsConglomerateSharedBrand(focused) {
			t.Fatalf("expected IsConglomerateSharedBrand(%q) == false", focused)
		}
	}
	tsCases := []struct {
		raw, sid, pcode, meth, pcat, title, buyer, want string
	}{
		{"soe_procurement", "zhejiang-government-procurement", "", "", "", "", "", "soe_procurement"},
		{"", "zhejiang-government-procurement", "", "", "", "", "", "government_procurement"},
		{"", "sichuan-ggzy-construction", "", "", "", "", "", "construction_bidding"},
		{"", "china-tower-cg", "", "", "", "", "", "soe_procurement"},
		{"", "guangxi-ggzy", "GXZC2026-G1-010001-JYZX", "", "", "", "", "government_procurement"},
		{"", "national-public-resources", "", "", "", "某项目工程施工总承包政府采购竞争性磋商公告", "", "government_procurement"},
		{"", "national-public-resources", "", "", "works", "", "", "construction_bidding"},
		{"", "national-public-resources", "", "", "goods", "", "", ""},
		{"", "some-commercial-bank-portal", "", "", "goods", "", "", ""},
		{"", "national-public-resources", "", "", "", "", "中国移动通信集团有限公司", "soe_procurement"},
		{"", "national-public-resources", "", "single_source", "", "中国移动某省分公司设备单一来源采购公告", "中国移动通信集团有限公司", "soe_procurement"},
	}
	for _, tc := range tsCases {
		if got := DeriveTradingSystem(tc.raw, tc.sid, tc.pcode, tc.meth, tc.pcat, tc.title, tc.buyer); got != tc.want {
			t.Fatalf("DeriveTradingSystem(%+v) = %q, want %q", tc, got, tc.want)
		}
	}
}
