"""Pure domain models and curated alias expansion for ent_canonical_aliases & ent_brand_candidates.

Zero framework, database, Kafka, or kernel imports (import-linter R5).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from miaoqia.sdk.canon import (
    classify_brand,
    clean_org_name,
    load_bundle,
    org_match_key,
    strip_cjk_inner_spaces,
    to_halfwidth_ascii,
)

EntityKind = Literal["brand", "org", "region", "taxonomy"]
AliasOrigin = Literal["curated_yaml", "uscc_derived", "promoted_candidate", "manual_override"]
AliasStatus = Literal["active", "deprecated", "rejected"]
CandidateStatus = Literal["pending", "promoted", "rejected_noise", "merged_alias"]


@dataclass(frozen=True)
class CanonicalAlias:
    entity_kind: EntityKind
    alias_norm: str
    alias_raw: str
    canonical_key: str
    canonical_name: str
    origin: AliasOrigin
    confidence: float = 1.0
    status: AliasStatus = "active"
    evidence_fact_id: str | None = None


@dataclass(frozen=True)
class BrandCandidateObservation:
    raw: str
    fact_id: str
    observed_at: datetime
    is_medical: bool = False
    distinct_buyer_increment: int = 0
    distinct_source_increment: int = 0


@dataclass(frozen=True)
class BrandCandidate:
    candidate_norm: str
    sample_raw: str
    status: CandidateStatus
    promoted_canonical: str | None
    mention_count: int
    distinct_buyer_count: int
    distinct_source_count: int
    sample_fact_ids: tuple[str, ...]
    first_seen_at: datetime
    last_seen_at: datetime
    reviewed_at: datetime | None = None
    review_note: str | None = None


def normalize_alias_key(kind: EntityKind, raw: str) -> str:
    """Compute canonical alias lookup key matching engine normalization per entity_kind."""
    if not isinstance(raw, str):
        return ""
    if kind == "org":
        cleaned = org_match_key(raw)
        if cleaned:
            return cleaned
        return strip_cjk_inner_spaces(raw).lower()
    if kind == "brand":
        return " ".join(to_halfwidth_ascii(raw).split()).lower()
    return " ".join(to_halfwidth_ascii(raw).split()).lower()


def curated_canonical_aliases() -> list[CanonicalAlias]:
    """Expand compiled canon_bundle.json into curated CanonicalAlias rows for ent_canonical_aliases."""
    bundle = load_bundle()
    out: list[CanonicalAlias] = []
    seen: set[tuple[str, str]] = set()

    def _add(entry: CanonicalAlias) -> None:
        key = (entry.entity_kind, entry.alias_norm)
        if entry.alias_norm and key not in seen:
            seen.add(key)
            out.append(entry)

    # 1. Brands (Tier A)
    for spec in bundle["brands"]["tier_a_brands"]:
        canonical = spec["canonical"]
        c_key = canonical.lower()
        for surface in [canonical, *spec["aliases"]]:
            anorm = normalize_alias_key("brand", surface)
            _add(CanonicalAlias(
                entity_kind="brand",
                alias_norm=anorm,
                alias_raw=surface,
                canonical_key=c_key,
                canonical_name=canonical,
                origin="curated_yaml",
            ))

    # 2. Orgs
    for spec in bundle["orgs"]["canonical_org_aliases"]:
        canonical = clean_org_name(spec["canonical"]) or spec["canonical"]
        c_key = org_match_key(canonical) or canonical.lower()
        for alias in spec["aliases"]:
            anorm = normalize_alias_key("org", alias)
            _add(CanonicalAlias(
                entity_kind="org",
                alias_norm=anorm,
                alias_raw=alias,
                canonical_key=c_key,
                canonical_name=canonical,
                origin="curated_yaml",
            ))

    # 3. Regions
    code_to_name = bundle["regions"]["code_to_name"]
    for name, code in bundle["regions"]["name_to_code"].items():
        anorm = normalize_alias_key("region", name)
        _add(CanonicalAlias(
            entity_kind="region",
            alias_norm=anorm,
            alias_raw=name,
            canonical_key=code,
            canonical_name=code_to_name.get(code, code),
            origin="curated_yaml",
        ))

    # 4. Taxonomy (prefixed with group: to avoid collisions across dimensions)
    tax = bundle["taxonomy"]
    for group_name in (
        "notice_types",
        "procurement_categories",
        "methods",
        "trading_systems",
        "evaluation_methods",
        "project_stages",
        "subject_categories",
    ):
        group = tax[group_name]
        labels = group["labels"]
        for alias, code in group["aliases"].items():
            anorm = f"{group_name}:{normalize_alias_key('taxonomy', alias)}"
            _add(CanonicalAlias(
                entity_kind="taxonomy",
                alias_norm=anorm,
                alias_raw=alias,
                canonical_key=f"{group_name}:{code}",
                canonical_name=labels.get(code, code),
                origin="curated_yaml",
            ))

    return out


def prepare_brand_candidate(obs: BrandCandidateObservation) -> tuple[str, str] | None:
    """Validate and classify a candidate observation; return (candidate_norm, sample_raw) only for Tier C."""
    res = classify_brand(obs.raw, is_medical=obs.is_medical)
    if res.tier != "C":
        return None
    sample_raw = " ".join(to_halfwidth_ascii(obs.raw).split()).strip()
    if not sample_raw:
        return None
    return sample_raw.lower(), sample_raw
