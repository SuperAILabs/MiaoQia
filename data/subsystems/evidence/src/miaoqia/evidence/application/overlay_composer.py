"""Cleaning Engine v3 layered overlay composer (`Tier-A > Tier-B > Tier-C`) and head persistence.

Domain-agnostic: zero pack business imports, zero regexes, and ZERO LLM HTTP calls inside
open PostgreSQL transactions.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import threading
from typing import Any

log = logging.getLogger(__name__)

from sqlalchemy import Connection, text

from miaoqia.kernel import ids, outbox, payloads, reqctx
from miaoqia.sdk import Document
from miaoqia.sdk.fingerprint import body_fingerprint_from_document
from miaoqia.sdk.validation import evidence_links, validate_extraction

from ..api import EXTRACTION_REVISED, NAME
from ..extensions import packs as evd_packs
from ..extensions.packs import PackEnrichmentCleanerPort, StructuredLLMProposerPort
from .budget import release_daily_budget, reserve_daily_budget, settle_daily_budget


@dataclass
class ComposedNoticeResult:
    """Result of composing deterministic rule facts with verified Tier-B model overlays."""

    composed_fact: dict[str, Any]
    evidence: dict[str, dict[str, Any]]
    applied_fields: list[str] = field(default_factory=list)
    blocked_tier_a_fields: list[str] = field(default_factory=list)
    validation_errors: list[dict[str, Any]] = field(default_factory=list)
    fell_back_to_rule: bool = False
    isolated_fields: list[str] = field(default_factory=list)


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


def _canonical_fact_digest(composed_fact: Mapping[str, Any] | None) -> str:
    if not isinstance(composed_fact, Mapping):
        return ""
    raw = json.dumps(dict(composed_fact), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _overlay_extractor_ref(
    overlay_ids: Sequence[str],
    *,
    rule_revision_id: str = "",
    composed_fact: Mapping[str, Any] | None = None,
) -> str:
    """Return a strict-semver extractor ref uniquely keyed by (active_overlays, rule_revision_id, fact_digest)."""
    parts = sorted(set(overlay_ids))
    if rule_revision_id:
        parts.append(f"rule:{rule_revision_id}")
    fdig = _canonical_fact_digest(composed_fact)
    if fdig:
        parts.append(f"fact:{fdig}")
    sig = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
    return f"proc.overlay-v3.{sig}@3.0.0"


def _revert_path_from_rule(composed: dict[str, Any], rule_fact: Mapping[str, Any], err_msg: str) -> str | None:
    """Parse a validate_extraction error message (pure string, zero regexes) and revert ONLY the offending subfield."""
    msg = err_msg.strip()
    if msg.startswith("facts/0/"):
        msg = msg[len("facts/0/"):]
    elif msg.startswith("/"):
        msg = msg[1:]
    end = len(msg)
    for i, ch in enumerate(msg):
        if ch in (":", " ", "\t", "\n", "\r"):
            end = i
            break
    raw_path = msg[:end].strip("/")
    if not raw_path or raw_path.startswith("blocks/") or raw_path.startswith("evidence/"):
        return None
    parts = [p for p in raw_path.split("/") if p]
    if not parts:
        return None
    # Validate path characters strictly (ASCII alnum, underscore, hyphen).
    for seg in parts:
        if not all(ch.isascii() and (ch.isalnum() or ch in ("_", "-")) for ch in seg):
            return None

    def _get(root: Any, segs: list[str]) -> tuple[bool, Any]:
        cur = root
        for s in segs:
            if isinstance(cur, dict) and s in cur:
                cur = cur[s]
            elif isinstance(cur, list) and s.isdigit() and 0 <= int(s) < len(cur):
                cur = cur[int(s)]
            else:
                return False, None
        return True, cur

    def _revert_leaf(segs: list[str]) -> bool:
        if len(segs) == 1:
            k = segs[0]
            if k in rule_fact:
                composed[k] = copy.deepcopy(rule_fact[k])
            else:
                composed.pop(k, None)
            return True
        ok_p, parent = _get(composed, segs[:-1])
        if not ok_p:
            return False
        leaf = segs[-1]
        ok_r, r_val = _get(rule_fact, segs)
        if isinstance(parent, dict):
            if ok_r:
                parent[leaf] = copy.deepcopy(r_val)
            else:
                parent.pop(leaf, None)
            return True
        if isinstance(parent, list) and leaf.isdigit():
            idx = int(leaf)
            if 0 <= idx < len(parent):
                if ok_r:
                    parent[idx] = copy.deepcopy(r_val)
                else:
                    parent.pop(idx)
                return True
        return False

    while len(parts) >= 2 and parts[-1] in ("prov", "evidence_ref", "ev_ref"):
        parts = parts[:-1]
    if _revert_leaf(parts):
        return "/" + "/".join(parts)
    if parts[0] in composed or parts[0] in rule_fact:
        if _revert_leaf([parts[0]]):
            return "/" + parts[0]
    return None


def compose(
    doc: Document,
    rule_fact: Mapping[str, Any],
    overlay_facts_list: Sequence[Mapping[str, Any]],
    *,
    cleaner_port: PackEnrichmentCleanerPort,
    rule_evidence: Mapping[str, dict[str, Any]] | None = None,
    overlay_evidence: Mapping[str, dict[str, Any]] | None = None,
    ambiguities: Sequence[str] = (),
) -> ComposedNoticeResult:
    """Compose `rule_fact` with verified overlays enforcing `Tier-A > Tier-B > Tier-C`.

    - Tier-A (`rule_authoritative`) fields are never overwritten by model overlays
      (domain-specific safety exclusions and ambiguity scoping are delegated to
      ``cleaner_port.apply_overlay``).
    - Tier-C (`rule_heuristic`, ambiguous, or missing) fields are upgraded by verified Tier-B overlays.
    - Validation failures isolate and revert ONLY the offending subfield(s) up to 8 iterations
      before falling back to `rule_fact`.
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

    if overlay_facts_list:
        for ov in overlay_facts_list:
            if not isinstance(ov, Mapping):
                continue
            ov_applied, ov_blocked = cleaner_port.apply_overlay(composed, ov, ambiguities=ambiguities)
            applied.extend(ov_applied)
            blocked_tier_a.extend(ov_blocked)
    else:
        ov_applied, ov_blocked = cleaner_port.apply_overlay(composed, {}, ambiguities=ambiguities)
        applied.extend(ov_applied)
        blocked_tier_a.extend(ov_blocked)

    isolated: list[str] = []
    reverted_top: set[str] = set()
    _FALLBACK_TOP_FIELDS = (
        "lots", "contract", "budget", "max_price", "award_amount",
        "buyer", "agency", "project_code", "subject_categories",
        "decision_brief", "contacts", "amendment",
    )
    pruned_ev: dict[str, dict[str, Any]] = {}
    errors: list[Any] = []
    for _ in range(8):
        pruned_ev = _prune_evidence(composed, pool)
        errors = validate_extraction(doc, [composed], pruned_ev, semantic_validator=cleaner_port.semantic_validator)
        if not errors:
            break
        changed = False
        for e in errors:
            err_text = e.get("message") if isinstance(e, Mapping) else str(e)
            if isinstance(e, Mapping) and isinstance(e.get("path"), str) and e["path"]:
                err_text = f"{e['path']}: {err_text}"
            rp = _revert_path_from_rule(composed, rule_fact, str(err_text))
            if rp is not None:
                isolated.append(rp)
                top = rp.strip("/").split("/", 1)[0]
                if top:
                    reverted_top.add(top)
                changed = True
        if not changed and errors:
            first_msg = str(errors[0])
            for fname in _FALLBACK_TOP_FIELDS:
                if fname in first_msg and (fname in composed or fname in rule_fact) and fname not in reverted_top:
                    if fname in rule_fact:
                        composed[fname] = copy.deepcopy(rule_fact[fname])
                    else:
                        composed.pop(fname, None)
                    isolated.append("/" + fname)
                    reverted_top.add(fname)
                    changed = True
                    break
        if not changed:
            break

    pruned_ev = _prune_evidence(composed, pool)
    errors = validate_extraction(doc, [composed], pruned_ev, semantic_validator=cleaner_port.semantic_validator)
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
            isolated_fields=isolated,
        )
    surviving_applied = [
        af for af in applied
        if af.split(".", 1)[0] not in reverted_top
    ]
    return ComposedNoticeResult(
        composed_fact=composed,
        evidence=pruned_ev,
        applied_fields=surviving_applied,
        blocked_tier_a_fields=blocked_tier_a,
        validation_errors=[],
        fell_back_to_rule=False,
        isolated_fields=isolated,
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


def _load_snapshot_evidence_records(conn: Connection, snapshot_id: str) -> dict[str, dict[str, Any]]:
    return {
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
            {"sid": snapshot_id},
        ).mappings().all()
    }


def _load_active_overlays(
    conn: Connection,
    snapshot_id: str,
    *,
    exclude_kinds: Sequence[str] = (),
) -> tuple[list[str], list[dict[str, Any]]]:
    excl = list(exclude_kinds)
    if excl:
        rows = conn.execute(
            text("""
                SELECT overlay_id, overlay_facts
                FROM public.evd_enrichment_overlays
                WHERE snapshot_id = :sid
                  AND status = 'active'
                  AND NOT (micro_schema_kind = ANY(CAST(:excl AS text[])))
                ORDER BY created_at ASC, overlay_id ASC
            """),
            {"sid": snapshot_id, "excl": excl},
        ).all()
    else:
        rows = conn.execute(
            text("""
                SELECT overlay_id, overlay_facts
                FROM public.evd_enrichment_overlays
                WHERE snapshot_id = :sid
                  AND status = 'active'
                ORDER BY created_at ASC, overlay_id ASC
            """),
            {"sid": snapshot_id},
        ).all()
    oids: list[str] = []
    facts_list: list[dict[str, Any]] = []
    for oid, ofacts in rows:
        oids.append(str(oid))
        if isinstance(ofacts, dict) and ofacts:
            facts_list.append(ofacts)
    return oids, facts_list


def load_raw_llm_proposal(
    conn: Connection,
    *,
    body_sha256: str,
    micro_schema_kind: str,
    prompt_ver: str,
) -> dict[str, Any] | None:
    """Load an immutable content-addressed raw LLM proposal by (body_sha256, micro_schema_kind, prompt_ver)."""
    if not body_sha256 or micro_schema_kind == "full_legacy_bridge":
        return None
    row = conn.execute(
        text("""
            SELECT proposal_id, raw_candidate_json, model, reasoning_effort
            FROM public.evd_llm_raw_proposals
            WHERE body_sha256 = :bsha
              AND micro_schema_kind = :kind
              AND prompt_ver = :pver
        """),
        {"bsha": body_sha256, "kind": micro_schema_kind, "pver": prompt_ver},
    ).mappings().first()
    if row is None or not isinstance(row.get("raw_candidate_json"), Mapping):
        return None
    return {
        "proposal_id": str(row["proposal_id"]),
        "raw_candidate_json": dict(row["raw_candidate_json"]),
        "model": str(row["model"]),
        "reasoning_effort": str(row["reasoning_effort"]),
    }


def persist_raw_llm_proposal(
    conn: Connection,
    *,
    body_sha256: str | None,
    pack_id: str,
    micro_schema_kind: str,
    prompt_ver: str,
    model: str,
    reasoning_effort: str,
    input_digest_sha256: str = "",
    raw_candidate_json: Mapping[str, Any] | None,
    usage: Mapping[str, int] | None = None,
    latency_ms: int = 0,
    overwrite: bool = False,
) -> str | None:
    """Persist raw LLM dataclass JSON into the content-addressed vault before downstream filtering."""
    if (
        not body_sha256
        or not isinstance(raw_candidate_json, Mapping)
        or not raw_candidate_json
        or micro_schema_kind == "full_legacy_bridge"
    ):
        return None
    prop_id = ids.new("prp")
    u = usage or {}
    eff = reasoning_effort if reasoning_effort in ("none", "low", "medium", "high", "xhigh", "max") else "medium"
    params = {
        "pid": prop_id,
        "bsha": body_sha256,
        "pack_id": pack_id,
        "kind": micro_schema_kind,
        "pver": prompt_ver,
        "model": model,
        "effort": eff,
        "dsha": input_digest_sha256 or "",
        "raw": json.dumps(dict(raw_candidate_json), ensure_ascii=False),
        "in_tok": max(0, int(u.get("input_tokens") or 0)),
        "out_tok": max(0, int(u.get("output_tokens") or 0)),
        "reas_tok": max(0, int(u.get("reasoning_tokens") or 0)),
        "lat_ms": max(0, int(latency_ms or 0)),
    }
    if overwrite:
        stored = conn.execute(
            text("""
                INSERT INTO public.evd_llm_raw_proposals (
                    proposal_id, body_sha256, pack_id, micro_schema_kind, prompt_ver,
                    model, reasoning_effort, input_digest_sha256, raw_candidate_json,
                    input_tokens, output_tokens, reasoning_tokens, latency_ms
                )
                VALUES (
                    :pid, :bsha, :pack_id, :kind, :pver,
                    :model, :effort, :dsha, CAST(:raw AS jsonb),
                    :in_tok, :out_tok, :reas_tok, :lat_ms
                )
                ON CONFLICT (body_sha256, micro_schema_kind, prompt_ver) DO UPDATE SET
                    model = EXCLUDED.model,
                    reasoning_effort = EXCLUDED.reasoning_effort,
                    input_digest_sha256 = EXCLUDED.input_digest_sha256,
                    raw_candidate_json = EXCLUDED.raw_candidate_json,
                    input_tokens = EXCLUDED.input_tokens,
                    output_tokens = EXCLUDED.output_tokens,
                    reasoning_tokens = EXCLUDED.reasoning_tokens,
                    latency_ms = EXCLUDED.latency_ms
                RETURNING proposal_id
            """),
            params,
        ).scalar_one()
        return str(stored)
    inserted = conn.execute(
        text("""
            INSERT INTO public.evd_llm_raw_proposals (
                proposal_id, body_sha256, pack_id, micro_schema_kind, prompt_ver,
                model, reasoning_effort, input_digest_sha256, raw_candidate_json,
                input_tokens, output_tokens, reasoning_tokens, latency_ms
            )
            VALUES (
                :pid, :bsha, :pack_id, :kind, :pver,
                :model, :effort, :dsha, CAST(:raw AS jsonb),
                :in_tok, :out_tok, :reas_tok, :lat_ms
            )
            ON CONFLICT (body_sha256, micro_schema_kind, prompt_ver) DO NOTHING
            RETURNING proposal_id
        """),
        params,
    ).scalar_one_or_none()
    if inserted is not None:
        return str(inserted)
    existing = conn.execute(
        text("""
            SELECT proposal_id
            FROM public.evd_llm_raw_proposals
            WHERE body_sha256 = :bsha
              AND micro_schema_kind = :kind
              AND prompt_ver = :pver
        """),
        {"bsha": body_sha256, "kind": micro_schema_kind, "pver": prompt_ver},
    ).scalar_one_or_none()
    return str(existing) if existing is not None else None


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
    proposal_id: str | None = None,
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
                input_tokens, output_tokens, reasoning_tokens, latency_ms, status,
                proposal_id
            )
            VALUES (
                :oid, :sid, :base_rev, :pack_id,
                :kind, :pver, :model, :effort,
                CAST(:facts AS jsonb), CAST(:ev_refs AS jsonb),
                CAST(:repairs AS jsonb), CAST(:flags AS jsonb),
                :in_tok, :out_tok, :reas_tok, :lat_ms, :status,
                :proposal_id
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
            "proposal_id": proposal_id,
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
    overlay_id: str | None = None,
    active_overlay_ids: Sequence[str] | None = None,
) -> str:
    """Persist composed revision cleanly (no fake @0.9.1 / +1ms forgery) and preserve head overlay pointers."""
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
    prev_eff_rev = conn.execute(
        text("SELECT effective_revision_id FROM public.evd_snapshot_heads WHERE snapshot_id = :sid"),
        {"sid": snapshot_id},
    ).scalar_one_or_none()
    active_json = json.dumps(list(active_overlay_ids), ensure_ascii=False) if active_overlay_ids is not None else None
    conn.execute(
        text("""
            INSERT INTO public.evd_snapshot_heads (
                snapshot_id, rule_revision_id, overlay_id, active_overlay_ids,
                effective_revision_id, gap_class, ambiguous_flags, updated_at
            )
            VALUES (
                :sid, :rule_rev, :oid, COALESCE(CAST(:active_ids AS jsonb), '[]'::jsonb),
                :eff_rev, :gap, CAST(:flags AS jsonb), now()
            )
            ON CONFLICT (snapshot_id) DO UPDATE SET
                rule_revision_id = EXCLUDED.rule_revision_id,
                overlay_id = COALESCE(:oid, evd_snapshot_heads.overlay_id),
                active_overlay_ids = COALESCE(CAST(:active_ids AS jsonb), evd_snapshot_heads.active_overlay_ids),
                effective_revision_id = EXCLUDED.effective_revision_id,
                gap_class = EXCLUDED.gap_class,
                ambiguous_flags = EXCLUDED.ambiguous_flags,
                updated_at = now()
        """),
        {
            "sid": snapshot_id,
            "rule_rev": rule_revision_id,
            "oid": overlay_id,
            "active_ids": active_json,
            "eff_rev": rev_id,
            "gap": gap_class,
            "flags": json.dumps(list(ambiguous_flags), ensure_ascii=False),
        },
    )
    if inserted is not None or str(prev_eff_rev or "") != rev_id:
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


def recompose_snapshot_with_active_overlays(
    conn: Connection,
    *,
    snapshot_id: str,
    pipeline_version: str,
    rule_revision_id: str,
    rule_fact: Mapping[str, Any],
    doc: Document,
    cleaner_port: PackEnrichmentCleanerPort,
    pack_id: str,
    pack_version: str,
    source_id: str,
    source_key: str,
    rights_tags: Sequence[str],
) -> str | None:
    """Zero-token recomposition of all active `evd_enrichment_overlays` onto a new rule revision."""
    active_oids, ov_facts_list = _load_active_overlays(conn, snapshot_id)
    if not active_oids:
        return None
    if not ov_facts_list:
        return None
    existing_evs = _load_snapshot_evidence_records(conn, snapshot_id)
    ambiguities = cleaner_port.diagnose_ambiguities(doc, rule_fact)
    composed = compose(
        doc,
        rule_fact,
        ov_facts_list,
        cleaner_port=cleaner_port,
        rule_evidence=existing_evs,
        overlay_evidence=existing_evs,
        ambiguities=ambiguities,
    )
    if composed.fell_back_to_rule:
        return None
    ext_ref = _overlay_extractor_ref(
        active_oids,
        rule_revision_id=rule_revision_id,
        composed_fact=composed.composed_fact,
    )
    return materialize_composed_head(
        conn,
        snapshot_id=snapshot_id,
        pipeline_version=pipeline_version,
        rule_revision_id=rule_revision_id,
        composed_fact=composed.composed_fact,
        evidence_records=composed.evidence,
        pack_id=pack_id,
        pack_version=pack_version,
        extractor_ref=ext_ref,
        source_id=source_id,
        source_key=source_key,
        rights_tags=rights_tags,
        gap_class="none" if not ambiguities else "arbitrated",
        ambiguous_flags=ambiguities,
        overlay_id=active_oids[-1],
        active_overlay_ids=active_oids,
    )


class _GroupMirrorProposer:
    """Per-body_sha256-group caching wrapper (lives only for one group; O(workers) memory)."""

    def __init__(self, inner: StructuredLLMProposerPort) -> None:
        self._inner = inner
        self.model = getattr(inner, "model", "unknown")
        self._cache: dict[tuple[str, str, str, str], Any] = {}
        self._current_kind: str = ""
        self.had_live_call: bool = False

    def set_current_kind(self, kind: str) -> None:
        self._current_kind = kind
        self.had_live_call = False

    def has_cached(self, kind: str) -> bool:
        return any(k == kind for (k, _, _, _) in self._cache)

    def stream_structured(
        self,
        *,
        instructions: str,
        input_text: str,
        text_format: type[Any],
        reasoning_effort: str | None = None,
    ) -> tuple[Any | None, dict[str, int], int, str | None]:
        fmt_name = getattr(text_format, "__name__", str(text_format))
        in_sha = hashlib.sha256((input_text or "").encode("utf-8")).hexdigest()
        cache_key = (self._current_kind, str(reasoning_effort or ""), fmt_name, in_sha)
        if cache_key in self._cache:
            return (
                self._cache[cache_key],
                {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                0,
                None,
            )
        self.had_live_call = True
        parsed, usage, latency_ms, err = self._inner.stream_structured(
            instructions=instructions,
            input_text=input_text,
            text_format=text_format,
            reasoning_effort=reasoning_effort,
        )
        if err is None and parsed is not None:
            self._cache[cache_key] = parsed
        return parsed, usage, latency_ms, err


def run_micro_arbitration_v3(
    database: Any,
    object_store: Any,
    packs_dir: str | Path,
    proposer: StructuredLLMProposerPort,
    *,
    snapshot_ids: Sequence[str],
    max_snapshots: int | None = None,
    dry_run: bool = False,
    kinds_override: Sequence[str] | None = None,
    daily_token_budget: int | None = None,
    reserve_tokens_per_call: int | None = None,
    workers: int = 1,
    source_id: str | None = None,
    dedup_body_sha256: bool = True,
    propagate_mirrors: bool = True,
    routing_mode: str = "full",
) -> dict[str, Any]:
    """3-phase decoupled micro-arbitration (ZERO LLM HTTP calls inside PG transactions)."""
    cleaner_port = evd_packs.load_enrichment_cleaner(packs_dir)
    if cleaner_port is None:
        raise RuntimeError(f"no enrichment_cleaner registered under {packs_dir}")
    if routing_mode not in ("full", "tiered"):
        raise ValueError(f"unsupported routing_mode: {routing_mode!r}")

    summary: dict[str, Any] = {
        "scanned": 0,
        "llm_calls": 0,
        "proposal_cache_hits": 0,
        "recomposed_snapshots": 0,
        "arbitrated_snapshots": 0,
        "mirror_propagated_snapshots": 0,
        "zero_token_checkpoints": 0,
        "overlays_persisted": 0,
        "heads_updated": 0,
        "errors": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "budget_exhausted": False,
        "dry_run": dry_run,
    }
    explicit_target_sids = bool(any(str(s).strip() for s in snapshot_ids))
    target_sids = list(dict.fromkeys(str(s).strip() for s in snapshot_ids if str(s).strip()))
    cap = (len(target_sids) if target_sids else 50) if max_snapshots is None else max(0, int(max_snapshots))
    n_workers = max(1, min(32, int(workers)))
    src_filter = str(source_id).strip() if source_id and str(source_id).strip() else None
    base_ctx = reqctx.get() or reqctx.service(NAME)

    if not target_sids and cap > 0:
        where_src = (
            "WHERE s.source_key NOT LIKE 'boq:%' AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%' AND s.source_id = :source_id"
            if src_filter
            else "WHERE s.source_key NOT LIKE 'boq:%' AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'"
        )
        sql_params: dict[str, Any] = {"cap": cap}
        if src_filter:
            sql_params["source_id"] = src_filter
        select_tail = (
            """
                        , deduped AS (
                            SELECT DISTINCT ON (COALESCE(body_sha256 || '|' || COALESCE(notice_type, ''), snapshot_id))
                                snapshot_id, prio, is_award, observed_at
                            FROM ranked
                            ORDER BY COALESCE(body_sha256 || '|' || COALESCE(notice_type, ''), snapshot_id), prio ASC, is_award ASC, observed_at DESC, snapshot_id DESC
                        )
                        SELECT snapshot_id
                        FROM deduped
                        ORDER BY prio ASC, is_award ASC, observed_at DESC, snapshot_id DESC
                        LIMIT :cap
            """
            if dedup_body_sha256
            else """
                        SELECT snapshot_id
                        FROM ranked
                        ORDER BY prio ASC, is_award ASC, observed_at DESC, snapshot_id DESC
                        LIMIT :cap
            """
        )
        with reqctx.use(base_ctx), database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            target_sids = [
                str(r)
                for r in conn.execute(
                    text(f"""
                        WITH latest AS (
                            SELECT DISTINCT ON (s.source_id, s.source_key)
                                s.id, s.observed_at, COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256
                            FROM public.evd_snapshots s
                            LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                            {where_src}
                            ORDER BY s.source_id, s.source_key, s.seq DESC
                        ),
                        latest_rule AS (
                            SELECT DISTINCT ON (r.snapshot_id)
                                r.snapshot_id, r.id AS rule_rev_id, r.facts->0 AS fact0
                            FROM public.evd_extraction_revisions r
                            JOIN latest l ON l.id = r.snapshot_id
                            WHERE r.extractor NOT LIKE 'proc.llm-cleaner@%'
                              AND r.extractor NOT LIKE 'proc.overlay-v3.%'
                              AND r.extractor NOT LIKE '%.overlay-v3@%'
                              AND r.extractor NOT LIKE 'proc.retract.%'
                              AND jsonb_array_length(r.facts) > 0
                            ORDER BY r.snapshot_id, r.created_at DESC, r.id DESC
                        ),
                        ranked AS (
                            SELECT
                                lr.snapshot_id,
                                l.body_sha256,
                                l.observed_at,
                                COALESCE(lr.fact0->>'notice_type', '') AS notice_type,
                                CASE
                                    WHEN lr.fact0->>'notice_type' IN ('award', 'contract', 'candidate') THEN 0
                                    ELSE 1
                                END AS is_award,
                                CASE
                                    WHEN (
                                        (
                                            lr.fact0->>'notice_type' IN ('award', 'contract', 'candidate')
                                            AND (
                                                (CASE WHEN jsonb_typeof(lr.fact0->'subject_categories') = 'array' THEN jsonb_array_length(lr.fact0->'subject_categories') ELSE 0 END) = 0
                                                OR NULLIF(BTRIM(COALESCE(lr.fact0->'location'->>'code', '')), '') IS NULL
                                                OR NULLIF(BTRIM(COALESCE(lr.fact0->'buyer'->>'name_raw', '')), '') IS NULL
                                                OR (
                                                    NULLIF(BTRIM(COALESCE(lr.fact0->'award_amount'->>'value', '')), '') IS NULL
                                                    AND NULLIF(BTRIM(COALESCE(lr.fact0->'contract'->'amount'->>'value', '')), '') IS NULL
                                                )
                                                OR (
                                                    (CASE WHEN jsonb_typeof(lr.fact0->'lots') = 'array' THEN jsonb_array_length(lr.fact0->'lots') ELSE 0 END) = 0
                                                    OR NOT EXISTS (
                                                        SELECT 1
                                                        FROM jsonb_array_elements(
                                                            CASE WHEN jsonb_typeof(lr.fact0->'lots') = 'array' THEN lr.fact0->'lots' ELSE '[]'::jsonb END
                                                        ) AS lot_el
                                                        WHERE (CASE WHEN jsonb_typeof(lot_el->'winners') = 'array' THEN jsonb_array_length(lot_el->'winners') ELSE 0 END) > 0
                                                           OR (CASE WHEN jsonb_typeof(lot_el->'bid_results') = 'array' THEN jsonb_array_length(lot_el->'bid_results') ELSE 0 END) > 0
                                                    )
                                                )
                                            )
                                        )
                                        OR (
                                            COALESCE(lr.fact0->'budget'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$'
                                            AND COALESCE(lr.fact0->'max_price'->>'value', '') ~ '^[0-9]+(\\.[0-9]+)?$'
                                            AND (lr.fact0->'budget'->>'value')::numeric > 0
                                            AND (lr.fact0->'max_price'->>'value')::numeric > (lr.fact0->'budget'->>'value')::numeric * 1.05
                                        )
                                    ) THEN 1
                                    WHEN (
                                        l.observed_at >= now() - interval '30 days'
                                        AND lr.fact0->>'notice_type' IN ('tender', 'amendment', 'price_limit', 'prequalification', 'negotiation', 'consultation')
                                        AND (
                                            (CASE WHEN jsonb_typeof(lr.fact0->'subject_categories') = 'array' THEN jsonb_array_length(lr.fact0->'subject_categories') ELSE 0 END) = 0
                                            OR (
                                                lr.fact0->>'notice_type' <> 'amendment'
                                                AND (
                                                    (
                                                        NULLIF(BTRIM(COALESCE(lr.fact0->'budget'->>'value', '')), '') IS NULL
                                                        AND NULLIF(BTRIM(COALESCE(lr.fact0->'max_price'->>'value', '')), '') IS NULL
                                                    )
                                                    OR NOT EXISTS (
                                                        SELECT 1
                                                        FROM jsonb_array_elements(
                                                            CASE WHEN jsonb_typeof(lr.fact0->'lots') = 'array' THEN lr.fact0->'lots' ELSE '[]'::jsonb END
                                                        ) AS lot_el
                                                        WHERE (CASE WHEN jsonb_typeof(lot_el->'deadlines') = 'array' THEN jsonb_array_length(lot_el->'deadlines') ELSE 0 END) > 0
                                                    )
                                                )
                                            )
                                            OR (
                                                lr.fact0->>'notice_type' = 'amendment'
                                                AND (CASE WHEN jsonb_typeof(lr.fact0->'amendment'->'changes') = 'array' THEN jsonb_array_length(lr.fact0->'amendment'->'changes') ELSE 0 END) = 0
                                            )
                                        )
                                    ) THEN 2
                                    WHEN (
                                        (CASE WHEN jsonb_typeof(lr.fact0->'subject_categories') = 'array' THEN jsonb_array_length(lr.fact0->'subject_categories') ELSE 0 END) = 0
                                        OR NULLIF(BTRIM(COALESCE(lr.fact0->'location'->>'code', '')), '') IS NULL
                                        OR NULLIF(BTRIM(COALESCE(lr.fact0->'buyer'->>'name_raw', '')), '') IS NULL
                                        OR lr.fact0->'decision_brief' IS NULL
                                    ) THEN 3
                                    ELSE 4
                                END AS prio
                            FROM latest_rule lr
                            JOIN latest l ON l.id = lr.snapshot_id
                            LEFT JOIN public.evd_snapshot_heads h ON h.snapshot_id = lr.snapshot_id
                            WHERE h.snapshot_id IS NULL
                               OR h.rule_revision_id IS DISTINCT FROM lr.rule_rev_id
                        )
                        {select_tail}
                    """),
                    sql_params,
                ).scalars().all()
            ]

    lock = threading.Lock()
    stop_event = threading.Event()

    def _bump(**kwargs: int) -> None:
        with lock:
            for k, v in kwargs.items():
                summary[k] += v

    def _process_one(sid: str, group_proposer: _GroupMirrorProposer, *, is_mirror: bool) -> None:
        if stop_event.is_set():
            return
        with reqctx.use(base_ctx):
            _bump(scanned=1)
            # Phase 1: short read-only PG tx
            with database.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                snap = conn.execute(
                    text("""
                        SELECT s.id, s.source_id, s.source_key, s.rights_tags, s.document_ref, s.pipeline_version,
                               COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256
                        FROM public.evd_snapshots s
                        LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                        WHERE s.id = :sid
                    """),
                    {"sid": sid},
                ).mappings().first()
                if snap is None:
                    return
                if str(snap.get("source_key") or "").startswith("boq:") or str(snap.get("pipeline_version") or "").startswith("boq.att"):
                    return
                rule_rev = conn.execute(
                    text("""
                        SELECT id, pack_id, pack_version, extractor, facts
                        FROM public.evd_extraction_revisions
                        WHERE snapshot_id = :sid
                          AND extractor NOT LIKE 'proc.llm-cleaner@%'
                          AND extractor NOT LIKE 'proc.overlay-v3.%'
                          AND extractor NOT LIKE '%.overlay-v3@%'
                          AND extractor NOT LIKE 'proc.retract.%'
                          AND jsonb_array_length(facts) > 0
                        ORDER BY created_at DESC, id DESC
                        LIMIT 1
                    """),
                    {"sid": sid},
                ).mappings().first()
                if rule_rev is None:
                    rule_rev = conn.execute(
                        text("""
                            SELECT id, pack_id, pack_version, extractor, facts
                            FROM public.evd_extraction_revisions
                            WHERE snapshot_id = :sid
                              AND extractor NOT LIKE 'proc.overlay-v3.%'
                              AND extractor NOT LIKE '%.overlay-v3@%'
                              AND extractor NOT LIKE 'proc.retract.%'
                              AND jsonb_array_length(facts) > 0
                            ORDER BY created_at DESC, id DESC
                            LIMIT 1
                        """),
                        {"sid": sid},
                    ).mappings().first()
                if rule_rev is None:
                    return
                head_row = conn.execute(
                    text("""
                        SELECT rule_revision_id, overlay_id
                        FROM public.evd_snapshot_heads
                        WHERE snapshot_id = :sid
                    """),
                    {"sid": sid},
                ).mappings().first()
                existing_active_kinds = {
                    str(k)
                    for k in conn.execute(
                        text("""
                            SELECT micro_schema_kind
                            FROM public.evd_enrichment_overlays
                            WHERE snapshot_id = :sid AND status = 'active'
                        """),
                        {"sid": sid},
                    ).scalars().all()
                }
                has_active_overlays = bool(existing_active_kinds)
                existing_evs = _load_snapshot_evidence_records(conn, sid)

            doc_bytes = object_store.get(str(snap["document_ref"]))
            doc_dict = json.loads(doc_bytes.decode("utf-8"))
            doc_dict["snapshot_ref"] = sid
            snap_body_sha = str(snap.get("body_sha256") or "").strip()
            computed_missing_sha = False
            if not snap_body_sha:
                snap_body_sha, _, _ = body_fingerprint_from_document(doc_dict)
                computed_missing_sha = bool(snap_body_sha)
            doc = Document(doc_dict)
            rule_fact = dict(rule_rev["facts"][0])
            ambiguities = cleaner_port.diagnose_ambiguities(doc, rule_fact)

            # Fast Path 1: Rule revision upgraded while active overlays already exist -> zero-token recompose!
            if (
                not explicit_target_sids
                and kinds_override is None
                and has_active_overlays
                and head_row is not None
                and str(head_row.get("rule_revision_id") or "") != str(rule_rev["id"])
            ):
                if not dry_run:
                    with database.tx() as conn:
                        if computed_missing_sha and snap_body_sha:
                            conn.execute(
                                text("""
                                    INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                                    VALUES (:sid, :b)
                                    ON CONFLICT (snapshot_id) DO NOTHING
                                """),
                                {"b": snap_body_sha, "sid": sid},
                            )
                        recomp_rev = recompose_snapshot_with_active_overlays(
                            conn,
                            snapshot_id=sid,
                            pipeline_version=str(snap["pipeline_version"]),
                            rule_revision_id=str(rule_rev["id"]),
                            rule_fact=rule_fact,
                            doc=doc,
                            cleaner_port=cleaner_port,
                            pack_id=str(rule_rev["pack_id"]),
                            pack_version=str(rule_rev["pack_version"]),
                            source_id=str(snap["source_id"]),
                            source_key=str(snap["source_key"]),
                            rights_tags=list(snap["rights_tags"] or ()),
                        )
                    if recomp_rev is not None:
                        _bump(recomposed_snapshots=1, heads_updated=1)
                        return

            if kinds_override is not None:
                kinds = [str(k).strip() for k in kinds_override if str(k).strip()]
            else:
                kinds = cleaner_port.select_micro_arbiters(ambiguities, tiered=(routing_mode == "tiered"))
            if not kinds:
                if not dry_run:
                    with database.tx() as conn:
                        if computed_missing_sha and snap_body_sha:
                            conn.execute(
                                text("""
                                    INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                                    VALUES (:sid, :b)
                                    ON CONFLICT (snapshot_id) DO NOTHING
                                """),
                                {"b": snap_body_sha, "sid": sid},
                            )
                        if has_active_overlays:
                            recomp_rev = recompose_snapshot_with_active_overlays(
                                conn,
                                snapshot_id=sid,
                                pipeline_version=str(snap["pipeline_version"]),
                                rule_revision_id=str(rule_rev["id"]),
                                rule_fact=rule_fact,
                                doc=doc,
                                cleaner_port=cleaner_port,
                                pack_id=str(rule_rev["pack_id"]),
                                pack_version=str(rule_rev["pack_version"]),
                                source_id=str(snap["source_id"]),
                                source_key=str(snap["source_key"]),
                                rights_tags=list(snap["rights_tags"] or ()),
                            )
                            if recomp_rev is not None:
                                _bump(recomposed_snapshots=1, heads_updated=1)
                                return
                        conn.execute(
                            text("""
                                INSERT INTO public.evd_snapshot_heads (
                                    snapshot_id, rule_revision_id, overlay_id, active_overlay_ids,
                                    effective_revision_id, gap_class, ambiguous_flags, updated_at
                                ) VALUES (
                                    :sid, :rrev, NULL, '[]'::jsonb,
                                    :rrev, 'none', '[]'::jsonb, now()
                                )
                                ON CONFLICT (snapshot_id) DO UPDATE SET
                                    rule_revision_id      = EXCLUDED.rule_revision_id,
                                    overlay_id            = NULL,
                                    active_overlay_ids    = '[]'::jsonb,
                                    effective_revision_id = EXCLUDED.effective_revision_id,
                                    gap_class             = 'none',
                                    ambiguous_flags       = '[]'::jsonb,
                                    updated_at            = now()
                            """),
                            {"sid": sid, "rrev": str(rule_rev["id"])},
                        )
                    _bump(zero_token_checkpoints=1)
                return

            # Phase 2: Check persistent body_sha256 raw proposal vault FIRST; ZERO PG tx during HTTP LLM calls
            results: list[dict[str, Any]] = []
            skipped_kinds = 0
            errors_here = 0
            all_cache_hits = True
            for kind in kinds:
                if stop_event.is_set():
                    break
                force_refresh_kind = bool(
                    explicit_target_sids
                    and kinds_override is not None
                    and kind in existing_active_kinds
                )
                cached_prop: dict[str, Any] | None = None
                if not force_refresh_kind and snap_body_sha:
                    pver = cleaner_port.prompt_version_for_kind(kind)
                    with database.tx() as conn:
                        conn.execute(text("SET TRANSACTION READ ONLY"))
                        cached_prop = load_raw_llm_proposal(
                            conn,
                            body_sha256=snap_body_sha,
                            micro_schema_kind=kind,
                            prompt_ver=pver,
                        )
                if cached_prop is not None:
                    out = cleaner_port.verify_raw_proposal(
                        kind,
                        doc,
                        rule_fact,
                        cached_prop["raw_candidate_json"],
                        model=cached_prop["model"],
                        reasoning_effort=cached_prop["reasoning_effort"],
                        prompt_ver=pver,
                    )
                    out["proposal_id"] = cached_prop["proposal_id"]
                    out["_overwrite_proposal"] = False
                    _bump(proposal_cache_hits=1)
                    results.append(out)
                    continue

                skip_budget = is_mirror and group_proposer.has_cached(kind)
                reservation_id: str | None = None
                if not dry_run and daily_token_budget is not None and not skip_budget:
                    if reserve_tokens_per_call is not None:
                        est_tokens = int(reserve_tokens_per_call)
                    else:
                        base_est = int(cleaner_port.estimated_tokens_for_kind(kind))
                        if kind == "full_notice_enrichment":
                            max_tbl_rows = max(
                                (len(b.get("rows") or ()) for b in doc.blocks if isinstance(b, Mapping) and b.get("kind") == "table"),
                                default=0,
                            )
                            total_doc_chars = sum(
                                len(str(b.get("text") or "")) if b.get("kind") != "table" else sum(
                                    len(str(c.get("text") or "")) for r in (b.get("rows") or ()) if isinstance(r, list) for c in r if isinstance(c, Mapping)
                                )
                                for b in doc.blocks
                                if isinstance(b, Mapping)
                            )
                            if max_tbl_rows > 200 or total_doc_chars > 48_000:
                                extra_chunks = max(
                                    (max_tbl_rows - 200 + 99) // 100 if max_tbl_rows > 200 else 0,
                                    (total_doc_chars - 48_000 + 27_999) // 28_000 if total_doc_chars > 48_000 else 0,
                                )
                                est_tokens = base_est * min(7, 1 + max(1, extra_chunks))
                            else:
                                est_tokens = base_est
                        else:
                            est_tokens = base_est
                    with database.tx() as conn:
                        reservation_id, _ = reserve_daily_budget(
                            conn,
                            daily_token_budget=daily_token_budget,
                            snapshot_id=sid,
                            cleaner_version=f"proc.overlay-v3.{kind.replace('_', '-')}@3.0.0",
                            owner_id="overlay-v3",
                            estimated_tokens=est_tokens,
                        )
                    if reservation_id is None:
                        with lock:
                            summary["budget_exhausted"] = True
                        stop_event.set()
                        break
                group_proposer.set_current_kind(kind)
                out = cleaner_port.arbitrate_micro(kind, doc, rule_fact, group_proposer, stop_event=stop_event)
                out["_overwrite_proposal"] = force_refresh_kind
                cache_hit = not bool(group_proposer.had_live_call)
                if not cache_hit:
                    all_cache_hits = False
                    if out.get("status") in ("ok", "error"):
                        _bump(llm_calls=1)
                u = out.get("usage") or {}
                in_tok = int(u.get("input_tokens") or 0)
                out_tok = int(u.get("output_tokens") or 0)
                reas_tok = int(u.get("reasoning_tokens") or 0)
                _bump(input_tokens=in_tok, output_tokens=out_tok, reasoning_tokens=reas_tok)
                if reservation_id is not None:
                    with database.tx() as conn:
                        if out.get("status") == "ok":
                            settle_daily_budget(conn, reservation_id, actual_tokens=max(0, in_tok + max(out_tok, reas_tok)))
                        else:
                            release_daily_budget(conn, reservation_id)
                if out.get("status") == "ok":
                    results.append(out)
                elif out.get("status") == "skipped":
                    skipped_kinds += 1
                elif out.get("status") == "error":
                    errors_here += 1
                    _bump(errors=1)

            if not results:
                if skipped_kinds > 0 and errors_here == 0 and not dry_run and not has_active_overlays:
                    with database.tx() as conn:
                        if computed_missing_sha and snap_body_sha:
                            conn.execute(
                                text("""
                                    INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                                    VALUES (:sid, :b)
                                    ON CONFLICT (snapshot_id) DO NOTHING
                                """),
                                {"b": snap_body_sha, "sid": sid},
                            )
                        conn.execute(
                            text("""
                                INSERT INTO public.evd_snapshot_heads (
                                    snapshot_id, rule_revision_id, overlay_id, active_overlay_ids,
                                    effective_revision_id, gap_class, ambiguous_flags, updated_at
                                ) VALUES (
                                    :sid, :rrev, NULL, '[]'::jsonb,
                                    :rrev, 'empty_digest', CAST(:flags AS jsonb), now()
                                )
                                ON CONFLICT (snapshot_id) DO UPDATE SET
                                    rule_revision_id      = EXCLUDED.rule_revision_id,
                                    effective_revision_id = COALESCE(evd_snapshot_heads.effective_revision_id, EXCLUDED.effective_revision_id),
                                    gap_class             = 'empty_digest',
                                    ambiguous_flags       = EXCLUDED.ambiguous_flags,
                                    updated_at            = now()
                            """),
                            {
                                "sid": sid,
                                "rrev": str(rule_rev["id"]),
                                "flags": json.dumps(list(ambiguities), ensure_ascii=False),
                            },
                        )
                    _bump(zero_token_checkpoints=1)
                return
            _bump(arbitrated_snapshots=1)
            if is_mirror and all_cache_hits:
                _bump(mirror_propagated_snapshots=1)
            if dry_run:
                return

            # Phase 3: load prior active overlays of OTHER kinds so multi-round arbitration composes additively
            new_kinds = [str(out["micro_schema_kind"]) for out in results]
            pipeline_version = str(snap["pipeline_version"])
            with database.tx() as conn:
                prior_oids, prior_ov_facts = _load_active_overlays(conn, sid, exclude_kinds=new_kinds)

            merged_ov_ev: dict[str, dict[str, Any]] = dict(existing_evs)
            ov_facts_list: list[Mapping[str, Any]] = list(prior_ov_facts)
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
                ambiguities=ambiguities,
            )
            with database.tx() as conn:
                if computed_missing_sha and snap_body_sha:
                    conn.execute(
                        text("""
                            INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                            VALUES (:sid, :b)
                            ON CONFLICT (snapshot_id) DO NOTHING
                        """),
                        {"b": snap_body_sha, "sid": sid},
                    )
                persisted_oids: list[str] = []
                for out in results:
                    prop_id = out.get("proposal_id")
                    if prop_id is None and isinstance(out.get("raw_candidate"), Mapping) and snap_body_sha:
                        prop_id = persist_raw_llm_proposal(
                            conn,
                            body_sha256=snap_body_sha,
                            pack_id=str(rule_rev["pack_id"]),
                            micro_schema_kind=str(out["micro_schema_kind"]),
                            prompt_ver=str(out["prompt_ver"]),
                            model=str(out["model"]),
                            reasoning_effort=str(out["reasoning_effort"]),
                            input_digest_sha256=str(out.get("input_digest_sha256") or ""),
                            raw_candidate_json=out["raw_candidate"],
                            usage=out.get("usage") or {},
                            latency_ms=int(out.get("latency_ms") or 0),
                            overwrite=bool(out.get("_overwrite_proposal")),
                        )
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
                        proposal_id=str(prop_id) if prop_id else None,
                    )
                    persisted_oids.append(oid)
                    _bump(overlays_persisted=1)
                if not composed.fell_back_to_rule:
                    all_active_oids = [*prior_oids, *persisted_oids]
                    materialize_composed_head(
                        conn,
                        snapshot_id=sid,
                        pipeline_version=pipeline_version,
                        rule_revision_id=str(rule_rev["id"]),
                        composed_fact=composed.composed_fact,
                        evidence_records=composed.evidence,
                        pack_id=str(rule_rev["pack_id"]),
                        pack_version=str(rule_rev["pack_version"]),
                        extractor_ref=_overlay_extractor_ref(
                            all_active_oids,
                            rule_revision_id=str(rule_rev["id"]),
                            composed_fact=composed.composed_fact,
                        ),
                        source_id=str(snap["source_id"]),
                        source_key=str(snap["source_key"]),
                        rights_tags=list(snap["rights_tags"] or ()),
                        gap_class="none" if not ambiguities else "arbitrated",
                        ambiguous_flags=ambiguities,
                        overlay_id=all_active_oids[-1],
                        active_overlay_ids=all_active_oids,
                    )
                    _bump(heads_updated=1)

    def _process_group(leader_sid: str, mirror_sids: Sequence[str]) -> None:
        if stop_event.is_set():
            return
        group_proposer = _GroupMirrorProposer(proposer)
        _process_one(leader_sid, group_proposer, is_mirror=False)
        for msid in mirror_sids:
            if stop_event.is_set():
                break
            _process_one(msid, group_proposer, is_mirror=True)

    batch = target_sids[:cap]
    groups: list[tuple[str, list[str]]] = []
    if batch:
        meta_by_sid: dict[str, tuple[str | None, str]] = {}
        if dedup_body_sha256 or propagate_mirrors:
            with reqctx.use(base_ctx), database.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                for row_sid, row_sha, row_nt in conn.execute(
                    text("""
                        SELECT s.id, COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256,
                               COALESCE((
                                   SELECT r.facts->0->>'notice_type'
                                   FROM public.evd_extraction_revisions r
                                   WHERE r.snapshot_id = s.id
                                     AND r.extractor NOT LIKE 'proc.overlay-v3.%'
                                     AND r.extractor NOT LIKE '%.overlay-v3@%'
                                     AND r.extractor NOT LIKE 'proc.retract.%'
                                     AND jsonb_array_length(r.facts) > 0
                                   ORDER BY r.created_at DESC, r.id DESC
                                   LIMIT 1
                               ), '') AS notice_type
                        FROM public.evd_snapshots s
                        LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                        WHERE s.id = ANY(CAST(:ids AS text[]))
                    """),
                    {"ids": batch},
                ).all():
                    meta_by_sid[str(row_sid)] = (str(row_sha) if row_sha else None, str(row_nt or ""))

        key_to_group_idx: dict[str, int] = {}
        shas_for_lookup: set[str] = set()
        for sid in batch:
            sha, nt = meta_by_sid.get(sid, (None, ""))
            gkey = f"{sha}|{nt}" if sha else ""
            if dedup_body_sha256 and gkey:
                if gkey in key_to_group_idx:
                    groups[key_to_group_idx[gkey]][1].append(sid)
                    continue
                key_to_group_idx[gkey] = len(groups)
                shas_for_lookup.add(sha)  # type: ignore[arg-type]
            elif gkey and gkey not in key_to_group_idx:
                key_to_group_idx[gkey] = len(groups)
                shas_for_lookup.add(sha)  # type: ignore[arg-type]
            groups.append((sid, []))

        if propagate_mirrors and shas_for_lookup:
            src_extra = "AND s.source_id = :source_id" if src_filter else ""
            sib_params: dict[str, Any] = {
                "shas": sorted(shas_for_lookup),
                "in_batch": batch,
            }
            if src_filter:
                sib_params["source_id"] = src_filter
            with reqctx.use(base_ctx), database.tx() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                sib_rows = conn.execute(
                    text(f"""
                        WITH latest AS (
                            SELECT DISTINCT ON (s.source_id, s.source_key)
                                s.id, COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256
                            FROM public.evd_snapshots s
                            LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                            WHERE COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) = ANY(CAST(:shas AS text[]))
                              AND s.source_key NOT LIKE 'boq:%'
                              AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'
                              {src_extra}
                            ORDER BY s.source_id, s.source_key, s.seq DESC
                        ),
                        sib_rule AS (
                            SELECT DISTINCT ON (r.snapshot_id)
                                r.snapshot_id,
                                COALESCE(r.facts->0->>'notice_type', '') AS notice_type
                            FROM public.evd_extraction_revisions r
                            JOIN latest l ON l.id = r.snapshot_id
                            WHERE jsonb_array_length(r.facts) > 0
                              AND r.extractor NOT LIKE 'proc.overlay-v3.%'
                              AND r.extractor NOT LIKE '%.overlay-v3@%'
                              AND r.extractor NOT LIKE 'proc.retract.%'
                            ORDER BY r.snapshot_id, r.created_at DESC, r.id DESC
                        )
                        SELECT l.body_sha256, sr.notice_type, l.id
                        FROM latest l
                        JOIN sib_rule sr ON sr.snapshot_id = l.id
                        LEFT JOIN public.evd_snapshot_heads h ON h.snapshot_id = l.id
                        WHERE h.snapshot_id IS NULL
                          AND NOT (l.id = ANY(CAST(:in_batch AS text[])))
                        ORDER BY l.id ASC
                    """),
                    sib_params,
                ).all()
            seen_mirrors: set[str] = set(batch)
            for row_sha, row_nt, sib_id in sib_rows:
                sib_s = str(sib_id)
                gkey = f"{row_sha}|{row_nt}"
                if sib_s in seen_mirrors:
                    continue
                idx = key_to_group_idx.get(gkey)
                if idx is not None:
                    groups[idx][1].append(sib_s)
                    seen_mirrors.add(sib_s)

    if n_workers <= 1 or len(groups) <= 1:
        for leader_sid, mirror_sids in groups:
            if stop_event.is_set():
                break
            _process_group(leader_sid, mirror_sids)
    else:
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = [pool.submit(_process_group, leader_sid, mirror_sids) for leader_sid, mirror_sids in groups]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    _bump(errors=1)
                    log.warning("micro_arbitrate worker error: %s: %s", type(exc).__name__, str(exc)[:200])
    return summary


# ---------- Zero-Token Maintenance & Re-Verification Operations (0 LLM Tokens) ----------


def backfill_missing_body_sha256(
    database: Any,
    object_store: Any,
    *,
    limit: int = 10000,
    source_id: str | None = None,
) -> dict[str, int]:
    """Stream-compute missing body_sha256 into append-only `evd_snapshot_body_hashes` at 0 tokens."""
    stats = {"scanned": 0, "updated": 0, "errors": 0}
    if limit <= 0:
        return stats
    base_ctx = reqctx.get() or reqctx.service(NAME)
    with reqctx.use(base_ctx):
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    SELECT s.id, s.document_ref
                    FROM public.evd_snapshots s
                    LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                    WHERE (s.body_sha256 IS NULL OR s.body_sha256 = '')
                      AND bh.snapshot_id IS NULL
                      AND s.source_key NOT LIKE 'boq:%'
                      AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'
                      AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                    ORDER BY s.observed_at DESC, s.id DESC
                    LIMIT :lim
                """),
                {"source_id": source_id, "lim": int(limit)},
            ).all()
        inserts: list[dict[str, str]] = []
        for sid, dref in rows:
            stats["scanned"] += 1
            try:
                raw_doc = object_store.get(str(dref))
                doc_dict = json.loads(raw_doc.decode("utf-8"))
                bsha, _, _ = body_fingerprint_from_document(doc_dict)
                if bsha:
                    inserts.append({"sid": str(sid), "bsha": str(bsha)})
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                log.warning("backfill_body_sha256 failed snapshot=%s error=%s", sid, exc)
            if len(inserts) >= 500:
                with database.tx() as conn:
                    conn.execute(
                        text("""
                            INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                            VALUES (:sid, :bsha)
                            ON CONFLICT (snapshot_id) DO NOTHING
                        """),
                        inserts,
                    )
                stats["updated"] += len(inserts)
                inserts.clear()
        if inserts:
            with database.tx() as conn:
                conn.execute(
                    text("""
                        INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256)
                        VALUES (:sid, :bsha)
                        ON CONFLICT (snapshot_id) DO NOTHING
                    """),
                    inserts,
                )
            stats["updated"] += len(inserts)
    return stats


def _load_latest_rule_revision_row(conn: Connection, snapshot_id: str) -> Mapping[str, Any] | None:
    row = conn.execute(
        text("""
            SELECT id, pack_id, pack_version, extractor, facts
            FROM public.evd_extraction_revisions
            WHERE snapshot_id = :sid
              AND extractor NOT LIKE 'proc.llm-cleaner@%'
              AND extractor NOT LIKE 'proc.overlay-v3.%'
              AND extractor NOT LIKE '%.overlay-v3@%'
              AND extractor NOT LIKE 'proc.retract.%'
              AND jsonb_array_length(facts) > 0
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """),
        {"sid": snapshot_id},
    ).mappings().first()
    return row


def _load_legacy_base_revision_row(conn: Connection, snapshot_id: str) -> Mapping[str, Any] | None:
    """Fallback base revision for legacy snapshots whose base was `proc.llm-cleaner@*`."""
    row = conn.execute(
        text("""
            SELECT er.id, er.pack_id, er.pack_version, er.extractor, er.facts
            FROM public.evd_snapshot_heads h
            JOIN public.evd_extraction_revisions er ON er.id = h.rule_revision_id
            WHERE h.snapshot_id = :sid
              AND er.extractor NOT LIKE 'proc.overlay-v3.%'
              AND er.extractor NOT LIKE '%.overlay-v3@%'
              AND er.extractor NOT LIKE 'proc.retract.%'
              AND jsonb_array_length(er.facts) > 0
            LIMIT 1
        """),
        {"sid": snapshot_id},
    ).mappings().first()
    if row is not None:
        return row
    return conn.execute(
        text("""
            SELECT id, pack_id, pack_version, extractor, facts
            FROM public.evd_extraction_revisions
            WHERE snapshot_id = :sid
              AND extractor LIKE 'proc.llm-cleaner@%'
              AND jsonb_array_length(facts) > 0
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """),
        {"sid": snapshot_id},
    ).mappings().first()


def reverify_proposals_zero_token(
    database: Any,
    object_store: Any,
    packs_dir: str | Path,
    *,
    limit: int = 5000,
    kinds: Sequence[str] | None = None,
    source_id: str | None = None,
    snapshot_ids: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-run local deterministic verification & composition from stored `evd_llm_raw_proposals` at 0 LLM tokens."""
    cleaner_port = evd_packs.load_enrichment_cleaner(packs_dir)
    if cleaner_port is None:
        raise RuntimeError(f"no enrichment_cleaner registered under {packs_dir}")
    summary: dict[str, Any] = {
        "scanned": 0,
        "reverified_snapshots": 0,
        "overlays_persisted": 0,
        "heads_updated": 0,
        "unchanged_heads": 0,
        "errors": 0,
        "dry_run": dry_run,
    }
    if limit <= 0:
        return summary
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    clean_kinds = [str(k).strip() for k in (kinds or ()) if str(k).strip()]
    base_ctx = reqctx.get() or reqctx.service(NAME)
    with reqctx.use(base_ctx):
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            cand_sids = list(
                conn.execute(
                    text("""
                        WITH latest AS (
                            SELECT DISTINCT ON (s.source_id, s.source_key)
                                s.id, COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256, s.observed_at
                            FROM public.evd_snapshots s
                            LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                            WHERE COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) IS NOT NULL
                              AND COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) <> ''
                              AND s.source_key NOT LIKE 'boq:%'
                              AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'
                              AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                              AND (CAST(:sids AS text[]) IS NULL OR s.id = ANY(CAST(:sids AS text[])))
                            ORDER BY s.source_id, s.source_key, s.seq DESC
                        )
                        SELECT l.id
                        FROM latest l
                        WHERE EXISTS (
                            SELECT 1 FROM public.evd_llm_raw_proposals p
                            WHERE p.body_sha256 = l.body_sha256
                              AND (CAST(:kinds AS text[]) IS NULL OR p.micro_schema_kind = ANY(CAST(:kinds AS text[])))
                        )
                        ORDER BY l.observed_at DESC, l.id DESC
                        LIMIT :lim
                    """),
                    {
                        "source_id": source_id,
                        "sids": target_sids if snapshot_ids is not None else None,
                        "kinds": clean_kinds if clean_kinds else None,
                        "lim": int(limit),
                    },
                ).scalars().all()
            )

        for sid_raw in cand_sids:
            sid = str(sid_raw)
            summary["scanned"] += 1
            try:
                with database.tx() as conn:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                    snap = conn.execute(
                        text("""
                            SELECT s.id, s.source_id, s.source_key, s.rights_tags, s.document_ref, s.pipeline_version,
                                   COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256
                            FROM public.evd_snapshots s
                            LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                            WHERE s.id = :sid
                        """),
                        {"sid": sid},
                    ).mappings().first()
                    if snap is None or not snap.get("body_sha256"):
                        continue
                    rule_rev = _load_latest_rule_revision_row(conn, sid) or _load_legacy_base_revision_row(conn, sid)
                    if rule_rev is None:
                        continue
                    props = list(
                        conn.execute(
                            text("""
                                SELECT DISTINCT ON (micro_schema_kind)
                                    proposal_id, micro_schema_kind, prompt_ver, model, reasoning_effort, raw_candidate_json
                                FROM public.evd_llm_raw_proposals
                                WHERE body_sha256 = :bsha
                                  AND (CAST(:kinds AS text[]) IS NULL OR micro_schema_kind = ANY(CAST(:kinds AS text[])))
                                ORDER BY micro_schema_kind, created_at DESC
                            """),
                            {
                                "bsha": str(snap["body_sha256"]),
                                "kinds": clean_kinds if clean_kinds else None,
                            },
                        ).mappings().all()
                    )
                    if not props:
                        continue
                    existing_evs = _load_snapshot_evidence_records(conn, sid)
                    prev_head_row = conn.execute(
                        text("""
                            SELECT h.rule_revision_id, h.effective_revision_id, r.extractor AS effective_extractor
                            FROM public.evd_snapshot_heads h
                            LEFT JOIN public.evd_extraction_revisions r ON r.id = h.effective_revision_id
                            WHERE h.snapshot_id = :sid
                        """),
                        {"sid": sid},
                    ).mappings().first()
                    cur_active_by_kind = {
                        str(r["micro_schema_kind"]): (r["overlay_facts"], str(r["proposal_id"] or ""))
                        for r in conn.execute(
                            text("""
                                SELECT micro_schema_kind, overlay_facts, proposal_id
                                FROM public.evd_enrichment_overlays
                                WHERE snapshot_id = :sid AND status = 'active'
                            """),
                            {"sid": sid},
                        ).mappings().all()
                    }

                doc_dict = json.loads(object_store.get(str(snap["document_ref"])).decode("utf-8"))
                doc_dict["snapshot_ref"] = sid
                doc = Document(doc_dict)
                rule_fact = dict(rule_rev["facts"][0])
                ambiguities = cleaner_port.diagnose_ambiguities(doc, rule_fact)

                verified_results: list[dict[str, Any]] = []
                all_overlays_identical = (
                    prev_head_row is not None
                    and str(prev_head_row.get("rule_revision_id") or "") == str(rule_rev["id"])
                    and bool(prev_head_row.get("effective_revision_id"))
                )
                for p in props:
                    kind = str(p["micro_schema_kind"])
                    out = cleaner_port.verify_raw_proposal(
                        kind,
                        doc,
                        rule_fact,
                        dict(p["raw_candidate_json"]),
                        model=str(p["model"]),
                        reasoning_effort=str(p["reasoning_effort"]),
                        prompt_ver=str(p["prompt_ver"]),
                    )
                    out["proposal_id"] = str(p["proposal_id"])
                    out["prompt_ver"] = str(p["prompt_ver"])
                    if cur_active_by_kind.get(kind) != (out.get("overlay_facts") or {}, str(p["proposal_id"])):
                        all_overlays_identical = False
                    verified_results.append(out)

                summary["reverified_snapshots"] += 1
                if dry_run:
                    continue
                prev_head = str(prev_head_row["effective_revision_id"]) if (prev_head_row and prev_head_row.get("effective_revision_id")) else None
                if all_overlays_identical:
                    with database.tx() as conn:
                        prior_oids_all, prior_ov_facts_all = _load_active_overlays(conn, sid)
                    composed_chk = compose(
                        doc,
                        rule_fact,
                        prior_ov_facts_all,
                        cleaner_port=cleaner_port,
                        rule_evidence=existing_evs,
                        overlay_evidence=existing_evs,
                        ambiguities=ambiguities,
                    )
                    expected_ext = _overlay_extractor_ref(
                        prior_oids_all,
                        rule_revision_id=str(rule_rev["id"]),
                        composed_fact=composed_chk.composed_fact,
                    )
                    prev_ext = str((prev_head_row or {}).get("effective_extractor") or "")
                    if composed_chk.fell_back_to_rule or not prior_oids_all or expected_ext == prev_ext:
                        summary["unchanged_heads"] += 1
                        continue
                    with database.tx() as conn:
                        new_rev = materialize_composed_head(
                            conn,
                            snapshot_id=sid,
                            pipeline_version=str(snap["pipeline_version"]),
                            rule_revision_id=str(rule_rev["id"]),
                            composed_fact=composed_chk.composed_fact,
                            evidence_records=composed_chk.evidence,
                            pack_id=str(rule_rev["pack_id"]),
                            pack_version=str(rule_rev["pack_version"]),
                            extractor_ref=expected_ext,
                            source_id=str(snap["source_id"]),
                            source_key=str(snap["source_key"]),
                            rights_tags=list(snap["rights_tags"] or ()),
                            gap_class="none" if not ambiguities else "arbitrated",
                            ambiguous_flags=ambiguities,
                            overlay_id=prior_oids_all[-1],
                            active_overlay_ids=prior_oids_all,
                        )
                    if str(prev_head or "") == new_rev:
                        summary["unchanged_heads"] += 1
                    else:
                        summary["heads_updated"] += 1
                    continue

                new_kinds = [str(o["micro_schema_kind"]) for o in verified_results]
                with database.tx() as conn:
                    prior_oids, prior_ov_facts = _load_active_overlays(conn, sid, exclude_kinds=new_kinds)
                merged_ev = dict(existing_evs)
                ov_facts_list: list[Mapping[str, Any]] = list(prior_ov_facts)
                for o in verified_results:
                    merged_ev.update(o.get("evidence") or {})
                    if o.get("overlay_facts"):
                        ov_facts_list.append(o["overlay_facts"])

                composed = compose(
                    doc,
                    rule_fact,
                    ov_facts_list,
                    cleaner_port=cleaner_port,
                    rule_evidence=existing_evs,
                    overlay_evidence=merged_ev,
                    ambiguities=ambiguities,
                )
                with database.tx() as conn:
                    persisted_oids: list[str] = []
                    for o in verified_results:
                        ov_ev_only = {k: v for k, v in (o.get("evidence") or {}).items() if k in set(o.get("evidence_refs") or ())}
                        oid = persist_enrichment_overlay(
                            conn,
                            snapshot_id=sid,
                            pipeline_version=str(snap["pipeline_version"]),
                            base_rule_revision_id=str(rule_rev["id"]),
                            pack_id=str(rule_rev["pack_id"]),
                            micro_schema_kind=str(o["micro_schema_kind"]),
                            prompt_ver=str(o["prompt_ver"]),
                            model=str(o["model"]),
                            reasoning_effort=str(o["reasoning_effort"]),
                            overlay_facts=o.get("overlay_facts") or {},
                            evidence_records=ov_ev_only,
                            invariant_repairs=o.get("invariant_repairs") or (),
                            ambiguous_flags=ambiguities,
                            usage={"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                            latency_ms=0,
                            status="rejected" if composed.fell_back_to_rule else "active",
                            proposal_id=str(o["proposal_id"]),
                        )
                        persisted_oids.append(oid)
                        summary["overlays_persisted"] += 1
                    if not composed.fell_back_to_rule:
                        all_oids = [*prior_oids, *persisted_oids]
                        new_rev = materialize_composed_head(
                            conn,
                            snapshot_id=sid,
                            pipeline_version=str(snap["pipeline_version"]),
                            rule_revision_id=str(rule_rev["id"]),
                            composed_fact=composed.composed_fact,
                            evidence_records=composed.evidence,
                            pack_id=str(rule_rev["pack_id"]),
                            pack_version=str(rule_rev["pack_version"]),
                            extractor_ref=_overlay_extractor_ref(
                                all_oids,
                                rule_revision_id=str(rule_rev["id"]),
                                composed_fact=composed.composed_fact,
                            ),
                            source_id=str(snap["source_id"]),
                            source_key=str(snap["source_key"]),
                            rights_tags=list(snap["rights_tags"] or ()),
                            gap_class="none" if not ambiguities else "arbitrated",
                            ambiguous_flags=ambiguities,
                            overlay_id=all_oids[-1],
                            active_overlay_ids=all_oids,
                        )
                        if str(prev_head or "") == new_rev:
                            summary["unchanged_heads"] += 1
                        else:
                            summary["heads_updated"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["errors"] += 1
                log.warning("reverify_proposals failed snapshot=%s error=%s", sid, exc)
    return summary


def recompose_active_heads_zero_token(
    database: Any,
    object_store: Any,
    packs_dir: str | Path,
    *,
    limit: int = 5000,
    source_id: str | None = None,
    snapshot_ids: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-run `compose(Tier-A > Tier-B > Tier-C)` across snapshots with active overlays onto latest `rule_rev` at 0 tokens."""
    cleaner_port = evd_packs.load_enrichment_cleaner(packs_dir)
    if cleaner_port is None:
        raise RuntimeError(f"no enrichment_cleaner registered under {packs_dir}")
    summary: dict[str, Any] = {
        "scanned": 0,
        "heads_updated": 0,
        "unchanged_heads": 0,
        "errors": 0,
        "dry_run": dry_run,
    }
    if limit <= 0:
        return summary
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    base_ctx = reqctx.get() or reqctx.service(NAME)
    with reqctx.use(base_ctx):
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            cand_sids = list(
                conn.execute(
                    text("""
                        SELECT DISTINCT s.id, s.observed_at
                        FROM public.evd_snapshots s
                        JOIN public.evd_enrichment_overlays o ON o.snapshot_id = s.id AND o.status = 'active'
                        WHERE s.source_key NOT LIKE 'boq:%'
                          AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'
                          AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                          AND (CAST(:sids AS text[]) IS NULL OR s.id = ANY(CAST(:sids AS text[])))
                        ORDER BY s.observed_at DESC, s.id DESC
                        LIMIT :lim
                    """),
                    {
                        "source_id": source_id,
                        "sids": target_sids if snapshot_ids is not None else None,
                        "lim": int(limit),
                    },
                ).scalars().all()
            )
        for sid_raw in cand_sids:
            sid = str(sid_raw)
            summary["scanned"] += 1
            try:
                with database.tx() as conn:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                    snap = conn.execute(
                        text("""
                            SELECT id, source_id, source_key, rights_tags, document_ref, pipeline_version
                            FROM public.evd_snapshots WHERE id = :sid
                        """),
                        {"sid": sid},
                    ).mappings().first()
                    if snap is None:
                        continue
                    rule_rev = _load_latest_rule_revision_row(conn, sid) or _load_legacy_base_revision_row(conn, sid)
                    if rule_rev is None:
                        continue
                    prev_head = conn.execute(
                        text("SELECT effective_revision_id FROM public.evd_snapshot_heads WHERE snapshot_id = :sid"),
                        {"sid": sid},
                    ).scalar_one_or_none()
                if dry_run:
                    continue
                doc_dict = json.loads(object_store.get(str(snap["document_ref"])).decode("utf-8"))
                doc_dict["snapshot_ref"] = sid
                doc = Document(doc_dict)
                with database.tx() as conn:
                    new_rev = recompose_snapshot_with_active_overlays(
                        conn,
                        snapshot_id=sid,
                        pipeline_version=str(snap["pipeline_version"]),
                        rule_revision_id=str(rule_rev["id"]),
                        rule_fact=dict(rule_rev["facts"][0]),
                        doc=doc,
                        cleaner_port=cleaner_port,
                        pack_id=str(rule_rev["pack_id"]),
                        pack_version=str(rule_rev["pack_version"]),
                        source_id=str(snap["source_id"]),
                        source_key=str(snap["source_key"]),
                        rights_tags=list(snap["rights_tags"] or ()),
                    )
                if new_rev is None or str(prev_head or "") == new_rev:
                    summary["unchanged_heads"] += 1
                else:
                    summary["heads_updated"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["errors"] += 1
                log.warning("recompose_active_heads failed snapshot=%s error=%s", sid, exc)
    return summary


def bridge_legacy_llm_revisions(
    database: Any,
    object_store: Any,
    packs_dir: str | Path,
    *,
    limit: int = 5000,
    source_id: str | None = None,
    snapshot_ids: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Zero-token harvest of legacy `proc.llm-cleaner@*` enrichments into `full_legacy_bridge` overlays + heads."""
    cleaner_port = evd_packs.load_enrichment_cleaner(packs_dir)
    if cleaner_port is None:
        raise RuntimeError(f"no enrichment_cleaner registered under {packs_dir}")
    summary: dict[str, Any] = {
        "scanned": 0,
        "bridged": 0,
        "zero_token_checkpoints": 0,
        "heads_updated": 0,
        "errors": 0,
        "dry_run": dry_run,
    }
    if limit <= 0:
        return summary
    target_sids = list(dict.fromkeys(str(s).strip() for s in (snapshot_ids or ()) if str(s).strip()))
    base_ctx = reqctx.get() or reqctx.service(NAME)
    with reqctx.use(base_ctx):
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            cand_sids = list(
                conn.execute(
                    text("""
                        WITH latest AS (
                            SELECT DISTINCT ON (s.source_id, s.source_key)
                                s.id, s.observed_at
                            FROM public.evd_snapshots s
                            WHERE s.source_key NOT LIKE 'boq:%'
                              AND COALESCE(s.pipeline_version, '') NOT LIKE 'boq.att%'
                              AND (CAST(:source_id AS text) IS NULL OR s.source_id = CAST(:source_id AS text))
                              AND (CAST(:sids AS text[]) IS NULL OR s.id = ANY(CAST(:sids AS text[])))
                            ORDER BY s.source_id, s.source_key, s.seq DESC
                        )
                        SELECT l.id
                        FROM latest l
                        LEFT JOIN public.evd_snapshot_heads h ON h.snapshot_id = l.id
                        WHERE h.snapshot_id IS NULL
                          AND EXISTS (
                              SELECT 1 FROM public.evd_extraction_revisions r
                              WHERE r.snapshot_id = l.id
                                AND r.extractor LIKE 'proc.llm-cleaner@%'
                                AND r.quality_status <> 'suspect'
                                AND jsonb_array_length(r.facts) > 0
                          )
                        ORDER BY l.observed_at DESC, l.id DESC
                        LIMIT :lim
                    """),
                    {
                        "source_id": source_id,
                        "sids": target_sids if snapshot_ids is not None else None,
                        "lim": int(limit),
                    },
                ).scalars().all()
            )
        for sid_raw in cand_sids:
            sid = str(sid_raw)
            summary["scanned"] += 1
            try:
                with database.tx() as conn:
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                    snap = conn.execute(
                        text("""
                            SELECT s.id, s.source_id, s.source_key, s.rights_tags, s.document_ref, s.pipeline_version,
                                   COALESCE(NULLIF(s.body_sha256, ''), bh.body_sha256) AS body_sha256
                            FROM public.evd_snapshots s
                            LEFT JOIN public.evd_snapshot_body_hashes bh ON bh.snapshot_id = s.id
                            WHERE s.id = :sid
                        """),
                        {"sid": sid},
                    ).mappings().first()
                    if snap is None:
                        continue
                    legacy_rev = conn.execute(
                        text("""
                            SELECT id, pack_id, pack_version, extractor, facts
                            FROM public.evd_extraction_revisions
                            WHERE snapshot_id = :sid
                              AND extractor LIKE 'proc.llm-cleaner@%'
                              AND quality_status <> 'suspect'
                              AND jsonb_array_length(facts) > 0
                            ORDER BY created_at DESC, id DESC
                            LIMIT 1
                        """),
                        {"sid": sid},
                    ).mappings().first()
                    if legacy_rev is None:
                        continue
                    rule_rev = _load_latest_rule_revision_row(conn, sid)
                    base_rev = rule_rev if rule_rev is not None else legacy_rev
                    existing_evs = _load_snapshot_evidence_records(conn, sid)

                doc_dict = json.loads(object_store.get(str(snap["document_ref"])).decode("utf-8"))
                doc_dict["snapshot_ref"] = sid
                snap_body_sha = str(snap.get("body_sha256") or "").strip()
                computed_missing_sha = False
                if not snap_body_sha:
                    snap_body_sha, _, _ = body_fingerprint_from_document(doc_dict)
                    computed_missing_sha = bool(snap_body_sha)
                doc = Document(doc_dict)
                rule_fact = dict(base_rev["facts"][0])
                legacy_fact = dict(legacy_rev["facts"][0])
                ambiguities = cleaner_port.diagnose_ambiguities(doc, rule_fact)
                bridge_out = cleaner_port.build_legacy_bridge_overlay(doc, rule_fact, legacy_fact, existing_evs)

                if bridge_out.get("status") != "ok" or not bridge_out.get("overlay_facts"):
                    if not dry_run:
                        with database.tx() as conn:
                            if computed_missing_sha and snap_body_sha:
                                conn.execute(
                                    text("INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256) VALUES (:sid, :b) ON CONFLICT (snapshot_id) DO NOTHING"),
                                    {"b": snap_body_sha, "sid": sid},
                                )
                            conn.execute(
                                text("""
                                    INSERT INTO public.evd_snapshot_heads (
                                        snapshot_id, rule_revision_id, overlay_id, active_overlay_ids,
                                        effective_revision_id, gap_class, ambiguous_flags, updated_at
                                    ) VALUES (
                                        :sid, :rrev, NULL, '[]'::jsonb,
                                        :rrev, 'legacy_no_overlay', CAST(:flags AS jsonb), now()
                                    )
                                    ON CONFLICT (snapshot_id) DO NOTHING
                                """),
                                {
                                    "sid": sid,
                                    "rrev": str(base_rev["id"]),
                                    "flags": json.dumps(list(ambiguities), ensure_ascii=False),
                                },
                            )
                        summary["zero_token_checkpoints"] += 1
                    continue

                summary["bridged"] += 1
                if dry_run:
                    continue

                composed = compose(
                    doc,
                    rule_fact,
                    [bridge_out["overlay_facts"]],
                    cleaner_port=cleaner_port,
                    rule_evidence=existing_evs,
                    overlay_evidence=existing_evs,
                    ambiguities=ambiguities,
                )
                with database.tx() as conn:
                    if computed_missing_sha and snap_body_sha:
                        conn.execute(
                            text("INSERT INTO public.evd_snapshot_body_hashes (snapshot_id, body_sha256) VALUES (:sid, :b) ON CONFLICT (snapshot_id) DO NOTHING"),
                            {"b": snap_body_sha, "sid": sid},
                        )
                    ov_ev_only = {
                        k: v for k, v in (bridge_out.get("evidence") or {}).items()
                        if k in set(bridge_out.get("evidence_refs") or ())
                    }
                    oid = persist_enrichment_overlay(
                        conn,
                        snapshot_id=sid,
                        pipeline_version=str(snap["pipeline_version"]),
                        base_rule_revision_id=str(base_rev["id"]),
                        pack_id=str(base_rev["pack_id"]),
                        micro_schema_kind="full_legacy_bridge",
                        prompt_ver=str(bridge_out["prompt_ver"]),
                        model=str(legacy_rev["extractor"]),
                        reasoning_effort="none",
                        overlay_facts=bridge_out["overlay_facts"],
                        evidence_records=ov_ev_only,
                        invariant_repairs=bridge_out.get("invariant_repairs") or (),
                        ambiguous_flags=ambiguities,
                        usage={"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
                        latency_ms=0,
                        status="rejected" if composed.fell_back_to_rule else "active",
                    )
                    if not composed.fell_back_to_rule:
                        materialize_composed_head(
                            conn,
                            snapshot_id=sid,
                            pipeline_version=str(snap["pipeline_version"]),
                            rule_revision_id=str(base_rev["id"]),
                            composed_fact=composed.composed_fact,
                            evidence_records=composed.evidence,
                            pack_id=str(base_rev["pack_id"]),
                            pack_version=str(base_rev["pack_version"]),
                            extractor_ref=_overlay_extractor_ref(
                                [oid],
                                rule_revision_id=str(base_rev["id"]),
                                composed_fact=composed.composed_fact,
                            ),
                            source_id=str(snap["source_id"]),
                            source_key=str(snap["source_key"]),
                            rights_tags=list(snap["rights_tags"] or ()),
                            gap_class="none" if not ambiguities else "legacy_bridged",
                            ambiguous_flags=ambiguities,
                            overlay_id=oid,
                            active_overlay_ids=[oid],
                        )
                        summary["heads_updated"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["errors"] += 1
                log.warning("bridge_legacy_llm failed snapshot=%s error=%s", sid, exc)
    return summary
