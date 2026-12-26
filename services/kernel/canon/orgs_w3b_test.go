package canon

import "testing"

func TestW3BParentheticalLegalSuffixRejected(t *testing.T) {
	junk := []string{
		"有限公司(湖北)",
		"有限公司（北京）",
		"有限责任公司(广东)",
	}
	for _, s := range junk {
		if !IsJunkOrg(s) {
			t.Fatalf("IsJunkOrg(%q) = false, want true", s)
		}
	}
	valid := []string{
		"广州市净水有限公司",
		"深圳市迈瑞生物医疗电子股份有限公司",
	}
	for _, s := range valid {
		if IsJunkOrg(s) {
			t.Fatalf("IsJunkOrg(%q) = true, want false", s)
		}
	}
}

func TestW45BOrgTrailingGlueAndProcurementOffice(t *testing.T) {
	cases := []struct {
		raw  string
		want string
	}{
		{"中铁电气化局集团有限公司、中盛弘宇建设科技有限公司投标联", "中铁电气化局集团有限公司、中盛弘宇建设科技有限公司"},
		{"中国建筑第七工程局有限公司、河北北华建筑设计有限公司投标联合", "中国建筑第七工程局有限公司、河北北华建筑设计有限公司"},
		{"中国建筑第八工程局有限公司、天津市政工程设计研究总院有限公司投标", "中国建筑第八工程局有限公司、天津市政工程设计研究总院有限公司"},
		{"四川洲桥水电工程有限公司和安徽中祥建设工程有限公司组成", "四川洲桥水电工程有限公司和安徽中祥建设工程有限公司"},
		{"杭州和利时自动化有限公司的项目负责人", "杭州和利时自动化有限公司"},
		{"中铁雄安建设有限公司负责本招标采购项目的实施工作", "中铁雄安建设有限公司"},
		{"中盐青海昆仑碱业有限公司-招标办公室", "中盐青海昆仑碱业有限公司"},
		{"宝安区中心医院招标办公室", "宝安区中心医院招标办公室"},
		{"杭州白马湖生态创意城投资开发有限公司,业绩证明材料中标通知书、合同", "杭州白马湖生态创意城投资开发有限公司"},
	}
	for _, tc := range cases {
		got := CleanOrgName(tc.raw)
		if got != tc.want {
			t.Fatalf("CleanOrgName(%q) = %q, want %q", tc.raw, got, tc.want)
		}
	}
	if !IsJunkOrg("招标办公室") {
		t.Fatal("bare 招标办公室 must remain junk")
	}
	if !IsJunkOrg("对项目") {
		t.Fatal("对项目 must be classified as junk")
	}
	if got := CleanOrgName("对项目"); got != "" {
		t.Fatalf("CleanOrgName(对项目) = %q, want empty", got)
	}
	if IsJunkOrg("对外经济贸易大学") {
		t.Fatal("对外经济贸易大学 must remain valid")
	}
}
