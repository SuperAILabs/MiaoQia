"""Cleaning Engine v3 layered overlay composer (`Tier-A > Tier-B > Tier-C`) and head persistence.

Domain-agnostic: zero pack business imports, zero regexes, and ZERO LLM HTTP calls inside
open PostgreSQL transactions.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, text

from miaoqia.kernel import ids, outbox, payloads
from miaoqia.sdk import Document
from miaoqia.sdk.validation import evidence_links

from ..api import EXTRACTION_REVISED, NAME
from ..extensions import packs as evd_packs
from ..extensions.packs import PackEnrichmentCleanerPort, StructuredLLMProposerPort


@dataclass
class ComposedNoticeResult:
    """Result of composing deterministic rule facts with verified Tier-B model overlays."""

    composed_fact: dict[str, Any]
    evidence: dict[str, dict[str, Any]]
    applied_fields: list[str] = field(default_factory=list)
    blocked_tier_a_fields: list[str] = field(default_factory=list)
    validation_errors: list[dict[str, Any]] = field(default_factory=list)
    fell_back_to_rule: bool = False


def _collect_ev_refs_from_obj(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in ("evidence_ref", "ev_ref") and isinstance(v, str) and v.startswith("ev_"):
                found.add(v)
            else:
                found.update(_collect_ev_refs_from_obj(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.update(_collect_ev_refs_from_obj(item))
    return found


def _prune_evidence(fact: dict[str, Any], evidence_pool: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    referenced = {ref for _, ref in evidence_links([fact])} | _collect_ev_refs_from_obj(fact)
    return {ev_id: dict(rec) for ev_id, rec in evidence_pool.items() if ev_id in referenced}


def compose(
    doc: Document,
    rule_fact: Mapping[str, Any],
    overlay_facts_list: Sequence[Mapping[str, Any]],
    *,
    cleaner_port: PackEnrichmentCleanerPort,
    rule_evidence: Mapping[str, dict[str, Any]] | None = None,
    overlay_evidence: Mapping[str, dict[str, Any]] | None = None,
) -> ComposedNoticeResult:
    """Compose `rule_fact` with verified overlays enforcing `Tier-A > Tier-B > Tier-C`.

    - Tier-A (`rule_authoritative`) fields are never overwritten by model overlays
      (domain-specific safety exclusions are delegated to ``cleaner_port.apply_overlay``).
    - Tier-C (`rule_heuristic` or missing) fields are upgraded by verified Tier-B overlays.
    - Unreferenced `ev_*` entries are pruned so zero orphan refs ever leave compose().
    """
    composed = copy.deepcopy(dict(rule_fact))
    pool: dict[str, dict[str, Any]] = {}
    if rule_evidence:
        pool.update({k: dict(v) for k, v in rule_evidence.items()})
    if overlay_evidence:
        pool.update({k: dict(v) for k, v in overlay_evidence.items()})

    applied: list[str] = []
    blocked_tier_a: list[str] = []

    for ov in overlay_facts_list:
        if not isinstance(ov, Mapping):
            continue
        ov_applied, ov_blocked = cleaner_port.apply_overlay(composed, ov)
        applied.extend(ov_applied)
        blocked_tier_a.extend(ov_blocked)

    pruned_ev = _prune_evidence(composed, pool)
    errors = list(cleaner_port.semantic_validator(doc, [composed], pruned_ev) or ())
    if errors:
        fallback_fact = copy.deepcopy(dict(rule_fact))
        fallback_ev = _prune_evidence(fallback_fact, rule_evidence or {})
        return ComposedNoticeResult(
            composed_fact=fallback_fact,
            evidence=fallback_ev,
            applied_fields=[],
            blocked_tier_a_fields=blocked_tier_a,
            validation_errors=errors,
            fell_back_to_rule=True,
        )
    return ComposedNoticeResult(
        composed_fact=composed,
        evidence=pruned_ev,
        applied_fields=applied,
        blocked_tier_a_fields=blocked_tier_a,
        validation_errors=[],
        fell_back_to_rule=False,
    )


def _insert_evidence_refs(
    conn: Connection,
    snapshot_id: str,
    pipeline_version: str,
    evidence_records: Mapping[str, dict[str, Any]],
) -> None:
    for ev_id, rec in sorted(evidence_records.items()):
        pver = str(rec.get("pipeline_version") or pipeline_version)
        loc_json = json.dumps(rec.get("locator") or {}, sort_keys=True, ensure_ascii=False)
        qhash = str(rec.get("quote_hash") or "")
        stored = conn.execute(
            text("""
                INSERT INTO public.evd_evidence_refs (id, snapshot_id, pipeline_version, locator, quote_hash)
                VALUES (:id, :sid, :pver, CAST(:loc AS jsonb), :qh)
                ON CONFLICT (id) DO NOTHING RETURNING id
            """),
            {
                "id": ev_id,
                "sid": snapshot_id,
                "pver": pver,
                "loc": loc_json,
                "qh": qhash,
            },
        ).first()
        if stored is None:
            same = conn.execute(
                text("""
                    SELECT snapshot_id = :sid AND pipeline_version = :pver
                           AND locator = CAST(:loc AS jsonb) AND quote_hash = :qh
                    FROM public.evd_evidence_refs WHERE id = :id
                """),
                {
                    "id": ev_id,
                    "sid": snapshot_id,
                    "pver": pver,
                    "loc": loc_json,
                    "qh": qhash,
                },
            ).scalar_one()
            if not same:
                raise ValueError(f"证据引用冲突：{ev_id}")


def persist_enrichment_overlay(
    conn: Connection,
    *,
    snapshot_id: str,
    pipeline_version: str,
    base_rule_revision_id: str,
    pack_id: str,
    micro_schema_kind: str,
    prompt_ver: str,
    model: str,
    reasoning_effort: str,
    overlay_facts: Mapping[str, Any],
    evidence_records: Mapping[str, dict[str, Any]],
    invariant_repairs: Sequence[str] = (),
    ambiguous_flags: Sequence[str] = (),
    usage: Mapping[str, int] | None = None,
    latency_ms: int = 0,
    status: str = "active",
) -> str:
    """Persist one verified Tier-B overlay and update `evd_snapshot_heads`."""
    _insert_evidence_refs(conn, snapshot_id, pipeline_version, evidence_records)
    overlay_id = ids.new("ovl")
    ev_refs = sorted(set(_collect_ev_refs_from_obj(overlay_facts)) | set(evidence_records.keys()))
    if status == "active":
        conn.execute(
            text("""
                UPDATE public.evd_enrichment_overlays
                SET status = 'superseded'
                WHERE snapshot_id = :sid
                  AND micro_schema_kind = :kind
                  AND status = 'active'
            """),
            {"sid": snapshot_id, "kind": micro_schema_kind},
        )
    u = usage or {}
    conn.execute(
        text("""
            INSERT INTO public.evd_enrichment_overlays (
                overlay_id, snapshot_id, base_rule_revision_id, pack_id,
                micro_schema_kind, prompt_ver, model, reasoning_effort,
                overlay_facts, evidence_refs, invariant_repairs, ambiguous_flags,
                input_tokens, output_tokens, reasoning_tokens, latency_ms, status
            )
            VALUES (
                :oid, :sid, :base_rev, :pack_id,
                :kind, :pver, :model, :effort,
                CAST(:facts AS jsonb), CAST(:ev_refs AS jsonb),
                CAST(:repairs AS jsonb), CAST(:flags AS jsonb),
                :in_tok, :out_tok, :reas_tok, :lat_ms, :status
            )
        """),
        {
            "oid": overlay_id,
            "sid": snapshot_id,
            "base_rev": base_rule_revision_id,
            "pack_id": pack_id,
            "kind": micro_schema_kind,
            "pver": prompt_ver,
            "model": model,
            "effort": reasoning_effort if reasoning_effort in ("none", "low", "medium", "high", "xhigh", "max") else "medium",
            "facts": json.dumps(dict(overlay_facts), ensure_ascii=False),
            "ev_refs": json.dumps(ev_refs, ensure_ascii=False),
            "repairs": json.dumps(list(invariant_repairs), ensure_ascii=False),
            "flags": json.dumps(list(ambiguous_flags), ensure_ascii=False),
            "in_tok": max(0, int(u.get("input_tokens") or 0)),
            "out_tok": max(0, int(u.get("output_tokens") or 0)),
            "reas_tok": max(0, int(u.get("reasoning_tokens") or 0)),
            "lat_ms": max(0, int(latency_ms or 0)),
            "status": status,
        },
    )
    active_ids = list(
        conn.execute(
            text("""
                SELECT overlay_id
                FROM public.evd_enrichment_overlays
                WHERE snapshot_id = :sid AND status = 'active'
                ORDER BY created_at ASC, overlay_id ASC
            """),
            {"sid": snapshot_id},
        ).scalars().all()
    )
    head_oid = active_ids[-1] if active_ids else None
    conn.execute(
        text("""
            INSERT INTO public.evd_snapshot_heads (
                snapshot_id, rule_revision_id, overlay_id, active_overlay_ids,
                ambiguous_flags, updated_at
            )
            VALUES (
                :sid, :rule_rev, :oid, CAST(:active_ids AS jsonb),
                CAST(:flags AS jsonb), now()
            )
            ON CONFLICT (snapshot_id) DO UPDATE SET
                rule_revision_id = EXCLUDED.rule_revision_id,
                overlay_id = EXCLUDED.overlay_id,
                active_overlay_ids = EXCLUDED.active_overlay_ids,
                ambiguous_flags = EXCLUDED.ambiguous_flags,
                updated_at = now()
        """),
        {
            "sid": snapshot_id,
            "rule_rev": base_rule_revision_id,
            "oid": head_oid,
            "active_ids": json.dumps(active_ids, ensure_ascii=False),
            "flags": json.dumps(list(ambiguous_flags), ensure_ascii=False),
        },
    )
    return overlay_id


def materialize_composed_head(
    conn: Connection,
    *,
    snapshot_id: str,
    pipeline_version: str,
    rule_revision_id: str,
    composed_fact: Mapping[str, Any],
    evidence_records: Mapping[str, dict[str, Any]],
    pack_id: str,
    pack_version: str,
    extractor_ref: str,
    source_id: str,
    source_key: str,
    rights_tags: Sequence[str],
    gap_class: str = "none",
    ambiguous_flags: Sequence[str] = (),
) -> str:
    """Persist composed revision cleanly (no fake @0.9.1 / +1ms forgery) and update head pointer."""
    _insert_evidence_refs(conn, snapshot_id, pipeline_version, evidence_records)
    rev_id = ids.new("exr")
    inserted = conn.execute(
        text("""
            INSERT INTO public.evd_extraction_revisions (
                id, snapshot_id, extractor, pack_id, pack_version,
                facts, quality_status, warnings
            )
            VALUES (
                :id, :sid, :ext, :pid, :pver,
                CAST(:facts AS jsonb), 'ok', '[]'::jsonb
            )
            ON CONFLICT (snapshot_id, extractor) DO NOTHING
            RETURNING id
        """),
        {
            "id": rev_id,
            "sid": snapshot_id,
            "ext": extractor_ref,
            "pid": pack_id,
            "pver": pack_version,
            "facts": json.dumps([dict(composed_fact)], ensure_ascii=False),
        },
    ).scalar_one_or_none()
    if inserted is None:
        rev_id = str(
            conn.execute(
                text("""
                    SELECT id
                    FROM public.evd_extraction_revisions
                    WHERE snapshot_id = :sid AND extractor = :ext
                """),
                {"sid": snapshot_id, "ext": extractor_ref},
            ).scalar_one()
        )
    else:
        rev_id = str(inserted)
    conn.execute(
        text("""
            INSERT INTO public.evd_snapshot_heads (
                snapshot_id, rule_revision_id, effective_revision_id,
                gap_class, ambiguous_flags, updated_at
            )
            VALUES (
                :sid, :rule_rev, :eff_rev, :gap, CAST(:flags AS jsonb), now()
            )
            ON CONFLICT (snapshot_id) DO UPDATE SET
                rule_revision_id = EXCLUDED.rule_revision_id,
                effective_revision_id = EXCLUDED.effective_revision_id,
                gap_class = EXCLUDED.gap_class,
                ambiguous_flags = EXCLUDED.ambiguous_flags,
                updated_at = now()
        """),
        {
            "sid": snapshot_id,
            "rule_rev": rule_revision_id,
            "eff_rev": rev_id,
            "gap": gap_class,
            "flags": json.dumps(list(ambiguous_flags), ensure_ascii=False),
        },
    )
    if inserted is not None:
        event_data = {
            "snapshot_ref": snapshot_id,
            "revision_ref": rev_id,
            "rights_tags": list(rights_tags),
            "pack_id": pack_id,
            "pack_version": pack_version,
            "quality_status": "ok",
        }
        payloads.validator(EXTRACTION_REVISED, {}).validate(event_data)
        outbox.Writer(NAME, "evidence").append(
            conn,
            outbox.Event(
                type=EXTRACTION_REVISED,
                subject=rev_id,
                partition_key=f"{source_id}|{source_key}",
                data=event_data,
            ),
        )
    return rev_id


def run_micro_arbitration_v3(
    database: Any,
    object_store: Any,
    packs_dir: str | Path,
    proposer: StructuredLLMProposerPort,
    *,
    snapshot_ids: Sequence[str],
    max_snapshots: int = 50,
    dry_run: bool = False,
) -> dict[str, Any]:
    """3-phase decoupled micro-arbitration (ZERO LLM HTTP calls inside PG transactions)."""
    cleaner_port = evd_packs.load_enrichment_cleaner(packs_dir)
    if cleaner_port is None:
        raise RuntimeError(f"no enrichment_cleaner registered under {packs_dir}")

    summary: dict[str, Any] = {
        "scanned": 0,
        "arbitrated_snapshots": 0,
        "overlays_persisted": 0,
        "heads_updated": 0,
        "errors": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "dry_run": dry_run,
    }
    for sid in list(snapshot_ids)[: max(0, int(max_snapshots))]:
        summary["scanned"] += 1
        # Phase 1: short read-only PG tx
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            snap = conn.execute(
                text("""
                    SELECT id, source_id, source_key, rights_tags, document_ref, pipeline_version
                    FROM public.evd_snapshots
                    WHERE id = :sid
                """),
                {"sid": sid},
            ).mappings().first()
            if snap is None:
                continue
            rule_rev = conn.execute(
                text("""
                    SELECT id, pack_id, pack_version, extractor, facts
                    FROM public.evd_extraction_revisions
                    WHERE snapshot_id = :sid
                      AND extractor NOT LIKE 'proc.llm-cleaner@%'
                      AND extractor NOT LIKE '%.overlay-v3@%'
                      AND jsonb_array_length(facts) > 0
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                """),
                {"sid": sid},
            ).mappings().first()
            if rule_rev is None:
                continue
            existing_evs = {
                str(r["id"]): {
                    "id": str(r["id"]),
                    "snapshot_ref": str(r["snapshot_id"]),
                    "pipeline_version": str(r["pipeline_version"]),
                    "locator": r["locator"],
                    "quote_hash": r["quote_hash"],
                }
                for r in conn.execute(
                    text("""
                        SELECT id, snapshot_id, pipeline_version, locator, quote_hash
                        FROM public.evd_evidence_refs
                        WHERE snapshot_id = :sid
                    """),
                    {"sid": sid},
                ).mappings().all()
            }

        doc_bytes = object_store.get(str(snap["document_ref"]))
        doc = Document(json.loads(doc_bytes.decode("utf-8")))
        rule_fact = dict(rule_rev["facts"][0])
        ambiguities = cleaner_port.diagnose_ambiguities(doc, rule_fact)
        kinds = cleaner_port.select_micro_arbiters(ambiguities)
        if not kinds:
            continue

        # Phase 2: ZERO PG transaction open during LLM calls
        results: list[dict[str, Any]] = []
        for kind in kinds:
            out = cleaner_port.arbitrate_micro(kind, doc, rule_fact, proposer)
            u = out.get("usage") or {}
            summary["input_tokens"] += int(u.get("input_tokens") or 0)
            summary["output_tokens"] += int(u.get("output_tokens") or 0)
            summary["reasoning_tokens"] += int(u.get("reasoning_tokens") or 0)
            if out.get("status") == "ok":
                results.append(out)
            elif out.get("status") == "error":
                summary["errors"] += 1

        if not results:
            continue
        summary["arbitrated_snapshots"] += 1
        if dry_run:
            continue

        # Phase 3: short write PG tx
        merged_ov_ev: dict[str, dict[str, Any]] = {}
        ov_facts_list: list[Mapping[str, Any]] = []
        for out in results:
            merged_ov_ev.update(out.get("evidence") or {})
            if out.get("overlay_facts"):
                ov_facts_list.append(out["overlay_facts"])

        composed = compose(
            doc,
            rule_fact,
            ov_facts_list,
            cleaner_port=cleaner_port,
            rule_evidence=existing_evs,
            overlay_evidence=merged_ov_ev,
        )
        pipeline_version = str(snap["pipeline_version"])
        with database.tx() as conn:
            persisted_oids: list[str] = []
            for out in results:
                ov_ev_only = {k: v for k, v in (out.get("evidence") or {}).items() if k in set(out.get("evidence_refs") or ())}
                oid = persist_enrichment_overlay(
                    conn,
                    snapshot_id=sid,
                    pipeline_version=pipeline_version,
                    base_rule_revision_id=str(rule_rev["id"]),
                    pack_id=str(rule_rev["pack_id"]),
                    micro_schema_kind=str(out["micro_schema_kind"]),
                    prompt_ver=str(out["prompt_ver"]),
                    model=str(out["model"]),
                    reasoning_effort=str(out["reasoning_effort"]),
                    overlay_facts=out.get("overlay_facts") or {},
                    evidence_records=ov_ev_only,
                    invariant_repairs=out.get("invariant_repairs") or (),
                    ambiguous_flags=ambiguities,
                    usage=out.get("usage") or {},
                    latency_ms=int(out.get("latency_ms") or 0),
                    status="rejected" if composed.fell_back_to_rule else "active",
                )
                persisted_oids.append(oid)
                summary["overlays_persisted"] += 1
            if not composed.fell_back_to_rule:
                sig = hashlib.sha256("|".join(sorted(persisted_oids)).encode("utf-8")).hexdigest()[:12]
                materialize_composed_head(
                    conn,
                    snapshot_id=sid,
                    pipeline_version=pipeline_version,
                    rule_revision_id=str(rule_rev["id"]),
                    composed_fact=composed.composed_fact,
                    evidence_records=composed.evidence,
                    pack_id=str(rule_rev["pack_id"]),
                    pack_version=str(rule_rev["pack_version"]),
                    extractor_ref=f"proc.overlay-v3@3.0.0+{sig}",
                    source_id=str(snap["source_id"]),
                    source_key=str(snap["source_key"]),
                    rights_tags=list(snap["rights_tags"] or ()),
                    gap_class="none" if not ambiguities else "arbitrated",
                    ambiguous_flags=ambiguities,
                )
                summary["heads_updated"] += 1
    return summary
