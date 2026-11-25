"""Pure domain extraction and normalization for public procurement organization mentions.

Zero framework, database, Kafka, or kernel imports (import-linter R5).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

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
)
PublicOrgRole = Literal[
    "buyer",
    "agency",
    "project_owner",
    "winner",
    "candidate",
    "consortium_member",
    "supplier",
]
IdentityBasis = Literal["uscc", "name_only"]

NTC_ID_RE = re.compile(r"^ntc_[0-9A-HJKMNP-TV-Z]{26}$")
EV_ID_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
USCC_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")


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


def normalize_org_name(name: str) -> str:
    """Normalize whitespace and full-width parentheses/spaces while preserving Chinese text."""
    if not isinstance(name, str):
        return ""
    normalized = name.replace("\u3000", " ").replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", " ", normalized).strip()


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
        name_norm = normalize_org_name(name_raw)
        if not name_norm or len(name_norm.encode("utf-8")) > MAX_ORG_NAME_BYTES:
            return
        prov = org.get("prov")
        if not isinstance(prov, dict):
            return
        evidence_ref = prov.get("evidence_ref")
        if not isinstance(evidence_ref, str) or not EV_ID_RE.fullmatch(evidence_ref):
            return

        raw_uscc = org.get("uscc")
        uscc = raw_uscc if isinstance(raw_uscc, str) and USCC_RE.fullmatch(raw_uscc) else None

        pk = (fact_id, fact_version, role, field_path, name_raw)
        if pk in seen_keys:
            return
        seen_keys.add(pk)
        mentions.append(
            PublicOrgMention(
                fact_id=fact_id,
                fact_version=fact_version,
                source_id=source_id,
                role=role,
                name_raw=name_raw,
                name_norm=name_norm,
                uscc=uscc,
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

                members = br.get("consortium_members")
                if isinstance(members, list):
                    for m_idx, member in enumerate(members):
                        _collect(
                            member,
                            "consortium_member",
                            f"/lots/{lot_idx}/bid_results/{br_idx}/consortium_members/{m_idx}",
                        )

    if fact.get("notice_type") == "contract" and isinstance(fact.get("contract"), dict):
        _collect(fact["contract"].get("supplier"), "supplier", "/contract/supplier")

    return mentions
