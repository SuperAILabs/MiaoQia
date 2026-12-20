package canon

import "testing"

func TestIsValidRegionCode6(t *testing.T) {
	if !IsValidRegionCode6("330000") {
		t.Fatal("expected 330000 (Zhejiang) to be valid")
	}
	if !IsValidRegionCode6("330100") {
		t.Fatal("expected 330100 (Hangzhou) to be valid")
	}
	for _, bad := range []string{"999999", "12345", "abcdef", ""} {
		if IsValidRegionCode6(bad) {
			t.Fatalf("expected %q to be invalid", bad)
		}
	}
}
