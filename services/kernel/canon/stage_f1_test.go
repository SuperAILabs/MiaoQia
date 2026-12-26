package canon

import (
	"slices"
	"testing"
)

func TestStageF1CanonParity(t *testing.T) {
	if got := MapSubjectCategory("弱电安防"); got != "security_weak_current" {
		t.Fatalf("MapSubjectCategory(弱电安防) = %q, want security_weak_current", got)
	}
	cats := ReconcileNoticeCategories([]string{"property_service"}, "中国电信股份有限公司河北分公司2027年网络安全保障服务采购项目", "services", "", 8)
	if !slices.Contains(cats, "it_software") || slices.Contains(cats, "property_service") {
		t.Fatalf("unexpected ReconcileNoticeCategories(cybersec): %v", cats)
	}
	propCats := ReconcileNoticeCategories([]string{"property_service"}, "河北省网络安全和信息化技术中心2027年度物业管理服务采购项目", "services", "", 8)
	if !slices.Contains(propCats, "property_service") {
		t.Fatalf("expected property_service preserved for cybersec agency property notice, got %v", propCats)
	}
	if !IsNonAwardRejectionTitle("某项目未入围公示") || IsNonAwardRejectionTitle("某项目中标候选人及未入围公示") {
		t.Fatalf("unexpected IsNonAwardRejectionTitle parity result")
	}
	med := ReconcileNoticeCategories([]string{"medical_consumables"}, "2027年寿制品供货项目", "goods", "", 8)
	if slices.Contains(med, "medical_consumables") {
		t.Fatalf("expected 寿制品 blocked from medical_consumables, got %v", med)
	}
	zs, _ := ExpandOrgQuery("中山医院")
	if !slices.Contains(zs, "复旦大学附属中山医院") {
		t.Fatalf("expected 复旦大学附属中山医院 in ExpandOrgQuery(中山医院), got %v", zs)
	}
	zd1, _ := ExpandOrgQuery("浙江大学医学院附属第一医院")
	if !slices.Contains(zd1, "浙大一院") {
		t.Fatalf("expected 浙大一院 retained in ExpandOrgQuery(浙江大学医学院附属第一医院), got %v", zd1)
	}
	parts := SplitConsortiumOrgs("中建三局集团有限公司-北京市建筑设计研究院股份有限公司对项目F0SG202600490")
	if len(parts) != 2 || parts[0] != "中建三局集团有限公司" || parts[1] != "北京市建筑设计研究院股份有限公司" {
		t.Fatalf("unexpected SplitConsortiumOrgs result: %v", parts)
	}
}
