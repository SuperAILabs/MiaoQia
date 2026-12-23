"""Pure domain rules for 4-tier notice deduplication, cross-source clustering, and representative election.

Zero SQL/kernel imports (safe under R5).
"""
from __future__ import annotations

from datetime import datetime, timezone
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    _SUBJECT_STRIP_RE as _LOT_NAME_STRIP_RE,
    ProjectCodeEntropyAndCoherencePolicy,
    body_fingerprint_from_notice,
    classify_project_scope,
    dice_3gram,
    extract_explicit_lot_key,
    extract_subproject_or_lot_token,
    is_batch_serial_project_code,
    normalize_buyer_equiv_name,
    normalize_core_title,
    is_ndrc_approval_code,
    normalize_project_code,
    region_compatible,
    simhash_hamming,
)

from .lifecycle import (
    REBID_TITLE_RE as _REBID_CLUSTER_TITLE_RE,
    resolve_reopened_cluster_stage,
    stage_from_notice_type,
)
from .notice_projection import (
    _instant_dt,
    derive_fallback_project_stage,
    effective_region_code,
    extract_search_metadata_fields,
)
from .typed_project_codes import (
    CodeClass,
    classify_code,
)

_MUNICIPAL_SOURCE_PREFIXES = (
    "hefei-", "nanjing-", "changzhou-", "suzhou-", "xuzhou-", "shenzhen-",
    "shijiazhuang-", "luzhou-", "beijing-", "shanghai-", "chongqing-", "tianjin-",
    "guangzhou-", "wuhan-", "chengdu-", "hangzhou-", "ningbo-", "qingdao-", "jinan-",
)
_ORIGIN_SOURCE_TOKENS = (
    "-uni", "comac", "cnce", "sinopec", "state-grid", "csg-", "china-", "crec", "ccccltd",
    "ccgp-central", "cgw-", "ceci-",
)
_STAGE_BUCKET_BY_TYPE = {
    "tender": "opportunity",
    "negotiation": "opportunity",
    "consultation": "opportunity",
    "inquiry": "opportunity",
    "prequalification": "opportunity",
    "single_source": "opportunity",
    "framework": "opportunity",
    "price_limit": "opportunity",
    "intent": "opportunity",
    "plan": "opportunity",
    "supplier_enrollment": "opportunity",
    "amendment": "amendment",
    "clarification": "amendment",
    "candidate": "candidate",
    "award": "award",
    "contract": "contract",
    "acceptance": "acceptance",
    "termination": "ending",
    "failure": "ending",
}
_REP_STAGE_PRIORITY = {
    "award": 6,
    "contract": 5,
    "candidate": 4,
    "opportunity": 3,
    "amendment": 2,
    "acceptance": 2,
    "ending": 1,
}
_PROJECT_STAGE_RANK = {
    "intent": 1,
    "announced": 2,
    "amended": 3,
    "candidate_published": 4,
    "awarded": 5,
    "terminated": 5,
    "failed": 5,
    "contracted": 6,
    "partially_accepted": 7,
    "acceptance_failed": 7,
    "accepted": 7,
}
_ORIG_REF_CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{2,}[A-Za-z0-9\-_/\.]{3,}[A-Za-z0-9])")
_SEQUENCE_BATCH_RE = re.compile(r"第([0-9]+|[一二三四五六七八九十百]+)(次|批)")
_REBID_SEQ_NUMS = frozenset({"1", "2", "3", "4", "5", "一", "二", "三", "四", "五"})
_REBID_AFTER_RE = re.compile(r"^(?:公开)?(?:招标|采购|公示|公告|询价|磋商|谈判|比选|更正|变更|澄清|答疑|补遗|延期|第[1-5一二三四五]次)")
_FRAMEWORK_SHORTLIST_RE = re.compile(r"框架协议|入围结果|入围公告|入围公示")


def _norm_lot_name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    return _LOT_NAME_STRIP_RE.sub("", _canon.to_halfwidth_ascii(raw.strip())).lower()


def _extract_sequence_batch_token(core_title: str | None) -> str | None:
    """Extract distinguishing round/batch sequence tokens (e.g. 22次, 73批), ignoring rebid suffixes."""
    if not core_title:
        return None
    tokens: list[str] = []
    for m in _SEQUENCE_BATCH_RE.finditer(core_title):
        num, unit = m.group(1), m.group(2)
        if unit == "次" and num in _REBID_SEQ_NUMS:
            before = core_title[: m.start()]
            after = core_title[m.end() :]
            if not before.endswith(("年", "年度")) and (
                before.endswith(("公示", "公告"))
                or after == ""
                or _REBID_AFTER_RE.match(after) is not None
            ):
                continue
        tokens.append(f"{num}{unit}")
    return "|".join(tokens) if tokens else None


def source_tier_for(source_id: str) -> int:
    """Rank portal authority: 1=origin/central, 2=municipal, 3=provincial, 4=national aggregator."""
    sid = (source_id or "").strip().lower()
    if sid == "national-public-resources":
        return 4
    if any(tok in sid for tok in _ORIGIN_SOURCE_TOKENS):
        return 1
    if sid.startswith(_MUNICIPAL_SOURCE_PREFIXES):
        return 2
    return 3


def project_stage_rank(stage: str | None) -> int:
    """Return numeric rank of a project lifecycle stage (higher = further along)."""
    return _PROJECT_STAGE_RANK.get((stage or "").strip(), 0)


def stage_bucket_for(notice_type: str | None) -> str:
    return _STAGE_BUCKET_BY_TYPE.get((notice_type or "").strip(), "opportunity")


def completeness_score_for(
    fact: dict,
    *,
    search_meta: dict | None = None,
    published_at_source: str = "observed_fallback",
) -> int:
    """Compute 0..100 deterministic completeness score for representative election."""
    meta = search_meta if search_meta is not None else extract_search_metadata_fields(fact)
    score = 0
    if isinstance(fact.get("buyer"), dict) and (fact["buyer"].get("name_raw") or "").strip():
        score += 15
        if (fact["buyer"].get("uscc") or "").strip():
            score += 10
    pcode = ((fact.get("project_code") or {}).get("value") or (fact.get("notice_code") or {}).get("value") or "")
    code_norm, _, _, _ = normalize_project_code(pcode)
    if code_norm:
        score += 15
    if any(meta.get(k) is not None for k in ("budget_cny", "max_price_cny", "award_amount_cny", "effective_amount_cny")):
        score += 15
    if meta.get("winners") or meta.get("candidates") or meta.get("item_names"):
        score += 15
    if published_at_source == "notice_body":
        score += 10
    elif published_at_source == "portal_list":
        score += 5
    title_val = ((fact.get("title") or {}).get("value") or "").strip()
    if len(title_val) >= 12:
        score += 10
    loc = ((fact.get("location") or {}).get("code") or "").strip()
    if _canon.is_six_digits(loc):
        score += 5
    return min(100, score)


def _extract_orig_ref_hints(fact: dict) -> tuple[str | None, str | None]:
    amd = fact.get("amendment")
    if not isinstance(amd, dict):
        return None, None
    orig_ref = ((amd.get("original_reference") or {}).get("value") or "").strip()
    if not orig_ref or orig_ref.startswith(("http://", "https://")):
        return None, None
    orig_code: str | None = None
    for m in _ORIG_REF_CODE_RE.finditer(orig_ref):
        c_norm, _, _, is_he = normalize_project_code(m.group(1))
        if c_norm and is_he:
            orig_code = c_norm
            break
    core = normalize_core_title(orig_ref)
    orig_title = core if len(core) >= 10 else None
    return orig_code, orig_title


def build_canonical_key_record(
    fact: dict,
    *,
    source_id: str,
    buyer_uscc_override: str | None = None,
    effective_pub_at: datetime | None = None,
    published_at_source: str = "observed_fallback",
    project_id: str | None = None,
) -> dict:
    """Build deterministic canonical key & LSH fingerprint record for dom_notice_canonical_keys."""
    title_val = ((fact.get("title") or {}).get("value") or "").strip()
    notice_type = (fact.get("notice_type") or "tender").strip()
    raw_code = (fact.get("project_code") or {}).get("value")
    pc_cls = classify_code(raw_code, notice_type=notice_type, is_contract_field=False)
    code_norm, code_base_norm, subproject_token, is_he = normalize_project_code(raw_code)
    if pc_cls.code_class != CodeClass.STATUTORY_TENDER_CODE:
        is_he = False
    elif pc_cls.stem:
        code_base_norm = pc_cls.stem
    if code_base_norm is not None and len(code_base_norm) > 48:
        is_he = False
    if code_norm is not None and is_ndrc_approval_code(code_norm):
        is_he = False
    if code_norm is None:
        raw_ncode = (fact.get("notice_code") or {}).get("value")
        nc_cls = classify_code(raw_ncode, notice_type=notice_type, is_contract_field=False)
        code_norm, code_base_norm, subproject_token, is_he = normalize_project_code(raw_ncode)
        if nc_cls.code_class != CodeClass.STATUTORY_TENDER_CODE:
            is_he = False
        elif nc_cls.stem:
            code_base_norm = nc_cls.stem
        if code_base_norm is not None and len(code_base_norm) > 48:
            is_he = False
        if code_norm is not None and is_ndrc_approval_code(code_norm):
            is_he = False
    if subproject_token is None:
        subproject_token = extract_subproject_or_lot_token(code_norm, title_val)

    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    buyer_uscc = (buyer.get("uscc") or buyer_uscc_override or "").strip()
    norm_b = normalize_buyer_equiv_name(buyer.get("name_raw"))
    if buyer_uscc:
        buyer_equiv_key: str | None = "uscc:" + buyer_uscc
    else:
        buyer_equiv_key = ("name:" + norm_b) if norm_b else None

    region_code = effective_region_code(fact, source_id=source_id)
    province_prefix = region_code[:2] if region_code and len(region_code) >= 2 and region_code != "000000" else ""

    core_title = normalize_core_title(title_val)
    title_stem_len = len(core_title)
    body_sha256, body_simhash, (b0, b1, b2, b3) = body_fingerprint_from_notice(fact)

    search_meta = extract_search_metadata_fields(fact)
    has_budget = search_meta.get("budget_cny") is not None or search_meta.get("max_price_cny") is not None
    has_award = search_meta.get("award_amount_cny") is not None or bool(search_meta.get("winners"))
    has_amount = search_meta.get("effective_amount_cny") is not None or has_budget or has_award

    pub_dt = (
        effective_pub_at
        or _instant_dt(fact.get("published_at"))
        or _instant_dt(fact.get("observed_at"))
        or datetime.now(timezone.utc)
    )
    orig_ref_code, orig_ref_title = _extract_orig_ref_hints(fact)
    return {
        "fact_id": fact["id"],
        "fact_version": int(fact.get("version") or 1),
        "source_id": source_id,
        "source_tier": source_tier_for(source_id),
        "notice_type": notice_type,
        "stage_bucket": stage_bucket_for(notice_type),
        "scope": classify_project_scope(title_val),
        "region_code": region_code,
        "province_prefix": province_prefix,
        "code_norm": code_norm,
        "code_base_norm": code_base_norm,
        "subproject_token": subproject_token,
        "code_high_entropy": bool(is_he),
        "buyer_equiv_key": buyer_equiv_key,
        "buyer_name_norm": norm_b,
        "core_title_norm": core_title or None,
        "title_stem_len": title_stem_len,
        "body_sha256": body_sha256,
        "body_simhash": body_simhash,
        "simhash_b0": b0,
        "simhash_b1": b1,
        "simhash_b2": b2,
        "simhash_b3": b3,
        "is_content_dup": False,
        "content_dup_of": None,
        "completeness_score": completeness_score_for(fact, search_meta=search_meta, published_at_source=published_at_source),
        "effective_pub_at": pub_dt,
        "has_amount": has_amount,
        "has_budget": has_budget,
        "has_award": has_award,
        "orig_ref_code": orig_ref_code,
        "orig_ref_title": orig_ref_title,
        "project_id": project_id,
    }


def _pub_days_diff(dt_a: object, dt_b: object) -> float | None:
    da = _instant_dt(dt_a) if not isinstance(dt_a, datetime) else dt_a
    db = _instant_dt(dt_b) if not isinstance(dt_b, datetime) else dt_b
    if da is None or db is None:
        return None
    return abs((da - db).total_seconds()) / 86400.0


_TITLE_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2,}[A-Za-z0-9\-_/]{4,}[0-9](?![A-Za-z0-9])")
_SHORT_LOT_RE = re.compile(r"(?:施工|采购|监理|设计|第)?([0-9]+|[一二三四五六七八九十]+|[A-Za-z])(?:标段|标包|标|包)(?![准志明识的])")


def _buyers_compatible(
    b1: str | None,
    b2: str | None,
    n1: str | None = None,
    n2: str | None = None,
) -> bool:
    u1 = b1[5:] if isinstance(b1, str) and b1.startswith("uscc:") else None
    u2 = b2[5:] if isinstance(b2, str) and b2.startswith("uscc:") else None
    if u1 and u2:
        return u1 == u2
    name1 = n1 or (b1[5:] if isinstance(b1, str) and b1.startswith("name:") else None)
    name2 = n2 or (b2[5:] if isinstance(b2, str) and b2.startswith("name:") else None)
    if not name1 or not name2:
        if (u1 and name2 and not name1) or (u2 and name1 and not name2):
            return False
        return True
    if name1 == name2:
        return True
    pk1 = _canon.org_profile_key(name1)
    pk2 = _canon.org_profile_key(name2)
    if pk1 and pk2 and pk1 == pk2:
        return True
    a1 = {a for a in _canon.expand_org_aliases(name1) if a}
    a2 = {a for a in _canon.expand_org_aliases(name2) if a}
    if a1 and a2 and (a1 & a2):
        return True
    return dice_3gram(name1, name2) >= 0.85


def _records_buyers_compatible(target: dict, candidate: dict) -> bool:
    return _buyers_compatible(
        target.get("buyer_equiv_key"),
        candidate.get("buyer_equiv_key"),
        target.get("buyer_name_norm"),
        candidate.get("buyer_name_norm"),
    )


def _same_exact_he_code(target: dict, candidate: dict) -> bool:
    t_code = target.get("code_norm")
    c_code = candidate.get("code_norm")
    return bool(
        t_code
        and c_code
        and t_code == c_code
        and target.get("code_high_entropy")
        and candidate.get("code_high_entropy")
    )


def _same_he_project_sibling_lots(target: dict, candidate: dict) -> bool:
    """Allow sibling package tokens (seg:N, never XM*/phase:*/codeless) sharing an exact HE code or HE code base + high subject overlap."""
    t_sub = str(target.get("subproject_token") or "")
    c_sub = str(candidate.get("subproject_token") or "")
    if not (t_sub.startswith("seg:") and c_sub.startswith("seg:") and t_sub != c_sub):
        return False
    if _same_exact_he_code(target, candidate):
        return True
    t_base = str(target.get("code_base_norm") or "")
    c_base = str(candidate.get("code_base_norm") or "")
    return bool(
        target.get("code_high_entropy")
        and candidate.get("code_high_entropy")
        and len(t_base) >= 8
        and t_base == c_base
        and _subject_title_dice(target, candidate) >= 0.80
    )


def has_hard_cluster_conflict(target: dict, candidate: dict) -> bool:
    """Return True when two canonical key records have incompatible scope, subproject, sequence round, or USCC."""
    if target.get("scope") != candidate.get("scope"):
        return True
    t_sub = target.get("subproject_token")
    c_sub = candidate.get("subproject_token")
    if t_sub and c_sub and t_sub != c_sub and not _same_he_project_sibling_lots(target, candidate):
        return True
    t_seq = _extract_sequence_batch_token(target.get("core_title_norm"))
    c_seq = _extract_sequence_batch_token(candidate.get("core_title_norm"))
    if t_seq and c_seq and t_seq != c_seq and not (
        _same_exact_he_code(target, candidate) and _subject_title_dice(target, candidate) >= 0.35
    ):
        return True
    t_buyer = target.get("buyer_equiv_key")
    c_buyer = candidate.get("buyer_equiv_key")
    if (
        isinstance(t_buyer, str)
        and isinstance(c_buyer, str)
        and t_buyer.startswith("uscc:")
        and c_buyer.startswith("uscc:")
        and t_buyer != c_buyer
    ):
        return True
    return False


def _has_conflicting_he_codes(target: dict, candidate: dict) -> bool:
    t_code = target.get("code_norm")
    c_code = candidate.get("code_norm")
    if not (t_code and c_code) or t_code == c_code:
        return False
    t_base = target.get("code_base_norm")
    c_base = candidate.get("code_base_norm")
    if t_base and c_base and t_base == c_base:
        return False
    if target.get("code_high_entropy") and candidate.get("code_high_entropy"):
        return True
    if is_batch_serial_project_code(t_code) and is_batch_serial_project_code(c_code):
        return True
    if len(t_code) >= 6 and len(c_code) >= 6 and t_code.isdigit() and c_code.isdigit():
        return True
    return False


def _strip_buyer_and_code_from_core(rec: dict) -> str:
    s = _canon.to_halfwidth_ascii((rec.get("core_title_norm") or "").strip()).lower()
    if not s:
        return ""
    buyer = rec.get("buyer_name_norm")
    if not buyer:
        beq = rec.get("buyer_equiv_key")
        if isinstance(beq, str) and beq.startswith("name:"):
            buyer = beq[5:]
    if isinstance(buyer, str):
        b_comp = _LOT_NAME_STRIP_RE.sub("", _canon.to_halfwidth_ascii(buyer)).lower()
        if len(b_comp) >= 4:
            s = s.replace(b_comp, "")
    for raw_code in (rec.get("code_norm"), rec.get("code_base_norm")):
        if isinstance(raw_code, str):
            c_comp = _LOT_NAME_STRIP_RE.sub("", _canon.to_halfwidth_ascii(raw_code)).lower()
            if len(c_comp) >= 4:
                s = s.replace(c_comp, "")
    return s


def _subject_title_dice(target: dict, candidate: dict) -> float:
    return dice_3gram(_strip_buyer_and_code_from_core(target), _strip_buyer_and_code_from_core(candidate))


def _is_same_series_different_serial(t_code: str | None, c_code: str | None) -> bool:
    if not (isinstance(t_code, str) and isinstance(c_code, str) and t_code and c_code and t_code != c_code):
        return False
    if len(t_code) != len(c_code):
        return False
    t_prefix = t_code.rstrip("0123456789")
    c_prefix = c_code.rstrip("0123456789")
    if not (t_prefix and t_prefix == c_prefix and len(t_prefix) >= 4 and len(t_prefix) < len(t_code)):
        return False
    return sum(ch.isalpha() for ch in t_prefix) >= 2


def evaluate_cluster_match(target: dict, candidate: dict) -> tuple[int, str, float] | None:
    """Evaluate 4-tier clustering compatibility between two canonical key records.

    Returns (match_tier, match_rule, confidence) or None when incompatible.
    """
    if target["fact_id"] == candidate["fact_id"]:
        return None
    if target.get("scope") != candidate.get("scope"):
        return None

    t_body = target.get("body_sha256")
    c_body = candidate.get("body_sha256")
    pub_days = _pub_days_diff(target.get("effective_pub_at"), candidate.get("effective_pub_at"))
    conflicting_he = _has_conflicting_he_codes(target, candidate)

    # Tier 0: Exact normalized body SHA-256 within identical scope;
    # national tier-4 aggregators bypass fallback-vs-buyer region asymmetry when buyer is compatible.
    if not conflicting_he and t_body and c_body and t_body == c_body:
        is_national_agg = target.get("source_tier") == 4 or candidate.get("source_tier") == 4
        region_ok = region_compatible(
            target.get("region_code"), candidate.get("region_code"), allow_central_cross_province=True
        )
        if (pub_days is None or pub_days <= 60.0) and (
            region_ok
            or (is_national_agg and _records_buyers_compatible(target, candidate))
        ):
            if target.get("subproject_token") and candidate.get("subproject_token") and target["subproject_token"] != candidate["subproject_token"]:
                return None
            rule = "same_source_body_sha256" if target["source_id"] == candidate["source_id"] else "cross_source_body_sha256"
            return (0, rule, 1.0)

    # Hard scope, subproject, round sequence & USCC conflict isolation for Tiers 0-near / 1 / 2 / 3 / 4
    if has_hard_cluster_conflict(target, candidate):
        return None
    t_sub = target.get("subproject_token")
    c_sub = candidate.get("subproject_token")
    t_buyer = target.get("buyer_equiv_key")
    c_buyer = candidate.get("buyer_equiv_key")

    title_dice = dice_3gram(target.get("core_title_norm") or "", candidate.get("core_title_norm") or "")

    # Tier 0-near: Body SimHash Hamming <= 3 within same stage_bucket, compatible buyer and region
    if not conflicting_he and target.get("stage_bucket") == candidate.get("stage_bucket"):
        hamming = simhash_hamming(int(target["body_simhash"]), int(candidate["body_simhash"]))
        if hamming <= 3 and (pub_days is None or pub_days <= 30.0):
            if region_compatible(target.get("region_code"), candidate.get("region_code"), allow_central_cross_province=True):
                if _records_buyers_compatible(target, candidate) and (
                    title_dice >= 0.70
                    or (target.get("code_norm") and candidate.get("code_norm") and target["code_norm"] == candidate["code_norm"])
                ) and ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                    target.get("core_title_norm"),
                    candidate.get("core_title_norm"),
                    buyer_a=target.get("buyer_name_norm") or "",
                    buyer_b=candidate.get("buyer_name_norm") or "",
                    code_a=target.get("code_norm") or "",
                    code_b=candidate.get("code_norm") or "",
                    cat_a=target.get("procurement_category"),
                    cat_b=candidate.get("procurement_category"),
                ):
                    return (0, "simhash_near_dup", 0.95)

    # Tier 1: High-entropy canonical project_code across any tiers/portals
    t_code = target.get("code_norm")
    c_code = candidate.get("code_norm")
    t_base = target.get("code_base_norm")
    c_base = candidate.get("code_base_norm")
    if t_code and c_code and target.get("code_high_entropy") and candidate.get("code_high_entropy"):
        same_reg = region_compatible(
            target.get("region_code"), candidate.get("region_code"), allow_central_cross_province=True
        )
        same_prov = bool(
            target.get("province_prefix")
            and target.get("province_prefix") == candidate.get("province_prefix")
        )
        same_real_buyer = bool(t_buyer and c_buyer and _records_buyers_compatible(target, candidate))
        he_coherent = ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
            target.get("core_title_norm"),
            candidate.get("core_title_norm"),
            buyer_a=target.get("buyer_name_norm") or "",
            buyer_b=candidate.get("buyer_name_norm") or "",
            code_a=t_code,
            code_b=c_code,
            cat_a=target.get("procurement_category"),
            cat_b=candidate.get("procurement_category"),
        )
        if t_code == c_code and (pub_days is None or pub_days <= 365.0) and he_coherent and (
            (same_reg and (_records_buyers_compatible(target, candidate) or title_dice >= 0.35))
            or (same_real_buyer and title_dice >= 0.50)
            or (same_prov and _records_buyers_compatible(target, candidate) and title_dice >= 0.65)
        ):
            return (1, "high_entropy_code", 0.98)
        if (
            t_base
            and c_base
            and len(t_base) >= 8
            and t_base == c_base
            and ((t_code == t_base or c_code == c_base) or _same_he_project_sibling_lots(target, candidate))
            and not (t_sub and c_sub and t_sub != c_sub and not _same_he_project_sibling_lots(target, candidate))
            and same_reg
            and (pub_days is None or pub_days <= 365.0)
            and he_coherent
            and (_records_buyers_compatible(target, candidate) or title_dice >= 0.55)
            and _subject_title_dice(target, candidate) >= 0.55
        ):
            return (1, "high_entropy_code_base", 0.96)

    # Tier 2: (buyer_equiv_key, code_norm or code_base_norm)
    if (
        t_buyer
        and c_buyer
        and _records_buyers_compatible(target, candidate)
        and region_compatible(target.get("region_code"), candidate.get("region_code"), allow_central_cross_province=True)
        and (pub_days is None or pub_days <= 365.0)
    ):
        t_base = target.get("code_base_norm")
        c_base = candidate.get("code_base_norm")
        codes_coherent = ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
            target.get("core_title_norm"),
            candidate.get("core_title_norm"),
            buyer_a=target.get("buyer_name_norm") or "",
            buyer_b=candidate.get("buyer_name_norm") or "",
            code_a=t_code,
            code_b=c_code,
            cat_a=target.get("procurement_category"),
            cat_b=candidate.get("procurement_category"),
        )
        if t_code and c_code and t_code == c_code and codes_coherent:
            return (2, "buyer_code_exact", 0.96)
        if t_base and c_base and t_base == c_base and len(t_base) >= 8 and (t_code == t_base or c_code == c_base):
            if not (t_sub and c_sub and t_sub != c_sub):
                if codes_coherent and _subject_title_dice(target, candidate) >= 0.55:
                    return (2, "buyer_code_base", 0.94)

    # Guard against merging two notices that carry conflicting high-entropy project codes in Tier 3,
    # except proven exact-title + compatible-buyer + compatible-region mirror pairs (cross-portal <=60d
    # or same-source same-stage dual-code copies <=14d).
    if conflicting_he:
        if _is_same_series_different_serial(t_code, c_code):
            return None
        t_core = target.get("core_title_norm") or ""
        c_core = candidate.get("core_title_norm") or ""
        t_sb = target.get("stage_bucket") or ""
        c_sb = candidate.get("stage_bucket") or ""
        compatible_buyer_region = bool(
            t_buyer
            and c_buyer
            and _records_buyers_compatible(target, candidate)
            and region_compatible(target.get("region_code"), candidate.get("region_code"))
        )
        exact_mirror_core = bool(t_core and t_core == c_core and len(t_core) >= 14)
        cross_portal_mirror = bool(
            target.get("source_id") != candidate.get("source_id")
            and pub_days is not None
            and pub_days <= 60.0
        )
        same_src_stage_mirror = bool(
            target.get("source_id") == candidate.get("source_id")
            and t_sb == c_sb
            and pub_days is not None
            and pub_days <= 14.0
        )
        if (
            exact_mirror_core
            and compatible_buyer_region
            and (cross_portal_mirror or same_src_stage_mirror)
        ):
            return (3, "buyer_title_exact_dual_code", 0.91)
        # Same-source cross-stage code drift (e.g. tender internal code vs award/contract code)
        if (
            target.get("source_id") == candidate.get("source_id")
            and t_sb != c_sb
            and bool(t_core and t_core == c_core and len(t_core) >= 12)
            and compatible_buyer_region
            and pub_days is not None
            and pub_days <= 180.0
        ):
            return (3, "same_source_stage_dual_code", 0.91)
        # Bounded award <-> contract dual-code pair (contract notices often carry contract code instead of tender code)
        if {t_sb, c_sb} == {"award", "contract"} and compatible_buyer_region:
            t_dt = _instant_dt(target.get("effective_pub_at"))
            c_dt = _instant_dt(candidate.get("effective_pub_at"))
            award_dt, contract_dt = (t_dt, c_dt) if t_sb == "award" else (c_dt, t_dt)
            ordered_window = (
                award_dt is not None
                and contract_dt is not None
                and -7.0 <= (contract_dt - award_dt).total_seconds() / 86400.0 <= 180.0
            )
            if ordered_window and (
                (t_core and t_core == c_core and len(t_core) >= 12) or title_dice >= 0.85
            ):
                return (3, "award_contract_dual_code", 0.90)
        return None

    # Tier 4: Amendment original_reference code or title match
    if target.get("stage_bucket") == "amendment" or candidate.get("stage_bucket") == "amendment":
        amd_pairs = []
        if target.get("stage_bucket") == "amendment":
            amd_pairs.append((target, candidate))
        if candidate.get("stage_bucket") == "amendment":
            amd_pairs.append((candidate, target))
        for amd_node, ref_node in amd_pairs:
            if not region_compatible(amd_node.get("region_code"), ref_node.get("region_code"), allow_central_cross_province=True):
                continue
            ref_code = amd_node.get("orig_ref_code")
            if ref_code and ref_code in (ref_node.get("code_norm"), ref_node.get("code_base_norm")) and (pub_days is None or pub_days <= 365.0):
                return (4, "amendment_original_code", 0.95)
            ref_title = amd_node.get("orig_ref_title")
            other_title = ref_node.get("core_title_norm") or ""
            if (
                ref_title
                and other_title
                and (pub_days is None or pub_days <= 180.0)
                and _records_buyers_compatible(target, candidate)
            ):
                if ref_title == other_title or dice_3gram(ref_title, other_title) >= 0.85:
                    return (4, "amendment_original_title", 0.90)

    # Tier 3: Same normalized buyer + same region branch + title stem len >= 10 + exact or Dice >= 0.85
    if (
        t_buyer
        and c_buyer
        and _records_buyers_compatible(target, candidate)
        and region_compatible(target.get("region_code"), candidate.get("region_code"))
        and (pub_days is None or pub_days <= 180.0)
        and min(int(target.get("title_stem_len") or 0), int(candidate.get("title_stem_len") or 0)) >= 10
    ):
        if target.get("core_title_norm") == candidate.get("core_title_norm"):
            return (3, "buyer_title_exact", 0.92)
        if title_dice >= 0.85 and ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
            target.get("core_title_norm"),
            candidate.get("core_title_norm"),
            buyer_a=target.get("buyer_name_norm") or "",
            buyer_b=candidate.get("buyer_name_norm") or "",
            code_a=target.get("code_norm") or "",
            code_b=candidate.get("code_norm") or "",
            cat_a=target.get("procurement_category"),
            cat_b=candidate.get("procurement_category"),
        ):
            return (3, "buyer_title_dice", 0.88)

    return None


def _stage_rank_for_member(member: dict) -> str:
    title = (member.get("member_title") or member.get("title") or "").strip()
    return stage_from_notice_type(member.get("notice_type"), title=title) or "announced"


def elect_cluster_representatives(
    members: list[dict],
    approved_sources: frozenset[str],
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    """Deterministically elect rights-safe cluster representatives among approved sources.

    Returns dict with:
      - rep_fact_id: str | None
      - cluster_stage: str | None
      - approved_member_count: int
      - by_fact: {fact_id: {"is_cluster_rep": bool, "is_content_dup": bool, "dedup_roles": list[str]}}
    """
    approved = [m for m in members if m.get("source_id") in approved_sources]
    if not approved:
        return {
            "rep_fact_id": None,
            "cluster_stage": None,
            "approved_member_count": 0,
            "by_fact": {},
        }

    def _pub_ts(m: dict) -> float:
        dt = _instant_dt(m.get("effective_pub_at")) if not isinstance(m.get("effective_pub_at"), datetime) else m.get("effective_pub_at")
        return dt.timestamp() if dt is not None else 0.0

    # Sort descending on score metrics, ascending on fact_id tie-breaker
    def _best(items: list[dict], key_fn) -> dict | None:
        if not items:
            return None
        return max(
            items,
            key=lambda m: (*key_fn(m)[:-1], tuple(-ord(ch) for ch in str(key_fn(m)[-1]))),
        )

    def _stage_key(m: dict) -> tuple:
        return (
            1 if m.get("has_amount") else 0,
            int(m.get("completeness_score") or 0),
            -int(m.get("source_tier") or 3),
            _pub_ts(m),
            "" if m.get("fact_id") is None else m["fact_id"],
        )

    # Promote the best approved duplicate per canonical stage_bucket when its canonical sibling is unapproved.
    effective_dup_by_fact: dict[str, bool] = {}
    by_sb_all: dict[str, list[dict]] = {}
    for m in approved:
        by_sb_all.setdefault(stage_bucket_for(m.get("notice_type")), []).append(m)
    for items in by_sb_all.values():
        if any(not m.get("is_content_dup") for m in items):
            for m in items:
                effective_dup_by_fact[m["fact_id"]] = bool(m.get("is_content_dup"))
        else:
            winner = _best(items, _stage_key)
            winner_fid = winner["fact_id"] if winner is not None else None
            for m in items:
                effective_dup_by_fact[m["fact_id"]] = m["fact_id"] != winner_fid

    pool = [m for m in approved if not effective_dup_by_fact[m["fact_id"]]]

    def _cluster_rep_key(m: dict) -> tuple:
        return (
            1 if m.get("has_amount") else 0,
            _REP_STAGE_PRIORITY.get(stage_bucket_for(m.get("notice_type")), 0),
            int(m.get("completeness_score") or 0),
            -int(m.get("source_tier") or 3),
            _pub_ts(m),
            "" if m.get("fact_id") is None else m["fact_id"],
        )

    rep_member = _best(pool, _cluster_rep_key)
    rep_fact_id = rep_member["fact_id"] if rep_member else None

    best_stage = max(
        (_stage_rank_for_member(m) for m in approved),
        key=lambda s: _PROJECT_STAGE_RANK.get(s, 0),
        default="announced",
    )
    if best_stage in ("awarded", "terminated", "failed") and any(
        _stage_rank_for_member(m) == "awarded" for m in approved
    ) and any(_stage_rank_for_member(m) in ("terminated", "failed") for m in approved):
        def _member_has_lot_scope(m: dict) -> bool:
            l0k = str(m.get("lot0_key") or "").strip().lower()
            if l0k and l0k not in ("1", "0", "all", "default", "unpartitioned"):
                return True
            l0n = str(m.get("lot0_name") or "").strip()
            if l0n and any(tok in l0n for tok in ("包", "标段", "标包", "分包")):
                return True
            t = str(m.get("member_title") or m.get("title") or "").strip()
            if "部分" in t and any(k in t for k in ("流标", "废标", "终止", "失败")):
                return True
            if extract_explicit_lot_key(t, None, None) is not None:
                return True
            return any(tok in t for tok in ("第", "包", "标段", "标包")) and any(
                k in t for k in ("流标", "废标", "终止", "失败")
            ) and ("包" in t or "标段" in t or "标包" in t)

        award_members = [m for m in approved if _stage_rank_for_member(m) == "awarded"]
        end_members = [m for m in approved if _stage_rank_for_member(m) in ("terminated", "failed")]
        award_ts = max((_pub_ts(m) for m in award_members), default=float("-inf"))
        end_ts = max((_pub_ts(m) for m in end_members), default=float("-inf"))
        all_end_lot_scoped = all(_member_has_lot_scope(m) for m in end_members)
        if award_ts > end_ts:
            best_stage = "awarded"
        elif all_end_lot_scoped and award_members:
            # Lot-scoped failure/termination on a multi-lot cluster must not poison awarded lots.
            best_stage = "awarded"
        elif award_ts == end_ts and not any(
            not _member_has_lot_scope(m) and _stage_rank_for_member(m) == "terminated"
            for m in end_members
        ):
            best_stage = "awarded"

    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    def _has_future_bid_deadline(m: dict) -> bool:
        if m.get("has_future_bid_deadline"):
            return True
        raw_bd = m.get("bid_deadline_at")
        bd_dt = _instant_dt(raw_bd) if raw_bd else None
        return bd_dt is not None and bd_dt.timestamp() > now_ts

    def _member_title(m: dict) -> str:
        return (m.get("member_title") or m.get("title") or "").strip()

    best_stage = resolve_reopened_cluster_stage(
        best_stage,
        approved,
        stage_fn=_stage_rank_for_member,
        pub_ts_fn=_pub_ts,
        has_future_bid_deadline_fn=_has_future_bid_deadline,
        member_title_fn=_member_title,
    )

    roles_by_fact: dict[str, set[str]] = {m["fact_id"]: set() for m in approved}
    if rep_fact_id is not None:
        roles_by_fact[rep_fact_id].add("cluster_rep")

    by_nt: dict[str, list[dict]] = {}
    for m in pool:
        by_nt.setdefault(m.get("notice_type") or "tender", []).append(m)
    for items in by_nt.values():
        if (sw := _best(items, _stage_key)) is not None:
            roles_by_fact[sw["fact_id"]].add("stage_rep")

    by_fact = {
        fid: {
            "is_cluster_rep": fid == rep_fact_id,
            "is_content_dup": effective_dup_by_fact[fid],
            "dedup_roles": sorted(rset),
        }
        for fid, rset in roles_by_fact.items()
    }
    return {
        "rep_fact_id": rep_fact_id,
        "cluster_stage": best_stage,
        "approved_member_count": len(pool),
        "by_fact": by_fact,
    }


__all__ = [
    "build_canonical_key_record",
    "completeness_score_for",
    "elect_cluster_representatives",
    "evaluate_cluster_match",
    "has_hard_cluster_conflict",
    "project_stage_rank",
    "source_tier_for",
    "stage_bucket_for",
]
