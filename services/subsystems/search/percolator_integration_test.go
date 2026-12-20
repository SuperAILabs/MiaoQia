package search

import (
	"context"
	"fmt"
	"math/rand/v2"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"github.com/pressly/goose/v3"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
	"github.com/superailabs/miaoqia/services/subsystems/search/migrations"
)

func percolatorContext(tenant, principal, kind string) context.Context {
	return reqctx.With(context.Background(), reqctx.Context{Tenant: tenant, Cell: "cell-01",
		Principal: reqctx.Principal{ID: principal, Kind: kind}, Purpose: "monitoring"})
}

func setupSearchTestDB(t *testing.T) (adminConn *pgx.Conn, ownerDSN, appDSN string, handle *db.DB) {
	t.Helper()
	admin := os.Getenv("MIAOQIA_TEST_PG")
	if admin == "" {
		t.Skip("未设置 MIAOQIA_TEST_PG（例如 postgres://postgres:postgres@localhost:5432/postgres）")
	}
	ctx := context.Background()
	conn, err := pgx.Connect(ctx, admin)
	if err != nil {
		t.Fatal(err)
	}
	name := fmt.Sprintf("sea%d_%04d", time.Now().Unix()%100000, rand.IntN(10000))
	for _, stmt := range []string{
		fmt.Sprintf(`CREATE ROLE %s_owner LOGIN PASSWORD 'pw'`, name),
		fmt.Sprintf(`CREATE ROLE %s_app LOGIN PASSWORD 'pw' NOBYPASSRLS`, name),
		fmt.Sprintf(`CREATE DATABASE %s OWNER %s_owner`, name, name),
	} {
		if _, err := conn.Exec(ctx, stmt); err != nil {
			conn.Close(ctx)
			t.Fatal(err)
		}
	}
	adminURL, err := url.Parse(admin)
	if err != nil {
		conn.Close(ctx)
		t.Fatal(err)
	}
	dsn := func(user string) string {
		u := *adminURL
		u.User = url.UserPassword(user, "pw")
		u.Path = "/" + name
		return u.String()
	}
	ownerDSN = dsn(name + "_owner")
	appDSN = dsn(name + "_app")
	owner, err := pgx.Connect(ctx, ownerDSN)
	if err != nil {
		conn.Close(ctx)
		t.Fatal(err)
	}
	for _, stmt := range []string{
		fmt.Sprintf(`GRANT USAGE ON SCHEMA public TO %s_app`, name),
		fmt.Sprintf(`ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %s_app`, name),
		fmt.Sprintf(`ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %s_app`, name),
	} {
		if _, err := owner.Exec(ctx, stmt); err != nil {
			owner.Close(ctx)
			conn.Close(ctx)
			t.Fatal(err)
		}
	}
	owner.Close(ctx)
	t.Cleanup(func() {
		conn.Close(context.Background())
		if c, err := pgx.Connect(context.Background(), admin); err == nil {
			defer c.Close(context.Background())
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP DATABASE IF EXISTS %s WITH (FORCE)`, name))
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_app`, name))
			_, _ = c.Exec(context.Background(), fmt.Sprintf(`DROP ROLE IF EXISTS %s_owner`, name))
		}
	})
	if err := db.Migrate(ctx, ownerDSN, name+"_app", migrations.FS); err != nil {
		t.Fatal(err)
	}
	// Verify DownTo(2) + Up() round-trip for 00003 migration cleanly.
	cfg, err := pgx.ParseConfig(ownerDSN)
	if err != nil {
		t.Fatal(err)
	}
	sqlDB := stdlib.OpenDB(*cfg)
	defer sqlDB.Close()
	if err := os.Setenv("MIAOQIA_DB_APP_ROLE", name+"_app"); err != nil {
		t.Fatal(err)
	}
	provider, err := goose.NewProvider(goose.DialectPostgres, sqlDB, migrations.FS)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := provider.DownTo(ctx, 2); err != nil {
		t.Fatalf("00003 down failed: %v", err)
	}
	if _, err := provider.Up(ctx); err != nil {
		t.Fatalf("00003 re-up failed: %v", err)
	}

	h, err := db.Open(ctx, appDSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(h.Close)
	return conn, ownerDSN, appDSN, h
}

func TestPercolatorPostgresPersistenceAndRLS(t *testing.T) {
	ctx := context.Background()
	_, _, _, handle := setupSearchTestDB(t)

	queryA := api.WatchQuery{ID: "obj_01JA8ZXXXXXXXXXXXXXXXXXXX1", Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX1", Cell: "cell-01", FactTypes: []string{"tendering.bid_result"}}
	queryB := api.WatchQuery{ID: "obj_01JA8ZXXXXXXXXXXXXXXXXXXX2", Tenant: "tnt_01JA8ZXXXXXXXXXXXXXXXXXXX2", Cell: "cell-01", FactTypes: []string{"tendering.bid_result"}}
	p := newPercolator(handle)
	if err := p.Register(percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user"), queryA); err != nil {
		t.Fatal(err)
	}
	if err := p.Register(percolatorContext(queryB.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX2", "user"), queryB); err != nil {
		t.Fatal(err)
	}
	if err := p.Register(percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user"), queryB); err == nil {
		t.Fatal("ordinary tenant principal registered another tenant query")
	}
	fact := api.Fact{Cell: "cell-01", Units: []api.FactUnit{{FactType: "tendering.bid_result"}}}

	matched, err := p.Percolate(percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user"), fact)
	if err != nil || len(matched) != 1 || matched[0] != queryA.Tenant {
		t.Fatalf("tenant A visibility matched=%v err=%v", matched, err)
	}
	// svc:detection with non-empty tenant MUST be strictly isolated to that single tenant!
	matched, err = p.Percolate(percolatorContext(queryA.Tenant, "svc:detection", "service"), fact)
	if err != nil || len(matched) != 1 || matched[0] != queryA.Tenant {
		t.Fatalf("tenant-scoped svc:detection leaked other tenant matched=%v err=%v", matched, err)
	}
	// svc:detection with empty tenant (public event coarse/multi-tenant lookup) sees both tenants.
	matched, err = p.Percolate(reqctx.Service(ctx, "detection"), fact)
	if err != nil || len(matched) != 2 || matched[0] != queryA.Tenant || matched[1] != queryB.Tenant {
		t.Fatalf("service cross-tenant visibility matched=%v err=%v", matched, err)
	}
	if err := p.Remove(percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user"), queryB.ID); err != nil {
		t.Fatal(err)
	}
	matched, err = p.Percolate(reqctx.Service(ctx, "detection"), fact)
	if err != nil || len(matched) != 2 {
		t.Fatalf("cross-tenant remove changed another tenant query matched=%v err=%v", matched, err)
	}

	if err := p.Remove(percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user"), queryA.ID); err != nil {
		t.Fatal(err)
	}
	matched, err = p.Percolate(reqctx.Service(ctx, "detection"), fact)
	if err != nil || len(matched) != 1 || matched[0] != queryB.Tenant {
		t.Fatalf("removed query still visible matched=%v err=%v", matched, err)
	}

	recovered := newPercolator(handle)
	matched, err = recovered.Percolate(percolatorContext(queryB.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX2", "user"), fact)
	if err != nil || len(matched) != 1 || matched[0] != queryB.Tenant {
		t.Fatalf("restart recovery matched=%v err=%v", matched, err)
	}

	// Verify 00002 + 00003 GIN indexes and TRUNCATE revocation.
	var ginCount int
	if err := handle.Tx(percolatorContext(queryB.Tenant, "svc:detection", "service"), func(tx pgx.Tx) error {
		return tx.QueryRow(ctx, `SELECT count(*) FROM pg_indexes WHERE tablename IN ('sea_watch_queries', 'sea_saved_watches')
 AND indexname IN (
  'sea_watch_queries_fact_types_gin','sea_watch_queries_regions_gin','sea_watch_queries_categories_gin',
  'sea_saved_watches_fact_types_gin','sea_saved_watches_regions_gin','sea_saved_watches_categories_gin'
 )`).Scan(&ginCount)
	}); err != nil || ginCount != 6 {
		t.Fatalf("ginCount=%d err=%v", ginCount, err)
	}
	for _, tbl := range []string{"sea_saved_watches", "sea_watch_hits"} {
		if err := handle.Tx(percolatorContext(queryB.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX2", "user"), func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, `TRUNCATE TABLE `+tbl)
			return err
		}); err == nil {
			t.Fatalf("app role was allowed to TRUNCATE %s", tbl)
		}
	}

	minAmt, maxAmt := int64(100_000), int64(2_000_000)
	authReq := true
	richWatch := api.WatchQuery{
		ID:                    "obj_01JA8ZXXXXXXXXXXXXXXXXXXX3",
		Tenant:                queryA.Tenant,
		Cell:                  "cell-01",
		FactTypes:             []string{"tendering.bid_result"},
		Regions:               []string{"330000"},
		Categories:            []string{"medical_equipment"},
		NoticeTypes:           []string{"award"},
		KeywordsAny:           []string{"监护仪", "呼吸机"},
		KeywordsAll:           []string{"三甲"},
		ExcludeKeywords:       []string{"废标"},
		Brands:                []string{"迈瑞"},
		Buyers:                []string{"人民医院"},
		Winners:               []string{"杭州医疗"},
		MinAmountCNY:          &minAmt,
		MaxAmountCNY:          &maxAmt,
		AuthorizationRequired: &authReq,
	}
	if err := recovered.Register(percolatorContext(queryA.Tenant, "svc:detection", "service"), richWatch); err != nil {
		t.Fatal(err)
	}
	if err := recovered.Remove(percolatorContext(queryB.Tenant, "svc:detection", "service"), queryB.ID); err != nil {
		t.Fatal(err)
	}
	amtOK := int64(800_000)
	matched, err = recovered.Percolate(percolatorContext(queryA.Tenant, "svc:detection", "service"), api.Fact{
		Cell: "cell-01",
		Units: []api.FactUnit{{
			FactType:              "tendering.bid_result",
			Region:                "330100",
			Categories:            []string{"medical_equipment-monitor"},
			Title:                 "某人民医院监护仪采购结果",
			NoticeType:            "award",
			BuyerName:             "杭州第一人民医院",
			WinnerName:            "杭州医疗科技有限公司",
			Brands:                []string{"迈瑞"},
			SemanticTags:          []string{"三甲医院"},
			AmountCNY:             &amtOK,
			AuthorizationRequired: &authReq,
		}},
	})
	if err != nil || len(matched) != 1 || matched[0] != queryA.Tenant {
		t.Fatalf("richWatch PG match=%v err=%v", matched, err)
	}
	matched, err = recovered.Percolate(percolatorContext(queryA.Tenant, "svc:detection", "service"), api.Fact{
		Cell: "cell-01",
		Units: []api.FactUnit{{
			FactType:   "tendering.bid_result",
			Region:     "440100",
			NoticeType: "award",
		}},
	})
	if err != nil || len(matched) != 0 {
		t.Fatalf("SQL pre-filtered cell-with-watches must return ([], nil), got matched=%v err=%v", matched, err)
	}
	if _, err := recovered.Percolate(percolatorContext(queryA.Tenant, "svc:detection", "service"), api.Fact{
		Cell:  "cell-empty",
		Units: []api.FactUnit{{FactType: "tendering.bid_result", Region: "330100"}},
	}); err != ErrPercolatorNotReady {
		t.Fatalf("empty cell err=%v want ErrPercolatorNotReady", err)
	}

	// SavedSearchWatch union + paused exclusion + MatchWatches UnitIndex + idempotent RecordSavedWatchHits + cross-tenant protection.
	watchSvc := newSavedWatchService(handle, withWatchAuthorizer(waveAWatchAuthz{allow: true}))
	userCtxA := percolatorContext(queryA.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX1", "user")
	userCtxB := percolatorContext(queryB.Tenant, "usr_01JA8ZXXXXXXXXXXXXXXXXXXX2", "user")
	activeSavedA, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "超声监控",
		Query: savedWatchQuery{
			Regions:     []string{"330000"},
			KeywordsAny: []string{"彩超"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	activeSavedB, err := watchSvc.Create(userCtxB, createWatchInput{
		Name: "租户B监控",
		Query: savedWatchQuery{
			Regions:     []string{"330000"},
			KeywordsAny: []string{"彩超"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	pausedStatus := "paused"
	pausedSavedA, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "暂停监控",
		Query: savedWatchQuery{
			Regions:     []string{"330000"},
			KeywordsAny: []string{"彩超"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := watchSvc.Update(userCtxA, pausedSavedA.ID, updateWatchInput{Status: &pausedStatus}); err != nil {
		t.Fatal(err)
	}

	coarseMatches, err := recovered.MatchWatches(reqctx.Service(ctx, "detection"), api.Fact{Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXS1", Version: 1})
	if err != nil {
		t.Fatal(err)
	}
	seenIDs := map[string]api.WatchKind{}
	for _, m := range coarseMatches {
		seenIDs[m.WatchID] = m.Kind
	}
	if seenIDs[activeSavedA.ID] != api.WatchKindSavedSearch || seenIDs[activeSavedB.ID] != api.WatchKindSavedSearch {
		t.Fatalf("coarse matches missing active saved watches: %#v", coarseMatches)
	}
	if _, ok := seenIDs[pausedSavedA.ID]; ok {
		t.Fatalf("paused saved watch should NOT appear in coarse MatchWatches: %#v", coarseMatches)
	}

	// Multi-unit fact: unit[0] doesn't match, unit[1] matches activeSavedA -> UnitIndex must equal 1.
	amtUnit := int64(950_000)
	multiFact := api.Fact{
		Cell:    "cell-01",
		FactID:  "ntc_01JA8ZXXXXXXXXXXXXXXXXXXS2",
		Version: 2,
		Units: []api.FactUnit{
			{
				FactType:   "tendering.bid_result",
				Region:     "440100",
				Title:      "无关标包办公桌采购",
				NoticeType: "award",
			},
			{
				FactType:             "tendering.bid_result",
				Region:               "330100",
				Title:                "杭州市某医院彩色多普勒超声采购",
				NoticeType:           "award",
				BuyerName:            "杭州市第二人民医院",
				WinnerName:           "杭州康泰医疗",
				SearchKeywords:       []string{"彩超"},
				DecisionBrief:        "二院采购彩超中标",
				AmountCNY:            &amtUnit,
				ProcurementProjectID: "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1",
			},
		},
	}
	matchesA, err := recovered.MatchWatches(percolatorContext(queryA.Tenant, "svc:detection", "service"), multiFact)
	if err != nil {
		t.Fatal(err)
	}
	if len(matchesA) != 1 || matchesA[0].WatchID != activeSavedA.ID || matchesA[0].Kind != api.WatchKindSavedSearch || matchesA[0].UnitIndex != 1 {
		t.Fatalf("expected activeSavedA match with UnitIndex=1 only, got %#v", matchesA)
	}
	// Cross-tenant hit recording attempt targeting activeSavedB inside tenant A context must be ignored safely.
	matchesWithForgedB := append(matchesA, api.WatchMatch{
		TenantID: queryB.Tenant, WatchID: activeSavedB.ID, Kind: api.WatchKindSavedSearch, UnitIndex: 1,
	})
	if err := recovered.RecordSavedWatchHits(percolatorContext(queryA.Tenant, "svc:detection", "service"), multiFact, matchesWithForgedB); err != nil {
		t.Fatal(err)
	}
	// Re-recording same fact_id + fact_version is idempotent.
	if err := recovered.RecordSavedWatchHits(percolatorContext(queryA.Tenant, "svc:detection", "service"), multiFact, matchesA); err != nil {
		t.Fatal(err)
	}
	hitsPageA, err := watchSvc.ListHits(userCtxA, activeSavedA.ID, 20, "", nil)
	if err != nil || len(hitsPageA.Hits) != 1 {
		t.Fatalf("hitsPageA=%#v err=%v", hitsPageA, err)
	}
	h := hitsPageA.Hits[0]
	if h.FactID != multiFact.FactID || h.FactVersion != 2 || h.Title != "杭州市某医院彩色多普勒超声采购" ||
		h.AmountCNY == nil || *h.AmountCNY != 950_000 || h.ProcurementProjectID != "pp_01JA8ZXXXXXXXXXXXXXXXXXXX1" {
		t.Fatalf("recorded hit fields mismatch: %#v", h)
	}
	hitsPageB, err := watchSvc.ListHits(userCtxB, activeSavedB.ID, 20, "", nil)
	if err != nil || len(hitsPageB.Hits) != 0 {
		t.Fatalf("tenant B should have 0 hits from tenant A call, got %#v err=%v", hitsPageB, err)
	}

	// Wave 3 PG-backed check: tendering.lot_opportunity with SubjectCategories + budget + items.brand_required hits activeSavedA,
	// while a sparse opportunity unit missing amount/region/categories still passes through to Objective queryB (never SavedSearch).
	oppSavedA, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "医疗器械招标监控",
		Query: savedWatchQuery{
			NoticeTypes: []string{"tender"},
			Categories:  []string{"medical_equipment"},
			KeywordsAny: []string{"超声"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	oppFact := api.Fact{
		Cell:    "cell-01",
		FactID:  "ntc_01JA8ZXXXXXXXXXXXXXXXXXXO2",
		Version: 1,
		Units: []api.FactUnit{
			{
				FactType:          "tendering.lot_opportunity",
				Domain:            "INF-PROC",
				Region:            "330100",
				SubjectCategories: []string{"medical_equipment"},
				Fields: map[string]any{
					"notice_type": "tender",
					"budget":      map[string]any{"value": "1500000", "currency": "CNY"},
					"items": []any{map[string]any{
						"name":           map[string]any{"value": "便携式彩色多普勒超声（彩超）"},
						"brand_required": map[string]any{"value": "迈瑞"},
					}},
				},
			},
		},
	}
	oppMatches, err := recovered.MatchWatches(percolatorContext(queryA.Tenant, "svc:detection", "service"), oppFact)
	if err != nil {
		t.Fatal(err)
	}
	oppMatchedIDs := map[string]bool{}
	for _, m := range oppMatches {
		oppMatchedIDs[m.WatchID] = true
	}
	if !oppMatchedIDs[oppSavedA.ID] || !oppMatchedIDs[activeSavedA.ID] {
		t.Fatalf("expected lot_opportunity to match both oppSavedA and activeSavedA, got %#v", oppMatches)
	}

	// Sparse objective pass-through via PG prefilter: missing region & categories on tenant B's objective query (which requires 330000 + CAT-MED),
	// while SavedSearch activeSavedB stays strict fail-closed on missing region.
	objPassB := api.WatchQuery{
		ID:         "obj_01JA8ZXXXXXXXXXXXXXXXXXXX9",
		Tenant:     queryB.Tenant,
		Cell:       "cell-01",
		FactTypes:  []string{"tendering.lot_opportunity"},
		Regions:    []string{"330000"},
		Categories: []string{"CAT-MED"},
	}
	if err := recovered.Register(percolatorContext(queryB.Tenant, "svc:detection", "service"), objPassB); err != nil {
		t.Fatal(err)
	}
	sparseMatchesB, err := recovered.MatchWatches(percolatorContext(queryB.Tenant, "svc:detection", "service"), api.Fact{
		Cell:    "cell-01",
		FactID:  "ntc_01JA8ZXXXXXXXXXXXXXXXXXXO3",
		Version: 1,
		Units: []api.FactUnit{{
			FactType: "tendering.lot_opportunity",
			Domain:   "INF-PROC",
			Fields:   map[string]any{"notice_type": "tender"},
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	foundObjB := false
	for _, m := range sparseMatchesB {
		if m.WatchID == objPassB.ID && m.Kind == api.WatchKindObjective {
			foundObjB = true
		}
		if m.WatchID == activeSavedB.ID {
			t.Fatalf("SavedSearch activeSavedB must stay strict fail-closed on missing region, got %#v", sparseMatchesB)
		}
	}
	if !foundObjB {
		t.Fatalf("expected sparse unit to pass through to Objective objPassB, got %#v", sparseMatchesB)
	}

	// Wave 3.5: sea_watch_hits v1->v2 upsert updates same row in place without duplicating,
	// v2 non-match retracts active hit (hiding from ListHits while preserving paused watches),
	// stale v1 replay cannot overwrite v2, and v3 re-match reactivates status='active'.
	const factUpsertID = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXU9"
	uV1 := api.Fact{
		Cell: "cell-01", FactID: factUpsertID, Version: 1,
		Units: []api.FactUnit{{
			FactType: "tendering.lot_opportunity", Domain: "INF-PROC", Region: "330100",
			Title: "v1初版超声招标", NoticeType: "tender", SubjectCategories: []string{"medical_equipment"},
			Fields: map[string]any{"notice_type": "tender", "items": []any{map[string]any{"name": map[string]any{"value": "彩色超声"}}}},
		}},
	}
	svcDetCtx := percolatorContext(queryA.Tenant, "svc:detection", "service")
	mV1, err := recovered.MatchWatches(svcDetCtx, uV1)
	if err != nil {
		t.Fatal(err)
	}
	if err := recovered.RecordSavedWatchHits(svcDetCtx, uV1, mV1); err != nil {
		t.Fatal(err)
	}
	hitsV1, err := watchSvc.ListHits(userCtxA, oppSavedA.ID, 20, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	var firstHitID string
	for _, h := range hitsV1.Hits {
		if h.FactID == factUpsertID {
			firstHitID = h.ID
		}
	}
	if firstHitID == "" {
		t.Fatalf("expected hit for %s at v1, got %#v", factUpsertID, hitsV1.Hits)
	}

	// v2 still matches oppSavedA with updated title -> same row ID updated to version 2 (no duplicate row).
	uV2Match := uV1
	uV2Match.Version = 2
	uV2Match.Units[0].Title = "v2清洗后高清超声招标"
	mV2, err := recovered.MatchWatches(svcDetCtx, uV2Match)
	if err != nil {
		t.Fatal(err)
	}
	if err := recovered.RecordSavedWatchHits(svcDetCtx, uV2Match, mV2); err != nil {
		t.Fatal(err)
	}
	// Late v1 delivery must NOT overwrite v2.
	if err := recovered.RecordSavedWatchHits(svcDetCtx, uV1, mV1); err != nil {
		t.Fatal(err)
	}
	hitsV2, err := watchSvc.ListHits(userCtxA, oppSavedA.ID, 20, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	v2Count := 0
	for _, h := range hitsV2.Hits {
		if h.FactID == factUpsertID {
			v2Count++
			if h.ID != firstHitID || h.FactVersion != 2 || h.Title != "v2清洗后高清超声招标" {
				t.Fatalf("v2 upsert mismatch: got %+v want id=%s ver=2", h, firstHitID)
			}
		}
	}
	if v2Count != 1 {
		t.Fatalf("expected single upserted hit row, got %d", v2Count)
	}

	// v3 corrects region out of 330000/filters -> empty saved matches retracts oppSavedA's hit cleanly!
	uV3Miss := api.Fact{
		Cell: "cell-01", FactID: factUpsertID, Version: 3,
		Units: []api.FactUnit{{
			FactType: "tendering.lot_opportunity", Domain: "INF-PROC", Region: "440100",
			Title: "v3纠偏为广东家具采购", NoticeType: "award",
		}},
	}
	mV3, err := recovered.MatchWatches(svcDetCtx, uV3Miss)
	if err != nil {
		t.Fatal(err)
	}
	if err := recovered.RecordSavedWatchHits(svcDetCtx, uV3Miss, mV3); err != nil {
		t.Fatal(err)
	}
	hitsV3, err := watchSvc.ListHits(userCtxA, oppSavedA.ID, 20, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, h := range hitsV3.Hits {
		if h.FactID == factUpsertID {
			t.Fatalf("expected v3 retracted hit hidden from ListHits, got %+v", h)
		}
	}

	// v4 re-matches oppSavedA -> reactivates the same swh_ row to status='active' at fact_version=4!
	uV4Revive := uV2Match
	uV4Revive.Version = 4
	uV4Revive.Units[0].Title = "v4重入围超声招标"
	mV4, err := recovered.MatchWatches(svcDetCtx, uV4Revive)
	if err != nil {
		t.Fatal(err)
	}
	if err := recovered.RecordSavedWatchHits(svcDetCtx, uV4Revive, mV4); err != nil {
		t.Fatal(err)
	}
	hitsV4, err := watchSvc.ListHits(userCtxA, oppSavedA.ID, 20, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	foundV4 := false
	for _, h := range hitsV4.Hits {
		if h.FactID == factUpsertID {
			foundV4 = true
			if h.ID != firstHitID || h.FactVersion != 4 || h.Title != "v4重入围超声招标" {
				t.Fatalf("v4 revive mismatch: %+v", h)
			}
		}
	}
	if !foundV4 {
		t.Fatalf("expected v4 reactivated hit in ListHits, got %#v", hitsV4.Hits)
	}

	// Wave 4B PG-backed SavedSearchWatch + Objective percolator roundtrip with procurement_categories, exclude_project_stages, consortium_allowed.
	consortiumTrue := true
	consortiumFalse := false
	epcSaved, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "PG工程联合体订阅",
		Query: savedWatchQuery{
			ProcurementCategories: []string{"works"},
			ExcludeProjectStages:  []string{"terminated", "failed"},
			ConsortiumAllowed:     &consortiumTrue,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	epcObj := api.WatchQuery{
		ID:                    "obj_01JA8ZXXXXXXXXXXXXXXXXXXX9",
		Tenant:                queryB.Tenant,
		Cell:                  "cell-01",
		ProcurementCategories: []string{"works"},
		ExcludeProjectStages:  []string{"awarded"},
		ConsortiumAllowed:     &consortiumFalse,
	}
	if err := recovered.Register(percolatorContext(queryB.Tenant, "svc:detection", "service"), epcObj); err != nil {
		t.Fatal(err)
	}
	mEPCHit, err := recovered.MatchWatches(svcDetCtx, api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE1", Version: 1,
		Units: []api.FactUnit{{
			FactType:            "tendering.lot_opportunity",
			Domain:              "INF-PROC",
			NoticeType:          "tender",
			ProcurementCategory: "works",
			ProjectStage:        "announced",
			ConsortiumAllowed:   &consortiumTrue,
		}},
	})
	if err != nil || len(mEPCHit) != 1 || mEPCHit[0].WatchID != epcSaved.ID {
		t.Fatalf("expected only epcSaved match for announced consortium=true works unit, got %#v err=%v", mEPCHit, err)
	}
	mEPCExcluded, err := recovered.MatchWatches(svcDetCtx, api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE2", Version: 1,
		Units: []api.FactUnit{{
			FactType:            "tendering.lot_opportunity",
			Domain:              "INF-PROC",
			NoticeType:          "tender",
			ProcurementCategory: "works",
			ProjectStage:        "terminated",
			ConsortiumAllowed:   &consortiumTrue,
		}},
	})
	if err != nil || len(mEPCExcluded) != 0 {
		t.Fatalf("expected excluded stage terminated to yield 0 matches, got %#v err=%v", mEPCExcluded, err)
	}

	// Wave 9A PG-backed SavedSearchWatch + Objective exclude_categories roundtrip.
	w9aSaved, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "PG排杂订阅",
		Query: savedWatchQuery{
			Categories:        []string{"it_software"},
			ExcludeCategories: []string{"medical_equipment"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	w9aObj := api.WatchQuery{
		ID:                "obj_01JA8ZXXXXXXXXXXXXXXXXXX10",
		Tenant:            queryA.Tenant,
		Cell:              "cell-01",
		Categories:        []string{"it_software"},
		ExcludeCategories: []string{"medical_equipment"},
	}
	if err := recovered.Register(svcDetCtx, w9aObj); err != nil {
		t.Fatal(err)
	}
	reloaded := newPercolator(handle)
	if m, err := reloaded.MatchWatches(svcDetCtx, api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE3", Version: 1,
		Units: []api.FactUnit{{
			FactType:          "tendering.lot_opportunity",
			Categories:        []string{"it_software"},
			SubjectCategories: []string{"medical_equipment"},
		}},
	}); err != nil || len(m) != 1 || m[0].WatchID != w9aObj.ID {
		t.Fatalf("expected subject_category medical_equipment to exclude saved watch only, got %#v err=%v", m, err)
	}
	if m, err := reloaded.MatchWatches(svcDetCtx, api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE5", Version: 1,
		Units: []api.FactUnit{{
			FactType:   "tendering.lot_opportunity",
			Categories: []string{"it_software", "medical_equipment"},
		}},
	}); err != nil || len(m) != 0 {
		t.Fatalf("expected excluded category in Categories to exclude both saved & obj, got %#v err=%v", m, err)
	}
	if m, err := reloaded.MatchWatches(svcDetCtx, api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE4", Version: 1,
		Units: []api.FactUnit{{
			FactType:          "tendering.lot_opportunity",
			Categories:        []string{"it_software"},
			SubjectCategories: []string{"security_weak_current"},
		}},
	}); err != nil || len(m) != 2 {
		t.Fatalf("expected 2 matches (saved + obj, got w=%s) for non-excluded category, got %#v err=%v", w9aSaved.ID, m, err)
	}

	// Wave 13C PG-backed SavedSearchWatch + Objective query_text & stages roundtrip
	w13Saved, err := watchSvc.Create(userCtxA, createWatchInput{
		Name: "PG表达式阶段订阅",
		Query: savedWatchQuery{
			QueryText: `(超声 OR MRI) AND -维修`,
			Stages:    []string{"announced", "candidate_published"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	w13Obj := api.WatchQuery{
		ID:        "obj_01JA8ZXXXXXXXXXXXXXXXXXX13",
		Tenant:    queryB.Tenant,
		Cell:      "cell-01",
		QueryText: `(超声 OR MRI)`,
		Stages:    []string{"awarded"},
	}
	if err := recovered.Register(percolatorContext(queryB.Tenant, "svc:detection", "service"), w13Obj); err != nil {
		t.Fatal(err)
	}
	reloaded13 := newPercolator(handle)
	if m, err := reloaded13.MatchWatches(percolatorContext(queryA.Tenant, "svc:detection", "service"), api.Fact{
		Cell: "cell-01", FactID: "ntc_01JA8ZXXXXXXXXXXXXXXXXXXE6", Version: 1,
		Units: []api.FactUnit{{
			FactType:     "tendering.lot_opportunity",
			Categories:   []string{"medical_equipment"},
			Title:        "某医院彩超（超声）采购招标公告",
			ProjectStage: "announced",
		}},
	}); err != nil || len(m) != 1 || m[0].WatchID != w13Saved.ID {
		t.Fatalf("expected only w13Saved match via PG migration 00008, got %#v err=%v", m, err)
	}

	// M1.4b: explicit domain.fact.retracted.v1 RetractSavedWatchHits retracts active hit cleanly.
	const retractFactID = "ntc_01JA8ZXXXXXXXXXXXXXXXXXXR1"
	rFact := api.Fact{
		Cell: "cell-01", FactID: retractFactID, Version: 1,
		Units: []api.FactUnit{{
			FactType:     "tendering.lot_opportunity",
			Categories:   []string{"medical_equipment"},
			Title:        "某医院超声设备采购招标公告",
			ProjectStage: "announced",
		}},
	}
	if err := recovered.RecordSavedWatchHits(svcDetCtx, rFact, []api.WatchMatch{{
		TenantID: queryA.Tenant, WatchID: oppSavedA.ID, Kind: api.WatchKindSavedSearch, UnitIndex: 0,
	}}); err != nil {
		t.Fatal(err)
	}
	if err := recovered.(api.WatchHitRetractor).RetractSavedWatchHits(svcDetCtx, retractFactID, 1); err != nil {
		t.Fatal(err)
	}
	hitsAfterRetract, err := watchSvc.ListHits(userCtxA, oppSavedA.ID, 20, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, h := range hitsAfterRetract.Hits {
		if h.FactID == retractFactID {
			t.Fatalf("expected retracted hit hidden from ListHits, got %+v", h)
		}
	}
}
