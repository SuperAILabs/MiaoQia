"""Application workflows for entity-graph curated alias sync and async Tier C brand queue."""
from __future__ import annotations

from sqlalchemy import Connection

from ..domain.canonical_aliases import (
    BrandCandidate,
    BrandCandidateObservation,
    CandidateStatus,
    curated_canonical_aliases,
)
from ..infrastructure import canonical_aliases as store


def sync_curated_aliases(conn: Connection) -> int:
    """Idempotently sync curated YAML canonical aliases from canon_bundle.json into ent_canonical_aliases."""
    return store.upsert_canonical_aliases(conn, curated_canonical_aliases())


def record_unverified_brand_candidates(
    conn: Connection,
    observations: list[BrandCandidateObservation],
) -> int:
    """Persist Tier C unverified brand mentions from entity-graph async jobs/workers (never real-time hot path)."""
    return store.upsert_brand_candidate_observations(conn, observations)


def list_pending_brand_candidates(
    conn: Connection,
    *,
    status: CandidateStatus = "pending",
    limit: int = 50,
) -> list[BrandCandidate]:
    if type(limit) is not int or not (1 <= limit <= 500):
        raise ValueError(f"limit must be in [1, 500], got {limit!r}")
    return store.list_brand_candidates(conn, status=status, limit=limit)


def promote_brand_candidate(
    conn: Connection,
    candidate_norm: str,
    *,
    canonical_name: str,
    as_alias: bool = False,
    review_note: str | None = None,
    evidence_fact_id: str | None = None,
) -> BrandCandidate | None:
    """Promote or merge a pending Tier C candidate into ent_canonical_aliases."""
    return store.resolve_brand_candidate(
        conn,
        candidate_norm,
        new_status="merged_alias" if as_alias else "promoted",
        promoted_canonical=canonical_name,
        review_note=review_note,
        evidence_fact_id=evidence_fact_id,
    )
