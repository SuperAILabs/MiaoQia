"""Sidecar storage helpers for dom_notice_search_enrichments (M1.3b)."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import Connection, text

SEARCH_ENRICHMENT_FIELDS: tuple[str, ...] = (
    "search_keywords",
    "flexible_attributes",
    "decision_brief",
    "semantic_tags",
)


def has_search_enrichments_table(conn: Connection) -> bool:
    """Return True when public.dom_notice_search_enrichments exists in this schema."""
    return bool(
        conn.execute(
            text(
                "SELECT EXISTS ("
                "  SELECT 1 FROM information_schema.tables "
                "  WHERE table_schema = 'public' AND table_name = 'dom_notice_search_enrichments'"
                ")"
            )
        ).scalar_one()
    )


def strip_search_enrichments(fact: dict | None) -> dict | None:
    """Return shallow copy without search-enrichment keys for core value_hash comparison."""
    if not isinstance(fact, dict):
        return fact
    if not any(k in fact for k in SEARCH_ENRICHMENT_FIELDS):
        return fact
    return {k: v for k, v in fact.items() if k not in SEARCH_ENRICHMENT_FIELDS}


def split_search_enrichments(fact: dict) -> tuple[dict, dict, str]:
    """Split search-enrichment keys out of notice fact and return (core_fact, enrichments, sha256_hex)."""
    core: dict = {}
    enrichments: dict = {}
    for k, v in fact.items():
        if k in SEARCH_ENRICHMENT_FIELDS and v is not None:
            enrichments[k] = v
        elif k not in SEARCH_ENRICHMENT_FIELDS:
            core[k] = v
    digest = hashlib.sha256(
        json.dumps(enrichments, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return core, enrichments, digest


def enrichment_revision_applied(conn: Connection, fact_id: str, revision_ref: str) -> bool:
    """Return True if sidecar already recorded this exact revision_ref for fact_id."""
    if not has_search_enrichments_table(conn):
        return False
    row = conn.execute(
        text(
            "SELECT 1 FROM dom_notice_search_enrichments WHERE fact_id = :f AND revision_ref = :r"
        ),
        {"f": fact_id, "r": revision_ref},
    ).first()
    return row is not None


def upsert_notice_search_enrichments(
    conn: Connection,
    fact_id: str,
    enrichments: dict,
    enrichment_hash: str,
    revision_ref: str,
) -> bool:
    """Upsert or delete dom_notice_search_enrichments; return True iff sidecar state changed."""
    if not has_search_enrichments_table(conn):
        return False
    existing = conn.execute(
        text("SELECT enrichment_hash, revision_ref FROM dom_notice_search_enrichments WHERE fact_id = :f"),
        {"f": fact_id},
    ).first()
    if not enrichments:
        if existing is None:
            return False
        conn.execute(text("DELETE FROM dom_notice_search_enrichments WHERE fact_id = :f"), {"f": fact_id})
        return True
    if existing is not None and (str(existing[0]) == enrichment_hash or str(existing[1]) == revision_ref):
        return False
    params = {
        "f": fact_id,
        "sk": json.dumps(enrichments["search_keywords"], ensure_ascii=False) if "search_keywords" in enrichments else None,
        "fa": json.dumps(enrichments["flexible_attributes"], ensure_ascii=False) if "flexible_attributes" in enrichments else None,
        "db": json.dumps(enrichments["decision_brief"], ensure_ascii=False) if "decision_brief" in enrichments else None,
        "st": json.dumps(enrichments["semantic_tags"], ensure_ascii=False) if "semantic_tags" in enrichments else None,
        "rev": revision_ref,
        "h": enrichment_hash,
    }
    conn.execute(
        text("""
            INSERT INTO dom_notice_search_enrichments (
                fact_id, search_keywords, flexible_attributes, decision_brief, semantic_tags,
                revision_ref, enrichment_hash, updated_at
            )
            VALUES (
                :f,
                CAST(:sk AS jsonb),
                CAST(:fa AS jsonb),
                CAST(:db AS jsonb),
                CAST(:st AS jsonb),
                :rev,
                :h,
                now()
            )
            ON CONFLICT (fact_id) DO UPDATE SET
                search_keywords     = EXCLUDED.search_keywords,
                flexible_attributes = EXCLUDED.flexible_attributes,
                decision_brief      = EXCLUDED.decision_brief,
                semantic_tags       = EXCLUDED.semantic_tags,
                revision_ref        = EXCLUDED.revision_ref,
                enrichment_hash     = EXCLUDED.enrichment_hash,
                updated_at          = now()
        """),
        params,
    )
    return True


def fetch_notice_search_enrichments(conn: Connection, fact_ids: list[str]) -> dict[str, dict]:
    """Batch-load sidecar search enrichments keyed by fact_id."""
    if not fact_ids or not has_search_enrichments_table(conn):
        return {}
    uniq_ids = sorted({fid for fid in fact_ids if isinstance(fid, str) and fid})
    if not uniq_ids:
        return {}
    rows = conn.execute(
        text("""
            SELECT fact_id, search_keywords, flexible_attributes, decision_brief, semantic_tags
            FROM dom_notice_search_enrichments
            WHERE fact_id = ANY(:fids)
        """),
        {"fids": uniq_ids},
    ).mappings().all()
    out: dict[str, dict] = {}
    for row in rows:
        entry = {
            k: row[k]
            for k in SEARCH_ENRICHMENT_FIELDS
            if row.get(k) is not None
        }
        if entry:
            out[str(row["fact_id"])] = entry
    return out


def overlay_notice_enrichments(fact: dict, enrichment_row: dict | None) -> dict:
    """Return a shallow copy of notice fact overlaid with sidecar search enrichments (never mutates closure input)."""
    if not isinstance(fact, dict) or not enrichment_row:
        return fact
    out = dict(fact)
    for k in SEARCH_ENRICHMENT_FIELDS:
        if enrichment_row.get(k) is not None:
            out[k] = enrichment_row[k]
    return out
