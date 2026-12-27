package canon

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"testing"
	"time"

	"go.yaml.in/yaml/v3"
)

type regionResolveCase struct {
	ID       string  `yaml:"id"`
	Raw      string  `yaml:"raw"`
	Expected *string `yaml:"expected"`
}

type regionFilterCase struct {
	ID          string   `yaml:"id"`
	Op          string   `yaml:"op"`
	Single      string   `yaml:"single"`
	Values      []string `yaml:"values"`
	ExpSingle   string   `yaml:"exp_single"`
	ExpList     []string `yaml:"exp_list"`
	ExpConflict bool     `yaml:"exp_conflict"`
	FactCode    string   `yaml:"fact_code"`
	QueryCode   string   `yaml:"query_code"`
	Code        string   `yaml:"code"`
	RawCode     string   `yaml:"raw_code"`
	SourceID    string   `yaml:"source_id"`
	Expected    any      `yaml:"expected"`
}

type brandClassifyCase struct {
	ID           string  `yaml:"id"`
	Raw          string  `yaml:"raw"`
	Medical      bool    `yaml:"medical"`
	ExpTier      string  `yaml:"exp_tier"`
	ExpCanonical *string `yaml:"exp_canonical"`
}

type brandExtractCase struct {
	ID         string   `yaml:"id"`
	Text       string   `yaml:"text"`
	StrongOnly bool     `yaml:"strong_only"`
	Medical    bool     `yaml:"medical"`
	Expected   []string `yaml:"expected"`
}

type orgCleanCase struct {
	ID             string   `yaml:"id"`
	Op             string   `yaml:"op"`
	Raw            string   `yaml:"raw"`
	USCC           string   `yaml:"uscc"`
	ExpClean       string   `yaml:"exp_clean"`
	ExpKey         string   `yaml:"exp_key"`
	ExpJunk        bool     `yaml:"exp_junk"`
	Expected       any      `yaml:"expected"`
	ExpContains    []string `yaml:"exp_contains"`
	ExpNotContains []string `yaml:"exp_not_contains"`
	ExpExcludes    []string `yaml:"exp_excludes"`
}

type taxonomyCase struct {
	ID          string   `yaml:"id"`
	Op          string   `yaml:"op"`
	Raw         string   `yaml:"raw"`
	Title       string   `yaml:"title"`
	Single      string   `yaml:"single"`
	Values      []string `yaml:"values"`
	ExpSingle   string   `yaml:"exp_single"`
	ExpList     []string `yaml:"exp_list"`
	ExpConflict bool     `yaml:"exp_conflict"`
	Expected    any      `yaml:"expected"`
}

type goldenSuite struct {
	RegionResolve    []regionResolveCase `yaml:"region_resolve"`
	RegionFilter     []regionFilterCase  `yaml:"region_filter"`
	BrandClassify    []brandClassifyCase `yaml:"brand_classify"`
	BrandExtractText []brandExtractCase  `yaml:"brand_extract_text"`
	OrgClean         []orgCleanCase      `yaml:"org_clean"`
	Taxonomy         []taxonomyCase      `yaml:"taxonomy"`
}

func loadGoldenSuite(t *testing.T) goldenSuite {
	t.Helper()
	path := filepath.Join("..", "..", "..", "contracts", "canon", "golden_cases.yaml")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read golden_cases.yaml: %v", err)
	}
	var suite goldenSuite
	if err := yaml.Unmarshal(raw, &suite); err != nil {
		t.Fatalf("unmarshal golden_cases.yaml: %v", err)
	}
	return suite
}

func toStringSlice(v any) []string {
	raw, _ := v.([]any)
	out := make([]string, 0, len(raw))
	for _, x := range raw {
		if s, ok := x.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func TestGoldenSuiteParity(t *testing.T) {
	suite := loadGoldenSuite(t)

	for _, c := range suite.RegionResolve {
		want := ""
		if c.Expected != nil {
			want = *c.Expected
		}
		if got := ResolveRegion(c.Raw); got != want {
			t.Errorf("%s: ResolveRegion(%q) = %q, want %q", c.ID, c.Raw, got, want)
		}
	}

	for _, c := range suite.RegionFilter {
		switch c.Op {
		case "normalize_regions_slice":
			s, l, conf := NormalizeRegionsSlice(c.Single, c.Values)
			if s != c.ExpSingle || !slices.Equal(l, c.ExpList) || (conf != "") != c.ExpConflict {
				t.Errorf("%s: NormalizeRegionsSlice(%q, %v) = (%q, %v, %q), want (%q, %v, conflict=%v)",
					c.ID, c.Single, c.Values, s, l, conf, c.ExpSingle, c.ExpList, c.ExpConflict)
			}
		case "normalize_watch_regions":
			if got := NormalizeWatchRegionList(c.Values); !slices.Equal(got, c.ExpList) {
				t.Errorf("%s: NormalizeWatchRegionList = %v, want %v", c.ID, got, c.ExpList)
			}
		case "region_matches":
			want, _ := c.Expected.(bool)
			if got := RegionMatches(c.FactCode, c.QueryCode); got != want {
				t.Errorf("%s: RegionMatches(%q, %q) = %v, want %v", c.ID, c.FactCode, c.QueryCode, got, want)
			}
		case "code_to_name":
			want, _ := c.Expected.(string)
			if got := RegionCodeToName(c.Code); got != want {
				t.Errorf("%s: RegionCodeToName(%q) = %q, want %q", c.ID, c.Code, got, want)
			}
		case "effective_region":
			want, _ := c.Expected.(string)
			if got := EffectiveRegionCode(c.RawCode, c.SourceID, nil); got != want {
				t.Errorf("%s: EffectiveRegionCode(%q, %q) = %q, want %q", c.ID, c.RawCode, c.SourceID, got, want)
			}
		default:
			t.Fatalf("unknown region_filter op %q", c.Op)
		}
	}

	for _, c := range suite.BrandClassify {
		res := ClassifyBrand(c.Raw, c.Medical)
		wantCan := ""
		if c.ExpCanonical != nil {
			wantCan = *c.ExpCanonical
		}
		if res.Tier != c.ExpTier || res.Canonical != wantCan {
			t.Errorf("%s: ClassifyBrand(%q, med=%v) = (%s, %q), want (%s, %q)",
				c.ID, c.Raw, c.Medical, res.Tier, res.Canonical, c.ExpTier, wantCan)
		}
	}

	for _, c := range suite.BrandExtractText {
		if got := ExtractBrandsFromText(c.Text, c.StrongOnly, c.Medical); !slices.Equal(got, c.Expected) {
			t.Errorf("%s: ExtractBrandsFromText = %v, want %v", c.ID, got, c.Expected)
		}
	}

	for _, c := range suite.OrgClean {
		op := c.Op
		if op == "" {
			op = "clean"
		}
		switch op {
		case "clean":
			if gotJunk := IsJunkOrg(c.Raw); gotJunk != c.ExpJunk {
				t.Errorf("%s: IsJunkOrg(%q) = %v, want %v", c.ID, c.Raw, gotJunk, c.ExpJunk)
			}
			if gotClean := CleanOrgName(c.Raw); gotClean != c.ExpClean {
				t.Errorf("%s: CleanOrgName(%q) = %q, want %q", c.ID, c.Raw, gotClean, c.ExpClean)
			}
			if gotKey := OrgMatchKey(c.Raw); gotKey != c.ExpKey {
				t.Errorf("%s: OrgMatchKey(%q) = %q, want %q", c.ID, c.Raw, gotKey, c.ExpKey)
			}
		case "split_consortium":
			want := toStringSlice(c.Expected)
			if got := SplitConsortiumOrgs(c.Raw); !slices.Equal(got, want) {
				t.Errorf("%s: SplitConsortiumOrgs(%q) = %v, want %v", c.ID, c.Raw, got, want)
			}
		case "expand_aliases":
			got := ExpandOrgAliases(c.Raw)
			for _, wanted := range c.ExpContains {
				if !slices.Contains(got, wanted) {
					t.Errorf("%s: ExpandOrgAliases(%q) = %v missing %q", c.ID, c.Raw, got, wanted)
				}
			}
		case "expand_org_query":
			got, gotEx := ExpandOrgQuery(c.Raw)
			for _, wanted := range c.ExpContains {
				if !slices.Contains(got, wanted) {
					t.Errorf("%s: ExpandOrgQuery(%q) = %v missing %q", c.ID, c.Raw, got, wanted)
				}
			}
			for _, forbidden := range c.ExpNotContains {
				if slices.Contains(got, forbidden) {
					t.Errorf("%s: ExpandOrgQuery(%q) = %v unexpectedly contains %q", c.ID, c.Raw, got, forbidden)
				}
			}
			if !slices.Equal(gotEx, c.ExpExcludes) {
				t.Errorf("%s: ExpandOrgQuery(%q) excludes = %v, want %v", c.ID, c.Raw, gotEx, c.ExpExcludes)
			}
		case "is_valid_org":
			want, _ := c.Expected.(bool)
			if got := IsValidOrg(c.Raw, c.USCC); got != want {
				t.Errorf("%s: IsValidOrg(%q, %q) = %v, want %v", c.ID, c.Raw, c.USCC, got, want)
			}
		default:
			t.Fatalf("unknown org_clean op %q", op)
		}
	}

	for _, c := range suite.Taxonomy {
		switch c.Op {
		case "notice_type":
			want, _ := c.Expected.(string)
			if got := MapNoticeType(c.Raw); got != want {
				t.Errorf("%s: MapNoticeType(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "procurement_category":
			want, _ := c.Expected.(string)
			if got := MapProcurementCategory(c.Raw); got != want {
				t.Errorf("%s: MapProcurementCategory(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "method_slice":
			s, l, conf := NormalizeMethodsSlice(c.Single, c.Values)
			if s != c.ExpSingle || !slices.Equal(l, c.ExpList) || (conf != "") != c.ExpConflict {
				t.Errorf("%s: NormalizeMethodsSlice = (%q, %v, %q), want (%q, %v, conflict=%v)",
					c.ID, s, l, conf, c.ExpSingle, c.ExpList, c.ExpConflict)
			}
		case "trading_system":
			want, _ := c.Expected.(string)
			if got := MapTradingSystem(c.Raw); got != want {
				t.Errorf("%s: MapTradingSystem(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "evaluation_method":
			want, _ := c.Expected.(string)
			if got := MapEvaluationMethod(c.Raw); got != want {
				t.Errorf("%s: MapEvaluationMethod(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "project_stage":
			want, _ := c.Expected.(string)
			if got := MapProjectStage(c.Raw); got != want {
				t.Errorf("%s: MapProjectStage(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "subject_category":
			want, _ := c.Expected.(string)
			if got := MapSubjectCategory(c.Raw); got != want {
				t.Errorf("%s: MapSubjectCategory(%q) = %q, want %q", c.ID, c.Raw, got, want)
			}
		case "classify_title":
			want := toStringSlice(c.Expected)
			if got := ClassifyTitleSubjectCategories(c.Title); !slices.Equal(got, want) {
				t.Errorf("%s: ClassifyTitleSubjectCategories(%q) = %v, want %v", c.ID, c.Title, got, want)
			}
		default:
			t.Fatalf("unknown taxonomy op %q", c.Op)
		}
	}
}

func TestRegionHintsAndSourceDefaults(t *testing.T) {
	if got := SourceDefaultRegion("bfjsjt-tender"); got != "650000" {
		t.Fatalf("SourceDefaultRegion(bfjsjt-tender) = %q, want 650000", got)
	}
	if got := SourceDefaultRegion("crccep-bidding-mat"); got != "100000" {
		t.Fatalf("SourceDefaultRegion(crccep-bidding-mat) = %q, want 100000", got)
	}
	if got := SourceDefaultRegion("national-public-resources"); got != "" {
		t.Fatalf("SourceDefaultRegion(national-public-resources) = %q, want empty", got)
	}
	if got := ResolveRegionFromUSCC("91410800MA40TEST1X"); got != "410800" {
		t.Fatalf("ResolveRegionFromUSCC = %q, want 410800", got)
	}
	// Multi-region portal resolves specific local county from title.
	gotCounty := EffectiveRegionCodeWithHints("", "", []string{"public:national-public-resources"}, RegionHints{
		Title: "中国电信股份有限公司沭阳分公司ICT项目",
	})
	if gotCounty != "321322" {
		t.Fatalf("EffectiveRegionCodeWithHints county = %q, want 321322", gotCounty)
	}
	// Dedicated central SOE portal falls back to 100000 when no local hint is present.
	gotDefault := EffectiveRegionCodeWithHints("", "", []string{"public:crccep-bidding-mat"}, RegionHints{
		Title: "国家电投集团能源科学技术研究院招标公告",
	})
	if gotDefault != "100000" {
		t.Fatalf("EffectiveRegionCodeWithHints central = %q, want 100000", gotDefault)
	}
	// Generic "全国集采" in title without buyer/location stays empty on ccgp.
	if got := EffectiveRegionCodeWithHints("", "", []string{"public:ccgp"}, RegionHints{
		Title: "无区划全国集采项目",
	}); got != "" {
		t.Fatalf("expected unlocalized title without buyer/location to stay empty, got %q", got)
	}
	// Central SOE HQ ignores Beijing HQ USCC prefix and lands on 100000 instead of hardcoding 110000.
	gotCentralSOE := EffectiveRegionCodeWithHints("", "", []string{"public:national-public-resources"}, RegionHints{
		BuyerName: "中国建筑集团有限公司",
		BuyerUSCC: "91110000100001001X",
		Title:     "集团统采项目",
	})
	if gotCentralSOE != "100000" {
		t.Fatalf("EffectiveRegionCodeWithHints central SOE = %q, want 100000", gotCentralSOE)
	}
}

func TestWave13DResidualOrgCleanAndSplitParity(t *testing.T) {
	for _, junk := range []string{"【联合体牵头人】", "【联合体成员】", "/(非联合体)", "拉萨市项目负责人"} {
		if !IsJunkOrg(junk) {
			t.Errorf("IsJunkOrg(%q) = false, want true", junk)
		}
		if got := CleanOrgName(junk); got != "" {
			t.Errorf("CleanOrgName(%q) = %q, want empty", junk, got)
		}
	}
	for _, tc := range []struct{ raw, want string }{
		{"上海东航招标咨询有限公司地址:上海市虹桥机场空港三路180号", "上海东航招标咨询有限公司"},
		{"公诚管理咨询有限公司招标代理机构地址:广州市天河区...", "公诚管理咨询有限公司"},
		{"中国华能集团有限公司北京睿采数动科技分公司地址:北京市昌平区联系人:王女士电话:400-010-1086", "中国华能集团有限公司北京睿采数动科技分公司"},
	} {
		if got := CleanOrgName(tc.raw); got != tc.want {
			t.Errorf("CleanOrgName(%q) = %q, want %q", tc.raw, got, tc.want)
		}
	}
	if got := SplitConsortiumOrgs("天长市住房和城乡建设局、天长市重点工程建设管理处"); !slices.Equal(got, []string{"天长市住房和城乡建设局", "天长市重点工程建设管理处"}) {
		t.Errorf("SplitConsortiumOrgs(天长) = %v", got)
	}
	if got := SplitConsortiumOrgs("庐江县柯坦镇人民政府、庐江县美江建设有限公司"); !slices.Equal(got, []string{"庐江县柯坦镇人民政府", "庐江县美江建设有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(庐江) = %v", got)
	}
	for _, tc := range []struct{ raw, want string }{
		{"安庆市水利水电规划设计院有限公司(联合体)", "安庆市水利水电规划设计院有限公司"},
		{"遵义医康医药有限公司 ,联合体: 无", "遵义医康医药有限公司"},
	} {
		if got := CleanOrgName(tc.raw); got != tc.want {
			t.Errorf("CleanOrgName(%q) = %q, want %q", tc.raw, got, tc.want)
		}
	}
	if got := SplitConsortiumOrgs("投标联合体:中移系统集成有限公司"); !slices.Equal(got, []string{"中移系统集成有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(投标联合体) = %v", got)
	}
	if got := SplitConsortiumOrgs("【联合体牵头人】湖北顺安"); !slices.Equal(got, []string{"湖北顺安"}) {
		t.Errorf("SplitConsortiumOrgs(湖北顺安) = %v", got)
	}
	if got := SplitConsortiumOrgs("中色科技股份有限公司(联合体牵头人)中国有色金属工业昆明勘察设计研究院有限公司"); !slices.Equal(got, []string{"中色科技股份有限公司", "中国有色金属工业昆明勘察设计研究院有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(中色) = %v", got)
	}
	if got := SplitConsortiumOrgs("河北建设集团股份有限公司和中冀轩辕建设科技有限公司联合体单位"); !slices.Equal(got, []string{"河北建设集团股份有限公司", "中冀轩辕建设科技有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(河北建设) = %v", got)
	}
	if got := SplitConsortiumOrgs("陆丰市市政建设工程公司/广东省建筑设计研究院集团股份有限公司/中国二冶集团有限公司<联合体>"); !slices.Equal(got, []string{"陆丰市市政建设工程公司", "广东省建筑设计研究院集团股份有限公司", "中国二冶集团有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(陆丰) = %v", got)
	}
	if got := CleanOrgName("太原市第一建筑工程集团有限公司(联合体单位)"); got != "太原市第一建筑工程集团有限公司" {
		t.Errorf("CleanOrgName(联合体单位) = %q", got)
	}
	if got := CleanOrgName("皓筠工程设计有限公司（联合体单位）"); got != "皓筠工程设计有限公司" {
		t.Errorf("CleanOrgName(全角联合体单位) = %q", got)
	}
	if got := SplitConsortiumOrgs("中国电建集团重庆工程有限公司&中国电建集团江西省电力设计院有限公司联合体项目负责人:徐本财身份证号:512225196905******"); !slices.Equal(got, []string{"中国电建集团重庆工程有限公司", "中国电建集团江西省电力设计院有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(重庆&江西联合体项目负责人) = %v", got)
	}
	if got := CleanOrgName("北京蓝波今朝科技\n有限公司"); got != "北京蓝波今朝科技有限公司" {
		t.Errorf("CleanOrgName(wrapped 北京蓝波今朝科技) = %q", got)
	}
	if IsJunkOrg("北京蓝波今朝科技\n有限公司") {
		t.Errorf("IsJunkOrg(wrapped 北京蓝波今朝科技) = true, want false")
	}
	if got := CleanOrgName("中船海通电子科技（沈阳）有限\n责任公司"); got != "中船海通电子科技(沈阳)有限责任公司" {
		t.Errorf("CleanOrgName(wrapped 中船海通) = %q", got)
	}
	if got := SplitConsortiumOrgs("北京蓝波今朝科技\n有限公司"); !slices.Equal(got, []string{"北京蓝波今朝科技有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(wrapped 北京蓝波今朝科技) = %v", got)
	}
	if got := CleanOrgName("甲科技有限公司\n乙科技有限公司"); got != "" {
		t.Errorf("CleanOrgName(stacked multi-orgs) = %q, want empty", got)
	}
	if !IsJunkOrg("甲科技有限公司\n乙科技有限公司") {
		t.Errorf("IsJunkOrg(stacked multi-orgs) = false, want true")
	}
}

func TestWave14BRegionCrossCheckAndBlockedCategories(t *testing.T) {
	if got := EffectiveRegionCodeWithHints("440300", "", []string{"public:national-public-resources"}, RegionHints{
		BuyerName: "南京市城市建设投资控股（集团）有限责任公司秦淮东河一期工程建设管理中心",
		Title:     "江苏省秦淮河防洪治理工程（南京市秦淮东河一期工程）施工7标",
	}); got != "320100" {
		t.Errorf("Qinhuai Nanjing override = %q, want 320100", got)
	}
	if got := EffectiveRegionCodeWithHints("620000", "", []string{"public:national-public-resources"}, RegionHints{
		BuyerName: "茂县住房和城乡建设局",
		Title:     "茂县某道路及排水改造工程招标公告",
	}); got != "513223" {
		t.Errorf("Maoxian override = %q, want 513223", got)
	}
	if got := EffectiveRegionCodeWithHints("110000", "", []string{"public:national-public-resources"}, RegionHints{
		BuyerName: "北京市财政局",
		Title:     "深圳迈瑞设备北京医院采购项目",
	}); got != "110000" {
		t.Errorf("corroborated Beijing kept = %q, want 110000", got)
	}
	if got := EffectiveRegionCodeWithHints("650400", "", []string{"public:national-public-resources"}, RegionHints{
		BuyerName: "吐鲁番市人民医院",
		Title:     "新疆维吾尔自治区吐鲁番市医疗设备采购",
	}); got != "650400" {
		t.Errorf("Turpan corroborated = %q, want 650400", got)
	}
	if got := FilterBlockedCategories([]string{"office_supplies"}, "河南省司法厅2026年警服采购项目合同"); len(got) != 0 {
		t.Errorf("FilterBlockedCategories(uniform) = %v, want empty", got)
	}
	if got := FilterBlockedCategories([]string{"office_supplies", "construction_engineering"}, "盐边县中学校校园提升改造工程-合同公告"); !slices.Equal(got, []string{"construction_engineering"}) {
		t.Errorf("FilterBlockedCategories(campus works) = %v, want [construction_engineering]", got)
	}
	if got := FilterBlockedCategories([]string{"medical_equipment"}, "F1中国核建中核二二北京核工业医院核技术医学应用项目（一期）项目标识标牌服务常规采购变更公告"); len(got) != 0 {
		t.Errorf("FilterBlockedCategories(hospital signage) = %v, want empty", got)
	}
	if got := FilterBlockedCategories([]string{"medical_equipment"}, "山西省民政厅机关竞争性磋商养老护理员培训结果公告"); len(got) != 0 {
		t.Errorf("FilterBlockedCategories(elderly care) = %v, want empty", got)
	}

	// Wave 15F: recursive SplitConsortiumOrgs idempotence across mixed separators
	mixedCases := []struct {
		raw  string
		want []string
	}{
		{
			raw:  "北京城建投资发展股份有限公司、北京城建设计发展集团股份有限公司和北京京城佳业物业股份有限公司",
			want: []string{"北京城建投资发展股份有限公司", "北京城建设计发展集团股份有限公司", "北京京城佳业物业股份有限公司"},
		},
		{
			raw:  "合肥市公共就业服务中心、合肥市人事考试中心及合肥市人才综合服务中心",
			want: []string{"合肥市公共就业服务中心", "合肥市人事考试中心", "合肥市人才综合服务中心"},
		},
		{
			raw:  "阜阳市重点工程建设管理处,阜阳市颍州区城市管理局（阜阳市颍州区城市管理行政执法局）",
			want: []string{"阜阳市重点工程建设管理处", "阜阳市颍州区城市管理局(阜阳市颍州区城市管理行政执法局)"},
		},
		{
			raw:  "安徽省不动产登记中心（安徽省国土资源储备发展中心）和安徽建筑大学联合体",
			want: []string{"安徽省不动产登记中心(安徽省国土资源储备发展中心)", "安徽建筑大学"},
		},
		{
			raw:  "天长市农业农村局（天长市乡村振兴局）、天长市石梁镇人民政府",
			want: []string{"天长市农业农村局(天长市乡村振兴局)", "天长市石梁镇人民政府"},
		},
		{
			raw:  "甲建筑工程有限公司（乙勘察设计有限公司）",
			want: []string{"甲建筑工程有限公司", "乙勘察设计有限公司"},
		},
	}
	for _, tc := range mixedCases {
		parts := SplitConsortiumOrgs(tc.raw)
		if !slices.Equal(parts, tc.want) {
			t.Errorf("SplitConsortiumOrgs(%q) = %v, want %v", tc.raw, parts, tc.want)
		}
		for _, part := range parts {
			if CleanOrgName(part) != part {
				t.Errorf("CleanOrgName(%q) != itself (%q)", part, CleanOrgName(part))
			}
			if again := SplitConsortiumOrgs(part); !slices.Equal(again, []string{part}) {
				t.Errorf("SplitConsortiumOrgs(%q) not idempotent: %v", part, again)
			}
		}
	}

	// Wave 15H: consortium role prefixes (联合体协办方/联合体方) and bare consortium labels (联合体施工/设计)
	if got := CleanOrgName("联合体协办方:滁州市虹信工程监理有限公司"); got != "滁州市虹信工程监理有限公司" {
		t.Errorf("CleanOrgName(联合体协办方) = %q", got)
	}
	if got := SplitConsortiumOrgs("联合体协办方:滁州市虹信工程监理有限公司"); !slices.Equal(got, []string{"滁州市虹信工程监理有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(联合体协办方) = %v", got)
	}
	if got := CleanOrgName("联合体方:福建省工大规划设计院有限公司"); got != "福建省工大规划设计院有限公司" {
		t.Errorf("CleanOrgName(联合体方) = %q", got)
	}
	if got := SplitConsortiumOrgs("联合体方:福建省工大规划设计院有限公司"); !slices.Equal(got, []string{"福建省工大规划设计院有限公司"}) {
		t.Errorf("SplitConsortiumOrgs(联合体方) = %v", got)
	}
	for _, bare := range []string{"联合体施工", "联合体设计"} {
		if !IsJunkOrg(bare) || CleanOrgName(bare) != "" || len(SplitConsortiumOrgs(bare)) != 0 {
			t.Errorf("expected bare consortium role %q rejected", bare)
		}
	}
	for _, legit := range []string{
		"中国铁建投资集团有限公司广西鱼宜高速公路联合体工程总承包部",
		"中铁十一局集团电务工程有限公司联合体沪昆铁路贵阳至昆明(成都局管段)改造工程项目经理部",
	} {
		if CleanOrgName(legit) != legit || !slices.Equal(SplitConsortiumOrgs(legit), []string{legit}) {
			t.Errorf("legitimate consortium project dept altered: %q -> %q", legit, CleanOrgName(legit))
		}
	}

	// Wave 16C: prefix canonicalization + bidirectional alias expansion + dash guard + GE context
	if got := CleanOrgName("广东电网公司江门供电局"); got != "广东电网有限责任公司江门供电局" {
		t.Errorf("CleanOrgName prefix alias = %q", got)
	}
	gdAliases := ExpandOrgAliases("广东电网公司江门供电局")
	if !slices.Contains(gdAliases, "广东电网有限责任公司江门供电局") || !slices.Contains(gdAliases, "广东电网公司江门供电局") {
		t.Errorf("ExpandOrgAliases bidirectional missing: %v", gdAliases)
	}
	gxAliases := ExpandOrgAliases("广西电网有限责任公司河池供电局")
	if !slices.Contains(gxAliases, "广西电网公司河池供电局") {
		t.Errorf("ExpandOrgAliases canonical->alias missing: %v", gxAliases)
	}
	if got := SplitConsortiumOrgs("中国电力技术装备有限公司-物资供应部"); !slices.Equal(got, []string{"中国电力技术装备有限公司-物资供应部"}) {
		t.Errorf("SplitConsortiumOrgs dash guard altered: %v", got)
	}
	if got := ExtractBrandsFromText("General text GE interface", true, false); len(got) != 0 {
		t.Errorf("expected bare GE suppressed outside medical, got %v", got)
	}
	if CleanOrgName("中医院") != "中医院" {
		t.Errorf("CleanOrgName(中医院) = %q, want 中医院", CleanOrgName("中医院"))
	}
	if !IsBareGenericOrgSuffix("中医院") || !IsBareGenericOrgSuffix("公安局(本级)") || !IsBareGenericOrgSuffix("公安局（本级）") {
		t.Errorf("IsBareGenericOrgSuffix failed for 中医院 / 公安局(本级)")
	}
	if IsBareGenericOrgSuffix("北京市公安局（本级）") {
		t.Errorf("IsBareGenericOrgSuffix falsely flagged 北京市公安局（本级）")
	}
	if got := ExtractBrandsFromText("64排CT及GE彩超采购", true, true); !slices.Contains(got, "GE") {
		t.Errorf("expected GE in medical context, got %v", got)
	}
	if got := ExtractBrandsFromText("GE医疗设备与通用电气仪器", true, false); !slices.Contains(got, "GE") {
		t.Errorf("expected GE strong aliases in any context, got %v", got)
	}

	// Wave 17A: StripAgencyAboutPrefix, FilterBlockedCategoriesWithProcCat, and EffectiveRegionCodeWithHints
	agencyMed := "浙江五石中正工程咨询有限公司关于温岭市第一人民医院超声诊断仪采购项目招标公告"
	if got := StripAgencyAboutPrefix(agencyMed); got != "温岭市第一人民医院超声诊断仪采购项目招标公告" {
		t.Errorf("StripAgencyAboutPrefix = %q", got)
	}
	if got := ClassifyTitleSubjectCategories(agencyMed); !slices.Equal(got, []string{"medical_equipment"}) {
		t.Errorf("ClassifyTitleSubjectCategories(agency med) = %v, want [medical_equipment]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat([]string{"consulting_design", "medical_equipment"}, agencyMed, "goods"); !slices.Equal(got, []string{"medical_equipment"}) {
		t.Errorf("FilterBlockedCategoriesWithProcCat(agency med) = %v, want [medical_equipment]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat([]string{"it_software", "construction_engineering"}, "某高速公路EPC总承包招标公告", "works"); !slices.Equal(got, []string{"construction_engineering"}) {
		t.Errorf("FilterBlockedCategoriesWithProcCat(works EPC) = %v, want [construction_engineering]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat([]string{"it_software", "medical_equipment"}, "某医院直线加速器全保维保服务", "services"); len(got) != 0 {
		t.Errorf("FilterBlockedCategoriesWithProcCat(services maint) = %v, want empty", got)
	}
	if got := EffectiveRegionCodeWithHints("510100", "", []string{"public:sichuan-ggzy-construction"}, RegionHints{Title: "眉山天府新区道路工程"}); got != "511400" {
		t.Errorf("EffectiveRegionCodeWithHints(meishan intra-prov) = %q, want 511400", got)
	}
	if got := EffectiveRegionCodeWithHints("", "", []string{"public:guangzhou-ggzy", "public:guangdong-portal"}, RegionHints{Title: "普通采购"}); got != "440100" {
		t.Errorf("EffectiveRegionCodeWithHints(multi-source agreed) = %q, want 440100", got)
	}
	if got := EffectiveRegionCodeWithHints("", "", []string{"public:national-public-resources"}, RegionHints{ConditionLocations: []string{"交付地点：福建省晋江市"}}); got != "350582" {
		t.Errorf("EffectiveRegionCodeWithHints(condition loc) = %q, want 350582", got)
	}
	if got := EffectiveRegionCodeWithHints("", "", []string{"public:national-public-resources"}, RegionHints{ProjectOwnerUSCC: "91370600MA3ABCD123"}); got != "370600" {
		t.Errorf("EffectiveRegionCodeWithHints(owner USCC) = %q, want 370600", got)
	}
	if !HasExplicitConsortiumCue("牵头人：甲公司（成员：乙公司）") || !HasExplicitConsortiumCue("甲公司（主）乙公司（成）") {
		t.Errorf("expected HasExplicitConsortiumCue=true on consortium cue strings")
	}
	if HasExplicitConsortiumCue("华为技术有限公司；联想（北京）有限公司") || HasExplicitConsortiumCue("华为技术有限公司、中兴通讯股份有限公司") {
		t.Errorf("expected HasExplicitConsortiumCue=false on plain multi-winner separators")
	}

	// Wave 17C-1: OEM owner_orgs, hospital/OEM aliases, bare-region guard & phone tail cleanup
	for _, tc := range []struct {
		alias string
		want  string
	}{
		{"浙大二院", "浙江大学医学院附属第二医院"},
		{"深圳迈瑞", "深圳迈瑞生物医疗电子股份有限公司"},
		{"协和", "中国医学科学院北京协和医院"},
		{"华西", "四川大学华西医院"},
		{"齐鲁", "山东大学齐鲁医院"},
		{"深信服", "深信服科技股份有限公司"},
		{"海康威视", "杭州海康威视数字技术股份有限公司"},
		{"联想", "联想(北京)有限公司"},
	} {
		got := ExpandOrgAliases(tc.alias)
		if !slices.Contains(got, tc.want) {
			t.Errorf("ExpandOrgAliases(%q) missing %q in %v", tc.alias, tc.want, got)
		}
	}
	if got := OwnerBrandsForOrg("上海联影医疗科技股份有限公司"); !slices.Equal(got, []string{"联影"}) {
		t.Errorf("OwnerBrandsForOrg(联影) = %v, want [联影]", got)
	}
	if got := BrandOwnerOrgs("华为"); !slices.Contains(got, "华为技术有限公司") {
		t.Errorf("BrandOwnerOrgs(华为) = %v, want 华为技术有限公司", got)
	}
	if got := SplitConsortiumOrgs("(主)甲建设有限公司、(成)乙设计研究院有限公司"); !slices.Equal(got, []string{"甲建设有限公司", "乙设计研究院有限公司"}) {
		t.Errorf("SplitConsortiumOrgs((主)/(成)) = %v", got)
	}
	if got := CleanOrgName("浙江省中医院（电话"); got != "浙江省中医院" {
		t.Errorf("CleanOrgName(（电话) = %q", got)
	}
	if got := CleanOrgName("浙江省中医院（电话）"); got != "浙江省中医院" {
		t.Errorf("CleanOrgName(（电话）) = %q", got)
	}
	for _, junk := range []string{"湖州南太湖", "杭州高新区", "浙江省"} {
		if !IsJunkOrg(junk) {
			t.Errorf("expected IsJunkOrg(%q)=true", junk)
		}
	}
	for _, valid := range []string{"湖州南太湖新区管理委员会", "合肥一中", "深圳迈瑞"} {
		if IsJunkOrg(valid) {
			t.Errorf("expected IsJunkOrg(%q)=false", valid)
		}
	}
}

func TestWave18CTaxonomyRegionDisplayAndOrgHygiene(t *testing.T) {
	if IsCategoryAllowedForNotice("it_software", "国家超级计算长沙中心升级建设项目二期工程总承包", "") {
		t.Errorf("expected data-center civil EPC to be disallowed for it_software")
	}
	if IsCategoryAllowedForNotice("it_software", "某某大学学术电子期刊数据库采购项目", "") {
		t.Errorf("expected academic journal database to be disallowed for it_software")
	}
	if IsCategoryAllowedForNotice("it_software", "某冷却塔水处理化学药剂采购", "") {
		t.Errorf("expected cooling-tower chemical reagent to be disallowed for it_software")
	}
	if !IsCategoryAllowedForNotice("it_software", "国家超级计算中心软件平台及算力调度系统采购", "") {
		t.Errorf("expected explicit IT software & compute scheduling platform to stay allowed for it_software")
	}
	if IsCategoryAllowedForNotice("medical_equipment", "400MHz核磁共振波谱仪采购项目", "") {
		t.Errorf("expected NMR spectrometer to be disallowed for medical_equipment")
	}
	if !IsCategoryAllowedForNotice("education_research", "400MHz核磁共振波谱仪采购项目", "") {
		t.Errorf("expected NMR spectrometer to be allowed for education_research")
	}

	regionCases := map[string]string{
		"430105": "湖南省长沙市开福区",
		"340111": "安徽省合肥市包河区",
		"421123": "湖北省黄冈市罗田县",
		"110108": "北京市海淀区",
		"429004": "湖北省仙桃市",
		"340100": "合肥市",
		"420000": "湖北省",
	}
	for code, want := range regionCases {
		if got := RegionDisplayName(code); got != want {
			t.Errorf("RegionDisplayName(%q) = %q, want %q", code, got, want)
		}
	}

	if got := CleanOrgName(":瑞金市陆空口岸管理有限公司"); got != "瑞金市陆空口岸管理有限公司" {
		t.Errorf("CleanOrgName leading colon = %q", got)
	}
	for _, a := range ExpandOrgAliases("北京协和医院") {
		if a == "协和" {
			t.Errorf("expected bare 2-char hospital alias '协和' excluded from ExpandOrgAliases(\"北京协和医院\")")
		}
	}
	var foundPUMCH bool
	for _, a := range ExpandOrgAliases("协和") {
		if a == "中国医学科学院北京协和医院" {
			foundPUMCH = true
		}
	}
	if !foundPUMCH {
		t.Errorf("expected ExpandOrgAliases(\"协和\") to retain 北京协和医院")
	}
	// Wave 18C.4: 联合: prefix, (联合:/) / (联合招标人) / (主办方) suffixes, and major EPC prime aliases
	for in, want := range map[string]string{
		"联合:中晏建设集团有限公司":          "中晏建设集团有限公司",
		"四川公路桥梁建设集团有限公司(联合:/)":    "四川公路桥梁建设集团有限公司",
		"平煤神马建工集团有限公司(联合招标人)":     "平煤神马建工集团有限公司",
		"上海公路桥梁(集团)有限公司(主办方)":     "上海公路桥梁(集团)有限公司",
	} {
		if got := CleanOrgName(in); got != want {
			t.Errorf("CleanOrgName(%q) = %q, want %q", in, got, want)
		}
	}
	for _, pair := range [][2]string{
		{"四川路桥", "四川公路桥梁建设集团有限公司"},
		{"中铁建工", "中铁建工集团有限公司"},
		{"安徽建工", "安徽建工集团股份有限公司"},
	} {
		if got := ExpandOrgAliases(pair[0]); !slices.Contains(got, pair[1]) {
			t.Errorf("ExpandOrgAliases(%q) missing %q in %v", pair[0], pair[1], got)
		}
	}

	if got := ClassifyTitleSubjectCategories("某医院一次性医用耗材及体外诊断试剂采购项目"); !slices.Equal(got, []string{"medical_consumables"}) {
		t.Errorf("ClassifyTitleSubjectCategories consumables = %v, want [medical_consumables]", got)
	}
	if !IsBlockedMedicalConsumablesTitle("某医院医用耗材SPD供应链管理服务项目", "") {
		t.Errorf("expected SPD logistics service to be blocked for medical_consumables")
	}
	if !IsBlockedMedicalTitle("重庆医科大学超声医学工程国家重点实验室采购实验专用设备一批(CQS26A05416)中标（成交）结果公告", "") {
		t.Errorf("expected 超声医学工程国家重点实验室实验专用设备 to be blocked for medical_equipment")
	}
	if got := ClassifyTitleSubjectCategories("重庆医科大学超声医学工程国家重点实验室采购实验专用设备一批(CQS26A05416)中标（成交）结果公告"); len(got) != 0 {
		t.Errorf("ClassifyTitleSubjectCategories 超声医学工程实验室 = %v, want []", got)
	}
	for in, want := range map[string]string{
		"合肥某医疗科技有限公司中标价格：1280000元":       "合肥某医疗科技有限公司",
		"安徽某生物科技有限公司,拟中标价：880000.00元":  "安徽某生物科技有限公司",
		"某某公司 综合得分：92.5":                  "某某公司",
		"某某公司评标得分91.2":                   "某某公司",
		"某某有限公司】联系人：张三":                 "某某有限公司",
	} {
		if got := CleanOrgName(in); got != want {
			t.Errorf("CleanOrgName(%q) = %q, want %q", in, got, want)
		}
	}
	if !IsDisqualificationReasonText("资格审查不通过，未提供不分包声明") {
		t.Errorf("expected disqualification reason to return true")
	}
	if IsDisqualificationReasonText("须提供类似业绩合同，未提供者不得分") {
		t.Errorf("expected prospective scoring rule not to be treated as disqualification")
	}
	if got := DeriveITSubcategoryTags("某厅2026年WPS正版软件采购项目", nil, []string{"it_software"}, "goods"); !slices.Contains(got, "IT-商用成品软件") {
		t.Errorf("DeriveITSubcategoryTags missing IT-商用成品软件: %v", got)
	}
	// P2 #8 unidirectional umbrella org query isolation
	for _, forbidden := range []string{"中铁", "中国铁建股份有限公司", "中铁十一局"} {
		if slices.Contains(ExpandOrgAliases("中国中铁"), forbidden) {
			t.Errorf("ExpandOrgAliases(\"中国中铁\") must not contain %q", forbidden)
		}
	}
	if got := ExpandOrgAliases("中铁"); !slices.Equal(got, []string{"中铁"}) {
		t.Errorf("ExpandOrgAliases(\"中铁\") = %v, want [中铁]", got)
	}
	// WS-R32-1: suppress ambiguous <=2-rune non-ASCII aliases across all alias groups (except 国网 / oc_034)
	if got := ExpandOrgAliases("海康威视"); slices.Contains(got, "海康") || !slices.Contains(got, "杭州海康") {
		t.Errorf("ExpandOrgAliases(\"海康威视\") = %v, want no bare '海康' and keep '杭州海康'", got)
	}
	if got := ExpandOrgAliases("海康"); !slices.Contains(got, "杭州海康威视数字技术股份有限公司") {
		t.Errorf("ExpandOrgAliases(\"海康\") = %v, want canonical Hikvision", got)
	}
	if got := ExpandOrgAliases("国家电网"); !slices.Contains(got, "国网") {
		t.Errorf("ExpandOrgAliases(\"国家电网\") = %v, want '国网' preserved for oc_034", got)
	}

	// Verify literal region matchers match the corresponding regexes identically.
	for _, sample := range []string{
		"广东省深圳市南山区人民政府",
		"安徽省合肥市高新区望江西路",
		"江苏省苏州市工业园区苏州大道东",
		"北京市海淀区中关村软件园",
		"新疆维吾尔自治区吐鲁番市托克逊县",
		"浙江省杭州市余杭区和龙市",
	} {
		for _, pair := range []struct {
			name string
			m    regionLiteralMatcher
			re   *regexp.Regexp
		}{
			{"county", regCountyMatcher, regCountyRe},
			{"city", regCityMatcher, regCityRe},
			{"province", regProvinceMatcher, regProvinceRe},
		} {
			gotM := pair.m.findAllMatches(sample)
			wantRaw := pair.re.FindAllStringIndex(sample, -1)
			if len(gotM) != len(wantRaw) {
				t.Fatalf("%s(%q) match len=%d != regex len=%d", pair.name, sample, len(gotM), len(wantRaw))
			}
			for i := range gotM {
				if gotM[i][0] != wantRaw[i][0] || gotM[i][1] != wantRaw[i][1] {
					t.Fatalf("%s(%q)[%d] = %v, want %v", pair.name, sample, i, gotM[i], wantRaw[i])
				}
			}
		}
	}

	// Systemic security_weak_current vs it_software decoupling parity
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"it_software", "security_weak_current"},
		"湖南移动2026年湖南省省级政务云扩容采购项目_招标公告",
		"goods",
	); !slices.Equal(got, []string{"it_software"}) {
		t.Errorf("cloud expansion decoupling got %v, want [it_software]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"security_weak_current", "industrial_equipment"},
		"2026年中国电信贵州公司互联网暴露面改造WAF和分光器设备采购二次--询比公告",
		"goods",
	); !slices.Equal(got, []string{"industrial_equipment"}) {
		t.Errorf("WAF decoupling got %v, want [industrial_equipment]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"it_software", "security_weak_current"},
		"中电信数智科技有限公司无锡市政企客户数字化集成项目260900192标包一询比公告",
		"services",
	); !slices.Equal(got, []string{"it_software"}) {
		t.Errorf("opaque IT without security cue got %v, want [it_software]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"security_weak_current"},
		"中国电信股份有限公司镇江分公司2026年扬中市曲棍球中心综合布线和监控建设项目询比公告",
		"",
	); !slices.Equal(got, []string{"security_weak_current"}) {
		t.Errorf("cabling + monitoring got %v, want [security_weak_current]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"it_software", "industrial_equipment"},
		"中移（杭州）信息技术有限公司2026年至2028年智能终端中试产线设备采购项目_招标公告",
		"goods",
	); !slices.Equal(got, []string{"industrial_equipment"}) {
		t.Errorf("corporate IT buyer mask + pilot line got %v, want [industrial_equipment]", got)
	}
	// Two-pass surviving non-IT primary pruning parity
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"security_weak_current", "it_software"},
		"河南省开封监狱安防设施提升项目",
		"goods",
	); !slices.Equal(got, []string{"security_weak_current"}) {
		t.Errorf("two-pass security primary pruning got %v, want [security_weak_current]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"office_supplies", "it_software"},
		"关于台式整机的框架协议合同公告",
		"goods",
	); !slices.Equal(got, []string{"office_supplies"}) {
		t.Errorf("two-pass office_supplies primary pruning got %v, want [office_supplies]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"medical_equipment", "it_software"},
		"山西省民政厅机关竞争性磋商养老护理员培训结果公告",
		"goods",
	); !slices.Equal(got, []string{"it_software"}) {
		t.Errorf("two-pass blocked medical preserves it_software got %v, want [it_software]", got)
	}
	if got := FilterBlockedCategoriesWithProcCat(
		[]string{"security_weak_current", "it_software"},
		"智慧医院弱电系统集成与HIS/OA系统定制开发、等保运维服务",
		"services",
	); !slices.Equal(got, []string{"security_weak_current", "it_software"}) {
		t.Errorf("two-pass explicit IT+security keeps both got %v", got)
	}
}

func TestWave20RegionProjectCodeSourceKeyAndSpacedBrands(t *testing.T) {
	if got := ResolveRegionFromProjectCode("E33112720260001001"); got != "331127" {
		t.Fatalf("ResolveRegionFromProjectCode = %q, want 331127", got)
	}
	if got := ResolveRegionFromSourceKey("national-public-resources", "notice:00610123456789abcdef01"); got != "610000" {
		t.Fatalf("ResolveRegionFromSourceKey = %q, want 610000", got)
	}
	if got := ResolveRegionFromSourceKey("national-public-resources", "notice:00670123456789abcdef01"); got != "" {
		t.Fatalf("ResolveRegionFromSourceKey 0067 = %q, want empty", got)
	}
	if got := EffectiveRegionCodeWithHints("330200", "", nil, RegionHints{
		LocationRaw: "宁波市",
		Title:       "宁波中冠工程管理咨询有限公司关于景宁县人民医院设备采购公告",
	}); got != "331127" {
		t.Fatalf("agency prefix self-heal = %q, want 331127", got)
	}
	if got := EffectiveRegionCodeWithHints("140000", "national-public-resources", nil, RegionHints{
		SourceKey:   "notice:00610123456789abcdef01",
		ProjectCode: "E61070020260001001",
		Title:       "某基础设施建设项目",
	}); got != "610700" {
		t.Fatalf("national source_key + pcode = %q, want 610700", got)
	}
	if got := EffectiveRegionCodeWithHints("140000", "national-public-resources", nil, RegionHints{
		SourceKey: "notice:00110123456789abcdef01",
		Title:     "朝阳区某市政道路维修项目",
	}); got != "110105" {
		t.Fatalf("beijing chaoyang disambig = %q, want 110105", got)
	}
	if cls := ClassifyBrand("卡尔史 托斯", true); cls.Canonical != "卡尔史托斯" || cls.Tier != "A" {
		t.Fatalf("spaced CJK brand classify = %+v, want 卡尔史托斯 Tier A", cls)
	}
}

func TestBatchECanonHelpers(t *testing.T) {
	if got := CleanCheckboxPolicy("□接受 ■不接受"); got != "不接受" {
		t.Fatalf("CleanCheckboxPolicy = %q, want 不接受", got)
	}
	if got := CleanCheckboxPolicy("□允许进口"); got != "" {
		t.Fatalf("CleanCheckboxPolicy unchecked = %q, want empty", got)
	}
	if !IsJunkRequirementText("3.2") || !IsJunkRequirementText("本项目的特定资格要求：") || IsJunkRequirementText("具有独立承担民事责任的能力") {
		t.Fatalf("unexpected IsJunkRequirementText classification")
	}
	if ca, ok := DeriveConsortiumFromText("本项目不接受联合体投标。"); !ok || ca {
		t.Fatalf("DeriveConsortiumFromText negative = (%v, %v)", ca, ok)
	}
	if ca, ok := DeriveConsortiumFromText("是否接受联合体投标：是"); !ok || !ca {
		t.Fatalf("DeriveConsortiumFromText QA = (%v, %v)", ca, ok)
	}
	dayZero := time.Date(2026, 12, 10, 16, 0, 0, 0, time.UTC)
	if got := NormalizeDayPrecisionDocObtainEnd(dayZero, "day"); got.Format(time.RFC3339) != "2026-12-11T15:59:59Z" {
		t.Fatalf("NormalizeDayPrecisionDocObtainEnd = %s", got.Format(time.RFC3339))
	}
	nonMidnight := time.Date(2026, 12, 10, 9, 0, 0, 0, time.UTC)
	if got := NormalizeDayPrecisionDocObtainEnd(nonMidnight, "day"); !got.Equal(nonMidnight) {
		t.Fatalf("expected non-midnight unchanged, got %s", got.Format(time.RFC3339))
	}
}

func TestBatchF3AndF6CanonHelpers(t *testing.T) {
	if got := ResolveRegionFromProjectCode("2408-440983-04-01-123456"); got != "440983" {
		t.Fatalf("ResolveRegionFromProjectCode = %q, want 440983", got)
	}
	if got := EffectiveRegionCodeWithHints("440100", "guangzhou-ggzy", nil, RegionHints{
		ApprovalCode: "2408-440983-04-01-123456",
		Title:        "某农业基础设施综合工程施工总承包招标公告",
	}); got != "440983" {
		t.Fatalf("EffectiveRegionCodeWithHints approval override = %q, want 440983", got)
	}
	if got := EffectiveRegionCodeWithHints("", "guangzhou-ggzy", nil, RegionHints{
		ApprovalCode: "2408-440983-04-01-123456",
		Title:        "某农业基础设施综合工程施工总承包招标公告",
	}); got != "440983" {
		t.Fatalf("EffectiveRegionCodeWithHints empty raw approval refine = %q, want 440983", got)
	}
	if got := FilterBlockedCategories([]string{"medical_equipment", "security_weak_current"}, "某医院4K荧光腹腔镜摄像头采购项目"); !slices.Equal(got, []string{"medical_equipment"}) {
		t.Fatalf("endoscope camera filter = %v, want [medical_equipment]", got)
	}
	if got := FilterBlockedCategories([]string{"it_software", "water_conservancy_agriculture"}, "某灌区信息化改造及渠道施工总承包项目"); !slices.Equal(got, []string{"water_conservancy_agriculture"}) {
		t.Fatalf("irrigation epc filter = %v, want [water_conservancy_agriculture]", got)
	}
	if got := ClassifyTitleSubjectCategories("某医院骨科植入类耗材及体外诊断试剂采购项目"); !slices.Equal(got, []string{"medical_consumables"}) {
		t.Errorf("medical_consumables classify = %v, want [medical_consumables]", got)
	}
	// WS-R32-4 & WS-R32-5 parity
	if !IsServiceBudgetTitle("某高速公路扩容工程技术服务招标公告") {
		t.Fatalf("expected IsServiceBudgetTitle true for pure technical service title")
	}
	if IsServiceBudgetTitle("某高速公路设计施工总承包（EPC）招标公告") {
		t.Fatalf("expected IsServiceBudgetTitle false for EPC works title")
	}
	if got := ClassifyTitleSubjectCategories("某医院数字化医用X射线摄影系统(DR)采购项目"); slices.Contains(got, "it_software") {
		t.Fatalf("DR X-ray must not classify as it_software, got %v", got)
	}
	if got := ClassifyTitleSubjectCategories("某公安信息化警服及被装采购项目"); slices.Contains(got, "it_software") {
		t.Fatalf("uniforms must not classify as it_software, got %v", got)
	}
	if got := ClassifyTitleSubjectCategories("某水电站边坡监测系统改造项目"); slices.Contains(got, "it_software") {
		t.Fatalf("slope monitoring must not classify as it_software, got %v", got)
	}
	if got := ClassifyTitleSubjectCategories("某市IVD产业园建设项目"); slices.Contains(got, "medical_consumables") {
		t.Fatalf("IVD industrial park must not classify as medical_consumables, got %v", got)
	}
	if got := ClassifyTitleSubjectCategories("某检验检测中心液相色谱进样瓶及隔垫耗材采购项目"); slices.Contains(got, "medical_consumables") {
		t.Fatalf("chromatography septa must not classify as medical_consumables, got %v", got)
	}
	if got := ClassifyTitleSubjectCategories("某县森林防火视频监控设备采购项目"); slices.Contains(got, "water_conservancy_agriculture") {
		t.Fatalf("forest fire video monitoring must not classify as water_conservancy_agriculture, got %v", got)
	}
	if !IsNonMedicalEquipmentNotice("某市博物馆藏品数字化采集及展陈设备采购项目") {
		t.Fatalf("expected IsNonMedicalEquipmentNotice true for museum/heritage non-medical title")
	}
	if IsNonMedicalEquipmentNotice("某市医院临床医疗博物馆史料数字化与医用病床采购项目") {
		t.Fatalf("expected IsNonMedicalEquipmentNotice false when explicit medical subject cue is present")
	}
	// Phase 2 P0-2 brand collision guards
	for _, neg := range []struct {
		text    string
		medical bool
		blocked string
	}{
		{"上海交通大学医学院附属新华医院CT设备采购招标公告", true, "新华医疗"},
		{"河北沧州新华区医院采购公告", true, "新华医疗"},
		{"翔宇县人民医院医疗设备采购", true, "翔宇医疗"},
		{"重庆山外山建设工程项目", false, "山外山"},
	} {
		if got := ExtractBrandsFromText(neg.text, false, neg.medical); slices.Contains(got, neg.blocked) {
			t.Fatalf("ExtractBrandsFromText(%q, medical=%v) = %v, must not contain %q", neg.text, neg.medical, got, neg.blocked)
		}
	}
	if got := ExtractBrandsFromText("某某医院新华三交换机采购", false, true); !slices.Equal(got, []string{"新华三"}) {
		t.Fatalf("h3c hospital extract = %v, want [新华三]", got)
	}
}
