package canon

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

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
	ID          string   `yaml:"id"`
	Op          string   `yaml:"op"`
	Raw         string   `yaml:"raw"`
	ExpClean    string   `yaml:"exp_clean"`
	ExpKey      string   `yaml:"exp_key"`
	ExpJunk     bool     `yaml:"exp_junk"`
	Expected    []string `yaml:"expected"`
	ExpContains []string `yaml:"exp_contains"`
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
			if got := SplitConsortiumOrgs(c.Raw); !slices.Equal(got, c.Expected) {
				t.Errorf("%s: SplitConsortiumOrgs(%q) = %v, want %v", c.ID, c.Raw, got, c.Expected)
			}
		case "expand_aliases":
			got := ExpandOrgAliases(c.Raw)
			for _, wanted := range c.ExpContains {
				if !slices.Contains(got, wanted) {
					t.Errorf("%s: ExpandOrgAliases(%q) = %v missing %q", c.ID, c.Raw, got, wanted)
				}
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
