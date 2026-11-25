"""Dead-Letter Queue (DLQ) inspection and safe replay utility (`mq-dlq`).

Operates non-destructively on `dlq.<subsystem>` topics produced by `miaoqia.kernel.consumer`:
  - `mq-dlq topics`  : list all `dlq.*` topics with partition and message counts.
  - `mq-dlq inspect` : classify dead-lettered messages by error/type/source/consumer and show samples.
  - `mq-dlq replay`  : dry-run by default; with `--execute`, validate CloudEvents envelope & target
                       topic, strip stale `dlq_*` headers, and republish synchronously to Kafka
                       (`kernel_inbox` on downstream consumers guarantees idempotent processing).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any

from confluent_kafka import Consumer as KafkaConsumer
from confluent_kafka import KafkaError, Message, Producer, TopicPartition

from . import kafka, outbox

DLQ_HEADER_PREFIX = "dlq_"
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 300.0


def _validate_timeout(timeout: float) -> float:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not (0 < timeout <= MAX_TIMEOUT_SECONDS):
        raise ValueError(f"timeout must be finite and in (0, {MAX_TIMEOUT_SECONDS}], got {timeout!r}")
    return float(timeout)


@dataclass(frozen=True)
class DLQFilter:
    error_contains: str | None = None
    event_type: str | None = None
    event_id: str | None = None
    partition: int | None = None
    since_offset: int | None = None
    until_offset: int | None = None

    def __post_init__(self) -> None:
        if self.partition is not None and (type(self.partition) is not int or self.partition < 0):
            raise ValueError(f"partition must be a non-negative integer, got {self.partition!r}")
        if self.since_offset is not None and (type(self.since_offset) is not int or self.since_offset < 0):
            raise ValueError(f"since_offset must be a non-negative integer, got {self.since_offset!r}")
        if self.until_offset is not None and (type(self.until_offset) is not int or self.until_offset < 0):
            raise ValueError(f"until_offset must be a non-negative integer, got {self.until_offset!r}")
        if (
            self.since_offset is not None
            and self.until_offset is not None
            and self.since_offset > self.until_offset
        ):
            raise ValueError("since_offset must be <= until_offset")


@dataclass(frozen=True)
class DLQRecord:
    topic: str
    partition: int
    offset: int
    timestamp_ms: int | None
    key: bytes | None
    raw_value: bytes
    headers: tuple[tuple[str, bytes | None], ...]
    dlq_consumer: str
    dlq_source_topic: str
    dlq_error: str
    event_id: str | None
    event_type: str | None
    subject: str | None
    envelope: dict[str, Any] | None
    envelope_valid: bool
    envelope_error: str | None

    def matches(self, flt: DLQFilter) -> bool:
        if flt.partition is not None and self.partition != flt.partition:
            return False
        if flt.since_offset is not None and self.offset < flt.since_offset:
            return False
        if flt.until_offset is not None and self.offset > flt.until_offset:
            return False
        if flt.error_contains and flt.error_contains.lower() not in self.dlq_error.lower():
            return False
        if flt.event_type and self.event_type != flt.event_type:
            return False
        if flt.event_id and self.event_id != flt.event_id:
            return False
        return True

    def summary_dict(self) -> dict[str, Any]:
        return {
            "partition": self.partition,
            "offset": self.offset,
            "timestamp_ms": self.timestamp_ms,
            "key": self.key.decode("utf-8", errors="replace") if isinstance(self.key, bytes) else None,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "subject": self.subject,
            "source_topic": self.dlq_source_topic or None,
            "consumer": self.dlq_consumer or None,
            "error": self.dlq_error or None,
            "envelope_valid": self.envelope_valid,
            "envelope_error": self.envelope_error,
        }


def _decode_header(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return ""


def _normalize_error_key(error: str) -> str:
    first_line = (error or "unknown").strip().splitlines()[0].strip() if error else "unknown"
    return first_line[:120] or "unknown"


def parse_dlq_message(msg: Message) -> DLQRecord:
    raw_headers = tuple((str(k), v) for k, v in (msg.headers() or []))
    header_map: dict[str, str] = {}
    for k, v in raw_headers:
        header_map[k] = _decode_header(v)

    dlq_consumer = header_map.get("dlq_consumer", "")
    dlq_source_topic = header_map.get("dlq_source_topic", "")
    dlq_error = header_map.get("dlq_error", "")

    raw_val = msg.value()
    raw_bytes = raw_val if isinstance(raw_val, bytes) else (raw_val.encode("utf-8") if isinstance(raw_val, str) else b"")
    envelope: dict[str, Any] | None = None
    event_id: str | None = None
    event_type: str | None = None
    subject: str | None = None
    envelope_valid = False
    envelope_error: str | None = None

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            envelope = parsed
            eid = parsed.get("id")
            etype = parsed.get("type")
            subj = parsed.get("subject")
            event_id = eid if isinstance(eid, str) else None
            event_type = etype if isinstance(etype, str) else None
            subject = subj if isinstance(subj, str) else None
            if dlq_source_topic:
                outbox.check_topic(dlq_source_topic, parsed)
            else:
                outbox.validate(parsed)
            envelope_valid = True
        else:
            envelope_error = "json_not_object"
    except Exception as exc:  # noqa: BLE001
        envelope_error = f"{type(exc).__name__}: {exc}"[:200]

    ts = msg.timestamp()
    ts_ms = int(ts[1]) if isinstance(ts, tuple) and len(ts) >= 2 and ts[0] != 0 else None
    key_raw = msg.key()
    key_bytes = key_raw if isinstance(key_raw, bytes) else (key_raw.encode("utf-8") if isinstance(key_raw, str) else None)

    return DLQRecord(
        topic=str(msg.topic()),
        partition=int(msg.partition()),
        offset=int(msg.offset()),
        timestamp_ms=ts_ms,
        key=key_bytes,
        raw_value=raw_bytes,
        headers=raw_headers,
        dlq_consumer=dlq_consumer,
        dlq_source_topic=dlq_source_topic,
        dlq_error=dlq_error,
        event_id=event_id,
        event_type=event_type,
        subject=subject,
        envelope=envelope,
        envelope_valid=envelope_valid,
        envelope_error=envelope_error,
    )


def _open_readonly_consumer(brokers: str) -> KafkaConsumer:
    connection = kafka.connection_config(brokers)
    return kafka.open_client(
        KafkaConsumer,
        {
            **connection,
            "group.id": f"miaoqia.dlq-cli.{uuid.uuid4().hex[:16]}",
            "enable.auto.commit": False,
            "enable.partition.eof": True,
        },
    )


def _require_dlq_topic(topic: str) -> None:
    if not isinstance(topic, str) or not topic.startswith("dlq.") or len(topic) <= 4:
        raise ValueError(f"topic must be a DLQ topic starting with 'dlq.': {topic!r}")


def list_dlq_topics(brokers: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """List all `dlq.*` topics on the Kafka cluster with partition and watermark counts."""
    timeout = _validate_timeout(timeout)
    kc = _open_readonly_consumer(brokers)
    try:
        cluster = kc.list_topics(timeout=timeout)
        results: list[dict[str, Any]] = []
        for topic_name in sorted(cluster.topics):
            if not topic_name.startswith("dlq."):
                continue
            meta = cluster.topics[topic_name]
            if getattr(meta, "error", None) is not None:
                continue
            total = 0
            part_ids = sorted(meta.partitions)
            for p in part_ids:
                low, high = kc.get_watermark_offsets(TopicPartition(topic_name, p), timeout=timeout)
                if high > low:
                    total += int(high - low)
            results.append({
                "topic": topic_name,
                "partitions": len(part_ids),
                "messages": total,
            })
        return results
    finally:
        kc.close()


def read_dlq_records(
    brokers: str,
    topic: str,
    *,
    flt: DLQFilter | None = None,
    limit: int = 500,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[list[DLQRecord], dict[str, Any]]:
    """Non-destructively read messages from a DLQ topic bounded by high watermarks."""
    _require_dlq_topic(topic)
    timeout = _validate_timeout(timeout)
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be >= 1")
    active_filter = flt or DLQFilter()

    kc = _open_readonly_consumer(brokers)
    matched: list[DLQRecord] = []
    total_messages = 0
    scanned_messages = 0
    partitions_count = 0
    try:
        cluster = kc.list_topics(topic=topic, timeout=timeout)
        meta = cluster.topics.get(topic)
        if meta is None or getattr(meta, "error", None) is not None:
            raise LookupError(f"DLQ topic not found: {topic}")

        part_ids = sorted(meta.partitions)
        partitions_count = len(part_ids)
        for p in part_ids:
            if active_filter.partition is not None and p != active_filter.partition:
                continue
            low, high = kc.get_watermark_offsets(TopicPartition(topic, p), timeout=timeout)
            if high > low:
                total_messages += int(high - low)
            start = max(low, active_filter.since_offset) if active_filter.since_offset is not None else low
            end = min(high, active_filter.until_offset + 1) if active_filter.until_offset is not None else high
            if start >= end or len(matched) >= limit:
                continue

            kc.assign([TopicPartition(topic, p, start)])
            deadline = time.monotonic() + timeout
            completed_partition = False
            while len(matched) < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                msg = kc.poll(min(0.25, remaining))
                if msg is None:
                    continue
                err = msg.error()
                if err is not None:
                    if err.code() == KafkaError._PARTITION_EOF:
                        completed_partition = True
                        break
                    raise RuntimeError(f"Kafka poll error on {topic}[{p}]: {err}")
                off = int(msg.offset())
                if off >= end:
                    completed_partition = True
                    break
                scanned_messages += 1
                rec = parse_dlq_message(msg)
                if rec.matches(active_filter):
                    matched.append(rec)
                if off + 1 >= end:
                    completed_partition = True
                    break
            if not completed_partition and len(matched) < limit:
                raise TimeoutError(
                    f"timed out reading {topic}[{p}] after {timeout:.2f}s (expected offsets [{start}, {end}))"
                )
    finally:
        kc.close()

    return matched, {
        "topic": topic,
        "partitions": partitions_count,
        "total_messages": total_messages,
        "scanned_messages": scanned_messages,
        "matched_messages": len(matched),
    }


def inspect_dlq(
    brokers: str,
    topic: str,
    *,
    flt: DLQFilter | None = None,
    limit: int = 500,
    samples: int = 5,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Summarize DLQ messages grouped by error, event_type, source_topic, and consumer."""
    records, meta = read_dlq_records(brokers, topic, flt=flt, limit=limit, timeout=timeout)
    by_error: Counter[str] = Counter()
    by_event_type: Counter[str] = Counter()
    by_source_topic: Counter[str] = Counter()
    by_consumer: Counter[str] = Counter()
    invalid_envelopes = 0

    for rec in records:
        by_error[_normalize_error_key(rec.dlq_error)] += 1
        by_event_type[rec.event_type or "<unknown>"] += 1
        by_source_topic[rec.dlq_source_topic or "<unknown>"] += 1
        by_consumer[rec.dlq_consumer or "<unknown>"] += 1
        if not rec.envelope_valid:
            invalid_envelopes += 1

    sample_count = max(0, int(samples))
    return {
        **meta,
        "invalid_envelopes": invalid_envelopes,
        "by_error": dict(by_error.most_common(25)),
        "by_event_type": dict(by_event_type.most_common(25)),
        "by_source_topic": dict(by_source_topic.most_common(25)),
        "by_consumer": dict(by_consumer.most_common(25)),
        "samples": [rec.summary_dict() for rec in records[:sample_count]],
    }


def _strip_dlq_headers(headers: tuple[tuple[str, bytes | None], ...]) -> list[tuple[str, bytes | None]]:
    return [(k, v) for k, v in headers if not k.startswith(DLQ_HEADER_PREFIX)]


def _deliver_sync(
    prod: Producer,
    *,
    target_topic: str,
    value: bytes,
    key: bytes | None,
    headers: list[tuple[str, bytes | None]],
    timeout: float,
) -> None:
    delivered = False
    delivery_error = None

    def on_delivery(err, _msg) -> None:
        nonlocal delivered, delivery_error
        delivered, delivery_error = True, err

    prod.produce(target_topic, value=value, key=key, headers=headers or None, on_delivery=on_delivery)
    pending = prod.flush(timeout)
    if pending or not delivered:
        raise TimeoutError(f"replay delivery timed out topic={target_topic}")
    if delivery_error is not None:
        raise RuntimeError(f"replay delivery failed topic={target_topic}: {delivery_error}")


def replay_dlq(
    brokers: str,
    topic: str,
    *,
    target_topic: str | None = None,
    flt: DLQFilter | None = None,
    limit: int = 100,
    execute: bool = False,
    allow_invalid_envelope: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Safely replay matching DLQ messages back to their source topic (dry-run by default)."""
    _require_dlq_topic(topic)
    if target_topic is not None and (not target_topic.strip() or target_topic.startswith("dlq.")):
        raise ValueError(f"target_topic must be a non-DLQ topic: {target_topic!r}")

    records, meta = read_dlq_records(brokers, topic, flt=flt, limit=limit, timeout=timeout)
    replayed = 0
    skipped_no_target = 0
    skipped_invalid = 0
    failed = 0
    items: list[dict[str, Any]] = []

    prod: Producer | None = None
    if execute:
        connection = kafka.connection_config(brokers)
        prod = kafka.open_client(Producer, {**connection, "enable.idempotence": True})

    try:
        for rec in records:
            dest = (target_topic.strip() if target_topic else rec.dlq_source_topic).strip()
            if not dest or dest.startswith("dlq."):
                skipped_no_target += 1
                items.append({
                    "partition": rec.partition,
                    "offset": rec.offset,
                    "event_id": rec.event_id,
                    "status": "skipped_no_target",
                })
                continue

            if not allow_invalid_envelope:
                if rec.envelope is None:
                    skipped_invalid += 1
                    items.append({
                        "partition": rec.partition,
                        "offset": rec.offset,
                        "event_id": rec.event_id,
                        "target_topic": dest,
                        "status": "skipped_invalid",
                        "reason": rec.envelope_error or "invalid_json",
                    })
                    continue
                try:
                    outbox.check_topic(dest, rec.envelope)
                except Exception as exc:  # noqa: BLE001
                    skipped_invalid += 1
                    items.append({
                        "partition": rec.partition,
                        "offset": rec.offset,
                        "event_id": rec.event_id,
                        "target_topic": dest,
                        "status": "skipped_invalid",
                        "reason": str(exc)[:200],
                    })
                    continue

            clean_headers = _strip_dlq_headers(rec.headers)
            if not execute:
                items.append({
                    "partition": rec.partition,
                    "offset": rec.offset,
                    "event_id": rec.event_id,
                    "event_type": rec.event_type,
                    "target_topic": dest,
                    "status": "planned",
                })
                continue

            assert prod is not None
            try:
                _deliver_sync(
                    prod,
                    target_topic=dest,
                    value=rec.raw_value,
                    key=rec.key,
                    headers=clean_headers,
                    timeout=timeout,
                )
                replayed += 1
                items.append({
                    "partition": rec.partition,
                    "offset": rec.offset,
                    "event_id": rec.event_id,
                    "event_type": rec.event_type,
                    "target_topic": dest,
                    "status": "replayed",
                })
            except Exception as exc:  # noqa: BLE001
                failed += 1
                items.append({
                    "partition": rec.partition,
                    "offset": rec.offset,
                    "event_id": rec.event_id,
                    "target_topic": dest,
                    "status": "failed",
                    "error": str(exc)[:200],
                })
    finally:
        if prod is not None:
            prod.flush(timeout)

    return {
        **meta,
        "dry_run": not execute,
        "replayed": replayed,
        "planned": sum(1 for it in items if it["status"] == "planned"),
        "skipped_no_target": skipped_no_target,
        "skipped_invalid": skipped_invalid,
        "failed": failed,
        "events": items,
    }


def _add_filter_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--error-contains", help="Case-insensitive substring filter on dlq_error header")
    ap.add_argument("--event-type", help="Exact CloudEvents type filter")
    ap.add_argument("--event-id", help="Exact CloudEvents id filter")
    ap.add_argument("--partition", type=int, help="Restrict scan to a single partition index")
    ap.add_argument("--since-offset", type=int, help="Start reading at this inclusive offset")
    ap.add_argument("--until-offset", type=int, help="Stop reading after this inclusive offset")


def _build_filter(args: argparse.Namespace) -> DLQFilter:
    return DLQFilter(
        error_contains=args.error_contains,
        event_type=args.event_type,
        event_id=args.event_id,
        partition=args.partition,
        since_offset=args.since_offset,
        until_offset=args.until_offset,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-dlq", description="Inspect and safely replay MiaoQia Kafka DLQ topics.")
    ap.add_argument("--brokers", default=os.environ.get("MIAOQIA_KAFKA_BROKERS", ""),
                    help="Kafka bootstrap servers (default: MIAOQIA_KAFKA_BROKERS)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                    help=f"Kafka metadata/poll/flush timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("topics", help="List all dlq.* topics with partition and message counts")

    p_inspect = sub.add_parser("inspect", help="Classify and sample messages in a dlq.* topic")
    p_inspect.add_argument("--topic", required=True, help="DLQ topic name (must start with dlq.)")
    p_inspect.add_argument("--limit", type=int, default=500, help="Max matched messages to aggregate (1..5000)")
    p_inspect.add_argument("--samples", type=int, default=5, help="Max sample entries to include (0..50)")
    _add_filter_args(p_inspect)

    p_replay = sub.add_parser("replay", help="Replay matching DLQ messages to their source topic (dry-run by default)")
    p_replay.add_argument("--topic", required=True, help="DLQ topic name (must start with dlq.)")
    p_replay.add_argument("--target-topic", help="Optional override target topic (must not start with dlq.)")
    p_replay.add_argument("--limit", type=int, default=100, help="Max matched messages to replay (1..1000)")
    p_replay.add_argument("--execute", action="store_true",
                          help="Actually publish messages back to Kafka (without this flag, runs in dry-run mode)")
    p_replay.add_argument("--allow-invalid-envelope", action="store_true",
                          help="Allow replaying messages whose CloudEvents envelope fails validation")
    _add_filter_args(p_replay)

    args = ap.parse_args(argv)
    try:
        _validate_timeout(args.timeout)
    except ValueError as exc:
        ap.error(str(exc))
    brokers = (args.brokers or "").strip()
    if not brokers:
        print("未配置 --brokers 或 MIAOQIA_KAFKA_BROKERS", file=sys.stderr)
        return 2

    try:
        if args.command == "topics":
            out = {"topics": list_dlq_topics(brokers, timeout=args.timeout)}
        elif args.command == "inspect":
            if not 1 <= args.limit <= 5000:
                ap.error("--limit for inspect must be between 1 and 5000")
            if not 0 <= args.samples <= 50:
                ap.error("--samples must be between 0 and 50")
            out = inspect_dlq(
                brokers,
                args.topic,
                flt=_build_filter(args),
                limit=args.limit,
                samples=args.samples,
                timeout=args.timeout,
            )
        else:
            if not 1 <= args.limit <= 1000:
                ap.error("--limit for replay must be between 1 and 1000")
            out = replay_dlq(
                brokers,
                args.topic,
                target_topic=args.target_topic,
                flt=_build_filter(args),
                limit=args.limit,
                execute=args.execute,
                allow_invalid_envelope=args.allow_invalid_envelope,
                timeout=args.timeout,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-dlq failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if out.get("failed", 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
