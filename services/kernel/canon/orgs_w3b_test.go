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
