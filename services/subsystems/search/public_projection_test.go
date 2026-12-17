package search

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/superailabs/miaoqia/services/contracts/events"
	"github.com/superailabs/miaoqia/services/kernel/consumer"
	"github.com/superailabs/miaoqia/services/kernel/db"
	"github.com/superailabs/miaoqia/services/kernel/ids"
	"github.com/superailabs/miaoqia/services/kernel/outbox"
	"github.com/superailabs/miaoqia/services/kernel/reqctx"
	"github.com/superailabs/miaoqia/services/subsystems/search/api"
	"github.com/superailabs/miaoqia/services/subsystems/search/publicmigrations"
	"github.com/twmb/franz-go/pkg/kadm"
	"github.com/twmb/franz-go/pkg/kgo"
)

type publicProjectionFunc func(context.Context, outbox.Envelope) ([]PublicMutation, error)

func (f publicProjectionFunc) LoadPublicMutationPage(ctx context.Context, envelope outbox.Envelope, _ string) (PublicMutationPage, error) {
	mutations, err := f(ctx, envelope)
	return PublicMutationPage{Mutations: mutations}, err
}

func publicProjectionDB(t *testing.T, dsn string) *db.DB {
	t.Helper()
	ctx := t.Context()
	admin, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	schema := pgx.Identifier{"search_" + randomPublicID()}.Sanitize()
	if _, err := admin.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_, err := admin.Exec(context.Background(), "DROP SCHEMA "+schema+" CASCADE")
		if err != nil {
			t.Error(err)
		}
		admin.Close(context.Background())
	})
	u, err := url.Parse(dsn)
	if err != nil {
		t.Fatal(err)
	}
	params := u.Query()
	params.Set("search_path", schema)
	u.RawQuery = params.Encode()
	if err := db.Migrate(ctx, u.String(), "", publicmigrations.FS); err != nil {
		t.Fatal(err)
	}
	database, err := db.Open(ctx, u.String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(database.Close)
	return database
}

func TestPublicNoticeArchiveEventsAreNoOps(t *testing.T) {
	var acquisition *consumer.Consumer
	for _, c := range PublicConsumers(nil, nil) {
		if slices.Equal(c.Topics, []string{"public.acquisition"}) {
			acquisition = c
			break
		}
	}
	if acquisition == nil {
		t.Fatal("missing public acquisition consumer")
	}
	if err := acquisition.Prepare(); err != nil {
		t.Fatalf("prepare public acquisition consumer: %v", err)
	}
	for _, eventType := range []string{
		"acquisition.notice.archived.v1",
		"acquisition.grouped_notice.archived.v1",
		"acquisition.browser_notice.archived.v1",
	} {
		t.Run(eventType, func(t *testing.T) {
			handler := acquisition.Handlers[eventType]
			if handler == nil {
				t.Fatal("missing notice archive handler")
			}
			event := outbox.Envelope{
				SpecVersion: "1.0", ID: ids.New("evt"), Source: "miaoqia/acquisition", Type: eventType,
				Time: time.Now(), Zone: reqctx.ZonePublic, DataContentType: "application/json", Data: json.RawMessage(`{}`),
			}
			// Payload schema validation precedes dispatch. A no-op needs no transaction.
			if err := handler(t.Context(), nil, &event); err != nil {
				t.Fatalf("notice archive no-op failed: %v", err)
			}
			wrongProducer := event
			wrongProducer.Source = "miaoqia/evidence"
			if err := handler(t.Context(), nil, &wrongProducer); err == nil {
				t.Fatal("notice archive accepted a mismatched producer")
			}
			event.Zone, event.Tenant, event.Cell = reqctx.ZoneTenant, "ta", "cell-01"
			if err := handler(t.Context(), nil, &event); err == nil {
				t.Fatal("notice archive accepted a tenant event")
			}
		})
	}
}

func TestPublicDomainPackEventsAreNoOps(t *testing.T) {
	var domain *consumer.Consumer
	for _, c := range PublicConsumers(nil, nil) {
		if slices.Equal(c.Topics, []string{"public.domain"}) {
			domain = c
			break
		}
	}
	if domain == nil {
		t.Fatal("missing public domain consumer")
	}
	if err := domain.Prepare(); err != nil {
		t.Fatalf("prepare public domain consumer: %v", err)
	}
	for _, eventType := range []string{
		"domain.aggregation.changed.v1",
		"domain.coverage.gap_detected.v1",
		"tendering.acceptance.published.v1",
		"tendering.contract.published.v1",
		"tendering.deadline.changed.v1",
		"tendering.framework.shortlisted.v1",
		"tendering.notice.amended.v1",
		"tendering.notice.published.v1",
		"tendering.procurement.failed.v1",
		"tendering.project.linked.v1",
		"tendering.project.stage_changed.v1",
		"tendering.project.unlinked.v1",
		"tendering.result.published.v1",
		"investment.approval.granted.v1",
		"investment.completion.filed.v1",
		"investment.construction_permit.issued.v1",
		"investment.record.published.v1",
		"org.abnormal.listed.v1",
		"org.abnormal.removed.v1",
		"org.change.recorded.v1",
		"org.registration.updated.v1",
		"org.status.changed.v1",
		"credit.record.published.v1",
		"credit.record.resolved.v1",
	} {
		t.Run(eventType, func(t *testing.T) {
			handler := domain.Handlers[eventType]
			if handler == nil {
				t.Fatal("missing domain-pack no-op handler")
			}
			event := outbox.Envelope{
				SpecVersion: "1.0", ID: ids.New("evt"), Source: "miaoqia/domain-intelligence", Type: eventType,
				Time: time.Now(), Zone: reqctx.ZonePublic, DataContentType: "application/json", Data: json.RawMessage(`{}`),
			}
			if err := handler(t.Context(), nil, &event); err != nil {
				t.Fatalf("domain-pack no-op failed: %v", err)
			}
			wrongProducer := event
			wrongProducer.Source = "miaoqia/acquisition"
			if err := handler(t.Context(), nil, &wrongProducer); err == nil {
				t.Fatal("domain-pack no-op accepted a mismatched producer")
			}
			event.Zone, event.Tenant, event.Cell = reqctx.ZoneTenant, "ta", "cell-01"
			if err := handler(t.Context(), nil, &event); err == nil {
				t.Fatal("domain-pack no-op accepted a tenant event")
			}
		})
	}
}

func TestPublicProjectionPostgresAndOpenSearch(t *testing.T) {
	dsn := os.Getenv("MIAOQIA_TEST_PG")
	endpoint := os.Getenv("MIAOQIA_TEST_OPENSEARCH")
	if dsn == "" || endpoint == "" {
		t.Skip("MIAOQIA_TEST_PG and MIAOQIA_TEST_OPENSEARCH must name local integration services")
	}
	database := publicProjectionDB(t, dsn)
	index, err := NewPublicOpenSearch(endpoint, "test-"+randomPublicID(), &http.Client{Timeout: 5 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.Service(t.Context(), "search")
	published := time.Date(2026, 11, 18, 0, 0, 0, 0, time.UTC)
	factID := ids.New("ntc")
	project := func(revision int64, withdraw bool) PublicMutation {
		return PublicMutation{
			Ref:      api.PublicRef{Kind: api.PublicFact, Domain: "procurement", ID: factID, Version: strconv.FormatInt(revision, 10)},
			Revision: revision, Withdrawn: withdraw,
			Title: "安徽建设中标公告", Text: "只用于合成测试的公告内容", Identifiers: []string{"AH-TEST-01"},
			Region: "340000", NoticeType: "award", PublishedAt: &published,
		}
	}
	resolveFailure := errors.New("synthetic owner outage")
	ownerUnavailable := false
	source := publicProjectionFunc(func(_ context.Context, event outbox.Envelope) ([]PublicMutation, error) {
		if ownerUnavailable {
			return nil, resolveFailure
		}
		var change struct {
			Version int64 `json:"fact_version"`
		}
		if err := json.Unmarshal(event.Data, &change); err != nil {
			return nil, err
		}
		return []PublicMutation{project(change.Version, change.Version == 5)}, nil
	})
	projector, err := NewPublicProjector(database, index, source)
	if err != nil {
		t.Fatal(err)
	}
	const eventType = "domain.fact.upserted.v1"
	broker := os.Getenv("MIAOQIA_TEST_PUBLIC_SEARCH_KAFKA")
	consumers := PublicConsumers(database, []string{broker})
	start := PublicOffsets{}
	var domainConsumer *consumer.Consumer
	for _, consumer := range consumers {
		if err := consumer.Prepare(); err != nil {
			t.Fatal(err)
		}
		if len(consumer.Topics) != 1 {
			t.Fatal("public event handlers must only receive their owner topic")
		}
		topic := consumer.Topics[0]
		start[topic] = map[int32]int64{0: 0}
		if eventHandler := consumer.Handlers[eventType]; eventHandler != nil {
			if topic != "public.domain" {
				t.Fatal("domain handler accepts another public producer's topic")
			}
			domainConsumer = consumer
		}
	}
	if domainConsumer == nil {
		t.Fatal("missing domain projection handler")
	}
	if broker != "" {
		start["public.domain"][1] = 0
	}
	handler := domainConsumer.Handlers[eventType]
	schema, err := events.Schema(eventType)
	if err != nil {
		t.Fatal(err)
	}
	envelope := func(version int64) outbox.Envelope {
		t.Helper()
		payload, err := json.Marshal(map[string]any{
			"info_domain": "INF-PROC", "fact_id": factID, "changed_fields": []string{"/title"},
			"rights_tags": []string{"synthetic"}, "snapshot_ref": ids.New("snp"), "revision_ref": ids.New("exr"),
			"object_type": "fixture", "fact_version": version, "schema_version": "1.0.0",
		})
		if err != nil {
			t.Fatal(err)
		}
		if err := events.Validate(schema, payload); err != nil {
			t.Fatal(err)
		}
		return outbox.Envelope{
			SpecVersion: "1.0", ID: ids.New("evt"), Source: "miaoqia/domain-intelligence", Subject: factID, Type: eventType,
			Time: published, Zone: reqctx.ZonePublic, DataContentType: "application/json", Data: payload,
		}
	}
	appendEvent := func(event outbox.Envelope) error {
		return database.Tx(ctx, func(tx pgx.Tx) error { return handler(ctx, tx, &event) })
	}
	wrongZone := envelope(3)
	wrongZone.Zone, wrongZone.Tenant, wrongZone.Cell = reqctx.ZoneTenant, "ta", "cell-01"
	if err := appendEvent(wrongZone); err == nil {
		t.Fatal("tenant event was written to the public journal")
	}
	wrongProducer := envelope(3)
	wrongProducer.Source = "miaoqia/acquisition"
	if err := appendEvent(wrongProducer); err == nil {
		t.Fatal("a mismatched public producer was admitted")
	}

	basis := PublicBuildBasis{SnapshotID: "synthetic-snapshot", AsOf: published, ReplayStart: start}
	barrier := make(PublicOffsets, len(start))
	for topic, offsets := range start {
		barrier[topic] = offsets
	}
	snapshot := []PublicMutation{project(3, false)}
	for _, kind := range []api.PublicKind{api.PublicNotice, api.PublicChunk, api.PublicEntity} {
		item := project(1, false)
		item.Ref.Kind = kind
		item.Ref.ID = "synthetic-" + string(kind)
		snapshot = append(snapshot, item)
	}
	build := func() string {
		t.Helper()
		generation, err := projector.BeginBuild(ctx, basis)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if _, err := index.call(context.Background(), http.MethodDelete, "/"+index.prefix+generation, nil, nil, nil); err != nil {
				t.Error(err)
			}
		})
		if err := projector.LoadSnapshot(ctx, generation, basis.SnapshotID, snapshot, true); err != nil {
			t.Fatal(err)
		}
		if err := projector.LoadSnapshot(ctx, generation, basis.SnapshotID, snapshot, true); err != nil {
			t.Fatalf("retry of sealed snapshot: %v", err)
		}
		return generation
	}
	assessment := func(generation string) PublicBuildAssessment {
		t.Helper()
		status, err := projector.BuildStatus(ctx, generation)
		if err != nil {
			t.Fatal(err)
		}
		return PublicBuildAssessment{
			Generation: generation, SnapshotID: basis.SnapshotID, AppliedSequence: status.AppliedSequence,
			Barrier: barrier, Compared: true,
		}
	}
	first := build()
	current, err := projector.Publish(ctx, first, "", assessment(first), barrier)
	if err != nil {
		t.Fatal(err)
	}

	// The authority fixture returns a different value from the indexed text.
	authority := publicAuthorityFunc(func(_ context.Context, _ api.PublicQuery, refs []api.PublicRef) ([]api.PublicHit, error) {
		hits := make([]api.PublicHit, 0, len(refs))
		for _, ref := range refs {
			hits = append(hits, api.PublicHit{Ref: ref, Excerpt: "合成权威摘录"})
		}
		return hits, nil
	})
	searcher, err := NewPublicSearcher(index, authority, bytes.Repeat([]byte{6}, 32))
	if err != nil {
		t.Fatal(err)
	}
	user := reqctx.With(ctx, publicUser())
	parameters := api.PublicSearchRequest{PageSize: 8, Query: api.PublicQuery{
		Text: "建设中标", Identifier: "AH-TEST-01", Region: "340000", NoticeType: "award", From: &published,
	}}
	query := func(request api.PublicSearchRequest) api.PublicSearchPage {
		t.Helper()
		page, err := searcher.Search(user, request)
		if err != nil {
			t.Fatal(err)
		}
		return page
	}
	all := query(parameters)
	if len(all.Hits) != 4 || !all.IndexedAt.Equal(published) {
		t.Fatalf("query didn't discover all indexed public families: %+v", all)
	}
	for _, hit := range all.Hits {
		if hit.Excerpt != "合成权威摘录" || hit.Text != "" {
			t.Fatalf("non-authority display content: %+v", hit)
		}
	}
	pageSizeOne := parameters
	pageSizeOne.PageSize = 1
	pageOne := query(pageSizeOne)
	pageSizeOne.Cursor = pageOne.NextCursor
	pageTwo := query(pageSizeOne)
	if pageSizeOne.Cursor == "" || len(pageTwo.Hits) != 1 || pageOne.Hits[0].Ref == pageTwo.Hits[0].Ref {
		t.Fatalf("real PIT did not advance: %+v %+v", pageOne, pageTwo)
	}
	wrongIdentifier := parameters
	wrongIdentifier.Query.Identifier = "AH-TEST"
	if page := query(wrongIdentifier); len(page.Hits) != 0 {
		t.Fatalf("nonexact identifier returned a public candidate: %+v", page)
	}
	parameters.Query.Kind = api.PublicFact

	shadow := build()
	update := envelope(4)
	events := []outbox.Envelope{update, update, envelope(2), envelope(4), envelope(5), envelope(3)}
	var kafka *publicKafkaTest
	var retryAttempts, failedAttempts atomic.Int32
	failed := envelope(6)
	if broker == "" {
		for _, event := range events {
			if err := appendEvent(event); err != nil {
				t.Fatal(err)
			}
		}
	} else {
		noop := envelope(4)
		noop.Type = "domain.coverage.gap_detected.v1"
		noop.Data = json.RawMessage(`{"info_domain":"INF-PROC","source_id":"synthetic-src","reason_code":"fixture","query":"synthetic"}`)
		domainConsumer.MaxAttempts = 2
		domainConsumer.Backoff = time.Millisecond
		observe := domainConsumer.ObserveDelivery
		domainConsumer.ObserveDelivery = func(ctx context.Context, tx pgx.Tx, delivery consumer.Delivery, outcome consumer.DeliveryOutcome, event *outbox.Envelope) error {
			if err := observe(ctx, tx, delivery, outcome, event); err != nil || event == nil {
				return err
			}
			if event.ID == failed.ID {
				failedAttempts.Add(1)
				return errors.New("synthetic rollback after recording delivery evidence")
			}
			if event.ID == update.ID && delivery.Partition == 0 && delivery.Offset == 0 && retryAttempts.Add(1) == 1 {
				return errors.New("synthetic transient rollback after recording delivery evidence")
			}
			return nil
		}
		kafka = startPublicKafka(t, domainConsumer)
		barrier["public.domain"] = map[int32]int64{0: kafka.produce(t, 0, events...), 1: kafka.produce(t, 1, update, noop)}
		kafka.waitCommits(t, barrier["public.domain"])
		if retryAttempts.Load() != 2 {
			t.Fatalf("delivery was attempted %d times, want 2", retryAttempts.Load())
		}
		var noops int
		if err := database.Pool.QueryRow(ctx, `SELECT count(*) FROM sea_public_delivery
			WHERE topic='public.domain' AND kafka_partition=1 AND kafka_offset=1 AND outcome='verified_noop' AND journal_seq IS NULL`).Scan(&noops); err != nil || noops != 1 {
			t.Fatalf("known no-op has no verified receipt: %d %v", noops, err)
		}
		replay, err := projector.ReplayStatus(ctx, shadow, barrier)
		if err != nil || len(replay.Gaps) != 2 || replay.Gaps[0].Reason != "unapplied" || replay.Gaps[1].Reason != "unapplied" {
			t.Fatalf("Kafka receipts got credit before projection: %+v %v", replay, err)
		}
	}
	if _, err := projector.Publish(ctx, shadow, current.Activation, assessment(shadow), barrier); err == nil {
		t.Fatal("published a generation with pending events")
	}
	ownerUnavailable = true
	if ok, err := projector.ApplyNext(ctx, first); ok || !errors.Is(err, resolveFailure) {
		t.Fatalf("owner failure advanced durable work: %v %v", ok, err)
	}
	ownerUnavailable = false
	if ok, err := projector.ApplyNext(ctx, first); err != nil || !ok {
		t.Fatalf("first event: %v %v", ok, err)
	}
	if page := query(parameters); len(page.Hits) != 1 || page.Hits[0].Ref.Version != "4" {
		t.Fatalf("new owner version didn't replace prior content: %+v", page)
	}
	projector, err = NewPublicProjector(database, index, source)
	if err != nil {
		t.Fatal(err)
	}
	for _, generation := range []string{first, shadow} {
		want := 5
		if generation == first {
			want--
		}
		count := 0
		for {
			advanced, err := projector.ApplyNext(ctx, generation)
			if err != nil {
				t.Fatal(err)
			}
			if !advanced {
				break
			}
			count++
		}
		if count != want {
			t.Fatalf("journal applied %d events, want %d", count, want)
		}
	}
	if page := query(parameters); len(page.Hits) != 0 {
		t.Fatalf("late update resurrected a withdrawn record: %+v", page)
	}
	conflict := project(5, false)
	if err := index.apply(ctx, first, conflict); err == nil {
		t.Fatal("conflicting equal revision was accepted")
	}
	insufficient := assessment(shadow)
	insufficient.Barrier = PublicOffsets{}
	if _, err := projector.Publish(ctx, shadow, current.Activation, insufficient, barrier); err == nil {
		t.Fatal("published a generation without successful replay evidence")
	}
	shadowActivation, err := projector.Publish(ctx, shadow, current.Activation, assessment(shadow), barrier)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := searcher.Search(user, pageSizeOne); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("cursor survived real alias switch: %v", err)
	}
	rolledBack, err := projector.Publish(ctx, first, shadowActivation.Activation, assessment(first), barrier)
	if err != nil || rolledBack.Activation == current.Activation || rolledBack.Generation != first {
		t.Fatalf("roll back: %+v %v", rolledBack, err)
	}
	if _, err := searcher.Search(user, pageSizeOne); !errors.Is(err, api.ErrPublicCursor) {
		t.Fatalf("cursor survived real alias rollback: %v", err)
	}
	if page := query(parameters); len(page.Hits) != 0 {
		t.Fatalf("rollback resurrected a withdrawn record: %+v", page)
	}
	if kafka != nil {
		verifyPublicReplayGaps(t, ctx, projector, database, kafka, shadow, rolledBack, assessment(shadow), update, failed)
		if failedAttempts.Load() != 2 {
			t.Fatalf("failed delivery was attempted %d times, want 2", failedAttempts.Load())
		}
	}
}

func verifyPublicReplayGaps(t *testing.T, ctx context.Context, projector *PublicProjector, database *db.DB, kafka *publicKafkaTest, generation string, current PublicPublication, assessment PublicBuildAssessment, update, failed outbox.Envelope) {
	t.Helper()
	topic := kafka.consumer.Topics[0]
	target := make(PublicOffsets, len(assessment.Barrier))
	for topic, partitions := range assessment.Barrier {
		target[topic] = partitions
	}
	ends := assessment.Barrier[topic]
	target[topic] = map[int32]int64{0: ends[0], 1: ends[1] + 1}
	replay, err := projector.ReplayStatus(ctx, generation, target)
	if err != nil || len(replay.Gaps) != 1 || replay.Gaps[0] != (PublicReplayGap{topic, 1, ends[1], "missing"}) {
		t.Fatalf("unseen Kafka offset got credit: %+v %v", replay, err)
	}
	if _, err := projector.Publish(ctx, generation, current.Activation, PublicBuildAssessment{
		Generation: assessment.Generation, SnapshotID: assessment.SnapshotID, AppliedSequence: assessment.AppliedSequence,
		Compared: true, Barrier: assessment.Barrier,
	}, target); err == nil || !strings.Contains(err.Error(), "missing") {
		t.Fatalf("published with an unseen offset: %v", err)
	}

	// Subsequent offsets are real duplicate deliveries. A group commit passes
	// both failures, but neither adjacent receipts nor retries can fill them.
	next := map[int32]int64{0: ends[0], 1: kafka.produce(t, 1, failed, update)}
	kafka.waitCommits(t, next)
	if _, err := projector.Publish(ctx, generation, current.Activation, assessment, assessment.Barrier); err == nil || !strings.Contains(err.Error(), "dead_lettered") {
		t.Fatalf("published over a committed dead letter: %v", err)
	}
	var events, inbox, proof int
	err = database.Pool.QueryRow(ctx, `SELECT
		(SELECT count(*) FROM sea_public_event WHERE event_id=$1),
		(SELECT count(*) FROM kernel_inbox WHERE event_id=$1),
		(SELECT count(*) FROM sea_public_delivery WHERE topic=$2 AND kafka_partition=1 AND kafka_offset=$3 AND journal_seq IS NOT NULL)`,
		failed.ID, topic, ends[1]).Scan(&events, &inbox, &proof)
	if err != nil || events != 0 || inbox != 0 || proof != 0 {
		t.Fatalf("failed transaction left a journal event, inbox or success receipt: %d %d %d %v", events, inbox, proof, err)
	}
	skipped := update
	skipped.ID, skipped.Type = ids.New("evt"), "domain.fact.unregistered.v1"
	next[0] = kafka.produce(t, 0, skipped, update)
	kafka.waitCommits(t, next)
	want := []PublicReplayGap{{topic, 0, ends[0], "skipped"}, {topic, 1, ends[1], "dead_lettered"}}
	target[topic] = next
	for _, barrier := range []PublicOffsets{target, assessment.Barrier} {
		replay, err := projector.ReplayStatus(ctx, generation, barrier)
		if err != nil || !slices.Equal(replay.Gaps, want) || !maps.Equal(replay.Checked[topic], next) || !maps.Equal(replay.Verified[topic], ends) {
			t.Fatalf("did not expose gaps behind Kafka group commits: %+v %v", replay, err)
		}
		assessment.Barrier = barrier
		if _, err := projector.Publish(ctx, generation, current.Activation, assessment, barrier); err == nil || !strings.Contains(err.Error(), "skipped") {
			t.Fatalf("published over committed gaps: %v", err)
		}
	}
	publication, err := projector.CurrentPublication(ctx)
	if err != nil || publication != current {
		t.Fatalf("failed publication altered the alias: %+v %v", publication, err)
	}
}

type publicKafkaTest struct {
	ctx      context.Context
	consumer *consumer.Consumer
	client   *kgo.Client
	admin    *kadm.Client
	result   chan error
}

// The canonical topics must be absent. Use a fresh disposable broker.
func startPublicKafka(t *testing.T, c *consumer.Consumer) *publicKafkaTest {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 40*time.Second)
	t.Cleanup(cancel)
	client, err := kgo.NewClient(kgo.SeedBrokers(c.Brokers...), kgo.RecordPartitioner(kgo.ManualPartitioner()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	admin := kadm.NewClient(client)
	if _, err := admin.CreateTopic(ctx, 2, 1, nil, c.Topics[0]); err != nil {
		t.Fatalf("create isolated Kafka topic: %v", err)
	}
	c.DeadLetter = "dlq.search"
	if _, err := admin.CreateTopic(ctx, 1, 1, nil, c.DeadLetter); err != nil {
		t.Fatalf("create isolated Kafka dead-letter topic: %v", err)
	}
	f := &publicKafkaTest{ctx: ctx, consumer: c, client: client, admin: admin, result: make(chan error, 1)}
	go func() {
		defer close(f.result)
		f.result <- c.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		if err, ok := <-f.result; ok && !errors.Is(err, context.Canceled) {
			t.Errorf("stop public Kafka consumer: %v", err)
		}
	})
	return f
}

func (f *publicKafkaTest) produce(t *testing.T, partition int32, events ...outbox.Envelope) int64 {
	t.Helper()
	records := make([]*kgo.Record, 0, len(events))
	for _, event := range events {
		value, err := json.Marshal(event)
		if err != nil {
			t.Fatal(err)
		}
		records = append(records, &kgo.Record{Topic: f.consumer.Topics[0], Partition: partition, Key: []byte(event.Subject), Value: value})
	}
	if err := f.client.ProduceSync(f.ctx, records...).FirstErr(); err != nil {
		t.Fatal(err)
	}
	return records[len(records)-1].Offset + 1
}

func (f *publicKafkaTest) waitCommits(t *testing.T, expected map[int32]int64) {
	t.Helper()
	poll := time.NewTicker(100 * time.Millisecond)
	defer poll.Stop()
	for {
		if offsets, err := f.admin.FetchOffsets(f.ctx, f.consumer.Name); err == nil {
			actual := make(map[int32]int64, len(expected))
			for partition := range expected {
				if offset, ok := offsets.Lookup(f.consumer.Topics[0], partition); ok && offset.Err == nil {
					actual[partition] = offset.At
				}
			}
			if maps.Equal(actual, expected) {
				t.Logf("Kafka %s committed next offsets %v", f.consumer.Topics[0], expected)
				return
			}
		}
		select {
		case <-f.ctx.Done():
			t.Fatalf("Kafka offsets %v were not committed: %v", expected, f.ctx.Err())
		case err := <-f.result:
			t.Fatalf("public Kafka consumer stopped before committing: %v", err)
		case <-poll.C:
		}
	}
}

func TestPublicProjectorSkipsPreReplayStartPrefix(t *testing.T) {
	dsn := os.Getenv("MIAOQIA_TEST_PG")
	if dsn == "" {
		t.Skip("MIAOQIA_TEST_PG must name local Postgres service")
	}
	database := publicProjectionDB(t, dsn)
	osStub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/_bulk" {
			_, _ = w.Write([]byte(`{"errors":false,"items":[]}`))
			return
		}
		_, _ = w.Write([]byte(`{"acknowledged":true}`))
	}))
	t.Cleanup(osStub.Close)
	index, err := NewPublicOpenSearch(osStub.URL, "test-"+randomPublicID(), osStub.Client())
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.Service(t.Context(), "search")
	published := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)

	makeEnvelope := func(factID string, version int64) outbox.Envelope {
		t.Helper()
		payload, err := json.Marshal(map[string]any{
			"info_domain": "INF-PROC", "fact_id": factID, "changed_fields": []string{"/title"},
			"rights_tags": []string{"synthetic"}, "snapshot_ref": ids.New("snp"), "revision_ref": ids.New("exr"),
			"object_type": "tendering.procurement_project", "fact_version": version, "schema_version": "1.0.0",
		})
		if err != nil {
			t.Fatal(err)
		}
		return outbox.Envelope{
			SpecVersion: "1.0", ID: ids.New("evt"), Source: "miaoqia/domain-intelligence",
			Subject: factID, Type: "domain.fact.upserted.v1",
			Time: published, Zone: reqctx.ZonePublic, DataContentType: "application/json", Data: payload,
		}
	}
	insertEventAndDelivery := func(factID string, version int64, topic string, partition int32, offset int64, outcome string, withDelivery bool) int64 {
		t.Helper()
		env := makeEnvelope(factID, version)
		var seq int64
		err := database.Tx(ctx, func(tx pgx.Tx) error {
			if err := tx.QueryRow(ctx, `INSERT INTO sea_public_event (event_id, envelope) VALUES ($1, $2) RETURNING seq`, env.ID, env).Scan(&seq); err != nil {
				return err
			}
			if !withDelivery {
				return nil
			}
			sha := bytes.Repeat([]byte{byte(seq & 0xff)}, 32)
			if outcome == "journaled" {
				_, err := tx.Exec(ctx, `INSERT INTO sea_public_delivery (topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq) VALUES ($1,$2,$3,$4,'journaled',$5)`,
					topic, partition, offset, sha, seq)
				return err
			}
			_, err := tx.Exec(ctx, `INSERT INTO sea_public_delivery (topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq) VALUES ($1,$2,$3,$4,$5,NULL)`,
				topic, partition, offset, sha, outcome)
			return err
		})
		if err != nil {
			t.Fatal(err)
		}
		return seq
	}

	// seq 1, 2: contiguous pre-ReplayStart events (offset 0,1 < start 2) -> skippable in one batch
	seq1 := insertEventAndDelivery(ids.New("pp"), 1, "public.domain", 0, 0, "journaled", true)
	seq2 := insertEventAndDelivery(ids.New("pp"), 1, "public.domain", 0, 1, "journaled", true)
	// seq 3: cross-boundary deduplicated event (has delivery offset 0<2 on p1 AND offset 3>=start 2 on p0) -> MUST NOT skip
	ppCross := ids.New("pp")
	seq3 := insertEventAndDelivery(ppCross, 1, "public.domain", 1, 0, "journaled", true)
	if err := database.Tx(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `INSERT INTO sea_public_delivery (topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq) VALUES ('public.domain',0,3,$1,'journaled',$2)`,
			bytes.Repeat([]byte{9}, 32), seq3)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	// seq 4: strictly pre-ReplayStart again (p1 offset 1 < start 5) -> skippable after seq 3
	seq4 := insertEventAndDelivery(ids.New("pp"), 1, "public.domain", 1, 1, "journaled", true)
	// seq 5: missing sea_public_delivery -> MUST NOT skip
	ppNoDelivery := ids.New("pp")
	seq5 := insertEventAndDelivery(ppNoDelivery, 1, "public.domain", 0, 99, "journaled", false)
	// seq 6: delivery in unknown partition 7 (absent from start) -> MUST NOT skip
	ppUnknownPart := ids.New("pp")
	seq6 := insertEventAndDelivery(ppUnknownPart, 1, "public.domain", 7, 0, "journaled", true)
	// seq 7: pre-ReplayStart, followed by seq 8 with continuation (pending_after != "") -> seq 8 MUST NOT skip
	seq7 := insertEventAndDelivery(ids.New("pp"), 1, "public.domain", 0, 1, "journaled", false) // no delivery -> wait, give delivery on p1 offset 2
	if err := database.Tx(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `INSERT INTO sea_public_delivery (topic, kafka_partition, kafka_offset, value_sha256, outcome, journal_seq) VALUES ('public.domain',1,2,$1,'journaled',$2)`,
			bytes.Repeat([]byte{7}, 32), seq7)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	ppCont := ids.New("pp")
	seq8 := insertEventAndDelivery(ppCont, 1, "public.domain", 1, 3, "journaled", true)

	var loadedSubjects []string
	// Custom wrapper to exercise continuation (pending_after != "") on seq8.
	contSource := &testContinuationProjectionSource{
		fn: func(_ context.Context, env outbox.Envelope, after string) (PublicMutationPage, error) {
			loadedSubjects = append(loadedSubjects, env.Subject+"@"+after)
			if env.Subject == ppCont && after == "" {
				return PublicMutationPage{NextAfter: "page1"}, nil
			}
			return PublicMutationPage{}, nil
		},
	}

	projector, err := NewPublicProjector(database, index, contSource)
	if err != nil {
		t.Fatal(err)
	}
	basis := PublicBuildBasis{
		SnapshotID: "snap-prefix-skip",
		AsOf:       published,
		ReplayStart: PublicOffsets{
			"public.evidence":    {0: 0},
			"public.domain":      {0: 2, 1: 5},
			"public.entity":      {0: 0},
			"public.acquisition": {0: 0},
		},
	}
	gen, err := projector.BeginBuild(ctx, basis)
	if err != nil {
		t.Fatal(err)
	}
	status, err := projector.BuildStatus(ctx, gen)
	if err != nil || status.AppliedSequence != 0 {
		t.Fatalf("BeginBuild must keep AppliedSequence == 0, got %+v err=%v", status, err)
	}
	if err := projector.LoadSnapshot(ctx, gen, basis.SnapshotID, nil, true); err != nil {
		t.Fatal(err)
	}

	// 1) One ApplyNext skips seq1..seq2 in one batch with 0 owner loads.
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("skip prefix 1..2: ok=%t err=%v", ok, err)
	}
	status, _ = projector.BuildStatus(ctx, gen)
	if status.AppliedSequence != seq2 || len(loadedSubjects) != 0 {
		t.Fatalf("expected AppliedSequence=%d and 0 loads, got %d loads=%v", seq2, status.AppliedSequence, loadedSubjects)
	}

	// 2) Next ApplyNext handles cross-boundary seq3 via owner load.
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("apply seq3: ok=%t err=%v", ok, err)
	}
	status, _ = projector.BuildStatus(ctx, gen)
	if status.AppliedSequence != seq3 || !slices.Equal(loadedSubjects, []string{ppCross + "@"}) {
		t.Fatalf("expected seq3 loaded, got seq=%d loads=%v", status.AppliedSequence, loadedSubjects)
	}

	// 3) Next ApplyNext skips seq4 with no additional load.
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("skip seq4: ok=%t err=%v", ok, err)
	}
	status, _ = projector.BuildStatus(ctx, gen)
	if status.AppliedSequence != seq4 || len(loadedSubjects) != 1 {
		t.Fatalf("expected seq4 skipped, got seq=%d loads=%v", status.AppliedSequence, loadedSubjects)
	}

	// 4) Next ApplyNext loads seq5 (missing delivery).
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("apply seq5: ok=%t err=%v", ok, err)
	}
	status, _ = projector.BuildStatus(ctx, gen)
	if status.AppliedSequence != seq5 || len(loadedSubjects) != 2 {
		t.Fatalf("expected seq5 loaded, got seq=%d loads=%v", status.AppliedSequence, loadedSubjects)
	}

	// 5) Next ApplyNext loads seq6 (unknown partition).
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("apply seq6: ok=%t err=%v", ok, err)
	}
	status, _ = projector.BuildStatus(ctx, gen)
	if status.AppliedSequence != seq6 || len(loadedSubjects) != 3 {
		t.Fatalf("expected seq6 loaded, got seq=%d loads=%v", status.AppliedSequence, loadedSubjects)
	}

	// 6) Verify pending_after != "" never skips even when seq > applied_seq has pre-ReplayStart delivery:
	// First skip seq7 naturally, then test seq8 after forcing a non-empty pending_after on seq7.
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("skip seq7: ok=%t err=%v", ok, err)
	}
	if err := database.Tx(ctx, func(tx pgx.Tx) error {
		_, err := tx.Exec(ctx, `UPDATE sea_public_generation SET applied_seq=$2, pending_after='resume_tok' WHERE name=$1`, gen, seq7)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	// seq8 is pre-ReplayStart (p1 offset 3 < 5), yet pending_after != "" forces LoadPublicMutationPage!
	if ok, err := projector.ApplyNext(ctx, gen); err != nil || !ok {
		t.Fatalf("apply seq8 with pending_after: ok=%t err=%v", ok, err)
	}
	if len(loadedSubjects) != 4 || loadedSubjects[3] != ppCont+"@resume_tok" {
		t.Fatalf("expected seq8 loaded with pending_after, got %v (seq8=%d)", loadedSubjects, seq8)
	}
	_ = seq1
	_ = ppNoDelivery
	_ = ppUnknownPart
}

type testContinuationProjectionSource struct {
	fn func(context.Context, outbox.Envelope, string) (PublicMutationPage, error)
}

func (s *testContinuationProjectionSource) LoadPublicMutationPage(ctx context.Context, env outbox.Envelope, after string) (PublicMutationPage, error) {
	return s.fn(ctx, env, after)
}

func TestCommit3BContinuedPublicEventAcceptsNoticesAndProjects(t *testing.T) {
	for _, tc := range []struct {
		name string
		env  outbox.Envelope
		want bool
	}{
		{
			name: "project_upserted",
			env:  outbox.Envelope{Type: "domain.fact.upserted.v1", Subject: "pp_01JAAAAAAAAAAAAAAAAAAAAA01"},
			want: true,
		},
		{
			name: "notice_upserted",
			env:  outbox.Envelope{Type: "domain.fact.upserted.v1", Subject: "ntc_01JAAAAAAAAAAAAAAAAAAAAA01"},
			want: true,
		},
		{
			name: "notice_retracted",
			env:  outbox.Envelope{Type: "domain.fact.retracted.v1", Subject: "ntc_01JAAAAAAAAAAAAAAAAAAAAA01"},
			want: true,
		},
		{
			name: "chunk_upserted",
			env:  outbox.Envelope{Type: "domain.fact.upserted.v1", Subject: "chk_01JAAAAAAAAAAAAAAAAAAAAA01"},
			want: false,
		},
		{
			name: "notice_other_event",
			env:  outbox.Envelope{Type: "domain.rights.changed.v1", Subject: "ntc_01JAAAAAAAAAAAAAAAAAAAAA01"},
			want: false,
		},
	} {
		if got := continuedPublicEvent(tc.env); got != tc.want {
			t.Fatalf("%s: continuedPublicEvent() = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestBeginBuildCoordinatesWithPublicProjectionAdvisoryLock(t *testing.T) {
	dsn := os.Getenv("MIAOQIA_TEST_PG")
	if dsn == "" {
		t.Skip("未设置 MIAOQIA_TEST_PG")
	}
	database := publicProjectionDB(t, dsn)
	osStub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"acknowledged":true}`))
	}))
	t.Cleanup(osStub.Close)
	index, err := NewPublicOpenSearch(osStub.URL, "test-"+randomPublicID(), osStub.Client())
	if err != nil {
		t.Fatal(err)
	}
	source := publicProjectionFunc(func(context.Context, outbox.Envelope) ([]PublicMutation, error) { return nil, nil })
	projector, err := NewPublicProjector(database, index, source)
	if err != nil {
		t.Fatal(err)
	}
	ctx := reqctx.Service(t.Context(), "search")
	basis := PublicBuildBasis{
		SnapshotID: "snap-lock-coord",
		AsOf:       time.Date(2026, 12, 17, 1, 0, 0, 0, time.UTC),
		ReplayStart: PublicOffsets{
			"public.evidence":    {0: 0},
			"public.domain":      {0: 1},
			"public.entity":      {0: 0},
			"public.acquisition": {0: 0},
		},
	}

	// Hold the shared sea_public advisory lock from a competing session (simulating mq-db-prune).
	conn, err := database.Pool.Acquire(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Release()
	if _, err := conn.Exec(ctx, `SELECT pg_advisory_lock(714423091892431::bigint)`); err != nil {
		t.Fatal(err)
	}
	locked := true
	defer func() {
		if locked {
			_, _ = conn.Exec(context.Background(), `SELECT pg_advisory_unlock(714423091892431::bigint)`)
		}
	}()

	blockedCtx, blockedCancel := context.WithTimeout(ctx, 250*time.Millisecond)
	defer blockedCancel()
	if _, err := projector.BeginBuild(blockedCtx, basis); err == nil {
		t.Fatal("expected BeginBuild to block while sea_public advisory lock 714423091892431 is held")
	}

	if _, err := conn.Exec(ctx, `SELECT pg_advisory_unlock(714423091892431::bigint)`); err != nil {
		t.Fatal(err)
	}
	locked = false

	gen, err := projector.BeginBuild(ctx, basis)
	if err != nil || gen == "" {
		t.Fatalf("expected BeginBuild to succeed once lock released, got gen=%q err=%v", gen, err)
	}
}
