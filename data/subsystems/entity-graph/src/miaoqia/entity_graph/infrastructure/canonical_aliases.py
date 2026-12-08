"""SQL persistence for ent_canonical_aliases and ent_brand_candidates."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Literal

from sqlalchemy import Connection, text

from ..domain.canonical_aliases import (
    BrandCandidate,
    BrandCandidateObservation,
    CanonicalAlias,
    CandidateStatus,
    EntityKind,
    prepare_brand_candidate,
)

MAX_SAMPLE_FACT_IDS = 20


def upsert_canonical_aliases(conn: Connection, aliases: list[CanonicalAlias]) -> int:
    """Idempotently upsert canonical alias entries into ent_canonical_aliases."""
    if not aliases:
        return 0
    rows = [
        {
            "entity_kind": a.entity_kind,
            "alias_norm": a.alias_norm,
            "alias_raw": a.alias_raw,
            "canonical_key": a.canonical_key,
            "canonical_name": a.canonical_name,
            "origin": a.origin,
            "confidence": a.confidence,
            "status": a.status,
            "evidence_fact_id": a.evidence_fact_id,
        }
        for a in aliases
    ]
    conn.execute(
        text("""
            INSERT INTO ent_canonical_aliases (
                entity_kind, alias_norm, alias_raw, canonical_key, canonical_name,
                origin, confidence, status, evidence_fact_id
            ) VALUES (
                :entity_kind, :alias_norm, :alias_raw, :canonical_key, :canonical_name,
                :origin, :confidence, :status, :evidence_fact_id
            )
            ON CONFLICT (entity_kind, alias_norm) DO UPDATE SET
                alias_raw = EXCLUDED.alias_raw,
                canonical_key = EXCLUDED.canonical_key,
                canonical_name = EXCLUDED.canonical_name,
                origin = CASE
                    WHEN ent_canonical_aliases.origin = 'manual_override' THEN 'manual_override'
                    ELSE EXCLUDED.origin
                END,
                confidence = EXCLUDED.confidence,
                status = CASE
                    WHEN ent_canonical_aliases.origin = 'manual_override' AND EXCLUDED.origin <> 'manual_override'
                        THEN ent_canonical_aliases.status
                    ELSE EXCLUDED.status
                END,
                evidence_fact_id = COALESCE(EXCLUDED.evidence_fact_id, ent_canonical_aliases.evidence_fact_id),
                updated_at = now()
            WHERE (
                ent_canonical_aliases.origin <> 'manual_override'
                OR EXCLUDED.origin = 'manual_override'
            ) AND (
                (ent_canonical_aliases.canonical_key, ent_canonical_aliases.canonical_name, ent_canonical_aliases.status)
                IS DISTINCT FROM (EXCLUDED.canonical_key, EXCLUDED.canonical_name, EXCLUDED.status)
                OR ent_canonical_aliases.alias_raw <> EXCLUDED.alias_raw
            )
        """),
        rows,
    )
    return len(rows)


def lookup_canonical_alias(conn: Connection, kind: EntityKind, alias_norm: str) -> CanonicalAlias | None:
    row = conn.execute(
        text("""
            SELECT entity_kind, alias_norm, alias_raw, canonical_key, canonical_name,
                   origin, confidence, status, evidence_fact_id
            FROM ent_canonical_aliases
            WHERE entity_kind = :kind AND alias_norm = :alias_norm AND status = 'active'
        """),
        {"kind": kind, "alias_norm": alias_norm},
    ).mappings().one_or_none()
    if row is None:
        return None
    return CanonicalAlias(
        entity_kind=row["entity_kind"],
        alias_norm=row["alias_norm"],
        alias_raw=row["alias_raw"],
        canonical_key=row["canonical_key"],
        canonical_name=row["canonical_name"],
        origin=row["origin"],
        confidence=float(row["confidence"]),
        status=row["status"],
        evidence_fact_id=row["evidence_fact_id"],
    )


def upsert_brand_candidate_observations(conn: Connection, observations: list[BrandCandidateObservation]) -> int:
    """Record Tier C unverified brand observations into ent_brand_candidates, capping sample_fact_ids at 20."""
    grouped: dict[str, dict] = {}
    for obs in observations:
        prepared = prepare_brand_candidate(obs)
        if prepared is None:
            continue
        cand_norm, sample_raw = prepared
        obs_ts = obs.observed_at.astimezone(timezone.utc) if obs.observed_at.tzinfo else obs.observed_at.replace(tzinfo=timezone.utc)
        cur = grouped.get(cand_norm)
        if cur is None:
            grouped[cand_norm] = {
                "candidate_norm": cand_norm,
                "sample_raw": sample_raw,
                "mention_count": 1,
                "buyer_inc": max(0, int(obs.distinct_buyer_increment)),
                "source_inc": max(0, int(obs.distinct_source_increment)),
                "fact_ids": [obs.fact_id] if obs.fact_id else [],
                "first_seen_at": obs_ts,
                "last_seen_at": obs_ts,
            }
        else:
            cur["mention_count"] += 1
            cur["buyer_inc"] += max(0, int(obs.distinct_buyer_increment))
            cur["source_inc"] += max(0, int(obs.distinct_source_increment))
            if obs.fact_id and obs.fact_id not in cur["fact_ids"] and len(cur["fact_ids"]) < MAX_SAMPLE_FACT_IDS:
                cur["fact_ids"].append(obs.fact_id)
            if obs_ts < cur["first_seen_at"]:
                cur["first_seen_at"] = obs_ts
            if obs_ts > cur["last_seen_at"]:
                cur["last_seen_at"] = obs_ts

    if not grouped:
        return 0

    for item in grouped.values():
        existing = conn.execute(
            text("SELECT sample_fact_ids FROM ent_brand_candidates WHERE candidate_norm = :cn FOR UPDATE"),
            {"cn": item["candidate_norm"]},
        ).scalar_one_or_none()
        merged_ids: list[str] = []
        if isinstance(existing, list):
            for fid in existing:
                if isinstance(fid, str) and fid not in merged_ids and len(merged_ids) < MAX_SAMPLE_FACT_IDS:
                    merged_ids.append(fid)
        for fid in item["fact_ids"]:
            if fid not in merged_ids and len(merged_ids) < MAX_SAMPLE_FACT_IDS:
                merged_ids.append(fid)

        conn.execute(
            text("""
                INSERT INTO ent_brand_candidates (
                    candidate_norm, sample_raw, status, promoted_canonical,
                    mention_count, distinct_buyer_count, distinct_source_count,
                    sample_fact_ids, first_seen_at, last_seen_at
                ) VALUES (
                    :candidate_norm, :sample_raw, 'pending', NULL,
                    :mention_count, :buyer_inc, :source_inc,
                    CAST(:sample_fact_ids AS jsonb), :first_seen_at, :last_seen_at
                )
                ON CONFLICT (candidate_norm) DO UPDATE SET
                    mention_count = ent_brand_candidates.mention_count + EXCLUDED.mention_count,
                    distinct_buyer_count = ent_brand_candidates.distinct_buyer_count + EXCLUDED.distinct_buyer_count,
                    distinct_source_count = ent_brand_candidates.distinct_source_count + EXCLUDED.distinct_source_count,
                    sample_fact_ids = COALESCE((
                        SELECT jsonb_agg(fid ORDER BY first_ord)
                        FROM (
                            SELECT fid, min(ord) AS first_ord
                            FROM (
                                SELECT elem AS fid, pos AS ord
                                FROM jsonb_array_elements_text(ent_brand_candidates.sample_fact_ids) WITH ORDINALITY AS a(elem, pos)
                                UNION ALL
                                SELECT elem AS fid, 1000000 + pos AS ord
                                FROM jsonb_array_elements_text(EXCLUDED.sample_fact_ids) WITH ORDINALITY AS b(elem, pos)
                            ) combined
                            GROUP BY fid
                            ORDER BY first_ord
                            LIMIT 20
                        ) capped
                    ), '[]'::jsonb),
                    first_seen_at = LEAST(ent_brand_candidates.first_seen_at, EXCLUDED.first_seen_at),
                    last_seen_at = GREATEST(ent_brand_candidates.last_seen_at, EXCLUDED.last_seen_at)
            """),
            {
                "candidate_norm": item["candidate_norm"],
                "sample_raw": item["sample_raw"],
                "mention_count": item["mention_count"],
                "buyer_inc": item["buyer_inc"],
                "source_inc": item["source_inc"],
                "sample_fact_ids": json.dumps(merged_ids),
                "first_seen_at": item["first_seen_at"],
                "last_seen_at": item["last_seen_at"],
            },
        )
    return len(grouped)


def list_brand_candidates(
    conn: Connection,
    *,
    status: CandidateStatus = "pending",
    limit: int = 50,
) -> list[BrandCandidate]:
    rows = conn.execute(
        text("""
            SELECT candidate_norm, sample_raw, status, promoted_canonical,
                   mention_count, distinct_buyer_count, distinct_source_count,
                   sample_fact_ids, first_seen_at, last_seen_at, reviewed_at, review_note
            FROM ent_brand_candidates
            WHERE status = :status
            ORDER BY mention_count DESC, last_seen_at DESC, candidate_norm ASC
            LIMIT :limit
        """),
        {"status": status, "limit": limit},
    ).mappings().all()
    return [
        BrandCandidate(
            candidate_norm=r["candidate_norm"],
            sample_raw=r["sample_raw"],
            status=r["status"],
            promoted_canonical=r["promoted_canonical"],
            mention_count=int(r["mention_count"]),
            distinct_buyer_count=int(r["distinct_buyer_count"]),
            distinct_source_count=int(r["distinct_source_count"]),
            sample_fact_ids=tuple(r["sample_fact_ids"] or ()),
            first_seen_at=r["first_seen_at"],
            last_seen_at=r["last_seen_at"],
            reviewed_at=r["reviewed_at"],
            review_note=r["review_note"],
        )
        for r in rows
    ]


def resolve_brand_candidate(
    conn: Connection,
    candidate_norm: str,
    *,
    new_status: Literal["promoted", "rejected_noise", "merged_alias"],
    promoted_canonical: str | None = None,
    review_note: str | None = None,
    evidence_fact_id: str | None = None,
) -> BrandCandidate | None:
    """Update a brand candidate's review decision and promote/merge it into ent_canonical_aliases if applicable."""
    if new_status in ("promoted", "merged_alias") and (not promoted_canonical or not promoted_canonical.strip()):
        raise ValueError("promoted_canonical is required when promoting or merging a brand candidate")
    clean_can = promoted_canonical.strip() if isinstance(promoted_canonical, str) else None
    row = conn.execute(
        text("""
            UPDATE ent_brand_candidates
            SET status = :status,
                promoted_canonical = :promoted_canonical,
                reviewed_at = now(),
                review_note = :review_note
            WHERE candidate_norm = :candidate_norm
            RETURNING candidate_norm, sample_raw, status, promoted_canonical,
                      mention_count, distinct_buyer_count, distinct_source_count,
                      sample_fact_ids, first_seen_at, last_seen_at, reviewed_at, review_note
        """),
        {
            "candidate_norm": candidate_norm,
            "status": new_status,
            "promoted_canonical": clean_can,
            "review_note": review_note,
        },
    ).mappings().one_or_none()
    if row is None:
        return None
    if new_status in ("promoted", "merged_alias") and clean_can:
        upsert_canonical_aliases(
            conn,
            [
                CanonicalAlias(
                    entity_kind="brand",
                    alias_norm=row["candidate_norm"],
                    alias_raw=row["sample_raw"],
                    canonical_key=clean_can.lower(),
                    canonical_name=clean_can,
                    origin="promoted_candidate",
                    confidence=0.95,
                    status="active",
                    evidence_fact_id=evidence_fact_id or ((row["sample_fact_ids"] or [None])[0]),
                )
            ],
        )
    return BrandCandidate(
        candidate_norm=row["candidate_norm"],
        sample_raw=row["sample_raw"],
        status=row["status"],
        promoted_canonical=row["promoted_canonical"],
        mention_count=int(row["mention_count"]),
        distinct_buyer_count=int(row["distinct_buyer_count"]),
        distinct_source_count=int(row["distinct_source_count"]),
        sample_fact_ids=tuple(row["sample_fact_ids"] or ()),
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
    )
