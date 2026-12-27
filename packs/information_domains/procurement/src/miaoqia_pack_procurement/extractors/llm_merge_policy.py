"""Protected Rule-First merge policy, model-only overlay sanitization, and rule-vs-LLM audit diff helpers."""
from __future__ import annotations

from collections import Counter
import copy
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import re
from collections.abc import Callable

from miaoqia.sdk import Document, ExtractionContext, ExtractionResult
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.canon import (
    is_blocked_it_software_title as _is_blocked_it_software_title,
    is_blocked_medical_consumables_title as _is_blocked_medical_consumables_title,
    is_blocked_medical_title,
    is_blocked_office_supplies_title as _is_blocked_office_supplies_title,
    is_blocked_security_weak_current_title as _is_blocked_security_weak_current_title,
)
from miaoqia.sdk.fingerprint import is_footnote_or_junk_lot_key
from miaoqia.sdk.validation import evidence_links
from miaoqia.sdk.zh import MAX_PLAUSIBLE_CNY

from .spec_filter import is_valid_model_or_spec
from ._common import (
    _HEADER_CODE_NOISE_RE,
    extract_emall_method,
    is_junk_org_name,
    normalize_procurement_category,
)
from .llm_verification_rules import (
    SUBJECT_CATEGORY_CODES,
    VALID_EVALUATION_METHODS,
    VALID_METHODS,
    VALID_PROCUREMENT_CATEGORIES,
    VALID_TRADING_SYSTEMS,
    _is_agency_fee_context,
    _is_award_money_context,
    _LEVEL2_WARN_CODES,
    _LEVEL3_WARN_CODES,
    _MERGEABLE_LOT_FIELDS,
    _MERGEABLE_ORG_FIELDS,
    _MERGEABLE_SCALAR_FIELDS,
    _NON_ELIGIBILITY_NOTICE_TYPES,
    _STRICT_NON_ELIGIBILITY_NOTICE_TYPES,
    _body_cat_blocked_by_primary_title,
    _brief_claims_grounded,
    _canonicalize_llm_lot_key,
    _clean_awarded_items_brands,
    _doc_full_text,
    _is_disqualification_reason,
    _is_inflated_total_investment_budget,
    _is_junk_brand,
    _is_junk_org_placeholder,
    _is_title_leak_sme,
    _is_winning_consortium_roster,
    _locator_is_agency_fee_context,
    _locator_within_title,
    _validate_confidence,
)


_JUNK_PROJECT_CODES_MERGE = frozenset({
    "/", "-", "—", "--", "无", "暂无", "空", "不详", "见附件", "详见附件", "无编号", "暂无编号", "未编号", "null", "none", "n/a", "na",
})


from miaoqia.sdk.normalize import STRICT_HTML_TAG_RE


def _is_junk_project_code_merge(val: object) -> bool:
    if not isinstance(val, dict):
        return True
    raw = val.get("value")
    if not isinstance(raw, str):
        return True
    s = raw.strip()
    if not s or s.lower() in _JUNK_PROJECT_CODES_MERGE or _HEADER_CODE_NOISE_RE.fullmatch(re.sub(r"\s+", "", s)):
        return True
    if STRICT_HTML_TAG_RE.search(s):
        return True
    if (s.startswith("<") and s.endswith(">")) or (s.startswith("＜") and s.endswith("＞")):
        return True
    if not re.search(r"[A-Za-z0-9]", s):
        return True
    return len(re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]", "", s)) < 4


_PLACEHOLDER_INHERIT_FIELDS = (
    "consortium_allowed",
    "deadlines",
    "requirements",
    "evaluation_method",
    "authorization_required",
    "procurement_category",
)


def _is_unconfirmed_placeholder_lot(lot: object) -> bool:
    """Return True when deterministic rules emitted only a default placeholder lot without lot-specific identity, money, items, or results."""
    if not isinstance(lot, dict):
        return False
    lkey = str(lot.get("lot_key") or "").strip()
    if lkey not in ("1", "默认", "01", "第一包", "包1", "标段1"):
        return False
    return not any(
        lot.get(k)
        for k in ("name", "budget", "max_price", "items", "bid_results", "ending")
    )


_TOP_MONEY_FIELDS = ("budget", "max_price", "award_amount")
_LOT_MONEY_FIELDS = ("budget", "max_price", "award_amount", "bid_bond", "document_fee")


def _is_implausible_cny_money(obj: object) -> bool:
    """Return True iff obj is a CNY (or untagged) money dict outside [0, MAX_PLAUSIBLE_CNY]."""
    if not isinstance(obj, dict):
        return False
    cur = obj.get("currency")
    if cur is not None and str(cur).strip() not in ("", "CNY"):
        return False
    raw_val = obj.get("value")
    if raw_val is None:
        return False
    try:
        dec = Decimal(str(raw_val).strip())
    except (InvalidOperation, ValueError):
        return False
    return dec < 0 or dec > MAX_PLAUSIBLE_CNY


def _merge_expanded_tender_lots(
    base_lots: list[dict],
    llm_lots: list[dict],
    notice_type: object,
    llm_notice_type: object,
) -> list[dict] | None:
    """Expand a single deterministic placeholder lot into >= 2 verified LLM tender/prequalification lots when valid."""
    if (
        notice_type not in ("tender", "prequalification")
        or (llm_notice_type is not None and llm_notice_type != notice_type)
        or len(base_lots) != 1
        or not _is_unconfirmed_placeholder_lot(base_lots[0])
    ):
        return None
    placeholder = base_lots[0]
    seen_keys: set[str] = set()
    valid_lots: list[dict] = []
    for raw_lot in llm_lots:
        if not isinstance(raw_lot, dict):
            continue
        raw_key = raw_lot.get("lot_key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        lkey = raw_key.strip()
        if is_footnote_or_junk_lot_key(lkey) or lkey in seen_keys:
            continue
        seen_keys.add(lkey)
        lot_copy = copy.deepcopy(raw_lot)
        lot_copy["lot_key"] = lkey
        lot_copy.pop("bid_results", None)
        lot_copy.pop("ending", None)
        for mf in ("budget", "max_price", "bid_bond", "document_fee"):
            if _is_implausible_cny_money(lot_copy.get(mf)):
                lot_copy.pop(mf, None)
        valid_lots.append(lot_copy)
    if len(valid_lots) < 2:
        return None
    substantive = sum(
        1
        for lot in valid_lots
        if any(
            lot.get(k)
            for k in (
                "name",
                "budget",
                "max_price",
                "items",
                "bid_bond",
                "document_fee",
                "deadlines",
                "requirements",
                "conditions",
            )
        )
    )
    if substantive < 2:
        return None
    for lot in valid_lots:
        ph_ddls = placeholder.get("deadlines")
        if isinstance(ph_ddls, list) and ph_ddls:
            if not lot.get("deadlines"):
                lot["deadlines"] = copy.deepcopy(ph_ddls)
            elif isinstance(lot["deadlines"], list):
                existing_types = {
                    d.get("type") for d in lot["deadlines"] if isinstance(d, dict) and d.get("type")
                }
                for d in ph_ddls:
                    if isinstance(d, dict) and d.get("type") and d["type"] not in existing_types:
                        lot["deadlines"].append(copy.deepcopy(d))
                        existing_types.add(d["type"])
        ph_cond = placeholder.get("conditions")
        if isinstance(ph_cond, dict) and ph_cond:
            if not isinstance(lot.get("conditions"), dict):
                lot["conditions"] = copy.deepcopy(ph_cond)
            else:
                for ck, cv in ph_cond.items():
                    if ck not in lot["conditions"]:
                        lot["conditions"][ck] = copy.deepcopy(cv)
        for inherit_field in _PLACEHOLDER_INHERIT_FIELDS:
            if inherit_field in ("deadlines",):
                continue
            if inherit_field in placeholder and (
                inherit_field not in lot
                or (isinstance(lot.get(inherit_field), list) and not lot[inherit_field])
            ):
                lot[inherit_field] = copy.deepcopy(placeholder[inherit_field])
    return valid_lots


_GENERIC_SINGLE_LOT_KEYS = frozenset({"1", "01", "默认", "第一包", "包1", "标段1"})
_LOT_UNIT_SUFFIXES = ("采购包", "标段", "标包", "分包", "包件", "标项", "包", "标")
_LOT_PREFIX_WORDS = ("标包", "采购包", "标段", "分包", "包件", "标项", "包", "标", "第")


def _extract_leading_bracket_code(raw: str) -> str:
    """Pure-Python extractor for a leading bracketed lot code like '【5-1】...' -> '5-1'."""
    s = (raw or "").strip()
    for open_c, close_c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")")):
        if s.startswith(open_c):
            close_idx = s.find(close_c)
            if 1 <= close_idx <= 17:
                inner = s[1:close_idx].strip()
                while True:
                    changed = False
                    for suf in _LOT_UNIT_SUFFIXES:
                        if inner.endswith(suf) and len(inner) > len(suf):
                            inner = inner[: -len(suf)].strip()
                            changed = True
                    if not changed:
                        break
                if inner and any(ch.isascii() and ch.isalnum() for ch in inner):
                    return _canonicalize_llm_lot_key(inner, inner.upper() if inner.isascii() else inner)
    return ""


def _lot_bracket_code(lot: dict) -> str:
    lk = str(lot.get("lot_key") or "").strip()
    bc = _extract_leading_bracket_code(lk)
    if bc:
        return bc
    nm_obj = lot.get("name")
    nm = str(nm_obj.get("value") if isinstance(nm_obj, dict) else (nm_obj or "")).strip()
    if nm:
        return _extract_leading_bracket_code(nm)
    return ""


def _norm_lot_name(lot: dict) -> str:
    """Normalize lot display name (or descriptive lot_key) for renumber-safe lot identity matching."""
    nm_obj = lot.get("name")
    raw = str(nm_obj.get("value") if isinstance(nm_obj, dict) else (nm_obj or "")).strip()
    if not raw:
        lk = str(lot.get("lot_key") or "").strip()
        stripped_lk = lk
        for open_c, close_c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")")):
            if stripped_lk.startswith(open_c):
                ci = stripped_lk.find(close_c)
                if 1 <= ci <= 17:
                    stripped_lk = stripped_lk[ci + 1 :].strip()
                    break
        if len(stripped_lk) > 12:
            raw = stripped_lk
    if not raw:
        return ""
    s = raw
    # Strip leading bracketed code prefix e.g. 【5-1】
    for open_c, close_c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")")):
        if s.startswith(open_c):
            ci = s.find(close_c)
            if 1 <= ci <= 17:
                s = s[ci + 1 :].strip()
                break
    # Strip leading '标包1：' / '第1包:' / '包件二、' prefix (pure Python)
    for sep in ("：", ":", "、"):
        pos = s.find(sep)
        if 1 <= pos <= 12:
            head = s[:pos].strip()
            if any(head.startswith(p) for p in _LOT_PREFIX_WORDS) and (
                any(ch.isdigit() or ("A" <= ch.upper() <= "Z") for ch in head)
                or any(ch in "一二三四五六七八九十" for ch in head)
            ):
                s = s[pos + 1 :].strip()
                break
    cleaned = "".join(ch.lower() for ch in s if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    return cleaned


def _lot_names_conflict(name_a: str, name_b: str) -> bool:
    """Return True when two substantial normalized lot names are clearly disjoint."""
    if len(name_a) < 4 or len(name_b) < 4:
        return False
    if name_a == name_b or name_a in name_b or name_b in name_a:
        return False
    grams_a = {name_a[i : i + 2] for i in range(len(name_a) - 1)}
    grams_b = {name_b[i : i + 2] for i in range(len(name_b) - 1)}
    if not grams_a or not grams_b:
        return False
    jaccard = len(grams_a & grams_b) / len(grams_a | grams_b)
    return jaccard < 0.25


def _merge_awarded_items_union(
    existing_items: Any,
    overlay_items: Any,
) -> list[dict]:
    """Union-append awarded_items by normalized SKU name (exact or len>=4 containment dedup)."""
    def _norm(ai: Any) -> str:
        if not isinstance(ai, dict):
            return ""
        raw = ai.get("name")
        val = raw.get("value") if isinstance(raw, dict) else raw
        if not isinstance(val, str):
            return ""
        return "".join(ch.lower() for ch in val if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    out: list[dict] = []
    seen_keys: list[str] = []
    for src_list in (existing_items, overlay_items):
        if not isinstance(src_list, list):
            continue
        for item in src_list:
            if not isinstance(item, dict):
                continue
            nk = _norm(item)
            if nk and any(
                nk == ek or (min(len(nk), len(ek)) >= 4 and (nk in ek or ek in nk))
                for ek in seen_keys
            ):
                continue
            out.append(copy.deepcopy(item))
            if nk:
                seen_keys.append(nk)
    return out


def _lot_winner_names(lot: dict) -> set[str]:
    names: set[str] = set()
    for br in lot.get("bid_results") or ():
        if not isinstance(br, dict):
            continue
        bidder = br.get("bidder")
        if isinstance(bidder, dict):
            raw = str(bidder.get("name_raw") or "").strip()
            if raw and not _is_junk_org_placeholder(raw) and not is_junk_org_name(raw) and _canon.is_valid_org(raw, uscc=bidder.get("uscc")):
                names.add(_canon.clean_org_name(raw) or raw)
        for mem in br.get("consortium_members") or ():
            if isinstance(mem, dict):
                mraw = str(mem.get("name_raw") or "").strip()
                if mraw and not _is_junk_org_placeholder(mraw) and not is_junk_org_name(mraw) and _canon.is_valid_org(mraw, uscc=mem.get("uscc")):
                    names.add(_canon.clean_org_name(mraw) or mraw)
    return names


def _lot_winner_counts(lot: dict, *, include_shortlist: bool = False) -> Counter[str]:
    counts: Counter[str] = Counter()
    for br in lot.get("bid_results") or ():
        if not isinstance(br, dict):
            continue
        if not (br.get("is_winner") is True or (include_shortlist and br.get("result_kind") == "framework_shortlist")):
            continue
        bidder = br.get("bidder")
        if isinstance(bidder, dict):
            raw = str(bidder.get("name_raw") or "").strip()
            if raw and not _is_junk_org_placeholder(raw) and not is_junk_org_name(raw) and _canon.is_valid_org(raw, uscc=bidder.get("uscc")):
                counts[_canon.clean_org_name(raw) or raw] += 1
    return counts


def _is_substantive_overlay_lot(lot: dict, notice_type: object) -> bool:
    if notice_type in ("award", "candidate"):
        return bool(lot.get("bid_results") or lot.get("ending") or (lot.get("name") and (lot.get("budget") or lot.get("max_price"))))
    return any(
        lot.get(k)
        for k in (
            "name",
            "budget",
            "max_price",
            "items",
            "bid_bond",
            "document_fee",
            "estimated_contract_amount",
            "deadlines",
            "requirements",
            "conditions",
            "bid_results",
            "ending",
        )
    )


def _clean_llm_lot_for_reconcile(raw_lot: dict, notice_type: object) -> dict | None:
    raw_key = raw_lot.get("lot_key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return None
    lkey = raw_key.strip()
    if is_footnote_or_junk_lot_key(lkey):
        return None
    lot_copy = copy.deepcopy(dict(raw_lot))
    lot_copy["lot_key"] = lkey
    if notice_type in ("tender", "prequalification"):
        lot_copy.pop("bid_results", None)
        lot_copy.pop("ending", None)
    for mf in ("budget", "max_price", "bid_bond", "document_fee", "estimated_contract_amount"):
        if _is_implausible_cny_money(lot_copy.get(mf)):
            lot_copy.pop(mf, None)
    if "name" in lot_copy:
        nm_val = lot_copy["name"].get("value") if isinstance(lot_copy["name"], dict) else lot_copy["name"]
        if _canon.is_junk_lot_name(nm_val):
            lot_copy.pop("name", None)
    if isinstance(lot_copy.get("bid_results"), list):
        kept_brs: list[dict] = []
        for br in lot_copy["bid_results"]:
            if not isinstance(br, dict):
                continue
            brc = copy.deepcopy(br)
            if _is_implausible_cny_money(brc.get("price")):
                brc.pop("price", None)
                brc.pop("price_kind", None)
                brc.pop("price_kind_prov", None)
            if notice_type == "candidate" or brc.get("stage") == "candidate":
                brc["stage"] = "candidate"
                brc["is_winner"] = False
            elif brc.get("result_kind") == "framework_shortlist":
                brc["is_winner"] = False
            kept_brs.append(brc)
        if kept_brs:
            lot_copy["bid_results"] = kept_brs
        else:
            lot_copy.pop("bid_results", None)
    if lot_copy.get("ending") and any(
        isinstance(br, dict) and br.get("is_winner") for br in (lot_copy.get("bid_results") or ())
    ):
        lot_copy.pop("ending", None)
    return lot_copy


def _next_unique_lot_key(candidate_lot: dict, used_keys: set[str], idx: int) -> str:
    raw_key = str(candidate_lot.get("lot_key") or "").strip() or str(idx + 1)
    if raw_key not in used_keys:
        return raw_key
    bc = _lot_bracket_code(candidate_lot)
    if bc and bc not in used_keys:
        return bc
    if all(k.isascii() and k.isdigit() for k in used_keys):
        nxt = max((int(k) for k in used_keys), default=0) + 1
        while str(nxt) in used_keys:
            nxt += 1
        return str(nxt)
    suf = 1
    while f"{raw_key}_ext{suf}" in used_keys:
        suf += 1
    return f"{raw_key}_ext{suf}"


def _inherit_placeholder_meta_into_lot(lot: dict, placeholder: dict) -> None:
    ph_ddls = placeholder.get("deadlines")
    if isinstance(ph_ddls, list) and ph_ddls:
        if not lot.get("deadlines"):
            lot["deadlines"] = copy.deepcopy(ph_ddls)
        elif isinstance(lot["deadlines"], list):
            existing_types = {d.get("type") for d in lot["deadlines"] if isinstance(d, dict) and d.get("type")}
            for d in ph_ddls:
                if isinstance(d, dict) and d.get("type") and d["type"] not in existing_types:
                    lot["deadlines"].append(copy.deepcopy(d))
                    existing_types.add(d["type"])
    ph_cond = placeholder.get("conditions")
    if isinstance(ph_cond, dict) and ph_cond:
        if not isinstance(lot.get("conditions"), dict):
            lot["conditions"] = copy.deepcopy(ph_cond)
        else:
            for ck, cv in ph_cond.items():
                if ck not in lot["conditions"]:
                    lot["conditions"][ck] = copy.deepcopy(cv)
    for inherit_field in _PLACEHOLDER_INHERIT_FIELDS:
        if inherit_field == "deadlines":
            continue
        if inherit_field in placeholder and (
            inherit_field not in lot
            or (isinstance(lot.get(inherit_field), list) and not lot[inherit_field])
        ):
            lot[inherit_field] = copy.deepcopy(placeholder[inherit_field])


def reconcile_overlay_lots(
    base_lots: list[dict],
    llm_lots: list[dict],
    notice_type: object,
    llm_notice_type: object,
) -> tuple[list[dict] | None, list[tuple[dict, dict]], list[dict], dict[str, int]]:
    """Unified lossless lot reconciliation for full-notice overlays across all notice types.

    Returns ``(expanded_lots, matched_pairs, appended_lots, drop_counts)``:
      - If ``expanded_lots`` is not None, caller replaces ``composed["lots"]`` with it
        (single generic rule lot collapsed multiple verified LLM lots, preserving all deterministic bidders/attrs).
      - Otherwise caller merges each ``(base_lot, llm_lot)`` in ``matched_pairs`` and appends ``appended_lots``
        with collision-free ``lot_key`` values (renumber-safe 2-pass matching).
    """
    drops: dict[str, int] = {}
    same_nt = llm_notice_type is None or llm_notice_type == notice_type

    valid_llm_lots: list[dict] = []
    seen_exact: set[str] = set()
    seen_key_name: set[tuple[str, str]] = set()
    for raw_lot in llm_lots:
        if not isinstance(raw_lot, dict):
            continue
        cleaned = _clean_llm_lot_for_reconcile(raw_lot, notice_type)
        if cleaned is None:
            drops["intentional_junk_or_implausible_money"] = drops.get("intentional_junk_or_implausible_money", 0) + 1
            continue
        lkey = cleaned["lot_key"]
        lname = _norm_lot_name(cleaned)
        dedup_pair = (_canonicalize_llm_lot_key(lkey, lkey), lname)
        if lkey in seen_exact or (lname and dedup_pair in seen_key_name):
            drops["intentional_duplicate_llm_lot_skipped"] = drops.get("intentional_duplicate_llm_lot_skipped", 0) + 1
            continue
        seen_exact.add(lkey)
        seen_key_name.add(dedup_pair)
        valid_llm_lots.append(cleaned)

    if not valid_llm_lots:
        return None, [], [], drops

    # Case A: Single generic rule lot collapsed >= 2 verified substantive LLM lots
    if len(base_lots) == 1 and isinstance(base_lots[0], dict) and len(valid_llm_lots) >= 2 and same_nt:
        placeholder = base_lots[0]
        ph_key = str(placeholder.get("lot_key") or "").strip()
        if ph_key in _GENERIC_SINGLE_LOT_KEYS:
            substantive = sum(1 for lt in valid_llm_lots if _is_substantive_overlay_lot(lt, notice_type))
            can_expand = False
            if notice_type in ("tender", "prequalification"):
                can_expand = _is_unconfirmed_placeholder_lot(placeholder) or substantive >= 2
            elif notice_type in ("award", "candidate", "contract", "amendment") and substantive >= 2:
                base_valid_bidders = _lot_winner_names(placeholder)
                llm_all_bidders: set[str] = set()
                for lt in valid_llm_lots:
                    llm_all_bidders |= _lot_winner_names(lt)
                multiplicity_ok = True
                if notice_type == "award":
                    base_win_counts = _lot_winner_counts(placeholder, include_shortlist=False)
                    llm_win_counts: Counter[str] = Counter()
                    for lt in valid_llm_lots:
                        llm_win_counts += _lot_winner_counts(lt, include_shortlist=True)
                    multiplicity_ok = all(
                        llm_win_counts[w] >= cnt
                        for w, cnt in base_win_counts.items()
                        if cnt >= 2
                    )
                can_expand = ((not base_valid_bidders) or (base_valid_bidders <= llm_all_bidders)) and multiplicity_ok
            if can_expand:
                # Preserve deterministic bid_result fields (price, uscc, consortium_members, awarded_items)
                # and notice-wide placeholder metadata before replacing base_lots.
                base_brs = [br for br in (placeholder.get("bid_results") or ()) if isinstance(br, dict)]
                for lot in valid_llm_lots:
                    if notice_type in ("award", "candidate"):
                        if isinstance(lot.get("bid_results"), list) and notice_type == "award":
                            # Never promote non-winners from an award LLM lot during expansion
                            winners_only = [
                                br for br in lot["bid_results"]
                                if isinstance(br, dict) and br.get("is_winner") is True and br.get("stage") == "award"
                            ]
                            skipped_nw = len(lot["bid_results"]) - len(winners_only)
                            if skipped_nw > 0:
                                # Keep non-winners only if base_brs explicitly carried them; otherwise skip
                                base_bnames = _lot_winner_names(placeholder)
                                kept = []
                                for br in lot["bid_results"]:
                                    if not isinstance(br, dict):
                                        continue
                                    bn = _canon.clean_org_name(str((br.get("bidder") or {}).get("name_raw") or "")) if isinstance(br.get("bidder"), dict) else ""
                                    if br.get("is_winner") is True or (bn and bn in base_bnames):
                                        kept.append(br)
                                    else:
                                        drops["intentional_award_non_winner_skipped"] = drops.get("intentional_award_non_winner_skipped", 0) + 1
                                if kept:
                                    lot["bid_results"] = kept
                                else:
                                    lot.pop("bid_results", None)
                    _inherit_placeholder_meta_into_lot(lot, placeholder)
                    if base_brs and isinstance(lot.get("bid_results"), list):
                        for lbr in lot["bid_results"]:
                            if not isinstance(lbr, dict) or not isinstance(lbr.get("bidder"), dict):
                                continue
                            lbn = _canon.clean_org_name(str(lbr["bidder"].get("name_raw") or ""))
                            if not lbn:
                                continue
                            for tbr in base_brs:
                                t_bidder = tbr.get("bidder")
                                if not isinstance(t_bidder, dict):
                                    continue
                                tbn = _canon.clean_org_name(str(t_bidder.get("name_raw") or ""))
                                if tbn != lbn:
                                    continue
                                if "price" in tbr and "price" not in lbr:
                                    lbr["price"] = copy.deepcopy(tbr["price"])
                                    for pk in ("price_kind", "price_kind_prov"):
                                        if pk in tbr and pk not in lbr:
                                            lbr[pk] = copy.deepcopy(tbr[pk])
                                if "uscc" in t_bidder and "uscc_prov" in t_bidder and "uscc" not in lbr["bidder"]:
                                    lbr["bidder"]["uscc"] = t_bidder["uscc"]
                                    lbr["bidder"]["uscc_prov"] = copy.deepcopy(t_bidder["uscc_prov"])
                                if tbr.get("consortium_members") and not lbr.get("consortium_members"):
                                    lbr["consortium_members"] = copy.deepcopy(tbr["consortium_members"])
                                if tbr.get("awarded_items"):
                                    merged_ai = _merge_awarded_items_union(lbr.get("awarded_items"), tbr.get("awarded_items"))
                                    if merged_ai:
                                        lbr["awarded_items"] = merged_ai
                                break
                return valid_llm_lots, [], [], drops

    # Case B: Renumber-safe 2-pass matching + disjoint missing lot append
    base_meta = [
        (
            idx,
            bl,
            str(bl.get("lot_key") or ""),
            _canonicalize_llm_lot_key(bl.get("lot_key"), ""),
            _lot_bracket_code(bl),
            _norm_lot_name(bl),
            _lot_winner_names(bl),
        )
        for idx, bl in enumerate(base_lots)
        if isinstance(bl, dict)
    ]
    used_base_idxs: set[int] = set()
    used_llm_idxs: set[int] = set()
    matched_pairs: list[tuple[dict, dict]] = []

    llm_meta = [
        (
            idx,
            ll,
            str(ll.get("lot_key") or ""),
            _canonicalize_llm_lot_key(ll.get("lot_key"), ""),
            _lot_bracket_code(ll),
            _norm_lot_name(ll),
            _lot_winner_names(ll),
        )
        for idx, ll in enumerate(valid_llm_lots)
    ]

    # Pass 1: Content Identity Match (exact normalized name >= 4, OR identical bracket code, OR unique winner overlap)
    for l_idx, ll, _lk, _lck, lbc, lname, lwins in llm_meta:
        target_pair: tuple[int, dict] | None = None
        if len(lname) >= 4:
            name_hits = [(bi, bl) for bi, bl, _bk, _bck, _bbc, bname, _bwins in base_meta if bi not in used_base_idxs and bname == lname]
            if len(name_hits) == 1:
                target_pair = name_hits[0]
        if target_pair is None and lbc:
            bc_hits = [
                (bi, bl) for bi, bl, _bk, _bck, bbc, bname, _bwins in base_meta
                if bi not in used_base_idxs and bbc == lbc and not _lot_names_conflict(bname, lname)
            ]
            if len(bc_hits) == 1:
                target_pair = bc_hits[0]
        if target_pair is None and notice_type in ("award", "candidate") and lwins:
            win_hits = [
                (bi, bl) for bi, bl, _bk, _bck, _bbc, bname, bwins in base_meta
                if bi not in used_base_idxs and bwins and (bwins <= lwins or lwins <= bwins) and not _lot_names_conflict(bname, lname)
            ]
            if len(win_hits) == 1:
                target_pair = win_hits[0]
        if target_pair is not None:
            used_base_idxs.add(target_pair[0])
            used_llm_idxs.add(l_idx)
            matched_pairs.append((target_pair[1], ll))

    # Pass 2: Key Match with Anti-Conflict Guard (prevents renumber merge like DOM lot '3' != OVL lot '3')
    for l_idx, ll, lk, lck, _lbc, lname, _lwins in llm_meta:
        if l_idx in used_llm_idxs:
            continue
        target_pair = None
        exact_hits = [
            (bi, bl) for bi, bl, bk, _bck, _bbc, bname, _bwins in base_meta
            if bi not in used_base_idxs and bk == lk and not _lot_names_conflict(bname, lname)
        ]
        if len(exact_hits) == 1:
            target_pair = exact_hits[0]
        elif lck:
            canon_hits = [
                (bi, bl) for bi, bl, _bk, bck, _bbc, bname, _bwins in base_meta
                if bi not in used_base_idxs and bck == lck and not _lot_names_conflict(bname, lname)
            ]
            if len(canon_hits) == 1:
                target_pair = canon_hits[0]
        if target_pair is not None:
            used_base_idxs.add(target_pair[0])
            used_llm_idxs.add(l_idx)
            matched_pairs.append((target_pair[1], ll))

    # Fallback: single base lot & single LLM lot
    if len(base_meta) == 1 and len(llm_meta) == 1 and not matched_pairs:
        used_base_idxs.add(base_meta[0][0])
        used_llm_idxs.add(llm_meta[0][0])
        matched_pairs.append((base_meta[0][1], llm_meta[0][1]))

    # Remaining unmatched LLM lots: append genuinely disjoint substantive lots with unique keys
    appended_lots: list[dict] = []
    used_keys = {str(bl.get("lot_key") or "") for bl in base_lots if isinstance(bl, dict)}
    all_base_winners: set[str] = set()
    if notice_type in ("award", "candidate"):
        for _bi, _bl, _bk, _bck, _bbc, _bname, bwins in base_meta:
            all_base_winners |= bwins
    for l_idx, ll, _lk, _lck, _lbc, _lname, lwins in llm_meta:
        if l_idx in used_llm_idxs:
            continue
        if notice_type in ("award", "candidate") and lwins and lwins <= all_base_winners:
            if notice_type == "award" and isinstance(ll.get("bid_results"), list) and ll["bid_results"]:
                overlap_hits = [bl for _bi, bl, _bk, _bck, _bbc, _bname, bwins in base_meta if bwins and (lwins & bwins)]
                if len(overlap_hits) == 1:
                    matched_pairs.append((overlap_hits[0], {"lot_key": ll.get("lot_key"), "bid_results": ll["bid_results"]}))
            drops["intentional_duplicate_llm_lot_skipped"] = drops.get("intentional_duplicate_llm_lot_skipped", 0) + 1
            continue
        if not same_nt or not _is_substantive_overlay_lot(ll, notice_type):
            drops["unmatched_lot_skipped"] = drops.get("unmatched_lot_skipped", 0) + 1
            continue
        new_lot = copy.deepcopy(ll)
        if notice_type == "award" and isinstance(new_lot.get("bid_results"), list):
            winners_only = [
                br for br in new_lot["bid_results"]
                if isinstance(br, dict) and br.get("is_winner") is True and br.get("stage") == "award"
            ]
            skipped_nw = len(new_lot["bid_results"]) - len(winners_only)
            if skipped_nw > 0:
                drops["intentional_award_non_winner_skipped"] = drops.get("intentional_award_non_winner_skipped", 0) + skipped_nw
            if winners_only:
                new_lot["bid_results"] = winners_only
            else:
                new_lot.pop("bid_results", None)
                if not _is_substantive_overlay_lot(new_lot, notice_type):
                    drops["unmatched_lot_skipped"] = drops.get("unmatched_lot_skipped", 0) + 1
                    continue
        assigned_key = _next_unique_lot_key(new_lot, used_keys, len(used_keys))
        new_lot["lot_key"] = assigned_key
        used_keys.add(assigned_key)
        appended_lots.append(new_lot)

    return None, matched_pairs, appended_lots, drops


def merge_verified_fact(
    base_fact: dict,
    base_evidence: dict[str, dict],
    llm_fact: dict,
    llm_evidence: dict[str, dict],
    *,
    doc: Document | None = None,
) -> tuple[dict, dict[str, dict], list[str]]:
    """把已逐字核验的 LLM 增强字段安全合入确定性规则事实。

    规则不变式：
      - 绝不覆盖确定性规则已提取出的合法字段、标包元数据与 notice_type（除非为明确废标/终止或更正重判）；
      - 仅在缺失或为垃圾占位时补充标量、组织、USCC、联系人、主题品类、标包元数据以及 award/candidate 的 bid_results；
      - 清理与当前标题/原文规则冲突的旧主体品类污染；
      - 自动清除已被补齐的 NO_RESULT / MISSING_KEY_FIELD 告警；
      - 最终证据字典严格裁剪到合并后事实引用的 ev_ 集合，杜绝孤儿证据。
    """
    merged = copy.deepcopy(base_fact)
    fields_added: list[str] = []
    notice_type = merged.get("notice_type")
    llm_notice_type = llm_fact.get("notice_type")
    if (
        isinstance(llm_notice_type, str)
        and llm_notice_type != notice_type
    ):
        if (
            notice_type in ("amendment", "clarification", "tender")
            and llm_notice_type in ("termination", "failure")
            and isinstance(llm_fact.get("ending"), dict)
        ):
            merged["notice_type"] = llm_notice_type
            merged["ending"] = copy.deepcopy(llm_fact["ending"])
            merged.pop("amendment", None)
            notice_type = llm_notice_type
            fields_added.append("notice_type")
        elif (
            notice_type == "tender"
            and llm_notice_type in ("amendment", "clarification")
            and isinstance(llm_fact.get("amendment"), dict)
        ):
            merged["notice_type"] = llm_notice_type
            merged["amendment"] = copy.deepcopy(llm_fact["amendment"])
            notice_type = llm_notice_type
            fields_added.append("notice_type")
    if (
        notice_type in ("amendment", "clarification")
        and isinstance(merged.get("amendment"), dict)
        and isinstance(llm_fact.get("amendment"), dict)
    ):
        base_amd = merged["amendment"]
        llm_amd = llm_fact["amendment"]
        if "summary" not in base_amd and isinstance(llm_amd.get("summary"), dict):
            base_amd["summary"] = copy.deepcopy(llm_amd["summary"])
            fields_added.append("amendment.summary")
        llm_changes = llm_amd.get("changes")
        if isinstance(llm_changes, list) and llm_changes:
            base_changes = list(base_amd.get("changes") or [])
            seen_ch = {
                (ch.get("field_path"), json.dumps(ch.get("after"), sort_keys=True, ensure_ascii=False))
                for ch in base_changes
                if isinstance(ch, dict)
            }
            added_ch = False
            for ch in llm_changes:
                if not isinstance(ch, dict):
                    continue
                ck = (ch.get("field_path"), json.dumps(ch.get("after"), sort_keys=True, ensure_ascii=False))
                if ck in seen_ch:
                    continue
                seen_ch.add(ck)
                base_changes.append(copy.deepcopy(ch))
                added_ch = True
            if added_ch:
                base_amd["changes"] = base_changes
                fields_added.append("amendment.changes")

    for field in _MERGEABLE_SCALAR_FIELDS:
        if field in _TOP_MONEY_FIELDS and _is_implausible_cny_money(llm_fact.get(field)):
            continue
        if field not in merged and field in llm_fact:
            merged[field] = copy.deepcopy(llm_fact[field])
            fields_added.append(field)
        elif (
            field == "project_code"
            and field in merged
            and field in llm_fact
            and _is_junk_project_code_merge(merged.get("project_code"))
            and not _is_junk_project_code_merge(llm_fact.get("project_code"))
        ):
            merged[field] = copy.deepcopy(llm_fact[field])
            fields_added.append(field)

    if (
        notice_type in ("award", "candidate")
        and "award_amount" not in merged
        and "award_amount" in llm_fact
        and not _is_implausible_cny_money(llm_fact.get("award_amount"))
    ):
        merged["award_amount"] = copy.deepcopy(llm_fact["award_amount"])
        fields_added.append("award_amount")

    for org_field in _MERGEABLE_ORG_FIELDS:
        if org_field not in merged and org_field in llm_fact:
            merged[org_field] = copy.deepcopy(llm_fact[org_field])
            fields_added.append(org_field)
        elif (
            org_field in merged
            and org_field in llm_fact
            and isinstance(merged[org_field], dict)
            and isinstance(llm_fact[org_field], dict)
            and _is_junk_org_placeholder(merged[org_field].get("name_raw"))
            and not _is_junk_org_placeholder(llm_fact[org_field].get("name_raw"))
        ):
            merged[org_field] = copy.deepcopy(llm_fact[org_field])
            fields_added.append(org_field)
        elif (
            org_field in merged
            and org_field in llm_fact
            and isinstance(merged[org_field], dict)
            and isinstance(llm_fact[org_field], dict)
            and "uscc" not in merged[org_field]
            and "uscc" in llm_fact[org_field]
            and "uscc_prov" in llm_fact[org_field]
            and merged[org_field].get("name_raw") == llm_fact[org_field].get("name_raw")
        ):
            merged[org_field]["uscc"] = llm_fact[org_field]["uscc"]
            merged[org_field]["uscc_prov"] = copy.deepcopy(llm_fact[org_field]["uscc_prov"])
            fields_added.append(f"{org_field}.uscc")

    if not merged.get("contacts") and llm_fact.get("contacts"):
        merged["contacts"] = copy.deepcopy(llm_fact["contacts"])
        fields_added.append("contacts")

    if not merged.get("flexible_attributes") and llm_fact.get("flexible_attributes"):
        merged["flexible_attributes"] = copy.deepcopy(llm_fact["flexible_attributes"])
        fields_added.append("flexible_attributes")

    if not merged.get("semantic_tags") and llm_fact.get("semantic_tags"):
        merged["semantic_tags"] = copy.deepcopy(llm_fact["semantic_tags"])
        fields_added.append("semantic_tags")

    if llm_fact.get("search_keywords"):
        existing_kws = merged.get("search_keywords")
        all_model_kws = isinstance(existing_kws, list) and all(
            isinstance(x, dict) and (x.get("prov") or {}).get("method") == "model" for x in existing_kws
        )
        if not existing_kws or (all_model_kws and len(llm_fact["search_keywords"]) > len(existing_kws)):
            merged["search_keywords"] = copy.deepcopy(llm_fact["search_keywords"])
            fields_added.append("search_keywords")

    if isinstance(llm_fact.get("decision_brief"), dict):
        existing_brief = merged.get("decision_brief")
        is_model_brief = (
            isinstance(existing_brief, dict)
            and (existing_brief.get("prov") or {}).get("method") == "model"
        )
        if "decision_brief" not in merged or (
            is_model_brief
            and len(llm_fact["decision_brief"].get("summary", "")) > len(existing_brief.get("summary", ""))
        ):
            merged["decision_brief"] = copy.deepcopy(llm_fact["decision_brief"])
            fields_added.append("decision_brief")

    # Enrich missing contract metadata sub-fields without overwriting deterministic contract fields.
    if (
        notice_type == "contract"
        and isinstance(merged.get("contract"), dict)
        and isinstance(llm_fact.get("contract"), dict)
    ):
        base_ctr = merged["contract"]
        llm_ctr = llm_fact["contract"]
        for cf in ("signed_at", "code", "name"):
            if cf not in base_ctr and cf in llm_ctr:
                base_ctr[cf] = copy.deepcopy(llm_ctr[cf])
                fields_added.append(f"contract.{cf}")
        cand_start = base_ctr.get("term_start") or llm_ctr.get("term_start")
        cand_end = base_ctr.get("term_end") or llm_ctr.get("term_end")
        terms_ok = True
        if cand_start is not None and cand_end is not None:
            ts = datetime.fromisoformat(cand_start["value"].replace("Z", "+00:00"))
            te = datetime.fromisoformat(cand_end["value"].replace("Z", "+00:00"))
            terms_ok = ts <= te
        if terms_ok:
            if "term_start" not in base_ctr and "term_start" in llm_ctr:
                base_ctr["term_start"] = copy.deepcopy(llm_ctr["term_start"])
                fields_added.append("contract.term_start")
            if "term_end" not in base_ctr and "term_end" in llm_ctr:
                base_ctr["term_end"] = copy.deepcopy(llm_ctr["term_end"])
                fields_added.append("contract.term_end")
        if not base_ctr.get("items") and isinstance(llm_ctr.get("items"), list) and llm_ctr["items"]:
            cleaned_ci = _clean_awarded_items_brands(llm_ctr["items"])
            if cleaned_ci:
                base_ctr["items"] = cleaned_ci
                fields_added.append("contract.items")

    # Subject categories: prune blocked legacy bleed on base_fact, then union-merge verified LLM categories
    # (including /body) onto valid base categories without losing cross-domain recall, capped at 5.
    title_obj = merged.get("title") if isinstance(merged.get("title"), dict) else None
    title_val = title_obj.get("value") if title_obj else None
    title_ev_id = (title_obj.get("prov") or {}).get("evidence_ref") if title_obj else None
    title_locator = (
        base_evidence[title_ev_id].get("locator")
        if isinstance(title_ev_id, str) and title_ev_id in base_evidence
        else None
    )
    existing_raw_cats = list(merged.get("subject_categories") or [])
    merged_cats: list[dict] = []
    pruned_any_cat = False
    for existing in existing_raw_cats:
        ec = existing.get("category") if isinstance(existing, dict) else None
        ec_code = ec.get("code", "") if isinstance(ec, dict) else ""
        ex_quote = ""
        ex_ev_ref = ((existing.get("prov") or {}).get("evidence_ref") if isinstance(existing, dict) else None)
        ex_ev_obj = (base_evidence.get(ex_ev_ref) if isinstance(ex_ev_ref, str) else None)
        if doc is not None and isinstance(ex_ev_obj, dict) and "locator" in ex_ev_obj:
            try:
                ex_quote = doc.quote(ex_ev_obj["locator"])
            except Exception:
                ex_quote = ""
        if ec_code == "medical_equipment" and is_blocked_medical_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "it_software" and _is_blocked_it_software_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        if ec_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_val or "", ex_quote):
            pruned_any_cat = True
            continue
        merged_cats.append(existing)

    added_any_cat = False
    if llm_fact.get("subject_categories"):
        seen_codes: set[tuple[str, str, str]] = set()
        seen_code_names: set[str] = set()
        for existing in merged_cats:
            if isinstance(existing, dict) and isinstance(existing.get("category"), dict):
                ec = existing["category"]
                seen_codes.add((ec.get("scheme", ""), ec.get("scheme_version", ""), ec.get("code", "")))
                if isinstance(ec.get("code"), str):
                    seen_code_names.add(ec["code"])
        for item in llm_fact["subject_categories"]:
            if len(merged_cats) >= 5:
                break
            if not isinstance(item, dict):
                continue
            cat = item.get("category")
            prov = item.get("prov")
            if not isinstance(cat, dict) or not isinstance(prov, dict):
                continue
            code_str = cat.get("code", "")
            key = (cat.get("scheme", ""), cat.get("scheme_version", ""), code_str)
            if key in seen_codes or code_str in seen_code_names or code_str not in SUBJECT_CATEGORY_CODES:
                continue
            ev_ref = prov.get("evidence_ref")
            ev_obj = llm_evidence.get(ev_ref) if isinstance(ev_ref, str) else None
            if ev_obj is None:
                continue
            source_field = item.get("source_field")
            quoted = ""
            if source_field == "/body":
                if doc is not None:
                    try:
                        quoted = doc.quote(ev_obj["locator"])
                    except Exception:
                        continue
                    if not isinstance(quoted, str) or not quoted.strip():
                        continue
            else:
                if not isinstance(title_val, str) or not title_val:
                    continue
                if not _locator_within_title(ev_obj.get("locator") or {}, title_locator):
                    continue
                if doc is not None:
                    try:
                        quoted = doc.quote(ev_obj["locator"])
                    except Exception:
                        continue
                    if quoted not in title_val:
                        continue
                elif llm_fact.get("title", {}).get("value") != title_val:
                    continue
            if code_str == "medical_equipment" and is_blocked_medical_title(title_val or "", quoted):
                continue
            if code_str == "medical_consumables" and _is_blocked_medical_consumables_title(title_val or "", quoted):
                continue
            if code_str == "it_software" and _is_blocked_it_software_title(title_val or "", quoted):
                continue
            if code_str == "security_weak_current" and _is_blocked_security_weak_current_title(title_val or "", quoted):
                continue
            if code_str == "office_supplies" and _is_blocked_office_supplies_title(title_val or "", quoted):
                continue
            if _body_cat_blocked_by_primary_title(code_str, source_field, title_val or "", quoted):
                continue
            seen_codes.add(key)
            seen_code_names.add(code_str)
            merged_cats.append(copy.deepcopy(item))
            added_any_cat = True
    if pruned_any_cat or added_any_cat:
        if merged_cats:
            merged["subject_categories"] = merged_cats
        else:
            merged.pop("subject_categories", None)
        fields_added.append("subject_categories")

    # Merge missing lot-level metadata (deadlines, items, requirements, conditions, lot budgets, etc.)
    # onto matching lot_key without overwriting any deterministic lot field or sub-field.
    base_lots = merged.get("lots") or []
    llm_lots = llm_fact.get("lots") or []
    lot_meta_added: set[str] = set()
    expanded_lots = _merge_expanded_tender_lots(
        base_lots,
        llm_lots,
        notice_type,
        llm_fact.get("notice_type"),
    )
    if expanded_lots is not None:
        merged["lots"] = expanded_lots
        base_lots = expanded_lots
        fields_added.append("lots")
    else:
        block_lot_money_graft = len(llm_lots) > len(base_lots)
        base_by_key = {
            lot["lot_key"]: lot for lot in base_lots if isinstance(lot, dict) and "lot_key" in lot
        }
        base_by_canon: dict[str, dict] = {}
        for lot in base_lots:
            if isinstance(lot, dict) and "lot_key" in lot:
                ck = _canonicalize_llm_lot_key(lot["lot_key"], "")
                if ck and ck not in base_by_canon:
                    base_by_canon[ck] = lot
        for llm_lot in llm_lots:
            if not isinstance(llm_lot, dict):
                continue
            lkey = llm_lot.get("lot_key")
            target_lot = base_by_key.get(lkey)
            if target_lot is None:
                c_lkey = _canonicalize_llm_lot_key(lkey, "")
                if c_lkey:
                    target_lot = base_by_canon.get(c_lkey)
            if target_lot is None:
                continue
            for lf in _MERGEABLE_LOT_FIELDS:
                if lf not in llm_lot:
                    continue
                if lf in ("budget", "max_price", "bid_bond", "document_fee") and _is_implausible_cny_money(llm_lot.get(lf)):
                    continue
                if block_lot_money_graft and lf in ("budget", "max_price", "bid_bond", "document_fee"):
                    continue
                if lf == "conditions":
                    llm_cond = llm_lot["conditions"]
                    if not isinstance(llm_cond, dict) or not llm_cond:
                        continue
                    if "conditions" not in target_lot or not isinstance(target_lot["conditions"], dict):
                        cleaned_cond = {}
                        for k, v in llm_cond.items():
                            cv_val = v.get("value") if isinstance(v, dict) else v
                            if k == "consortium_terms" and (
                                notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                                or _is_winning_consortium_roster(cv_val)
                            ):
                                continue
                            if k == "imported_products" and isinstance(cv_val, str) and not _canon.clean_checkbox_policy(cv_val):
                                continue
                            cleaned_cond[k] = copy.deepcopy(v)
                        if cleaned_cond:
                            target_lot["conditions"] = cleaned_cond
                            lot_meta_added.add("lots.conditions")
                    else:
                        cond_added = False
                        for ck, cv in llm_cond.items():
                            cv_val = cv.get("value") if isinstance(cv, dict) else cv
                            if ck == "consortium_terms" and (
                                notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                                or _is_winning_consortium_roster(cv_val)
                            ):
                                continue
                            if ck == "imported_products" and isinstance(cv_val, str) and not _canon.clean_checkbox_policy(cv_val):
                                continue
                            if ck not in target_lot["conditions"]:
                                target_lot["conditions"][ck] = copy.deepcopy(cv)
                                cond_added = True
                        if cond_added:
                            lot_meta_added.add("lots.conditions")
                elif lf == "deadlines":
                    llm_ddls = llm_lot["deadlines"]
                    if not isinstance(llm_ddls, list) or not llm_ddls:
                        continue
                    if not target_lot.get("deadlines"):
                        target_lot["deadlines"] = copy.deepcopy(llm_ddls)
                        lot_meta_added.add("lots.deadlines")
                    elif isinstance(target_lot["deadlines"], list):
                        existing_types = {
                            d.get("type") for d in target_lot["deadlines"] if isinstance(d, dict) and d.get("type")
                        }
                        ddl_added = False
                        for d in llm_ddls:
                            if isinstance(d, dict) and d.get("type") and d["type"] not in existing_types:
                                target_lot["deadlines"].append(copy.deepcopy(d))
                                existing_types.add(d["type"])
                                ddl_added = True
                        if ddl_added:
                            lot_meta_added.add("lots.deadlines")
                elif lf == "requirements":
                    if notice_type in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
                        continue
                    llm_list = [
                        r for r in (llm_lot[lf] if isinstance(llm_lot[lf], list) else [])
                        if isinstance(r, dict)
                        and not _is_disqualification_reason((r.get("text") or {}).get("value"))
                        and not _canon.is_junk_requirement_text((r.get("text") or {}).get("value"))
                    ]
                    if not llm_list:
                        continue
                    if not target_lot.get(lf):
                        target_lot[lf] = copy.deepcopy(llm_list)
                        lot_meta_added.add(f"lots.{lf}")
                elif lf == "items":
                    llm_list = _clean_awarded_items_brands(llm_lot[lf])
                    if not llm_list:
                        continue
                    if not target_lot.get(lf):
                        target_lot[lf] = copy.deepcopy(llm_list)
                        lot_meta_added.add(f"lots.{lf}")
                elif lf not in target_lot:
                    if lf == "name":
                        val = llm_lot[lf]
                        name_str = val.get("value") if isinstance(val, dict) else val
                        if _canon.is_junk_lot_name(name_str):
                            continue
                    target_lot[lf] = copy.deepcopy(llm_lot[lf])
                    lot_meta_added.add(f"lots.{lf}")

            # Enrich missing awarded_items, price, and bidder.uscc on existing deterministic bid_results
            # matched by (stage, bidder.name_raw).
            if isinstance(target_lot.get("bid_results"), list) and isinstance(llm_lot.get("bid_results"), list):
                llm_br_by_bidder: dict[tuple[str, str], dict] = {}
                for lbr in llm_lot["bid_results"]:
                    if not isinstance(lbr, dict):
                        continue
                    bname = (lbr.get("bidder") or {}).get("name_raw") if isinstance(lbr.get("bidder"), dict) else None
                    stage = lbr.get("stage")
                    if isinstance(bname, str) and isinstance(stage, str):
                        llm_br_by_bidder.setdefault((stage, bname), lbr)
                if llm_br_by_bidder:
                    for tbr in target_lot["bid_results"]:
                        if not isinstance(tbr, dict):
                            continue
                        if tbr.get("awarded_items"):
                            tbr["awarded_items"] = _clean_awarded_items_brands(tbr["awarded_items"])
                        bname = (tbr.get("bidder") or {}).get("name_raw") if isinstance(tbr.get("bidder"), dict) else None
                        stage = tbr.get("stage")
                        if not (isinstance(bname, str) and isinstance(stage, str)):
                            continue
                        match_lbr = llm_br_by_bidder.get((stage, bname))
                        if not isinstance(match_lbr, dict):
                            continue
                        if not tbr.get("awarded_items") and match_lbr.get("awarded_items"):
                            cleaned_mi = _clean_awarded_items_brands(match_lbr["awarded_items"])
                            if cleaned_mi:
                                tbr["awarded_items"] = cleaned_mi
                                lot_meta_added.add("lots.bid_results.awarded_items")
                        if (
                            "price" not in tbr
                            and isinstance(match_lbr.get("price"), dict)
                            and not _is_implausible_cny_money(match_lbr.get("price"))
                        ):
                            tbr["price"] = copy.deepcopy(match_lbr["price"])
                            if isinstance(match_lbr.get("price_kind"), str):
                                tbr["price_kind"] = match_lbr["price_kind"]
                            if isinstance(match_lbr.get("price_kind_prov"), dict):
                                tbr["price_kind_prov"] = copy.deepcopy(match_lbr["price_kind_prov"])
                            lot_meta_added.add("lots.bid_results.price")
                        t_bidder = tbr.get("bidder")
                        l_bidder = match_lbr.get("bidder")
                        if (
                            isinstance(t_bidder, dict)
                            and isinstance(l_bidder, dict)
                            and "uscc" not in t_bidder
                            and "uscc" in l_bidder
                            and "uscc_prov" in l_bidder
                        ):
                            t_bidder["uscc"] = l_bidder["uscc"]
                            t_bidder["uscc_prov"] = copy.deepcopy(l_bidder["uscc_prov"])
                            lot_meta_added.add("lots.bid_results.bidder.uscc")
    base_by_key = {
        lot["lot_key"]: lot for lot in base_lots if isinstance(lot, dict) and "lot_key" in lot
    }
    for lf in sorted(lot_meta_added):
        fields_added.append(lf)

    # Fill bid_results / result_details_pending ONLY when base_fact lacks valid results
    # (missing OR only junk table-header placeholders like "名称"/"投标人名称") on award/candidate notices,
    # while NEVER overwriting valid deterministic lot-level fields (ending, conditions, budget, deadlines, etc.).
    if notice_type in ("award", "candidate"):
        base_has_valid_results = any(
            isinstance(lot, dict)
            and any(
                isinstance(br, dict)
                and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
                for br in (lot.get("bid_results") or [])
            )
            for lot in base_lots
        )
        llm_has_results = any(isinstance(lot, dict) and lot.get("bid_results") for lot in llm_lots)
        # Also allow expanding a collapsed single-"1" award/candidate into >=2 distinct verified LLM lots
        # when the LLM partitions more lots and preserves every deterministic rule-verified bidder.
        base_is_collapsed_single = (
            len(base_lots) == 1
            and isinstance(base_lots[0], dict)
            and str(base_lots[0].get("lot_key") or "").strip() in ("1", "01", "默认", "第一包", "包1", "标段1")
            and sum(1 for l in llm_lots if isinstance(l, dict) and l.get("bid_results")) >= 2
        )
        base_bidder_names = {
            _canon.clean_org_name((br.get("bidder") or {}).get("name_raw")) or ((br.get("bidder") or {}).get("name_raw") or "").strip()
            for lot in base_lots if isinstance(lot, dict)
            for br in (lot.get("bid_results") or [])
            if isinstance(br, dict) and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
        }
        llm_bidder_names = {
            _canon.clean_org_name((br.get("bidder") or {}).get("name_raw")) or ((br.get("bidder") or {}).get("name_raw") or "").strip()
            for lot in llm_lots if isinstance(lot, dict)
            for br in (lot.get("bid_results") or [])
            if isinstance(br, dict) and not _is_junk_org_placeholder((br.get("bidder") or {}).get("name_raw"))
        }
        can_expand_multilot = bool(
            base_has_valid_results
            and base_is_collapsed_single
            and base_bidder_names
            and base_bidder_names <= llm_bidder_names
        )
        if not base_has_valid_results or can_expand_multilot:
            if llm_has_results and llm_fact.get("notice_type") == notice_type:
                cleaned_lots = copy.deepcopy(llm_lots)
                valid_lots = True
                llm_has_winner = False
                for lot in cleaned_lots:
                    if not isinstance(lot, dict) or not lot.get("lot_key"):
                        valid_lots = False
                        break
                    if lot.get("ending") and any(br.get("is_winner") for br in lot.get("bid_results", [])):
                        valid_lots = False
                        break
                    for mf in ("budget", "max_price", "bid_bond", "document_fee"):
                        if _is_implausible_cny_money(lot.get(mf)):
                            lot.pop(mf, None)
                    for br in lot.get("bid_results", []):
                        if br.get("stage") != notice_type:
                            valid_lots = False
                            break
                        if _is_implausible_cny_money(br.get("price")):
                            br.pop("price", None)
                            br.pop("price_kind", None)
                            br.pop("price_kind_prov", None)
                        if notice_type == "candidate" and br.get("is_winner"):
                            valid_lots = False
                            break
                        if br.get("result_kind") == "framework_shortlist" and br.get("is_winner"):
                            valid_lots = False
                            break
                        if br.get("is_winner"):
                            llm_has_winner = True
                    if not valid_lots:
                        break
                base_has_ending = any(isinstance(lot, dict) and lot.get("ending") for lot in base_lots)
                if valid_lots and not (base_has_ending and llm_has_winner):
                    bare_placeholders = bool(base_lots) and all(
                        isinstance(lot, dict) and set(lot.keys()) == {"lot_key"} for lot in base_lots
                    )
                    if not base_lots or bare_placeholders or can_expand_multilot:
                        merged["lots"] = cleaned_lots
                        merged.pop("result_details_pending", None)
                        fields_added.append("lots.bid_results")
                    else:
                        added_any = False
                        for llm_lot in cleaned_lots:
                            brs = llm_lot.get("bid_results")
                            if not brs:
                                continue
                            lkey = llm_lot["lot_key"]
                            if lkey in base_by_key:
                                target_lot = base_by_key[lkey]
                                if target_lot.get("ending") and any(br.get("is_winner") for br in brs):
                                    continue
                                target_lot["bid_results"] = brs
                                added_any = True
                            else:
                                base_lots.append(llm_lot)
                                base_by_key[lkey] = llm_lot
                                added_any = True
                        if added_any:
                            merged["lots"] = base_lots
                            merged.pop("result_details_pending", None)
                            fields_added.append("lots.bid_results")
            elif not merged.get("result_details_pending") and llm_fact.get("result_details_pending") is True:
                merged["result_details_pending"] = True
                fields_added.append("result_details_pending")

    # Clean resolved quality warnings and maintain notice.schema.json invariants.
    existing_warnings = list((merged.get("quality") or {}).get("warnings") or [])
    if fields_added:
        kept_warnings: list[dict] = []
        for w in existing_warnings:
            if not isinstance(w, dict):
                continue
            code = w.get("code")
            fp = w.get("field_path")
            if "lots.bid_results" in fields_added and code in ("NO_RESULT", "RESULT_DETAILS_PENDING"):
                continue
            if "buyer" in fields_added and code == "MISSING_KEY_FIELD" and fp == "/buyer":
                continue
            if "budget" in fields_added and code == "MISSING_KEY_FIELD" and fp == "/budget":
                continue
            kept_warnings.append(w)
        if merged.get("result_details_pending") is True and not any(
            w.get("code") == "RESULT_DETAILS_PENDING" for w in kept_warnings
        ):
            kept_warnings.append({
                "code": "RESULT_DETAILS_PENDING",
                "field_path": "/result_details_pending",
                "message": "模型定位到正文标注结果详见附件",
            })
        if kept_warnings:
            prev_status = (merged.get("quality") or {}).get("status")
            merged["quality"] = {
                "status": "suspect" if prev_status == "suspect" else "warning",
                "warnings": kept_warnings,
            }
        else:
            merged.pop("quality", None)

    combined_ev = {**base_evidence, **llm_evidence}
    used_refs = {ref for _, ref in evidence_links([merged])}
    pruned_ev = {k: v for k, v in combined_ev.items() if k in used_refs}
    return merged, pruned_ev, fields_added


def _is_model_prov_obj(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    prov = obj.get("prov") if "prov" in obj else obj
    if not isinstance(prov, dict):
        return False
    ext = str(prov.get("extractor") or "")
    return prov.get("method") == "model" or ext.startswith(("proc.llm-cleaner@", "proc.overlay-v3."))


def _clean_overlay_brand(val: object) -> dict | None:
    if not isinstance(val, dict) or not _is_model_prov_obj(val):
        return None
    raw = val.get("value")
    if not isinstance(raw, str) or _is_junk_brand(raw):
        return None
    return copy.deepcopy(val)


def extract_model_only_overlay(
    llm_fact: dict,
    base_fact: dict | None = None,
    *,
    doc: Document | None = None,
    llm_evidence: dict[str, dict] | None = None,
) -> dict:
    """Strip legacy deterministic rule fields from a historical LLM revision, retaining only clean model-sourced enrichments."""
    if not isinstance(llm_fact, dict):
        return {}
    overlay: dict = {}
    notice_type = (base_fact.get("notice_type") if isinstance(base_fact, dict) else None) or llm_fact.get("notice_type")
    llm_nt = llm_fact.get("notice_type")
    if isinstance(llm_nt, str):
        overlay["notice_type"] = llm_nt

    title_val = ""
    if isinstance(base_fact, dict) and isinstance(base_fact.get("title"), dict):
        title_val = str(base_fact["title"].get("value") or "")
    elif isinstance(llm_fact.get("title"), dict):
        title_val = str(llm_fact["title"].get("value") or "")

    for sf in (
        "project_code", "notice_code", "approval_code", "funding_source",
        "budget", "max_price", "award_amount", "published_at", "location",
    ):
        val = llm_fact.get(sf)
        if not isinstance(val, dict) or not _is_model_prov_obj(val):
            continue
        if sf == "project_code" and _is_junk_project_code_merge(val):
            continue
        if sf in _TOP_MONEY_FIELDS and _is_implausible_cny_money(val):
            continue
        if sf == "award_amount":
            aw_raw = str(val.get("raw") or "")
            if _is_agency_fee_context(aw_raw) and not _is_award_money_context(aw_raw):
                continue
            ev_ref = (val.get("prov") or {}).get("evidence_ref") if isinstance(val.get("prov"), dict) else None
            ev_obj = llm_evidence.get(ev_ref) if (isinstance(llm_evidence, dict) and isinstance(ev_ref, str)) else None
            if doc is not None and isinstance(ev_obj, dict) and _locator_is_agency_fee_context(doc, ev_obj.get("locator"), aw_raw):
                continue
        overlay[sf] = copy.deepcopy(val)

    base_mp = base_fact.get("max_price") if isinstance(base_fact, dict) else None
    if _is_inflated_total_investment_budget(overlay.get("budget"), overlay.get("max_price") or base_mp, title_val):
        overlay.pop("budget", None)

    for org_field in _MERGEABLE_ORG_FIELDS:
        val = llm_fact.get(org_field)
        if not isinstance(val, dict):
            continue
        name_raw = val.get("name_raw")
        if _is_junk_org_placeholder(name_raw) or (isinstance(name_raw, str) and is_junk_org_name(name_raw)):
            continue
        if _is_model_prov_obj(val):
            cleaned_org = copy.deepcopy(val)
            if "uscc" in cleaned_org and not _is_model_prov_obj(cleaned_org.get("uscc_prov")):
                cleaned_org.pop("uscc", None)
                cleaned_org.pop("uscc_prov", None)
            overlay[org_field] = cleaned_org
        elif (
            isinstance(base_fact, dict)
            and isinstance(base_fact.get(org_field), dict)
            and base_fact[org_field].get("name_raw") == name_raw
            and "uscc" in val
            and _is_model_prov_obj(val.get("uscc_prov"))
        ):
            overlay[org_field] = {
                "name_raw": name_raw,
                "prov": copy.deepcopy(base_fact[org_field]["prov"]),
                "uscc": val["uscc"],
                "uscc_prov": copy.deepcopy(val["uscc_prov"]),
            }

    raw_cat = llm_fact.get("procurement_category")
    norm_cat = normalize_procurement_category(raw_cat if isinstance(raw_cat, str) else None, title_val)
    if norm_cat in VALID_PROCUREMENT_CATEGORIES:
        overlay["procurement_category"] = norm_cat
    if isinstance(llm_fact.get("trading_system"), str) and llm_fact["trading_system"] in VALID_TRADING_SYSTEMS:
        overlay["trading_system"] = llm_fact["trading_system"]
    emall_m = extract_emall_method(title_val)
    if isinstance(llm_fact.get("method"), str) and llm_fact["method"] in VALID_METHODS:
        overlay["method"] = (
            emall_m
            if (emall_m is not None and llm_fact["method"] in ("comparison", "inquiry", "other", "direct"))
            else llm_fact["method"]
        )
    elif emall_m is not None:
        base_m = base_fact.get("method") if isinstance(base_fact, dict) else None
        if base_m is None or base_m in ("comparison", "inquiry", "other", "direct"):
            overlay["method"] = emall_m

    if isinstance(llm_fact.get("contacts"), list):
        kept_contacts = [
            copy.deepcopy(c)
            for c in llm_fact["contacts"]
            if isinstance(c, dict) and (_is_model_prov_obj(c.get("name")) or _is_model_prov_obj(c.get("phone")) or _is_model_prov_obj(c.get("email")))
        ]
        if kept_contacts:
            overlay["contacts"] = kept_contacts

    for list_field in ("flexible_attributes", "semantic_tags", "search_keywords", "subject_categories"):
        items = llm_fact.get(list_field)
        if not isinstance(items, list):
            continue
        kept_list = []
        for it in items:
            if not isinstance(it, dict) or not _is_model_prov_obj(it):
                continue
            if list_field == "semantic_tags":
                tag_val = it.get("value")
                if not isinstance(tag_val, str) or not tag_val.strip():
                    continue
                if "SME" in str(it.get("category") or "") and _is_title_leak_sme(tag_val):
                    continue
            elif list_field == "subject_categories":
                cat_obj = it.get("category") if isinstance(it.get("category"), dict) else {}
                cat_code = cat_obj.get("code", "")
                if cat_code == "medical_equipment" and is_blocked_medical_title(title_val):
                    continue
                if cat_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_val):
                    continue
                if cat_code == "it_software" and _is_blocked_it_software_title(title_val):
                    continue
                if cat_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_val):
                    continue
            kept_list.append(copy.deepcopy(it))
        if kept_list:
            overlay[list_field] = kept_list

    if isinstance(llm_fact.get("decision_brief"), dict) and _is_model_prov_obj(llm_fact["decision_brief"]):
        overlay["decision_brief"] = copy.deepcopy(llm_fact["decision_brief"])

    if isinstance(llm_fact.get("contract"), dict):
        ctr_out = {
            cf: copy.deepcopy(llm_fact["contract"][cf])
            for cf in ("signed_at", "code", "name", "term_start", "term_end")
            if isinstance(llm_fact["contract"].get(cf), dict) and _is_model_prov_obj(llm_fact["contract"][cf])
        }
        if isinstance(llm_fact["contract"].get("items"), list):
            c_items = [
                ai for ai in _clean_awarded_items_brands(llm_fact["contract"]["items"])
                if isinstance(ai, dict) and _is_model_prov_obj(ai.get("name"))
            ]
            if c_items:
                ctr_out["items"] = c_items
        if ctr_out:
            overlay["contract"] = ctr_out

    if isinstance(llm_fact.get("ending"), dict) and _is_model_prov_obj(llm_fact["ending"].get("reason")):
        overlay["ending"] = copy.deepcopy(llm_fact["ending"])
    elif llm_fact.get("notice_type") in ("termination", "failure") and notice_type != llm_fact.get("notice_type"):
        # Avoid re-triggering notice_type flip when ending wasn't model-verified.
        overlay["notice_type"] = notice_type

    if isinstance(llm_fact.get("amendment"), dict):
        amd = llm_fact["amendment"]
        changes_out = [
            copy.deepcopy(c)
            for c in (amd.get("changes") or ())
            if isinstance(c, dict) and (_is_model_prov_obj(c) or _is_model_prov_obj(c.get("after")))
        ]
        has_summary = isinstance(amd.get("summary"), dict) and _is_model_prov_obj(amd["summary"])
        if has_summary or changes_out:
            amd_out: dict = {"amends_notice_ids": [], "changes": changes_out}
            if has_summary:
                amd_out["summary"] = copy.deepcopy(amd["summary"])
            if isinstance(amd.get("original_reference"), dict):
                amd_out["original_reference"] = copy.deepcopy(amd["original_reference"])
            overlay["amendment"] = amd_out
        elif llm_fact.get("notice_type") in ("amendment", "clarification") and notice_type != llm_fact.get("notice_type"):
            overlay["notice_type"] = notice_type

    if llm_fact.get("result_details_pending") is True:
        overlay["result_details_pending"] = True

    base_bidders_by_lot: dict[str, set[tuple[str, str]]] = {}
    if isinstance(base_fact, dict):
        for blot in base_fact.get("lots") or []:
            if not isinstance(blot, dict) or not isinstance(blot.get("lot_key"), str):
                continue
            bset = base_bidders_by_lot.setdefault(blot["lot_key"], set())
            for br in blot.get("bid_results") or []:
                if isinstance(br, dict) and isinstance(br.get("stage"), str):
                    bn = (br.get("bidder") or {}).get("name_raw") if isinstance(br.get("bidder"), dict) else None
                    if isinstance(bn, str) and bn.strip() and not _is_junk_org_placeholder(bn):
                        bset.add((br["stage"], bn))

    doc_full_text = _doc_full_text(doc) if doc is not None else ""
    out_lots: list[dict] = []
    for lot in llm_fact.get("lots") or []:
        if not isinstance(lot, dict) or not isinstance(lot.get("lot_key"), str) or not lot["lot_key"].strip():
            continue
        lkey = lot["lot_key"]
        if is_footnote_or_junk_lot_key(lkey):
            continue
        ol: dict = {"lot_key": lkey}
        lot_title = (lot.get("name") or {}).get("value") if isinstance(lot.get("name"), dict) else ""
        for lf in ("name", "budget", "max_price", "bid_bond", "document_fee"):
            lv = lot.get(lf)
            if not (isinstance(lv, dict) and _is_model_prov_obj(lv)):
                continue
            if lf in ("budget", "max_price", "bid_bond", "document_fee") and _is_implausible_cny_money(lv):
                continue
            ol[lf] = copy.deepcopy(lv)
        if _is_inflated_total_investment_budget(ol.get("budget"), ol.get("max_price") or overlay.get("max_price"), str(lot_title or title_val)):
            ol.pop("budget", None)

        if isinstance(lot.get("procurement_category"), str):
            lnorm = normalize_procurement_category(lot["procurement_category"], str(lot_title or title_val))
            if lnorm in VALID_PROCUREMENT_CATEGORIES:
                ol["procurement_category"] = lnorm
        if isinstance(lot.get("evaluation_method"), str) and lot["evaluation_method"] in VALID_EVALUATION_METHODS:
            ol["evaluation_method"] = lot["evaluation_method"]
        if isinstance(lot.get("consortium_allowed"), bool):
            ol["consortium_allowed"] = lot["consortium_allowed"]
        if isinstance(lot.get("authorization_required"), bool):
            auth_val = lot["authorization_required"]
            if auth_val and doc is not None and not _canon.has_oem_auth_positive_cue(doc_full_text):
                auth_val = False
            ol["authorization_required"] = auth_val

        if isinstance(lot.get("deadlines"), list):
            ddls = [
                copy.deepcopy(d) for d in lot["deadlines"]
                if isinstance(d, dict) and _is_model_prov_obj(d.get("at"))
            ]
            if ddls:
                ol["deadlines"] = ddls

        if isinstance(lot.get("items"), list):
            items_out = []
            for it in lot["items"]:
                if not isinstance(it, dict) or not _is_model_prov_obj(it.get("name")):
                    continue
                oit = copy.deepcopy(it)
                if "brand_required" in oit and _clean_overlay_brand(oit["brand_required"]) is None:
                    oit.pop("brand_required", None)
                for sf, is_m in (("model_required", True), ("spec", False)):
                    if isinstance(oit.get(sf), dict):
                        sval = oit[sf].get("value")
                        if not isinstance(sval, str) or not is_valid_model_or_spec(sval, is_model=is_m):
                            oit.pop(sf, None)
                items_out.append(oit)
            if items_out:
                ol["items"] = items_out

        if notice_type not in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES and isinstance(lot.get("requirements"), list):
            reqs = [
                copy.deepcopy(r) for r in lot["requirements"]
                if isinstance(r, dict)
                and _is_model_prov_obj(r.get("text"))
                and not _is_disqualification_reason((r.get("text") or {}).get("value"))
                and not _canon.is_junk_requirement_text((r.get("text") or {}).get("value"))
            ]
            if reqs:
                ol["requirements"] = reqs

        if isinstance(lot.get("conditions"), dict):
            cond_out = {}
            for ck, cv in lot["conditions"].items():
                if not isinstance(cv, dict) or not _is_model_prov_obj(cv):
                    continue
                if ck == "sme_policy" and isinstance(cv.get("value"), str) and _is_title_leak_sme(cv["value"]):
                    continue
                if ck == "consortium_terms" and (
                    notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                    or _is_winning_consortium_roster(cv.get("value"))
                ):
                    continue
                if ck == "imported_products" and isinstance(cv.get("value"), str) and not _canon.clean_checkbox_policy(cv["value"]):
                    continue
                cond_out[ck] = copy.deepcopy(cv)
            if cond_out:
                ol["conditions"] = cond_out

        if isinstance(lot.get("bid_results"), list):
            brs_out = []
            existing_bidders = base_bidders_by_lot.get(lkey, set())
            for br in lot["bid_results"]:
                if not isinstance(br, dict) or not isinstance(br.get("bidder"), dict):
                    continue
                bname = br["bidder"].get("name_raw")
                if not isinstance(bname, str) or _is_junk_org_placeholder(bname) or is_junk_org_name(bname):
                    continue
                stage = br.get("stage")
                bidder_is_model = _is_model_prov_obj(br["bidder"])
                price_is_model = _is_model_prov_obj(br.get("price")) and not _is_implausible_cny_money(br.get("price"))
                uscc_is_model = _is_model_prov_obj(br["bidder"].get("uscc_prov"))
                raw_aitems = br.get("awarded_items") if isinstance(br.get("awarded_items"), list) else []
                model_aitems = []
                for ai in raw_aitems:
                    if not isinstance(ai, dict) or not _is_model_prov_obj(ai.get("name")):
                        continue
                    oai = copy.deepcopy(ai)
                    if "brand" in oai and _clean_overlay_brand(oai["brand"]) is None:
                        oai.pop("brand", None)
                    for sf, is_m in (("model", True), ("spec", False)):
                        if isinstance(oai.get(sf), dict):
                            sval = oai[sf].get("value")
                            if not isinstance(sval, str) or not is_valid_model_or_spec(sval, is_model=is_m):
                                oai.pop(sf, None)
                    model_aitems.append(oai)
                if not bidder_is_model and not ((stage, bname) in existing_bidders and (price_is_model or uscc_is_model or model_aitems)):
                    continue
                obr = copy.deepcopy(br)
                if not price_is_model:
                    obr.pop("price", None)
                    obr.pop("price_kind", None)
                    obr.pop("price_kind_prov", None)
                if "uscc" in obr["bidder"] and not uscc_is_model:
                    obr["bidder"].pop("uscc", None)
                    obr["bidder"].pop("uscc_prov", None)
                if model_aitems:
                    obr["awarded_items"] = model_aitems
                else:
                    obr.pop("awarded_items", None)
                if "consortium_members" in obr:
                    cms = [cm for cm in (obr["consortium_members"] or []) if _is_model_prov_obj(cm)]
                    if cms:
                        obr["consortium_members"] = cms
                    else:
                        obr.pop("consortium_members", None)
                brs_out.append(obr)
            if brs_out:
                ol["bid_results"] = brs_out

        if len(ol) > 1:
            out_lots.append(ol)
    if out_lots:
        overlay["lots"] = out_lots
    return overlay


def sanitize_llm_only_fact(
    llm_fact: dict,
    *,
    doc: Document | None = None,
    llm_evidence: dict[str, dict] | None = None,
) -> tuple[dict, dict[str, dict], list[str]]:
    """Re-verify and strip stale/dirty fields from an LLM-only revision when no rule extractor applies."""
    if not isinstance(llm_fact, dict):
        return {}, {}, []
    sanitized = copy.deepcopy(llm_fact)
    changed_fields: list[str] = []
    notice_type = sanitized.get("notice_type")
    title_val = (sanitized.get("title") or {}).get("value") if isinstance(sanitized.get("title"), dict) else ""
    title_str = str(title_val or "")

    if _is_junk_project_code_merge(sanitized.get("project_code")):
        if "project_code" in sanitized:
            sanitized.pop("project_code", None)
            changed_fields.append("project_code")

    for mf in _TOP_MONEY_FIELDS:
        if _is_implausible_cny_money(sanitized.get(mf)):
            sanitized.pop(mf, None)
            changed_fields.append(mf)

    if isinstance(sanitized.get("award_amount"), dict):
        aw_raw = str(sanitized["award_amount"].get("raw") or "")
        ev_ref = (sanitized["award_amount"].get("prov") or {}).get("evidence_ref") if isinstance(sanitized["award_amount"].get("prov"), dict) else None
        ev_obj = llm_evidence.get(ev_ref) if (isinstance(llm_evidence, dict) and isinstance(ev_ref, str)) else None
        if (_is_agency_fee_context(aw_raw) and not _is_award_money_context(aw_raw)) or (
            doc is not None and isinstance(ev_obj, dict) and _locator_is_agency_fee_context(doc, ev_obj.get("locator"), aw_raw)
        ):
            sanitized.pop("award_amount", None)
            changed_fields.append("award_amount")

    if _is_inflated_total_investment_budget(sanitized.get("budget"), sanitized.get("max_price"), title_str):
        if "budget" in sanitized:
            sanitized.pop("budget", None)
            changed_fields.append("budget")

    for org_field in _MERGEABLE_ORG_FIELDS:
        val = sanitized.get(org_field)
        if not isinstance(val, dict):
            continue
        name_raw = val.get("name_raw")
        if _is_junk_org_placeholder(name_raw) or (isinstance(name_raw, str) and is_junk_org_name(name_raw)):
            sanitized.pop(org_field, None)
            changed_fields.append(org_field)

    if isinstance(sanitized.get("subject_categories"), list):
        kept_sc = []
        for it in sanitized["subject_categories"]:
            if not isinstance(it, dict):
                continue
            cat_code = (it.get("category") or {}).get("code", "") if isinstance(it.get("category"), dict) else ""
            if cat_code == "medical_equipment" and is_blocked_medical_title(title_str):
                continue
            if cat_code == "medical_consumables" and _is_blocked_medical_consumables_title(title_str):
                continue
            if cat_code == "it_software" and _is_blocked_it_software_title(title_str):
                continue
            if cat_code == "security_weak_current" and _is_blocked_security_weak_current_title(title_str):
                continue
            kept_sc.append(it)
        if len(kept_sc) != len(sanitized["subject_categories"]):
            changed_fields.append("subject_categories")
            if kept_sc:
                sanitized["subject_categories"] = kept_sc
            else:
                sanitized.pop("subject_categories", None)

    if isinstance(sanitized.get("semantic_tags"), list):
        kept_tags = [
            it for it in sanitized["semantic_tags"]
            if isinstance(it, dict)
            and isinstance(it.get("value"), str)
            and it["value"].strip()
            and not ("SME" in str(it.get("category") or "") and _is_title_leak_sme(it["value"]))
        ]
        if len(kept_tags) != len(sanitized["semantic_tags"]):
            changed_fields.append("semantic_tags")
            if kept_tags:
                sanitized["semantic_tags"] = kept_tags
            else:
                sanitized.pop("semantic_tags", None)

    normalize_fact_procurement_category(sanitized)
    if sanitized.get("procurement_category") != llm_fact.get("procurement_category"):
        changed_fields.append("procurement_category")

    if isinstance(sanitized.get("lots"), list):
        doc_full_text = _doc_full_text(doc) if doc is not None else ""
        kept_lots: list[dict] = []
        lots_changed = False
        for lot in sanitized["lots"]:
            if not isinstance(lot, dict) or not isinstance(lot.get("lot_key"), str) or not lot["lot_key"].strip():
                lots_changed = True
                continue
            if is_footnote_or_junk_lot_key(lot["lot_key"]):
                lots_changed = True
                continue
            lot_title = (lot.get("name") or {}).get("value") if isinstance(lot.get("name"), dict) else ""
            for mf in _LOT_MONEY_FIELDS:
                if _is_implausible_cny_money(lot.get(mf)):
                    lot.pop(mf, None)
                    lots_changed = True
            if _is_inflated_total_investment_budget(lot.get("budget"), lot.get("max_price") or sanitized.get("max_price"), str(lot_title or title_str)):
                lot.pop("budget", None)
                lots_changed = True
            if lot.get("authorization_required") is True and doc is not None and not _canon.has_oem_auth_positive_cue(doc_full_text):
                lot["authorization_required"] = False
                lots_changed = True
            if isinstance(lot.get("items"), list):
                for it in lot["items"]:
                    if not isinstance(it, dict):
                        continue
                    if isinstance(it.get("brand_required"), dict):
                        braw = it["brand_required"].get("value")
                        if not isinstance(braw, str) or _is_junk_brand(braw):
                            it.pop("brand_required", None)
                            lots_changed = True
                    for sf, is_m in (("model_required", True), ("spec", False)):
                        if isinstance(it.get(sf), dict):
                            sval = it[sf].get("value")
                            if not isinstance(sval, str) or not is_valid_model_or_spec(sval, is_model=is_m):
                                it.pop(sf, None)
                                lots_changed = True
            if isinstance(lot.get("requirements"), list):
                if notice_type in _STRICT_NON_ELIGIBILITY_NOTICE_TYPES:
                    lot.pop("requirements", None)
                    lots_changed = True
                else:
                    reqs = [
                        r for r in lot["requirements"]
                        if isinstance(r, dict)
                        and not _is_disqualification_reason((r.get("text") or {}).get("value"))
                        and not _canon.is_junk_requirement_text((r.get("text") or {}).get("value"))
                    ]
                    if len(reqs) != len(lot["requirements"]):
                        lots_changed = True
                        if reqs:
                            lot["requirements"] = reqs
                        else:
                            lot.pop("requirements", None)
            if isinstance(lot.get("conditions"), dict):
                cond = lot["conditions"]
                if isinstance(cond.get("sme_policy"), dict) and _is_title_leak_sme(str(cond["sme_policy"].get("value") or "")):
                    cond.pop("sme_policy", None)
                    lots_changed = True
                if isinstance(cond.get("consortium_terms"), dict) and (
                    notice_type in _NON_ELIGIBILITY_NOTICE_TYPES
                    or _is_winning_consortium_roster(cond["consortium_terms"].get("value"))
                ):
                    cond.pop("consortium_terms", None)
                    lots_changed = True
                if isinstance(cond.get("imported_products"), dict) and not _canon.clean_checkbox_policy(str(cond["imported_products"].get("value") or "")):
                    cond.pop("imported_products", None)
                    lots_changed = True
                if not cond:
                    lot.pop("conditions", None)
            if isinstance(lot.get("bid_results"), list):
                kept_brs = []
                for br in lot["bid_results"]:
                    if not isinstance(br, dict) or not isinstance(br.get("bidder"), dict):
                        lots_changed = True
                        continue
                    bname = br["bidder"].get("name_raw")
                    if not isinstance(bname, str) or _is_junk_org_placeholder(bname) or is_junk_org_name(bname):
                        lots_changed = True
                        continue
                    if _is_implausible_cny_money(br.get("price")):
                        br.pop("price", None)
                        br.pop("price_kind", None)
                        br.pop("price_kind_prov", None)
                        lots_changed = True
                    if isinstance(br.get("awarded_items"), list):
                        for ai in br["awarded_items"]:
                            if not isinstance(ai, dict):
                                continue
                            if isinstance(ai.get("brand"), dict):
                                braw = ai["brand"].get("value")
                                if not isinstance(braw, str) or _is_junk_brand(braw):
                                    ai.pop("brand", None)
                                    lots_changed = True
                            for sf, is_m in (("model", True), ("spec", False)):
                                if isinstance(ai.get(sf), dict):
                                    sval = ai[sf].get("value")
                                    if not isinstance(sval, str) or not is_valid_model_or_spec(sval, is_model=is_m):
                                        ai.pop(sf, None)
                                        lots_changed = True
                    kept_brs.append(br)
                if len(kept_brs) != len(lot["bid_results"]):
                    lots_changed = True
                    if kept_brs:
                        lot["bid_results"] = kept_brs
                    else:
                        lot.pop("bid_results", None)
            kept_lots.append(lot)
        if lots_changed:
            changed_fields.append("lots")
            sanitized["lots"] = kept_lots

    if isinstance(sanitized.get("contract"), dict) and isinstance(sanitized["contract"].get("items"), list):
        ctr_items = sanitized["contract"]["items"]
        cleaned_ctr = _clean_awarded_items_brands(ctr_items)
        if cleaned_ctr != ctr_items:
            sanitized["contract"]["items"] = cleaned_ctr
            changed_fields.append("contract")

    if isinstance(sanitized.get("decision_brief"), dict) and doc is not None:
        db = sanitized["decision_brief"]
        db_prov = db.get("prov") if isinstance(db.get("prov"), dict) else None
        if isinstance(db_prov, dict) and db_prov.get("method") != "rule":
            db_summary = str(db.get("summary") or "")
            if _brief_claims_grounded(db_summary, doc, sanitized, None) is not None:
                sanitized.pop("decision_brief", None)
                changed_fields.append("decision_brief")

    used_refs = {ref for _, ref in evidence_links([sanitized])}
    pruned_ev = {k: copy.deepcopy(v) for k, v in (llm_evidence or {}).items() if k in used_refs}
    return sanitized, pruned_ev, list(dict.fromkeys(changed_fields))


def normalize_fact_procurement_category(fact: dict) -> bool:
    """Re-apply deterministic procurement_category rules to a merged fact; returns True if modified."""
    if not isinstance(fact, dict):
        return False
    title_val = (fact.get("title") or {}).get("value") if isinstance(fact.get("title"), dict) else ""
    sc_codes = [
        (sc.get("category") or {}).get("code")
        for sc in (fact.get("subject_categories") or ())
        if isinstance(sc, dict) and isinstance((sc.get("category") or {}).get("code"), str)
    ]
    raw_cat = fact.get("procurement_category") if isinstance(fact.get("procurement_category"), str) else None
    norm = normalize_procurement_category(raw_cat, str(title_val or ""), sc_codes)
    if norm is not None and norm != raw_cat:
        fact["procurement_category"] = norm
        return True
    return False


def is_complete_notice_fact(fact: dict) -> bool:
    """检查事实是否满足 notice.schema.json 的阶段必填结构约束，防止物化阶段触发契约失败。"""
    if not isinstance(fact, dict):
        return False
    notice_type = fact.get("notice_type")
    if not isinstance(notice_type, str) or "title" not in fact:
        return False
    lots = fact.get("lots")
    if not isinstance(lots, list) or not lots:
        return False
    if notice_type in ("amendment", "clarification") and "amendment" not in fact:
        return False
    if notice_type == "contract" and "contract" not in fact:
        return False
    if notice_type == "acceptance" and "acceptance" not in fact:
        return False
    if notice_type in ("termination", "failure") and "ending" not in fact:
        return False
    if notice_type in ("award", "candidate"):
        if fact.get("result_details_pending") is True:
            warnings = (fact.get("quality") or {}).get("warnings") or []
            return any(isinstance(w, dict) and w.get("code") == "RESULT_DETAILS_PENDING" for w in warnings)
        return any(isinstance(lot, dict) and bool(lot.get("bid_results")) for lot in lots)
    return True


class ModelVerifiedNoticeExtractor:
    """可插拔的混合提取器：通过外部 proposer 提供候选 JSON，经逐字核验生成带证据领域事实。"""

    id = "proc.llm-verified"
    version = "0.1.0"
    fact_types = ("tendering.notice",)

    def __init__(
        self,
        proposer: Callable[[Document], dict | None],
        *,
        default_confidence: float = 0.85,
    ) -> None:
        self._proposer = proposer
        self._default_confidence = _validate_confidence(default_confidence)

    def applies(self, doc: Document, source: dict) -> bool:
        return bool(doc.blocks)

    def extract(self, doc: Document, ctx: ExtractionContext) -> ExtractionResult:
        candidate = self._proposer(doc)
        if candidate is None:
            return ExtractionResult()
        from .llm_verified import verify_model_extraction

        return verify_model_extraction(
            doc, ctx, candidate, default_confidence=self._default_confidence
        )


def _norm_compare_scalar(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = "".join(value.split()).strip().lower()
    return s or None


def _norm_compare_money(obj: object) -> str | None:
    if not isinstance(obj, dict) or obj.get("currency") != "CNY":
        return None
    raw = obj.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dec = Decimal(raw.strip()).normalize()
        return str(dec)
    except InvalidOperation:
        return raw.strip()


def _fact_field_snapshot(fact: dict | None, *, raw_candidate: dict | None = None) -> dict[str, object]:
    if not isinstance(fact, dict):
        return {}
    out: dict[str, object] = {}
    nt = (raw_candidate.get("notice_type") if isinstance(raw_candidate, dict) else None) or fact.get("notice_type")
    if isinstance(nt, str) and nt.strip():
        out["notice_type"] = nt.strip()
    for org_key in ("buyer", "agency", "project_owner", "single_source_supplier"):
        org = fact.get(org_key)
        if isinstance(org, dict) and (n := _norm_compare_scalar(org.get("name_raw"))):
            out[org_key] = n
    for code_key in ("project_code", "notice_code"):
        obj = fact.get(code_key)
        if isinstance(obj, dict) and (v := _norm_compare_scalar(obj.get("value"))):
            out[code_key] = v
    loc = fact.get("location")
    if isinstance(loc, dict) and isinstance(loc.get("code"), str) and loc["code"].strip():
        out["location"] = loc["code"].strip()
    for money_key in ("budget", "max_price", "award_amount"):
        if (m := _norm_compare_money(fact.get(money_key))):
            out[money_key] = m
    for enum_key in ("procurement_category", "method", "trading_system"):
        val = fact.get(enum_key)
        if isinstance(val, str) and val.strip():
            out[enum_key] = val.strip()
    winners: set[str] = set()
    eval_method: str | None = None
    bid_ddl: str | None = None
    for lot in fact.get("lots") or []:
        if not isinstance(lot, dict):
            continue
        if eval_method is None and isinstance(lot.get("evaluation_method"), str) and lot["evaluation_method"].strip():
            eval_method = lot["evaluation_method"].strip()
        for ddl in lot.get("deadlines") or []:
            if isinstance(ddl, dict) and ddl.get("type") == "bid_submission" and isinstance(ddl.get("at"), dict):
                at_v = ddl["at"].get("value")
                if isinstance(at_v, str) and at_v.strip():
                    if bid_ddl is None or at_v.strip() < bid_ddl:
                        bid_ddl = at_v.strip()
        for br in lot.get("bid_results") or []:
            if not isinstance(br, dict):
                continue
            if br.get("stage") == "award" or br.get("is_winner") is True:
                bidder = br.get("bidder")
                if isinstance(bidder, dict) and (bn := _norm_compare_scalar(bidder.get("name_raw"))):
                    winners.add(bn)
    if winners:
        out["winners"] = sorted(winners)
    if eval_method:
        out["evaluation_method"] = eval_method
    if bid_ddl:
        out["deadline_bid_submission"] = bid_ddl
    return out


def compute_rule_llm_diff(
    base_fact: dict | None,
    llm_fact: dict,
    *,
    raw_candidate: dict | None = None,
) -> dict:
    """保留规则层与 LLM 提取字段的双轨对比矩阵，用于持续评估幻觉率/一致率与反哺确定性规则。"""
    rule_snap = _fact_field_snapshot(base_fact)
    llm_snap = _fact_field_snapshot(llm_fact, raw_candidate=raw_candidate)
    fields: dict[str, dict] = {}
    counts = {"agree": 0, "conflict": 0, "llm_fill": 0, "rule_only": 0}
    for key in sorted(set(rule_snap) | set(llm_snap)):
        in_r = key in rule_snap
        in_l = key in llm_snap
        if in_r and in_l:
            status = "agree" if rule_snap[key] == llm_snap[key] else "conflict"
            fields[key] = {"rule": rule_snap[key], "llm": llm_snap[key], "status": status}
        elif in_l:
            status = "llm_fill"
            fields[key] = {"rule": None, "llm": llm_snap[key], "status": status}
        else:
            status = "rule_only"
            fields[key] = {"rule": rule_snap[key], "llm": None, "status": status}
        counts[status] += 1
    return {"fields": fields, "summary": counts}


def summarize_verification_tiers(llm_fact: dict, warnings: list[dict]) -> dict:
    """按 Level 1 (硬事实) / Level 2 (灵活属性) / Level 3 (语义标签与摘要) 统计核验通过与拦截数。"""
    l1_acc = sum(
        1 for k in (
            "title", "notice_code", "project_code", "approval_code", "funding_source",
            "buyer", "agency", "project_owner", "single_source_supplier",
            "budget", "max_price", "award_amount", "published_at", "location",
            "procurement_category", "trading_system", "method", "contract",
        )
        if k in llm_fact
    )
    l1_acc += len(llm_fact.get("contacts") or []) + len(llm_fact.get("subject_categories") or [])
    for lot in llm_fact.get("lots") or []:
        if isinstance(lot, dict):
            l1_acc += len(lot.get("items") or []) + len(lot.get("requirements") or [])
            l1_acc += len(lot.get("deadlines") or []) + len(lot.get("bid_results") or [])
    l2_acc = len(llm_fact.get("flexible_attributes") or [])
    l3_acc = (
        len(llm_fact.get("semantic_tags") or [])
        + len(llm_fact.get("search_keywords") or [])
        + (1 if isinstance(llm_fact.get("decision_brief"), dict) else 0)
    )

    l1_rej = l2_rej = l3_rej = 0
    for w in warnings:
        if not isinstance(w, dict):
            continue
        code = w.get("code", "")
        if code in _LEVEL2_WARN_CODES:
            l2_rej += 1
        elif code in _LEVEL3_WARN_CODES:
            l3_rej += 1
        elif isinstance(code, str) and code.startswith("UNVERIFIED_MODEL_"):
            l1_rej += 1
    return {
        "l1": {"accepted": l1_acc, "rejected": l1_rej},
        "l2": {"accepted": l2_acc, "rejected": l2_rej},
        "l3": {"accepted": l3_acc, "rejected": l3_rej},
    }


class ProtectedRuleMergePolicy:
    """Facade encapsulating Rule-First protected merge, overlay extraction/sanitization, completeness & audit diff."""

    @staticmethod
    def merge(
        base_fact: dict,
        base_evidence: dict[str, dict],
        llm_fact: dict,
        llm_evidence: dict[str, dict],
        *,
        doc: Document | None = None,
    ) -> tuple[dict, dict[str, dict], list[str]]:
        return merge_verified_fact(base_fact, base_evidence, llm_fact, llm_evidence, doc=doc)

    @staticmethod
    def extract_overlay(
        merged_fact: dict,
        merged_evidence: dict[str, dict],
    ) -> tuple[dict, dict[str, dict], str]:
        return extract_model_only_overlay(merged_fact, merged_evidence)

    @staticmethod
    def sanitize_llm_only(
        llm_fact: dict,
        llm_evidence: dict[str, dict],
        doc: Document | None = None,
    ) -> tuple[dict, dict[str, dict], list[str]]:
        return sanitize_llm_only_fact(llm_fact, llm_evidence, doc=doc)

    @staticmethod
    def is_complete(fact: dict) -> bool:
        return is_complete_notice_fact(fact)

    @staticmethod
    def diff(base_fact: dict | None, llm_fact: dict, *, raw_candidate: dict | None = None) -> dict:
        return compute_rule_llm_diff(base_fact, llm_fact, raw_candidate=raw_candidate)

    @staticmethod
    def tier_stats(llm_fact: dict, warnings: list[dict]) -> dict:
        return summarize_verification_tiers(llm_fact, warnings)
