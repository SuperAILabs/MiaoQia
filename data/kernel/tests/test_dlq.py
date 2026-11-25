"""Tests for `miaoqia.kernel.dlq` (`mq-dlq` CLI and library functions)."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from confluent_kafka import KafkaError

from miaoqia.kernel import dlq


def _valid_envelope(event_id: str = "evt_01JA8ZXXXXXXXXXXXXXXXXXXX1", event_type: str = "domain.fact.upserted.v1") -> bytes:
    return json.dumps({
        "specversion": "1.0",
        "id": event_id,
        "source": "miaoqia/domain-intelligence",
        "type": event_type,
        "subject": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1",
        "time": "2026-11-25T08:00:00Z",
        "datacontenttype": "application/json",
        "miaoqiazone": "public",
        "data": {"fact_id": "ntc_01JA8ZXXXXXXXXXXXXXXXXXXX1", "fact_version": 1},
    }).encode("utf-8")


def _fake_msg(
    *,
    topic: str = "dlq.entity-graph",
    partition: int = 0,
    offset: int = 0,
    value: bytes,
    key: bytes | None = b"ntc_1",
    headers: list[tuple[str, bytes | None]] | None = None,
    error: object = None,
) -> Mock:
    msg = Mock()
    msg.topic.return_value = topic
    msg.partition.return_value = partition
    msg.offset.return_value = offset
    msg.value.return_value = value
    msg.key.return_value = key
    msg.headers.return_value = headers
    msg.timestamp.return_value = (1, 1_764_000_000_000)
    msg.error.return_value = error
    return msg


def _fake_cluster(topics: dict[str, list[int]]) -> SimpleNamespace:
    return SimpleNamespace(
        topics={
            name: SimpleNamespace(partitions={p: SimpleNamespace(id=p) for p in parts}, error=None)
            for name, parts in topics.items()
        }
    )


def _eof_msg() -> Mock:
    err = Mock()
    err.code.return_value = KafkaError._PARTITION_EOF
    return _fake_msg(value=b"", error=err)


def test_list_dlq_topics_filters_and_sums_watermarks(monkeypatch):
    kc = Mock()
    kc.list_topics.return_value = _fake_cluster({
        "public.acquisition": [0, 1],
        "dlq.evidence": [0, 1],
        "dlq.entity-graph": [0],
    })
    watermarks = {
        ("dlq.evidence", 0): (0, 3),
        ("dlq.evidence", 1): (5, 7),
        ("dlq.entity-graph", 0): (2, 2),
    }
    kc.get_watermark_offsets.side_effect = lambda tp, timeout=10.0: watermarks[(tp.topic, tp.partition)]
    monkeypatch.setattr(dlq, "KafkaConsumer", lambda _cfg: kc)

    res = dlq.list_dlq_topics("127.0.0.1:9092")
    assert res == [
        {"topic": "dlq.entity-graph", "partitions": 1, "messages": 0},
        {"topic": "dlq.evidence", "partitions": 2, "messages": 5},
    ]
    kc.close.assert_called_once()


def test_inspect_dlq_classifies_and_filters(monkeypatch):
    msgs = [
        _fake_msg(
            offset=0,
            value=_valid_envelope("evt_01JA8ZXXXXXXXXXXXXXXXXXXX1"),
            headers=[
                ("traceparent", b"00-abc-def-01"),
                ("dlq_consumer", b"entity-graph.procurement-mentions"),
                ("dlq_source_topic", b"public.domain"),
                ("dlq_error", b"OperationalError: index row size 3400 exceeds btree maximum\nDETAIL: long org"),
            ],
        ),
        _fake_msg(
            offset=1,
            value=b"not-valid-json",
            headers=[
                ("dlq_consumer", b"entity-graph.procurement-mentions"),
                ("dlq_source_topic", b"public.domain"),
                ("dlq_error", b"JSONDecodeError: bad payload"),
            ],
        ),
        _eof_msg(),
    ]
    kc = Mock()
    kc.list_topics.return_value = _fake_cluster({"dlq.entity-graph": [0]})
    kc.get_watermark_offsets.return_value = (0, 2)
    kc.poll.side_effect = list(msgs)
    monkeypatch.setattr(dlq, "KafkaConsumer", lambda _cfg: kc)

    report = dlq.inspect_dlq("127.0.0.1:9092", "dlq.entity-graph", samples=5)
    assert report["total_messages"] == 2
    assert report["matched_messages"] == 2
    assert report["invalid_envelopes"] == 1
    assert report["by_source_topic"] == {"public.domain": 2}
    assert report["by_event_type"] == {"domain.fact.upserted.v1": 1, "<unknown>": 1}
    assert len(report["samples"]) == 2
    assert report["samples"][0]["envelope_valid"] is True
    assert report["samples"][1]["envelope_valid"] is False

    # Filter by error_contains only matches the btree error record.
    kc.poll.side_effect = list(msgs)
    filtered = dlq.inspect_dlq(
        "127.0.0.1:9092",
        "dlq.entity-graph",
        flt=dlq.DLQFilter(error_contains="btree"),
    )
    assert filtered["matched_messages"] == 1
    assert filtered["samples"][0]["event_id"] == "evt_01JA8ZXXXXXXXXXXXXXXXXXXX1"


def test_replay_dlq_dry_run_and_execute(monkeypatch):
    valid_bytes = _valid_envelope("evt_01JA8ZXXXXXXXXXXXXXXXXXXX2")
    raw_msgs = [
        _fake_msg(
            offset=10,
            key=b"ntc_2",
            value=valid_bytes,
            headers=[
                ("custom_hdr", b"keep-me"),
                ("dlq_consumer", b"entity-graph.procurement-mentions"),
                ("dlq_source_topic", b"public.domain"),
                ("dlq_error", b"transient db error"),
            ],
        ),
        _fake_msg(
            offset=11,
            key=b"bad_1",
            value=b"corrupt",
            headers=[
                ("dlq_consumer", b"entity-graph.procurement-mentions"),
                ("dlq_source_topic", b"public.domain"),
                ("dlq_error", b"bad json"),
            ],
        ),
        _fake_msg(
            offset=12,
            key=b"notarget",
            value=valid_bytes,
            headers=[("dlq_error", b"missing source topic")],
        ),
        _eof_msg(),
    ]

    kc = Mock()
    kc.list_topics.return_value = _fake_cluster({"dlq.entity-graph": [0]})
    kc.get_watermark_offsets.return_value = (10, 13)
    kc.poll.side_effect = list(raw_msgs)

    produced: list[dict] = []

    class FakeProducer:
        def __init__(self, _cfg):
            self._callbacks = []

        def produce(self, topic, *, value, key, headers, on_delivery):
            produced.append({"topic": topic, "value": value, "key": key, "headers": headers})
            self._callbacks.append(on_delivery)

        def flush(self, _timeout):
            while self._callbacks:
                cb = self._callbacks.pop(0)
                cb(None, None)
            return 0

    monkeypatch.setattr(dlq, "KafkaConsumer", lambda _cfg: kc)
    monkeypatch.setattr(dlq, "Producer", FakeProducer)

    # 1. Default dry-run produces nothing.
    dry = dlq.replay_dlq("127.0.0.1:9092", "dlq.entity-graph", execute=False)
    assert dry["dry_run"] is True
    assert dry["planned"] == 1
    assert dry["replayed"] == 0
    assert dry["skipped_invalid"] == 1
    assert dry["skipped_no_target"] == 1
    assert produced == []

    # 2. Execute replays only valid event and strips dlq_* headers while preserving custom headers.
    kc.poll.side_effect = list(raw_msgs)
    live = dlq.replay_dlq("127.0.0.1:9092", "dlq.entity-graph", execute=True)
    assert live["dry_run"] is False
    assert live["replayed"] == 1
    assert live["skipped_invalid"] == 1
    assert live["skipped_no_target"] == 1
    assert live["failed"] == 0
    assert len(produced) == 1
    assert produced[0]["topic"] == "public.domain"
    assert produced[0]["key"] == b"ntc_2"
    assert produced[0]["value"] == valid_bytes
    assert produced[0]["headers"] == [("custom_hdr", b"keep-me")]


def test_dlq_cli_safety_guards(monkeypatch, capsys):
    # Rejects non-dlq source topic.
    assert dlq.main(["--brokers", "127.0.0.1:9092", "inspect", "--topic", "public.domain"]) == 1
    assert "must be a DLQ topic" in capsys.readouterr().err

    # Rejects dlq.* as target-topic.
    assert dlq.main([
        "--brokers", "127.0.0.1:9092", "replay",
        "--topic", "dlq.evidence", "--target-topic", "dlq.other",
    ]) == 1
    assert "must be a non-DLQ topic" in capsys.readouterr().err

    # Missing brokers returns exit code 2.
    monkeypatch.delenv("MIAOQIA_KAFKA_BROKERS", raising=False)
    assert dlq.main(["topics"]) == 2

    # Invalid timeout (<= 0 or NaN) rejected by CLI argparse (SystemExit 2) and library.
    for bad_timeout in ("0", "-1", "nan", "301"):
        with pytest.raises(SystemExit) as exc_info:
            dlq.main(["--brokers", "127.0.0.1:9092", "--timeout", bad_timeout, "topics"])
        assert exc_info.value.code == 2

    # Invalid DLQFilter bounds rejected.
    with pytest.raises(ValueError, match="since_offset"):
        dlq.DLQFilter(since_offset=10, until_offset=5)
    with pytest.raises(ValueError, match="partition"):
        dlq.DLQFilter(partition=-1)


def test_replay_strips_go_dlq_headers_rejects_cross_zone_and_reports_delivery_failure(monkeypatch, capsys):
    valid_bytes = _valid_envelope("evt_01JA8ZXXXXXXXXXXXXXXXXXXX3")
    raw_msgs = [
        _fake_msg(
            offset=0,
            key=b"ntc_3",
            value=valid_bytes,
            headers=[
                ("traceparent", b"00-aaa-bbb-01"),
                ("dlq_consumer", b"search.projection.public.domain"),
                ("dlq_source_topic", b"public.domain"),
                ("dlq_source_partition", b"0"),
                ("dlq_source_offset", b"42"),
                ("dlq_error", b"transient error"),
            ],
        ),
        _eof_msg(),
    ]
    kc = Mock()
    kc.list_topics.return_value = _fake_cluster({"dlq.search": [0]})
    kc.get_watermark_offsets.return_value = (0, 1)

    # 1. Cross-zone target mismatch (public envelope -> cell-c1.domain) must be skipped as invalid.
    kc.poll.side_effect = list(raw_msgs)
    monkeypatch.setattr(dlq, "KafkaConsumer", lambda _cfg: kc)
    cross = dlq.replay_dlq(
        "127.0.0.1:9092", "dlq.search", target_topic="cell-c1.domain", execute=False,
    )
    assert cross["skipped_invalid"] == 1
    assert cross["planned"] == 0

    # 2. Execute strips ALL dlq_* headers (including Go's dlq_source_partition & dlq_source_offset).
    produced: list[dict] = []

    class OkProducer:
        def __init__(self, _cfg):
            self._cbs = []

        def produce(self, topic, *, value, key, headers, on_delivery):
            produced.append({"topic": topic, "headers": headers})
            self._cbs.append(on_delivery)

        def flush(self, _timeout):
            while self._cbs:
                self._cbs.pop(0)(None, None)
            return 0

    kc.poll.side_effect = list(raw_msgs)
    monkeypatch.setattr(dlq, "Producer", OkProducer)
    ok = dlq.replay_dlq("127.0.0.1:9092", "dlq.search", execute=True)
    assert ok["replayed"] == 1
    assert produced[0]["headers"] == [("traceparent", b"00-aaa-bbb-01")]

    # 3. Delivery failure sets failed == 1 and CLI returns exit code 1.
    class FailingProducer:
        def __init__(self, _cfg):
            self._cbs = []

        def produce(self, topic, *, value, key, headers, on_delivery):
            self._cbs.append(on_delivery)

        def flush(self, _timeout):
            while self._cbs:
                self._cbs.pop(0)("broker rejected", None)
            return 0

    kc.poll.side_effect = list(raw_msgs)
    monkeypatch.setattr(dlq, "Producer", FailingProducer)
    rc = dlq.main(["--brokers", "127.0.0.1:9092", "replay", "--topic", "dlq.search", "--execute"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] == 1
    assert out["replayed"] == 0


def test_read_dlq_survives_many_none_polls_and_raises_on_real_timeout(monkeypatch):
    valid_bytes = _valid_envelope("evt_01JA8ZXXXXXXXXXXXXXXXXXXX4")
    msg = _fake_msg(
        offset=0,
        value=valid_bytes,
        headers=[("dlq_source_topic", b"public.domain"), ("dlq_error", b"err")],
    )
    kc = Mock()
    kc.list_topics.return_value = _fake_cluster({"dlq.evidence": [0]})
    kc.get_watermark_offsets.return_value = (0, 1)
    # 6 transient None polls followed by the message must succeed (no premature 1s cutoff).
    kc.poll.side_effect = [None, None, None, None, None, None, msg]
    monkeypatch.setattr(dlq, "KafkaConsumer", lambda _cfg: kc)

    records, meta = dlq.read_dlq_records("127.0.0.1:9092", "dlq.evidence", timeout=2.0)
    assert len(records) == 1
    assert meta["matched_messages"] == 1

    # Endless None polls must raise TimeoutError when deadline expires (never silently truncate).
    kc.poll.side_effect = lambda _t: None
    with pytest.raises(TimeoutError, match="timed out reading dlq.evidence"):
        dlq.read_dlq_records("127.0.0.1:9092", "dlq.evidence", timeout=0.05)
