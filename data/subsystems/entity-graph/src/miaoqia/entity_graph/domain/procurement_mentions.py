"""Pure domain extraction and normalization for public procurement organization mentions.

Zero framework, database, Kafka, or kernel imports (import-linter R5).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from miaoqia.sdk.canon import (
    classify_brand,
    clean_org_name,
    extract_brands_from_text,
    filter_blocked_categories,
    has_explicit_consortium_cue,
    is_bare_generic_org_suffix,
    is_junk_org,
    split_consortium_orgs,
    strip_cjk_inner_spaces,
    to_halfwidth_ascii,
)

from .canonical_aliases import BrandCandidateObservation, normalize_alias_key

SOURCE_COVERAGE = "public_procurement_notice"
MAX_ORG_NAME_BYTES = 1024
VALID_ROLES = (
    "buyer",
    "agency",
    "project_owner",
    "winner",
    "candidate",
    "consortium_member",
    "supplier",
    "manufacturer",
)
PublicOrgRole = Literal[
    "buyer",
    "agency",
    "project_owner",
    "winner",
    "candidate",
    "consortium_member",
    "supplier",
    "manufacturer",
]
IdentityBasis = Literal["uscc", "name_only"]

NTC_ID_RE = re.compile(r"^ntc_[0-9A-HJKMNP-TV-Z]{26}$")
EV_ID_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
ORG_ID_RE = re.compile(r"^org_[0-9A-HJKMNP-TV-Z]{26}$")
USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def public_org_id_for(profile_key: str) -> str:
    """Deterministically derive an org_ ULID-shaped ID from a profile_key (bit-for-bit parity with ent 0004)."""
    if not isinstance(profile_key, str) or not profile_key:
        raise ValueError("profile_key must be non-empty")
    digest = hashlib.sha256(f"miaoqia:org_profile:v1:{profile_key}".encode("utf-8")).digest()
    return "org_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


@dataclass(frozen=True)
class PublicOrgMention:
    fact_id: str
    fact_version: int
    source_id: str
    role: PublicOrgRole
    name_raw: str
    name_norm: str
    uscc: str | None
    evidence_ref: str
    field_path: str
    observed_at: datetime
    recorded_at: datetime
    source_coverage: str = SOURCE_COVERAGE


@dataclass(frozen=True)
class PublicOrgProfile:
    profile_key: str
    identity_basis: IdentityBasis
    display_name: str
    name_norm: str
    uscc: str | None
    source_coverage: str
    mention_count: int
    award_count: int
    buyer_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    linked_org_id: str | None
    public_org_id: str = ""

    def __post_init__(self) -> None:
        if not self.public_org_id and self.profile_key:
            object.__setattr__(self, "public_org_id", public_org_id_for(self.profile_key))

    @property
    def canonical_org_id(self) -> str:
        return self.linked_org_id or self.public_org_id


def normalize_org_name(name: str) -> str:
    """Normalize whitespace, CJK inner spaces, and full-width ASCII while preserving Chinese text."""
    if not isinstance(name, str):
        return ""
    return strip_cjk_inner_spaces(to_halfwidth_ascii(name))


def _split_brand_surface_parts(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in raw:
        if ch in ("(", "（"):
            depth += 1
            cur.append(ch)
        elif ch in (")", "）"):
            if depth > 0:
                depth -= 1
            cur.append(ch)
        elif ch in ("、", "，", ",", "；", ";") or (ch in ("/", "／") and depth == 0):
            parts.append("".join(cur))
            cur.clear()
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def extract_tier_c_brand_candidates(fact: dict) -> list[BrandCandidateObservation]:
    """Extract strict Tier C (non-Tier A, non-Tier B) brand mentions for async candidate harvesting."""
    if not isinstance(fact, dict):
        return []
    fact_id = fact.get("id")
    if not isinstance(fact_id, str) or not NTC_ID_RE.fullmatch(fact_id):
        return []
    observed_at = _parse_timestamp(fact.get("observed_at"), "observed_at")
    title_obj = fact.get("title")
    title = title_obj.get("value", "") if isinstance(title_obj, dict) and isinstance(title_obj.get("value"), str) else ""

    raw_cats: list[str] = []
    for sc in fact.get("subject_categories") or []:
        if isinstance(sc, dict) and isinstance(sc.get("category"), dict):
            code = sc["category"].get("code")
            if isinstance(code, str) and code.strip():
                raw_cats.append(code.strip())
    for lot in fact.get("lots") or []:
        if isinstance(lot, dict):
            for item in lot.get("items") or []:
                if isinstance(item, dict):
                    for cat in item.get("categories") or []:
                        if isinstance(cat, dict) and isinstance(cat.get("code"), str) and cat["code"].strip():
                            raw_cats.append(cat["code"].strip())
    is_medical = "medical_equipment" in filter_blocked_categories(raw_cats, title)

    raw_brand_values: list[str] = []
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        for item in lot.get("items") or []:
            if isinstance(item, dict) and isinstance(item.get("brand_required"), dict):
                v = item["brand_required"].get("value")
                if isinstance(v, str) and v.strip():
                    raw_brand_values.append(v.strip())
        for collection_key in ("bid_results", "winners"):
            for entry in lot.get(collection_key) or []:
                if not isinstance(entry, dict):
                    continue
                for aitem in entry.get("awarded_items") or []:
                    if isinstance(aitem, dict) and isinstance(aitem.get("brand"), dict):
                        v = aitem["brand"].get("value")
                        if isinstance(v, str) and v.strip():
                            raw_brand_values.append(v.strip())
    contract = fact.get("contract")
    if isinstance(contract, dict):
        for citem in contract.get("items") or []:
            if isinstance(citem, dict) and isinstance(citem.get("brand"), dict):
                v = citem["brand"].get("value")
                if isinstance(v, str) and v.strip():
                    raw_brand_values.append(v.strip())

    out: list[BrandCandidateObservation] = []
    seen_norms: set[str] = set()
    for brand_val in raw_brand_values:
        for part in _split_brand_surface_parts(brand_val):
            cls = classify_brand(part, is_medical=is_medical)
            if cls.tier != "C":
                continue
            if extract_brands_from_text(part, is_medical=is_medical, strong_only=False):
                continue
            norm = normalize_alias_key("brand", part)
            if not norm or norm in seen_norms:
                continue
            seen_norms.add(norm)
            out.append(
                BrandCandidateObservation(
                    raw=part.strip(),
                    fact_id=fact_id,
                    observed_at=observed_at,
                    is_medical=is_medical,
                    distinct_buyer_increment=1,
                    distinct_source_increment=1,
                )
            )
    return out


def profile_key_for(name_raw: str, uscc: str | None) -> tuple[str, IdentityBasis]:
    """Compute (profile_key, identity_basis). USCC-bearing and name-only identities never merge."""
    if uscc is not None:
        if not isinstance(uscc, str) or not USCC_RE.fullmatch(uscc):
            raise ValueError(f"invalid USCC format: {uscc!r}")
        return f"uscc:{uscc}", "uscc"
    norm = normalize_org_name(name_raw)
    if not norm:
        raise ValueError("organization name_raw cannot be empty")
    if len(norm.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        raise ValueError(f"organization name exceeds maximum {MAX_ORG_NAME_BYTES} bytes")
    return f"name:{norm}", "name_only"


def _parse_timestamp(value: object, field_name: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, str) and value.strip():
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    raise ValueError(f"invalid or missing {field_name}: {value!r}")


def extract_procurement_org_mentions(fact: dict, *, source_id: str) -> list[PublicOrgMention]:
    """Extract verified organization mentions with exact evidence_ref and JSON Pointer field_path."""
    if not isinstance(fact, dict):
        raise ValueError("procurement fact must be a dict")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")

    fact_id = fact.get("id")
    if not isinstance(fact_id, str) or not NTC_ID_RE.fullmatch(fact_id):
        raise ValueError(f"invalid procurement notice id: {fact_id!r}")

    fact_version = fact.get("version")
    if type(fact_version) is not int or fact_version <= 0:
        raise ValueError(f"invalid procurement notice version: {fact_version!r}")

    observed_at = _parse_timestamp(fact.get("observed_at"), "observed_at")
    recorded_at = _parse_timestamp(fact.get("recorded_at"), "recorded_at")

    mentions: list[PublicOrgMention] = []
    seen_keys: set[tuple[str, int, str, str, str]] = set()

    def _collect(org: object, role: PublicOrgRole, field_path: str) -> None:
        if not isinstance(org, dict):
            return
        name_raw = org.get("name_raw")
        if not isinstance(name_raw, str) or not name_raw.strip():
            return
        if len(name_raw.encode("utf-8")) > MAX_ORG_NAME_BYTES:
            return
        prov = org.get("prov")
        if not isinstance(prov, dict):
            return
        evidence_ref = prov.get("evidence_ref")
        if not isinstance(evidence_ref, str) or not EV_ID_RE.fullmatch(evidence_ref):
            return

        parts = split_consortium_orgs(name_raw)
        if not parts:
            return
        raw_uscc = org.get("uscc")
        single_uscc = raw_uscc if len(parts) == 1 and isinstance(raw_uscc, str) and USCC_RE.fullmatch(raw_uscc) else None
        is_explicit_consortium = has_explicit_consortium_cue(name_raw)

        for part_idx, part in enumerate(parts):
            cleaned_part = clean_org_name(part)
            if not cleaned_part or is_junk_org(cleaned_part) or is_bare_generic_org_suffix(cleaned_part):
                continue
            if len(cleaned_part.encode("utf-8")) > MAX_ORG_NAME_BYTES:
                continue
            name_norm = normalize_org_name(cleaned_part)
            if not name_norm or len(name_norm.encode("utf-8")) > MAX_ORG_NAME_BYTES:
                continue
            eff_role: PublicOrgRole = (
                "consortium_member"
                if (role == "winner" and len(parts) > 1 and part_idx > 0 and is_explicit_consortium)
                else role
            )
            pk = (fact_id, fact_version, eff_role, field_path, cleaned_part)
            if pk in seen_keys:
                continue
            seen_keys.add(pk)
            mentions.append(
                PublicOrgMention(
                    fact_id=fact_id,
                    fact_version=fact_version,
                    source_id=source_id,
                    role=eff_role,
                    name_raw=cleaned_part,
                    name_norm=name_norm,
                    uscc=single_uscc,
                    evidence_ref=evidence_ref,
                    field_path=field_path,
                    observed_at=observed_at,
                    recorded_at=recorded_at,
                    source_coverage=SOURCE_COVERAGE,
                )
            )

    _collect(fact.get("buyer"), "buyer", "/buyer")
    _collect(fact.get("agency"), "agency", "/agency")
    _collect(fact.get("project_owner"), "project_owner", "/project_owner")

    lots = fact.get("lots")
    if isinstance(lots, list):
        for lot_idx, lot in enumerate(lots):
            if not isinstance(lot, dict):
                continue
            bid_results = lot.get("bid_results")
            if not isinstance(bid_results, list):
                continue
            for br_idx, br in enumerate(bid_results):
                if not isinstance(br, dict):
                    continue
                stage = br.get("stage")
                is_winner = br.get("is_winner")
                result_kind = br.get("result_kind")
                role: PublicOrgRole | None = None
                if stage == "award" and result_kind != "framework_shortlist" and is_winner is not False:
                    role = "winner"
                elif stage == "candidate" and is_winner is not True:
                    role = "candidate"
                if role is None:
                    continue
                _collect(br.get("bidder"), role, f"/lots/{lot_idx}/bid_results/{br_idx}/bidder")

                if role == "winner":
                    awarded_items = br.get("awarded_items")
                    if isinstance(awarded_items, list):
                        for item_idx, item in enumerate(awarded_items):
                            if isinstance(item, dict) and item.get("manufacturer") is not None:
                                _collect(
                                    item.get("manufacturer"),
                                    "manufacturer",
                                    f"/lots/{lot_idx}/bid_results/{br_idx}/awarded_items/{item_idx}/manufacturer",
                                )

                members = br.get("consortium_members")
                if isinstance(members, list):
                    member_role: PublicOrgRole = "consortium_member" if role == "winner" else "candidate"
                    for m_idx, member in enumerate(members):
                        _collect(
                            member,
                            member_role,
                            f"/lots/{lot_idx}/bid_results/{br_idx}/consortium_members/{m_idx}",
                        )

    if fact.get("notice_type") == "contract" and isinstance(fact.get("contract"), dict):
        _collect(fact["contract"].get("supplier"), "supplier", "/contract/supplier")
        for item_idx, item in enumerate(fact["contract"].get("items") or []):
            if isinstance(item, dict) and item.get("manufacturer") is not None:
                _collect(
                    item.get("manufacturer"),
                    "manufacturer",
                    f"/contract/items/{item_idx}/manufacturer",
                )

    return mentions
