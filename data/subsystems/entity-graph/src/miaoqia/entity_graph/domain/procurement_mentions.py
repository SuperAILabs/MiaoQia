"""Pure domain extraction and normalization for public procurement organization mentions.

Zero framework, database, Kafka, or kernel imports (import-linter R5).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from miaoqia.sdk.canon import (
    brand_owner_orgs,
    classify_brand,
    clean_org_name,
    extract_brands_from_text,
    filter_blocked_categories,
    has_explicit_consortium_cue,
    has_real_org_suffix,
    is_bare_generic_org_suffix,
    is_conglomerate_shared_brand,
    is_junk_org,
    owner_brands_for_org,
    public_org_id_for,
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
_BRAND_ORIGIN_SUFFIX_RE = re.compile(
    r"\s*[/／]\s*(?:中国(?:大陆|台湾|香港)?|国产|进口|境内|境外|德国|美国|日本|瑞士|荷兰|韩国|英国|法国|意大利|瑞典|芬兰|丹麦|以色列|奥地利|比利时|爱尔兰|新加坡|澳大利亚|加拿大)\s*$"
)
_LEGAL_CORP_SUFFIX_RE = re.compile(r"(?:有限责任公司|股份有限公司|有限公司)$")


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
    source_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.public_org_id and self.profile_key:
            object.__setattr__(self, "public_org_id", public_org_id_for(self.profile_key))

    @property
    def canonical_org_id(self) -> str:
        return self.linked_org_id or self.public_org_id


_NON_ORG_PROSE_START_RE = re.compile(
    r"^(?:投标报价|通过初评的投标人|与评审有关的时间|④?证明材料|[①-⑩]|综合得分|评审得分|评标得分|中标金额|招标失败|某(?:部队|部|单位|公司|医院)(?:[,，\s]|$))"
)
_NON_ORG_PROSE_END_RE = re.compile(r"(?:垃圾清运服务|大厦\d+室)$")
_ADDR_NUMBER_COMMA_RE = re.compile(r"\d+号\s*[,，]")
_LEADING_ROLE_PREFIX_RE = re.compile(
    r"^(?:投标人名称|采购人名称|招标人名称|中标人名称|供应商名称)\s*[:：]\s*"
)
_PERSON_TITLE_LIST_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{1,2}(?:先生|女士|小姐|工|老师|主任|经理|总))"
    r"(?:[、,，\s]+[\u4e00-\u9fff]{1,2}(?:先生|女士|小姐|工|老师|主任|经理|总))*$"
)
_TRAILING_SCORE_PAREN_RE = re.compile(r"\s*[(（](?:评审总得分|综合排序|得分)[^)）]*[)）]\s*$")
_TRAILING_SCORE_COLON_RE = re.compile(r"\s*[:：]\s*(?:评标)?(?:综合)?得分.*$")
_TRAILING_STAMP_TAIL_RE = re.compile(r"[(（]\s*盖?章\s*[)）].*$")
_TRAILING_ALT_NAME_RE = re.compile(r"\s*第二名称\s*[:：].*$")
_TRAILING_USCC_RE = re.compile(r"\s*[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}$")
_DOUBLED_ORG_NAME_RE = re.compile(r"^(.{4,32}?)\1$")
_TRAILING_COMMA_META_RE = re.compile(
    r"\s*[,，]\s*(?:拟中标价|投标总|最终|三年期[^\n]{0,20}报价|含税报价|税率|资质等级|评审|综合).*$"
)
_TRAILING_PERSON_LIST_RE = re.compile(
    r"^(.+?(?:有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|事务所|医院|大学|中心|集团|局|委))\s*[,，]\s*[\u4e00-\u9fff]{2,4}(?:[、,，][\u4e00-\u9fff]{2,4}){0,4}$"
)
_PHONE_NUM_RE = re.compile(r"1[3-9]\d{9}")
_CONTACT_TAIL_SPLIT_RE = re.compile(r"\s*(?:联系人|联系电话|电话)\s*[:：]|\s+(?=1[3-9]\d{9}\b)")
_CONTACT_ORG_LEAD_RE = re.compile(
    r"^(.+(?:分公司|子公司|有限公司|有限责任公司|股份有限公司|研究院|设计院|研究所|事务所|医院|大学|中心|集团|局|委|中学|小学|敬老院|政府|公司))"
)
_CORP_COMMA_SAFE_RE = re.compile(
    r"(?i),\s*(?=(?:Co\.?\s*,?\s*)?Ltd\b|LIMITED\b|Inc\b|LLC\b|Co\.?(?:\b|$)|Corp\b|PLC\b|GmbH\b)"
)
_ORDINAL_PAREN_TAIL_RE = re.compile(r"\s*[(（]\d{1,2}[)）]\s*$")


def _sanitize_mention_org_names(raw: str) -> list[str]:
    """Sanitize noisy tails/prose and split comma-glued multi-org strings while preserving English corporate suffixes."""
    s = (raw or "").strip()
    if not s:
        return []
    if _NON_ORG_PROSE_START_RE.search(s) or _NON_ORG_PROSE_END_RE.search(s) or _ADDR_NUMBER_COMMA_RE.search(s):
        return []
    s = _LEADING_ROLE_PREFIX_RE.sub("", s).strip()
    s = _TRAILING_STAMP_TAIL_RE.sub("", s).strip()
    s = _TRAILING_SCORE_PAREN_RE.sub("", s).strip()
    s = _TRAILING_SCORE_COLON_RE.sub("", s).strip()
    s = _TRAILING_ALT_NAME_RE.sub("", s).strip()
    s = _TRAILING_USCC_RE.sub("", s).strip()
    s = _TRAILING_COMMA_META_RE.sub("", s).strip()
    s = _DOUBLED_ORG_NAME_RE.sub(r"\1", s).strip()
    if m_per := _TRAILING_PERSON_LIST_RE.match(s):
        s = m_per.group(1).strip()
    if not s or _NON_ORG_PROSE_START_RE.search(s) or _PERSON_TITLE_LIST_RE.fullmatch(s):
        return []
    if _PHONE_NUM_RE.search(s) or re.search(r"(?:联系人|联系电话|电话)\s*[:：]", s):
        if "、" in s:
            kept: list[str] = []
            seen_k: set[str] = set()
            for part in (p.strip() for p in s.split("、") if p.strip()):
                if _PHONE_NUM_RE.search(part) or "·" in part or re.search(r"\d+号", part):
                    continue
                cand = clean_org_name(part)
                if cand and has_real_org_suffix(cand) and not is_junk_org(cand) and cand not in seen_k:
                    seen_k.add(cand)
                    kept.append(cand)
            return kept
        head = _CONTACT_TAIL_SPLIT_RE.split(s, maxsplit=1)[0].strip()
        if m_org := _CONTACT_ORG_LEAD_RE.match(head):
            s = m_org.group(1).strip()
        else:
            return []

    sentinel = "\x00CORP_COMMA\x00"
    protected = _CORP_COMMA_SAFE_RE.sub(lambda m: m.group(0).replace(",", sentinel, 1), s)
    raw_segs = [seg.replace(sentinel, ",").strip() for seg in re.split(r"[,，]+", protected) if seg.strip()]
    if len(raw_segs) >= 2:
        cleaned_segs: list[str] = []
        valid_split = True
        for seg in raw_segs:
            cand = _ORDINAL_PAREN_TAIL_RE.sub("", seg).strip()
            cand = clean_org_name(cand)
            if not cand or len(cand) < 4 or is_junk_org(cand) or is_bare_generic_org_suffix(cand):
                valid_split = False
                break
            cleaned_segs.append(cand)
        if valid_split and sum(1 for c in cleaned_segs if has_real_org_suffix(c)) >= max(1, len(cleaned_segs) - 1):
            return cleaned_segs

    return [s]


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
    filtered_cats = filter_blocked_categories(raw_cats, title)
    is_medical = "medical_equipment" in filtered_cats or "medical_consumables" in filtered_cats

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

        parts: list[str] = []
        for raw_part in (split_consortium_orgs(name_raw) or [name_raw]):
            for sub in _sanitize_mention_org_names(raw_part):
                for leaf in split_consortium_orgs(sub):
                    cleaned_leaf = clean_org_name(leaf)
                    if not cleaned_leaf:
                        continue
                    for final_part in split_consortium_orgs(cleaned_leaf):
                        final_clean = clean_org_name(final_part)
                        if final_clean:
                            parts.append(final_clean)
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

    title_str = ""
    raw_title = fact.get("title")
    if isinstance(raw_title, dict) and isinstance(raw_title.get("value"), str):
        title_str = raw_title["value"]
    elif isinstance(raw_title, str):
        title_str = raw_title
    raw_cats = [
        str(c).strip()
        for c in (fact.get("categories") or ())
        if isinstance(c, str) and str(c).strip()
    ]
    if not raw_cats:
        for sc in (fact.get("subject_categories") or ()):
            if isinstance(sc, dict):
                cat_obj = sc.get("category")
                if isinstance(cat_obj, dict) and isinstance(cat_obj.get("code"), str):
                    raw_cats.append(cat_obj["code"].strip())
    filtered_cats = filter_blocked_categories(raw_cats, title_str)
    is_medical_notice = "medical_equipment" in filtered_cats or "medical_consumables" in filtered_cats

    def _collect_brand_manufacturer(brand_obj: object, field_path: str) -> None:
        if not isinstance(brand_obj, dict):
            return
        val = brand_obj.get("value")
        prov = brand_obj.get("prov")
        if not isinstance(val, str) or not isinstance(prov, dict):
            return
        ev_ref = prov.get("evidence_ref")
        if not isinstance(ev_ref, str) or not EV_ID_RE.fullmatch(ev_ref):
            return
        stripped = _BRAND_ORIGIN_SUFFIX_RE.sub("", val.strip()).strip()
        cleaned = clean_org_name(stripped)
        if cleaned and _LEGAL_CORP_SUFFIX_RE.search(cleaned) and owner_brands_for_org(cleaned):
            _collect({"name_raw": cleaned, "prov": prov}, "manufacturer", field_path)
            return
        cls = classify_brand(stripped, is_medical=is_medical_notice)
        if cls.tier == "A" and cls.canonical and not is_conglomerate_shared_brand(cls.canonical):
            owners = brand_owner_orgs(cls.canonical, is_medical=is_medical_notice)
            if len(owners) == 1:
                _collect({"name_raw": owners[0], "prov": prov}, "manufacturer", field_path)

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
                            if not isinstance(item, dict):
                                continue
                            if item.get("manufacturer") is not None:
                                _collect(
                                    item.get("manufacturer"),
                                    "manufacturer",
                                    f"/lots/{lot_idx}/bid_results/{br_idx}/awarded_items/{item_idx}/manufacturer",
                                )
                            if item.get("brand") is not None:
                                _collect_brand_manufacturer(
                                    item.get("brand"),
                                    f"/lots/{lot_idx}/bid_results/{br_idx}/awarded_items/{item_idx}/brand",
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
            if not isinstance(item, dict):
                continue
            if item.get("manufacturer") is not None:
                _collect(
                    item.get("manufacturer"),
                    "manufacturer",
                    f"/contract/items/{item_idx}/manufacturer",
                )
            if item.get("brand") is not None:
                _collect_brand_manufacturer(
                    item.get("brand"),
                    f"/contract/items/{item_idx}/brand",
                )

    return mentions
