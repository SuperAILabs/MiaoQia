package search

import (
	"reflect"
	"strings"
	"testing"

	"github.com/superailabs/miaoqia/services/subsystems/search/api"
)

// watchQueryAliases maps a PublicQuery filter onto the savedWatchQuery field that stores it.
// Watches persist list-valued filters; the single-valued search spellings fold into the list.
var watchQueryAliases = map[string]string{
	"text":                   "query_text",
	"kind":                   "fact_types",
	"region":                 "regions",
	"notice_type":            "notice_types",
	"procurement_category":   "procurement_categories",
	"category":               "categories",
	"method":                 "methods",
	"trading_system":         "trading_systems",
	"project_stage":          "stages",
	"project_stages":         "stages",
	"buyer":                  "buyers",
	"agency":                 "agencies",
	"project_owner":          "project_owners",
	"winner":                 "winners",
	"candidate":              "candidates",
	"single_source_supplier": "single_source_suppliers",
	"brand":                  "brands",
	"tag":                    "tags",
	"evaluation_method":      "evaluation_methods",
}

// watchQueryExclusions lists search filters a watch deliberately does not store, with the reason.
// Adding a PublicQuery filter without either a watch field or an entry here fails the test below.
var watchQueryExclusions = map[string]string{
	"domain": "watches are INF-PROC only; queryFromContract rejects any other domain",
	"consortium_role": "live percolation matches notice-level winners only; filtering by lead/member " +
		"needs per-winner roles on percolated documents plus watch table columns",
}

func jsonFieldNames(t reflect.Type) map[string]bool {
	out := make(map[string]bool, t.NumField())
	for i := 0; i < t.NumField(); i++ {
		name, _, _ := strings.Cut(t.Field(i).Tag.Get("json"), ",")
		if name != "" && name != "-" {
			out[name] = true
		}
	}
	return out
}

func TestEverySearchFilterIsStoredByWatchesOrExplicitlyExcluded(t *testing.T) {
	watchFields := jsonFieldNames(reflect.TypeOf(savedWatchQuery{}))
	searchFields := jsonFieldNames(reflect.TypeOf(api.PublicQuery{}))
	for name := range searchFields {
		if _, excluded := watchQueryExclusions[name]; excluded {
			if watchFields[name] {
				t.Errorf("search filter %q is excluded but savedWatchQuery stores it; drop the exclusion", name)
			}
			continue
		}
		target := name
		if alias, ok := watchQueryAliases[name]; ok {
			target = alias
		}
		if !watchFields[target] {
			t.Errorf("search filter %q has no savedWatchQuery field %q; add it to watches or to watchQueryExclusions with a reason", name, target)
		}
	}
	for name := range watchQueryAliases {
		if !searchFields[name] {
			t.Errorf("stale alias %q: PublicQuery no longer has this filter", name)
		}
	}
	for name := range watchQueryExclusions {
		if !searchFields[name] {
			t.Errorf("stale exclusion %q: PublicQuery no longer has this filter", name)
		}
	}
}
