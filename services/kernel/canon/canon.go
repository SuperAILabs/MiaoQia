// Package canon implements MiaoQia's shared canonical alias, region, brand,
// organization, and procurement taxonomy normalization engine backed by
// contracts/canon/canon_bundle.json.
package canon

import (
	"sync"

	contractcanon "github.com/superailabs/miaoqia/services/contracts/canon"
)

// Bundle returns the embedded canonical registry.
func Bundle() *contractcanon.Bundle {
	return contractcanon.MustLoad()
}

func isASCIIAlnum(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9')
}

func isASCIIRuneAlnum(r rune) bool {
	return (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9')
}

func isCJK(r rune) bool {
	return r >= '\u4e00' && r <= '\u9fff'
}

var (
	initOnce sync.Once
)

func ensureInit() {
	initOnce.Do(func() {
		b := Bundle()
		initRegions(b)
		initOrgs(b)
		initBrands(b)
		initTaxonomy(b)
		initPolicy(b)
	})
}
