"""冻结来源的保守采购项目聚合；公告原版本不回填，关联和依赖独立保存。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import yaml
from sqlalchemy import text

from miaoqia.contracts import models
from miaoqia.kernel import ids, outbox, payloads
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.derivation import fingerprint
from miaoqia.sdk.fingerprint import (
    _LOT_SEG_PATTERNS,
    ALPHANUM_LOT_CODE_RE,
    ProjectCodeEntropyAndCoherencePolicy,
    classify_project_scope,
    dice_3gram,
    extract_subproject_or_lot_token,
    is_batch_serial_project_code,
    is_footnote_or_junk_lot_key,
    normalize_buyer_equiv_name,
    normalize_core_title,
    is_ndrc_approval_code,
    normalize_project_code,
    region_compatible,
)
from miaoqia.sdk.title_parser import (
    balanced_brackets as _balanced_brackets,
    normalize_subproject_stem as _normalize_subproject_stem,
    split_top_level_subproject as _split_top_level_subproject,
    strip_portal_echo_tail as _strip_portal_echo_tail,
)
from miaoqia.sdk.fingerprint import _LOT_PHASE_RE, _LOT_ZONE_RE
from miaoqia.sdk.zh import parse_multi_lot_money_cny

from .award_line_sync import AwardLineProjectSyncService
from .source_catalog import load_default_excluded_sources
from ..domain.bidder_merge import BidderMergePolicy
from ..domain.clustering import _STAGE_BUCKET_BY_TYPE, _extract_orig_ref_hints, _extract_sequence_batch_token
from ..domain.lifecycle import (
    ACTIVE_REOPEN_TYPES as _ACTIVE_REOPEN_TYPES,
    REBID_TITLE_RE as _REBID_TITLE_RE,
    TENDER_STAGE_TYPES as _TENDER_STAGE_TYPES,
    ProjectLifecycleRoundResolver,
    active_retender_after_award_stage as _active_retender_after_award_stage,
    compute_project_stage,
    derive_lot_status as _derive_lot_status,
    effective_member_type as _effective_member_type,
    member_has_future_bid_deadline as _member_has_future_bid_deadline,
    member_order_dt as _member_order_dt,
    notice_timeline_sort_key as _notice_timeline_sort_key,
    selected_title_member as _selected_title_member,
    valid_pub_dt as _valid_pub_dt,
)
from ..domain.project_lots import (
    PLACEHOLDER_LOT_NAME_RE as _PLACEHOLDER_LOT_NAME_RE,
    LotKeyCanonicalizer,
    _LOT_ID_RE,
)
from ..domain.project_lot_ledger import ProjectLotLedger
from ..domain.project_ledger_reducer import ProjectLedgerReducer, canonical_db_lot_key, notice_fact_to_ledger_record
from ..domain.notice_projection import (
    _EMALL_SMALL_ORDER_RE,
    _LOT1_OR_UNIT_RAW_RE,
    _RESULT_AMEND_TITLE_RE,
    _TOTAL_INVEST_RAW_RE,
    MAX_CNY_AMOUNT,
    TERMINAL_DEADLINE_NOTICE_TYPES,
    TERMINAL_PROJECT_STAGES,
    _cny_decimal,
    _derive_award_amount_cny,
    _derive_budget_cny,
    _instant_dt,
    _normalize_procurement_category,
    _raw_money_text,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_search_metadata_fields,
    has_junk_project_code,
    is_disqualification_reason_text,
    is_junk_project_code,
    repair_spaced_decimal_money as _repair_spaced_decimal_money,
    resolve_cluster_finer_region,
    sanitize_published_at,
)
from .clusters import resolve_buyer_uscc, upsert_buyer_alias
from ..api import FACT_RETRACTED
from .facts import fact_version, write_version, writer

RULE = "procurement-project@1.5.4"


def _is_public_only_project(proj: dict | None) -> bool:
    """Return True iff project is strictly public-classified with non-empty public:* rights tags."""
    if not isinstance(proj, dict) or proj.get("classification") != "public":
        return False
    tags = proj.get("rights_tags")
    return bool(tags) and all(isinstance(t, str) and t.startswith("public:") for t in tags)
PROJECT_TYPE = "tendering.procurement_project"
MAX_PROJECT_CODE_BYTES = 160
MAX_BUYER_NAME_BYTES = 256

PROJECT_ELIGIBLE_NOTICE_TYPES = frozenset({
    "intent",
    "plan",
    "tender",
    "prequalification",
    "inquiry",
    "consultation",
    "negotiation",
    "single_source",
    "framework",
    "price_limit",
    "supplier_enrollment",
    "amendment",
    "clarification",
    "candidate",
    "award",
    "contract",
    "acceptance",
    "failure",
    "termination",
})

_FALLBACK_PROCUREMENT_SOURCE_IDS = (
    "anhui-ggzy-construction",
    "anhui-government-procurement-spa",
    "national-public-resources",
    "cncecyc-ywgg1gc",
    "crecgec-home",
    "scbid-zbxx",
    "ygcgfwpt-transaction",
    "ccgp-central-public-tenders",
    "hubei-government-procurement-homepage",
    "hunan-government-procurement",
    "shanghai-government-procurement",
    "guangxi-government-procurement",
    "shanxi-government-procurement",
    "guizhou-government-procurement",
    "hefei-ggzy-engineer",
    "henan-ggzy-homepage-direct",
    "hubei-ggzy-construction",
    "hunan-ggzy-construction",
    "jiangxi-ggzy-announcements",
    "jiangsu-ggzy-construction",
    "changzhou-ggzy",
    "shijiazhuang-ggzy-construction",
    "shaanxi-ggzy-construction",
    "shaanxi-government-procurement",
    "shanxi-prec",
    "sichuan-ggzy-construction",
    "tibet-ggzy-construction",
    "xinjiang-ggzy-construction",
    "henan-government-procurement-home",
    "tibet-government-procurement-home",
    "xinjiang-government-procurement-home",
    "bfjsjt-tender",
    "china-tender-soe",
    "chnenergy-bidding",
    "csg-bidding",
    "chongqing-ggzy-trade-014",
    "cotenders-news",
    "crccep-bidding-mat",
    "js-218-206-153-6-trade",
    "jsjyztb-web-list",
    "luzhou-ggzy-tzgg",
    "m2-bid-list",
    "suzhou-ggzy-trade",
    "xuzhou-ggzy",
    "ymzec-trade-info",
    "zhejiang-government-procurement",
    "beijing-ggzy",
    "shenzhen-ggzy",
    "zhejiang-ggzy",
    "beijing-ccgp",
    "fudan-cggg",
    "nanjing-ggzy",
    "guangzhou-ggzy",
    "sanming-ggzy",
    "zhangzhou-ggzy",
    "yantai-ggzy",
    "wuhan-ggzy",
    "hebei-ccgp",
    "dalian-ggzy",
    "guangxi-ggzy",
    "shanghai-ggzy",
    "sjtu-cg",
    "sysu-cg",
    "china-post-cg",
    "china-tower-cg",
    "qilu-hospital",
)


def _load_registered_namespaces() -> dict[str, str]:
    namespaces = {"official-qzygjy": "qzygjy:buyer-project-code"}
    for sid in _FALLBACK_PROCUREMENT_SOURCE_IDS:
        namespaces[sid] = f"{sid}:buyer-project-code"
    candidates: list[Path] = []
    packs_env = os.environ.get("MIAOQIA_PACKS_DIR", "").strip()
    if packs_env:
        candidates.append(Path(packs_env) / "information_domains/procurement/sources.yaml")
    for parent in Path(__file__).resolve().parents:
        cand = parent / "packs/information_domains/procurement/sources.yaml"
        if cand.is_file():
            candidates.append(cand)
            break
    for path in candidates:
        if path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for src in data.get("sources") or ():
                sid = str((src or {}).get("source_id") or "").strip()
                if sid and sid not in namespaces:
                    namespaces[sid] = f"{sid}:buyer-project-code"
            break
    return namespaces


# Each registered procurement source receives a source-scoped project_code namespace;
# cross-platform codes are never merged blindly, and unknown sources stay pending_namespace.
NAMESPACES = _load_registered_namespaces()

_NOTICE_TYPE_TITLE_PRIORITY = {
    "tender": 0,
    "negotiation": 0,
    "consultation": 0,
    "inquiry": 0,
    "prequalification": 0,
    "single_source": 0,
    "framework": 0,
    "intent": 1,
    "plan": 1,
    "price_limit": 1,
    "supplier_enrollment": 1,
    "candidate": 2,
    "award": 3,
    "contract": 4,
    "acceptance": 4,
}
def _is_pure_ancillary_title(title: str) -> bool:
    """Identify construction-engineering ancillary notices (supervision/design/survey/cost/testing/audit) for round isolation."""
    return _canon.is_ancillary_engineering_split_title(title)


_ELIG_CONSORTIUM_RULE_CUES = (
    "不得", "须", "应当", "要求", "不超过", "协议", "具备", "资质",
    "接受联合体", "不接受", "联合体投标",
)
_ELIG_ORG_ROSTER_CUES = (
    "牵头人：", "牵头人:", "联合体成员：", "联合体成员:", "成员单位：", "成员单位:",
    "中标人：", "中标人:", "中标单位：", "中标单位:", "中标供应商：", "中标供应商:",
    "有限公司", "有限责任公司", "股份有限公司", "研究院", "设计院", "研究所", "事务所",
)
_NON_ELIGIBILITY_NOTICE_TYPES = frozenset({
    "award", "candidate", "contract", "acceptance", "termination", "failure",
})


def _is_winning_consortium_roster(text: object) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return any(c in text for c in _ELIG_ORG_ROSTER_CUES) and not any(c in text for c in _ELIG_CONSORTIUM_RULE_CUES)


def _sanitize_lot_conditions(conds: object, *, notice_type: str | None) -> dict | None:
    if not isinstance(conds, dict) or not conds:
        return None
    out = dict(conds)
    ct = out.get("consortium_terms")
    if ct is not None:
        ct_val = ct.get("value") if isinstance(ct, dict) else (ct if isinstance(ct, str) else "")
        if notice_type in _NON_ELIGIBILITY_NOTICE_TYPES or _is_winning_consortium_roster(ct_val):
            out.pop("consortium_terms", None)
    imp = out.get("imported_products")
    if imp is not None:
        imp_val = imp.get("value") if isinstance(imp, dict) else (imp if isinstance(imp, str) else "")
        cleaned_imp = _canon.clean_checkbox_policy(imp_val) if isinstance(imp_val, str) else None
        if not cleaned_imp:
            out.pop("imported_products", None)
        elif isinstance(imp, dict):
            out["imported_products"] = {**imp, "value": cleaned_imp}
        else:
            out["imported_products"] = cleaned_imp
    return out or None


def _scrub_bid_result_entry(br: dict, *, is_medical: bool = False) -> dict:
    repaired_price = _repair_spaced_decimal_money(br.get("price")) if isinstance(br.get("price"), dict) else None
    repaired_amt = _repair_spaced_decimal_money(br.get("amount")) if isinstance(br.get("amount"), dict) else None
    aitems = br.get("awarded_items")
    cleaned_aitems = None
    if isinstance(aitems, list):
        changed_ai = False
        new_ai = []
        for ai in aitems:
            if not isinstance(ai, dict):
                new_ai.append(ai)
                continue
            b_obj = ai.get("brand")
            b_val = b_obj.get("value") if isinstance(b_obj, dict) else (b_obj if isinstance(b_obj, str) else "")
            m_obj = ai.get("model")
            m_val = m_obj.get("value") if isinstance(m_obj, dict) else (m_obj if isinstance(m_obj, str) else "")
            ai_work = dict(ai)
            ai_dirty = False
            if b_obj is not None and _canon.is_junk_brand(b_val, is_medical=is_medical):
                ai_work.pop("brand", None)
                ai_dirty = True
            elif isinstance(b_obj, dict) and b_val:
                nb = _canon.normalize_brand(b_val, is_medical=is_medical)
                if nb and nb != b_val:
                    ai_work["brand"] = {**b_obj, "value": nb}
                    ai_dirty = True
            if isinstance(m_obj, dict) and m_val:
                cm = _canon.clean_model_surface(m_val)
                if cm and cm != m_val:
                    ai_work["model"] = {**m_obj, "value": cm}
                    ai_dirty = True
            new_ai.append(ai_work if ai_dirty else ai)
            if ai_dirty:
                changed_ai = True
        if changed_ai:
            cleaned_aitems = new_ai
    if (
        (repaired_price is None or repaired_price is br.get("price"))
        and (repaired_amt is None or repaired_amt is br.get("amount"))
        and cleaned_aitems is None
    ):
        return br
    return {
        **br,
        **({"price": repaired_price} if repaired_price is not None else {}),
        **({"amount": repaired_amt} if repaired_amt is not None else {}),
        **({"awarded_items": cleaned_aitems} if cleaned_aitems is not None else {}),
    }


_fold_same_rank_candidate_consortiums = BidderMergePolicy.fold_same_rank_candidate_consortiums
_canonical_lead_org_key = BidderMergePolicy.canonical_lead_org_key
_UNPARTITIONED_LOT_KEYS = LotKeyCanonicalizer.UNPARTITIONED_LOT_KEYS
_normalize_lot_num = LotKeyCanonicalizer.normalize_lot_num
_canonical_lot_key = LotKeyCanonicalizer.canonical_lot_key
_is_valid_lot_name = LotKeyCanonicalizer.is_valid_lot_name
_is_confirmed_notice_lot = LotKeyCanonicalizer.is_confirmed_notice_lot


_ACTIVE_REOPEN_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
    "amendment", "clarification", "candidate",
})
_TENDER_STAGE_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
})
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _requirement_text(req: object) -> str:
    if not isinstance(req, dict):
        return ""
    txt = req.get("text")
    if isinstance(txt, dict):
        return str(txt.get("value") or "").strip()
    if isinstance(txt, str):
        return txt.strip()
    return ""


def _map_lot_items_to_awarded_items(items: object) -> list[dict]:
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("name"), dict):
            continue
        ai: dict = {"name": it["name"]}
        if isinstance(it.get("spec"), dict):
            ai["spec"] = it["spec"]
        br = it.get("brand") or it.get("brand_required")
        if isinstance(br, dict):
            ai["brand"] = br
        md = it.get("model") or it.get("model_required")
        if isinstance(md, dict):
            ai["model"] = md
        if isinstance(it.get("quantity"), dict):
            ai["quantity"] = it["quantity"]
        if isinstance(it.get("unit_price"), dict) and isinstance(it.get("unit_price_unit"), dict):
            ai["unit_price"] = _repair_spaced_decimal_money(it["unit_price"])
            ai["unit_price_unit"] = it["unit_price_unit"]
        out.append(ai)
    return out


def _extract_explicit_lot_discriminator(m: dict) -> str | None:
    texts: list[str] = []
    m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
    if len(m_lots) == 1:
        lname = ((m_lots[0].get("name") or {}).get("value") or "").strip() if isinstance(m_lots[0].get("name"), dict) else ""
        if lname and (not _PLACEHOLDER_LOT_NAME_RE.fullmatch(lname) or re.search(r"[0-9一二三四五六七八九十Ⅰ-Ⅹ]", lname)):
            texts.append(lname)
    title = ((m.get("title") or {}).get("value") or "").strip() if isinstance(m.get("title"), dict) else ""
    if title:
        texts.append(title)
    for text in texts:
        seg_hits: set[str] = set()
        for pat in _LOT_SEG_PATTERNS:
            for match in pat.finditer(text):
                seg_hits.add(f"seg:{_normalize_lot_num(match.group(1))}")
        if len(seg_hits) == 1:
            return next(iter(seg_hits))
    for text in texts:
        phase_hits = {f"phase:{_normalize_lot_num(match.group(1))}" for match in _LOT_PHASE_RE.finditer(text)}
        if len(phase_hits) == 1:
            return next(iter(phase_hits))
    for text in texts:
        zone_hits = {
            f"zone:{_normalize_lot_num(match.group(1) or match.group(2))}"
            for match in _LOT_ZONE_RE.finditer(text)
        }
        if len(zone_hits) == 1:
            return next(iter(zone_hits))
    own_codes: set[str] = set()
    for field_name in ("project_code", "notice_code"):
        obj = m.get(field_name)
        if isinstance(obj, dict):
            raw_val = (obj.get("value") or "").strip()
            if raw_val:
                compact = _canon.to_halfwidth_ascii(raw_val).upper().strip()
                own_codes.add(compact)
    for text in texts:
        upper_text = _canon.to_halfwidth_ascii(text).upper()
        code_hits = {
            match.group(1)
            for match in ALPHANUM_LOT_CODE_RE.finditer(upper_text)
            if not any(match.group(1) == oc or match.group(1) in oc for oc in own_codes)
            or re.match(r"^\s*(?:标段|标包|包件|分包|标项)", upper_text[match.end():])
        }
        if len(code_hits) == 1:
            return f"code:{next(iter(code_hits))}"
    return None


def _member_norm_proc_cat(m: dict) -> str | None:
    raw_proc_cat = m.get("procurement_category")
    m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
    if not (isinstance(raw_proc_cat, str) and raw_proc_cat.strip()):
        lot_cats = {
            l.get("procurement_category").strip()
            for l in m_lots
            if isinstance(l.get("procurement_category"), str) and l.get("procurement_category").strip()
        }
        if len(lot_cats) == 1:
            raw_proc_cat = next(iter(lot_cats))
    title_str = (m.get("title") or {}).get("value") if isinstance(m.get("title"), dict) else ""
    subj_cats = [
        sc.get("category", {}).get("code", "")
        for sc in (m.get("subject_categories") or ())
        if isinstance(sc, dict) and isinstance(sc.get("category"), dict)
    ]
    return _normalize_procurement_category(raw_proc_cat, title_str or "", subj_cats)


def _extract_subproject_stems(round_members: list[dict]) -> dict[str, str]:
    by_prefix: dict[str, list[tuple[str, str]]] = {}
    unsplit_single: list[tuple[str, str]] = []
    for m in round_members:
        if m.get("notice_type") in ("amendment", "clarification"):
            continue
        m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
        if len(m_lots) != 1:
            continue
        title = ((m.get("title") or {}).get("value") or "").strip() if isinstance(m.get("title"), dict) else ""
        if not title:
            continue
        split_res = _split_top_level_subproject(title)
        if split_res is None:
            unsplit_single.append((m["id"], _strip_portal_echo_tail(title)))
            continue
        prefix, raw_tail = split_res
        stem = _normalize_subproject_stem(raw_tail, prefix)
        if len(prefix) < 6 or stem is None:
            unsplit_single.append((m["id"], _strip_portal_echo_tail(title)))
            continue
        by_prefix.setdefault(prefix, []).append((m["id"], stem))

    # Recover unsplit EPC members (e.g. '施工图设计-采购-施工总承包EPC(临时用电)') sharing a multi-lot prefix.
    dominant_prefixes = sorted(
        (p for p, items in by_prefix.items() if len(p) >= 8 and items),
        key=len,
        reverse=True,
    )
    for mid, ctitle in unsplit_single:
        for prefix in dominant_prefixes:
            if len(ctitle) > len(prefix) + 3 and ctitle.startswith(prefix):
                tail = ctitle[len(prefix) :].lstrip()
                stem = _normalize_subproject_stem(tail, prefix)
                if stem is not None:
                    by_prefix[prefix].append((mid, stem))
                break

    out: dict[str, str] = {}
    for items in by_prefix.values():
        if len({stem for _, stem in items}) >= 2:
            for mid, stem in items:
                out[mid] = f"sub:{stem[:40]}"
    return out


def _is_inflated_member_budget(m: dict) -> bool:
    m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
    title = ((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else ""
    if len(m_lots) > 1:
        b_dec = _cny_decimal(m.get("budget"), allow_multi_lot=True)
        if b_dec is None:
            return False
        raw_mp = m.get("max_price")
        mp_dec = _cny_decimal(raw_mp, allow_multi_lot=True)
        if mp_dec is None and all(isinstance(l.get("max_price"), dict) for l in m_lots):
            lot_mps = [_cny_decimal(l["max_price"], allow_multi_lot=True) for l in m_lots]
            if all(v is not None for v in lot_mps):
                mp_dec = sum(v for v in lot_mps if v is not None)
                raw_mp = None
        if mp_dec is None or mp_dec < Decimal("10000") or _LOT1_OR_UNIT_RAW_RE.search(_raw_money_text(raw_mp)):
            return False
        if _is_pure_ancillary_title(title) and b_dec >= mp_dec * Decimal("2"):
            return True
        return b_dec >= mp_dec * Decimal("10")
    raw_b = m.get("budget") or (m_lots[0].get("budget") if len(m_lots) == 1 else None)
    raw_mp = m.get("max_price") or (m_lots[0].get("max_price") if len(m_lots) == 1 else None)
    b_dec = _cny_decimal(raw_b, allow_multi_lot=True)
    mp_dec = _cny_decimal(raw_mp, allow_multi_lot=True)
    if b_dec is None:
        return False
    # Guard single-lot/outcome members against classic 10,000x 万元-unit typos when award_amount is present.
    aw_dec = _derive_award_amount_cny(m)
    if aw_dec is not None and aw_dec >= Decimal("10000") and b_dec >= aw_dec * Decimal("50"):
        return True
    if mp_dec is None or mp_dec < Decimal("10000"):
        if _extract_explicit_lot_discriminator(m) is not None:
            if _TOTAL_INVEST_RAW_RE.search(_raw_money_text(raw_b)):
                return True
            if b_dec >= Decimal("500000000") and _member_norm_proc_cat(m) == "works":
                return True
        return False
    if _LOT1_OR_UNIT_RAW_RE.search(_raw_money_text(raw_mp)):
        return False
    from miaoqia.sdk.canon.amount_policy import should_prefer_max_price as _sdk_should_prefer_max_price

    return _sdk_should_prefer_max_price(
        b_dec,
        mp_dec,
        budget_raw=_raw_money_text(raw_b),
        mp_raw=_raw_money_text(raw_mp),
        norm_proc_cat=_member_norm_proc_cat(m),
        total_lots=1,
        max_price_is_full_project=True,
    )


def _is_inflated_notice_budget_vs_lot(m: dict) -> bool:
    """Detect single-lot notices whose notice-level budget reflects total project capex while lot.budget holds the lot budget."""
    m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
    if len(m_lots) != 1:
        return False
    raw_nb = m.get("budget")
    raw_lb = m_lots[0].get("budget")
    if not isinstance(raw_nb, dict) or not isinstance(raw_lb, dict):
        return False
    nb = _cny_decimal(raw_nb, allow_multi_lot=True)
    lb = _cny_decimal(raw_lb, allow_multi_lot=True)
    if nb is None or lb is None or lb < Decimal("10000"):
        return False
    title = ((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else ""
    if _is_pure_ancillary_title(title) and nb >= lb * Decimal("2"):
        return True
    return nb >= lb * Decimal("10")


def _valid_member_pub_dt(m: dict) -> datetime | None:
    pub_raw = (m.get("published_at") or {}).get("value") if isinstance(m.get("published_at"), dict) else None
    obs_raw = m.get("observed_at")
    return sanitize_published_at(_instant_dt({"value": pub_raw} if pub_raw else None), _instant_dt(obs_raw))


def _deterministic_crockford_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    val = int.from_bytes(digest[:17], "big") >> 6
    chars = [_CROCKFORD[(val >> (5 * i)) & 31] for i in range(25, -1, -1)]
    return prefix + "".join(chars)


def _deterministic_lot_id(key: str) -> str:
    return _deterministic_crockford_id("lot_", key)


def _deterministic_bdr_id(key: str) -> str:
    return _deterministic_crockford_id("bdr_", key)


_LOT_RANGE_KEY_RE = re.compile(
    r"(?:\d+\s*[-~—至到]\s*\d+|[一二三四五六七八九十]+\s*[-~—至到]\s*[一二三四五六七八九十]+)"
)


def _active_round_members(ordered: list[dict]) -> tuple[int, list[dict]]:
    """Delegate round splitting to the SSOT ProjectLifecycleRoundResolver."""
    return ProjectLifecycleRoundResolver.split_active_round(
        ordered,
        extract_lot_disc=_extract_explicit_lot_discriminator,
    )


def _active_round_members_for(ordered: list[dict]) -> tuple[int, list[dict]]:
    """Chronologically sort ordered members and return (round_idx, round_members)."""
    return ProjectLifecycleRoundResolver.split_active_round_for(
        ordered,
        extract_lot_disc=_extract_explicit_lot_discriminator,
    )


def resolve_cluster_post_award_retender_stage(
    eligible_facts: list[dict],
    cluster_id: str,
    *,
    has_positive_reduced_award: bool = False,
    is_multilot_confirmed_award: bool = False,
) -> str | None:
    """Public application facade evaluating post-award stage overrides in exact parity with `_build_project_body`."""
    if not eligible_facts:
        return None
    ord_main = [
        m for m in eligible_facts if not _is_pure_ancillary_title(((m.get("title") or {}).get("value") or ""))
    ] or eligible_facts
    r_idx, r_mems = _active_round_members_for(ord_main)
    r_main = [
        m for m in r_mems if not _is_pure_ancillary_title(((m.get("title") or {}).get("value") or ""))
    ] or r_mems
    merged_lots_cl, _, _ = _collect_group_project_lots(r_main, cluster_id, r_idx)
    if not is_multilot_confirmed_award:
        retender_stage = _active_retender_after_award_stage(ord_main, merged_lots=merged_lots_cl)
        if retender_stage in ("announced", "amended"):
            return retender_stage
    max_aw_dt = max(
        (
            dt
            for m in ord_main
            if _effective_member_type(m) in ("award", "contract")
            and (dt := (_valid_pub_dt(m) or _member_order_dt(m))) is not None
        ),
        default=None,
    )
    has_later_tender = max_aw_dt is not None and any(
        _effective_member_type(m) in (_TENDER_STAGE_TYPES | {"amendment", "clarification"})
        and (dt := (_valid_pub_dt(m) or _member_order_dt(m))) is not None
        and dt > max_aw_dt
        for m in ord_main
    )
    if not has_later_tender:
        return None
    stage = compute_project_stage(r_main, merged_lots=merged_lots_cl, has_prior_round=(r_idx > 0))
    raw_award = _pick_project_award_amount(r_main, merged_lots_cl)
    cur_raw_aw_d = _cny_decimal(raw_award)
    has_pos_aw = has_positive_reduced_award or (cur_raw_aw_d is not None and cur_raw_aw_d > 0)
    real_lots = [lt for lt in merged_lots_cl if isinstance(lt, dict) and lt.get("lot_key") != "all"]
    if (
        not has_pos_aw
        and len(real_lots) >= 2
        and stage == "announced"
        and any(lt.get("status") == "open" for lt in real_lots)
    ):
        return "announced"
    if (
        stage == "candidate_published"
        and len(real_lots) >= 3
        and any(lt.get("status") == "awarded" for lt in real_lots)
        and any(lt.get("status") == "candidate_published" for lt in real_lots)
        and any(lt.get("status") == "open" for lt in real_lots)
    ):
        return "candidate_published"
    return None


def _prioritized_members(members: list[dict], selected: dict) -> list[dict]:
    def _key(n: dict) -> tuple[int, int, int, str]:
        is_sel = 0 if n["id"] == selected["id"] else 1
        is_anc = 1 if _is_pure_ancillary_title(((n.get("title") or {}).get("value") or "")) else 0
        is_tender = 0 if n.get("notice_type") in _TENDER_STAGE_TYPES else 1
        return (is_sel, is_anc, is_tender, n["id"])
    return sorted(members, key=_key)


def _lot_award_amount(
    winners: list[dict],
    active_lot_count: int,
    notice_award: dict | None,
    *,
    contract_award: dict | None = None,
    has_multi_distinct_contracts: bool = False,
) -> dict | None:
    winners_award: dict | None = None
    winners_total: Decimal | None = None
    win_cur: str | None = None
    if winners:
        currencies = {(w.get("price") or {}).get("currency") for w in winners if isinstance(w.get("price"), dict)}
        if (
            len(currencies) == 1
            and None not in currencies
            and len(winners) == sum(1 for w in winners if isinstance(w.get("price"), dict))
            and all(BidderMergePolicy.has_usable_total_price(w) for w in winners)
        ):
            cur = next(iter(currencies))
            if len(winners) == 1:
                winners_award = winners[0]["price"]
                win_cur = cur
                try:
                    winners_total = Decimal(str(winners[0]["price"]["value"]))
                except (InvalidOperation, KeyError, TypeError):
                    winners_total = None
            else:
                try:
                    total = sum(Decimal(str(w["price"]["value"])) for w in winners)
                except (InvalidOperation, KeyError, TypeError):
                    total = None
                if total is not None and total >= 0:
                    val_str = format(total.normalize(), "f")
                    if "." in val_str:
                        val_str = val_str.rstrip("0").rstrip(".") or "0"
                    winners_award = {"value": val_str, "currency": cur, "prov": winners[0]["price"]["prov"]}
                    winners_total = total
                    win_cur = cur
    if has_multi_distinct_contracts and isinstance(contract_award, dict):
        if winners_award is None:
            return contract_award
        try:
            c_val = Decimal(str(contract_award["value"]))
        except (InvalidOperation, KeyError, TypeError):
            c_val = None
        c_cur = contract_award.get("currency")
        if c_val is not None and winners_total is not None and c_cur == win_cur and c_val >= winners_total:
            return contract_award
        return winners_award
    if winners_award is not None:
        return winners_award
    if isinstance(contract_award, dict):
        return contract_award
    if active_lot_count == 1 and isinstance(notice_award, dict):
        return notice_award
    return None


def _merge_lot_member_fields(
    entry: dict,
    touching: list[dict],
    m: dict,
    l: dict,
    *,
    shared_member_budgets: set[str] | None = None,
    member_disc: str | None = None,
    is_flattened_default_award: bool = False,
) -> None:
    """Merge a member notice lot's descriptive fields, deadlines, and bid results into an aggregated lot entry."""
    touching.append(m)
    m_lots = [x for x in (m.get("lots") or ()) if isinstance(x, dict)]
    _CORRECTION_TOKS = ("更正", "变更", "澄清", "答疑", "补充公告", "延期")
    if isinstance(l.get("name"), dict) and _is_valid_lot_name(l["name"].get("value") or ""):
        cand_name = str(l["name"].get("value") or "").strip()
        is_amend = m.get("notice_type") == "amendment"
        is_correction_echo = is_amend and any(tok in cand_name for tok in _CORRECTION_TOKS)
        m_title_val = str(((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "").strip()
        echoes_title = is_amend and bool(m_title_val and cand_name == m_title_val)
        cur_name_val = str(((entry.get("name") or {}).get("value") or "") if isinstance(entry.get("name"), dict) else "")
        cur_is_correction_echo = bool(cur_name_val and any(tok in cur_name_val for tok in _CORRECTION_TOKS))
        has_result_state = bool(entry.get("_winners") or entry.get("_candidates") or entry.get("_contract_amts"))
        if (
            ("name" not in entry and not is_correction_echo and not echoes_title)
            or (cur_is_correction_echo and not is_correction_echo and not echoes_title)
            or (is_amend and not has_result_state and not is_correction_echo and not echoes_title)
        ):
            entry["name"] = l["name"]
    elif "name" not in entry and isinstance(m.get("title"), dict) and (m["title"].get("value") or "").strip():
        t_val = str(m["title"].get("value") or "").strip()
        if not (m.get("notice_type") == "amendment" and any(tok in t_val for tok in _CORRECTION_TOKS)):
            entry["name"] = m["title"]
    for field in (
        "procurement_category", "budget", "max_price", "consortium_allowed", "authorization_required",
        "conditions", "project_name", "project_code", "project_owner", "estimated_contract_amount",
    ):
        val = l.get(field)
        if val is None and len(m_lots) == 1 and field in ("budget", "max_price", "procurement_category"):
            val = m.get(field)
            if field == "max_price" and val is not None:
                val_dec = _cny_decimal(val, allow_multi_lot=True)
                b_dec = _cny_decimal(m.get("budget"), allow_multi_lot=True)
                if val_dec is not None and b_dec is not None and val_dec == b_dec:
                    if _is_inflated_member_budget(m):
                        val = None
                    elif "max_price" in entry:
                        cur_mp = _cny_decimal(entry["max_price"], allow_multi_lot=True)
                        if cur_mp is not None and val_dec > cur_mp:
                            val = None
        if field == "budget" and val is not None and l.get("budget") is None and len(m_lots) == 1:
            if _is_inflated_member_budget(m):
                val = None
            else:
                b_dec = _cny_decimal(val, allow_multi_lot=True)
                if b_dec is not None and shared_member_budgets and _format_decimal_str(b_dec) in shared_member_budgets:
                    val = None
                elif member_disc and member_disc.startswith("seg:"):
                    mp_cand = l.get("max_price") or m.get("max_price")
                    mp_dec = _cny_decimal(mp_cand, allow_multi_lot=True)
                    if b_dec is not None and mp_dec is not None and mp_dec > Decimal(0) and b_dec > mp_dec * Decimal("1.05"):
                        val = None
        elif field == "budget" and len(m_lots) == 1 and _is_inflated_member_budget(m):
            val = None
        if val is not None and field == "procurement_category" and isinstance(val, str):
            val = _normalize_procurement_category(val, ((m.get("title") or {}).get("value") or "")) or val
        if val is not None and field == "conditions":
            val = _sanitize_lot_conditions(val, notice_type=m.get("notice_type"))
        if val is not None and (field not in entry or m.get("notice_type") == "amendment"):
            if field in ("budget", "max_price") and isinstance(val, dict):
                val = _repair_spaced_decimal_money(val)
            if field == "budget" and m.get("notice_type") == "amendment":
                entry["_amended_budget"] = True
            entry[field] = val
    items_vals = l.get("items")
    if isinstance(items_vals, list) and items_vals and ("items" not in entry or m.get("notice_type") == "amendment"):
        entry["items"] = items_vals
    req_vals = l.get("requirements")
    if (
        isinstance(req_vals, list)
        and req_vals
        and m.get("notice_type") not in _NON_ELIGIBILITY_NOTICE_TYPES
        and ("requirements" not in entry or m.get("notice_type") == "amendment")
    ):
        clean_reqs = [
            r for r in req_vals
            if isinstance(r, dict) and not (
                _requirement_text(r)
                and (
                    is_disqualification_reason_text(_requirement_text(r))
                    or _canon.is_junk_requirement_text(_requirement_text(r))
                    or _canon.is_non_eligibility_slot_text(_requirement_text(r))
                )
            )
        ]
        if clean_reqs:
            entry["requirements"] = clean_reqs
    for ddl in l.get("deadlines") or ():
        if isinstance(ddl, dict) and isinstance(ddl.get("type"), str):
            entry["_deadlines"][ddl["type"]] = ddl
    if isinstance(l.get("ending"), dict):
        entry["ending"] = l["ending"]
    is_med_member = any(
        isinstance(sc, dict)
        and isinstance(sc.get("category"), dict)
        and sc["category"].get("code") in ("medical_equipment", "medical_consumables")
        for sc in (m.get("subject_categories") or ())
    )
    if isinstance(l.get("ending"), dict):
        return
    if m.get("notice_type") == "amendment":
        disq_names: set[str] = set()
        for ch in ((m.get("amendment") or {}).get("changes") or ()):
            if (
                isinstance(ch, dict)
                and ch.get("field_path") == "/lots/0/bid_results"
                and isinstance(ch.get("before"), dict)
                and ch["before"].get("status") == "disqualified"
            ):
                b_nm = ((ch["before"].get("bidder") or {}).get("name_raw") or "").strip()
                if b_nm:
                    disq_names.add(_normalize_buyer_key_name(b_nm))
        repl_cands: list[dict] = []
        for raw_br in l.get("bid_results") or ():
            if not isinstance(raw_br, dict):
                continue
            b_nm = ((raw_br.get("bidder") or {}).get("name_raw") or "").strip()
            norm_b = _normalize_buyer_key_name(b_nm) if b_nm else ""
            if raw_br.get("stage") == "candidate" and norm_b and norm_b not in disq_names:
                repl_cands.append(_scrub_bid_result_entry(raw_br, is_medical=is_med_member))
        if len(repl_cands) >= 2:
            prev_by_norm: dict[str, dict] = {}
            for old_c in entry["_candidates"]:
                old_nm = ((old_c.get("bidder") or {}).get("name_raw") or "").strip()
                if old_nm:
                    prev_by_norm.setdefault(_normalize_buyer_key_name(old_nm), old_c)
            entry["_candidates"] = []
            entry["_cand_by_name"] = {}
            for br in l.get("bid_results") or ():
                if not isinstance(br, dict) or br.get("stage") != "candidate":
                    continue
                b_nm = ((br.get("bidder") or {}).get("name_raw") or "").strip()
                norm_b = _normalize_buyer_key_name(b_nm) if b_nm else ""
                if not norm_b or norm_b in disq_names:
                    continue
                merged_br = dict(br)
                prev_c = prev_by_norm.get(norm_b)
                if prev_c is not None:
                    if merged_br.get("price") is None and isinstance(prev_c.get("price"), dict):
                        merged_br["price"] = prev_c["price"]
                        for pk in ("price_kind", "price_kind_prov"):
                            if pk in prev_c and pk not in merged_br:
                                merged_br[pk] = prev_c[pk]
                    prev_b = prev_c.get("bidder") if isinstance(prev_c.get("bidder"), dict) else None
                    cur_b = merged_br.get("bidder") if isinstance(merged_br.get("bidder"), dict) else None
                    if prev_b and cur_b and not cur_b.get("uscc") and prev_b.get("uscc"):
                        b_copy = dict(cur_b)
                        b_copy["uscc"] = prev_b["uscc"]
                        merged_br["bidder"] = b_copy
                merged_br = _scrub_bid_result_entry(merged_br, is_medical=is_med_member)
                orig_lk = str(l.get("lot_key") or "1").strip() or "1"
                BidderMergePolicy.merge_candidate_row(
                    entry["_candidates"],
                    entry["_cand_by_name"],
                    merged_br,
                    source_notice_id=m["id"],
                    orig_lot_key=orig_lk,
                )
            return
        if disq_names:
            kept: list[dict] = []
            for old_c in entry["_candidates"]:
                old_nm = ((old_c.get("bidder") or {}).get("name_raw") or "").strip()
                old_norm = _normalize_buyer_key_name(old_nm) if old_nm else ""
                if old_norm in disq_names:
                    continue
                kept.append(old_c)
            entry["_candidates"] = kept
            entry["_cand_by_name"] = {
                _normalize_buyer_key_name(((c.get("bidder") or {}).get("name_raw") or "").strip()): idx
                for idx, c in enumerate(kept)
                if ((c.get("bidder") or {}).get("name_raw") or "").strip()
            }
    for br in l.get("bid_results") or ():
        if not isinstance(br, dict):
            continue
        br = _scrub_bid_result_entry(br, is_medical=is_med_member)
        bidder_name = ((br.get("bidder") or {}).get("name_raw") or "").strip()
        br_key = (br.get("stage"), bidder_name, br.get("rank"))
        if br.get("stage") == "candidate":
            orig_lk = str(l.get("lot_key") or "1").strip() or "1"
            BidderMergePolicy.merge_candidate_row(
                entry["_candidates"],
                entry["_cand_by_name"],
                br,
                source_notice_id=m["id"],
                orig_lot_key=orig_lk,
            )
        elif br.get("stage") == "award" and br.get("result_kind") == "framework_shortlist":
            if br_key not in entry["_short_seen"]:
                entry["_short_seen"].add(br_key)
                entry["_shortlist"].append(br)
        elif br.get("stage") == "award" and br.get("is_winner", True):
            BidderMergePolicy.merge_winner_row(
                entry["_winners"],
                entry["_win_by_name"],
                entry["_win_seen"],
                entry["_flat_win_indices"],
                br,
                is_flattened_default_award=is_flattened_default_award,
                source_notice_id=m["id"],
            )
    if isinstance(m.get("award_amount"), dict) and not _is_implausible_cny_money(m["award_amount"]) and entry["_notice_award"] is None:
        entry["_notice_award"] = m["award_amount"]
    contract = m.get("contract")
    if m.get("notice_type") == "contract" and isinstance(contract, dict) and len(m_lots) <= 1:
        sup = contract.get("supplier")
        sup_name = (sup.get("name_raw") or "").strip() if isinstance(sup, dict) else ""
        m_awd_raw = m.get("award_amount")
        m_awd_rep = _repair_spaced_decimal_money(m_awd_raw) if isinstance(m_awd_raw, dict) else None
        m_awd_dec = _cny_decimal(m_awd_rep) if isinstance(m_awd_rep, dict) and not _is_implausible_cny_money(m_awd_rep) else None
        c_amt_raw = contract.get("amount")
        c_amt_rep = _repair_spaced_decimal_money(c_amt_raw) if isinstance(c_amt_raw, dict) else None
        if isinstance(m_awd_rep, dict) and m_awd_dec is not None and m_awd_dec > Decimal(0):
            ctr_price = m_awd_rep
        else:
            ctr_price = (
                c_amt_rep
                if isinstance(c_amt_rep, dict)
                and not _is_implausible_cny_money(c_amt_rep)
                and contract.get("amount_kind") not in ("ceiling", "estimated")
                else None
            )
        ctr_pk = (
            contract.get("amount_kind")
            if contract.get("amount_kind") in ("total", "ceiling", "estimated") and isinstance(contract.get("amount_kind_prov"), dict)
            else None
        )
        ctr_items = (
            contract["items"]
            if isinstance(contract.get("items"), list) and contract.get("items")
            else _map_lot_items_to_awarded_items(l.get("items"))
        )
        if isinstance(sup, dict):
            BidderMergePolicy.merge_contract_supplier_row(
                entry["_winners"],
                entry["_win_by_name"],
                entry["_win_seen"],
                entry_id=entry["id"],
                supplier=sup,
                ctr_price=ctr_price,
                ctr_pk=ctr_pk,
                ctr_pk_prov=contract.get("amount_kind_prov") if isinstance(contract.get("amount_kind_prov"), dict) else None,
                ctr_items=ctr_items,
                row_id_fn=_deterministic_bdr_id,
                is_multi_winner_title=BidderMergePolicy.is_multi_winner_or_framework_title(
                    ((m.get("title") or {}).get("value") or "")
                ),
            )
        if isinstance(m_awd_rep, dict) and m_awd_dec is not None and m_awd_dec > Decimal(0):
            sup_key = BidderMergePolicy.canonical_lead_org_key(sup_name) if sup_name else ""
            amt_key = (sup_key, m_awd_rep.get("currency"), _format_decimal_str(m_awd_dec))
            if amt_key not in entry["_contract_amt_seen"]:
                entry["_contract_amt_seen"].add(amt_key)
                entry["_contract_amts"].append((m_awd_rep, m_awd_dec))
        elif contract.get("amount_kind") not in ("ceiling", "estimated"):
            c_amt = contract.get("amount")
            c_dec = _cny_decimal(c_amt)
            if isinstance(c_amt, dict) and c_dec is not None and c_dec > Decimal(0):
                sup_key = BidderMergePolicy.canonical_lead_org_key(sup_name) if sup_name else ""
                amt_key = (sup_key, c_amt.get("currency"), _format_decimal_str(c_dec))
                if amt_key not in entry["_contract_amt_seen"]:
                    entry["_contract_amt_seen"].add(amt_key)
                    entry["_contract_amts"].append((c_amt, c_dec))


def _format_decimal_str(d: Decimal) -> str:
    val_str = format(d.normalize(), "f")
    if "." in val_str:
        val_str = val_str.rstrip("0").rstrip(".") or "0"
    return val_str


def _is_implausible_cny_money(obj: object) -> bool:
    """Return True iff obj is a CNY (or untagged) money dict outside [0, MAX_CNY_AMOUNT] or non-finite."""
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
    return not dec.is_finite() or dec < Decimal(0) or dec > MAX_CNY_AMOUNT


def _sum_distinct_contract_awards(contract_amts: list[tuple[dict, Decimal]]) -> dict | None:
    if not contract_amts:
        return None
    if len(contract_amts) == 1:
        amt, dec = contract_amts[0]
        if _is_implausible_cny_money(amt) or not dec.is_finite() or dec < Decimal(0):
            return None
        return amt
    currencies = {amt.get("currency") for amt, _ in contract_amts}
    if len(currencies) != 1 or None in currencies:
        return None
    if any(_is_implausible_cny_money(amt) or not dec.is_finite() or dec < Decimal(0) for amt, dec in contract_amts):
        return None
    first_prov = contract_amts[0][0].get("prov")
    if not isinstance(first_prov, dict):
        return None
    cur = next(iter(currencies))
    total = sum((dec for _, dec in contract_amts), Decimal(0))
    if cur in ("", "CNY") and total > MAX_CNY_AMOUNT:
        return None
    return {"value": _format_decimal_str(total), "currency": cur, "prov": first_prov}


def _sum_money_dicts(amts: list[dict]) -> dict | None:
    if not amts:
        return None
    first_prov = next((a.get("prov") for a in amts if isinstance(a.get("prov"), dict)), None)
    if not isinstance(first_prov, dict):
        return None
    if len(amts) == 1:
        return None if _is_implausible_cny_money(amts[0]) else amts[0]
    currencies = {a.get("currency") for a in amts}
    if len(currencies) != 1 or None in currencies:
        return None
    cur = next(iter(currencies))
    total = Decimal(0)
    try:
        for a in amts:
            if _is_implausible_cny_money(a):
                return None
            val = Decimal(str(a["value"]))
            if not val.is_finite() or val < Decimal(0):
                return None
            total += val
    except (InvalidOperation, KeyError, TypeError):
        return None
    if cur in ("", "CNY") and total > MAX_CNY_AMOUNT:
        return None
    return {"value": _format_decimal_str(total), "currency": cur, "prov": first_prov}


def _has_buyer(notice: dict | None) -> bool:
    return bool(isinstance(notice, dict) and (((notice.get("buyer") or {}).get("name_raw") or "").strip()))


def _has_explicit_lots(notice: dict | None) -> bool:
    if not isinstance(notice, dict):
        return False
    lots = [l for l in (notice.get("lots") or ()) if isinstance(l, dict)]
    if len(lots) > 1:
        return True
    for lot in lots:
        if ((lot.get("name") or {}).get("value") or "").strip():
            return True
        lkey = str(lot.get("lot_key") or "").strip()
        if lkey and lkey not in ("1", "default"):
            return True
    return False


def _has_winners(notice: dict | None) -> bool:
    if not isinstance(notice, dict):
        return False
    for lot in notice.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict) and br.get("is_winner") is True:
                return True
    return False


def _win_dedupe_pair(br: dict) -> tuple[str, str] | None:
    name = re.sub(r"[\s()（）]+", "", ((br.get("bidder") or {}).get("name_raw") or "").strip())
    pr = br.get("price")
    if not name or not isinstance(pr, dict):
        return None
    try:
        dec = Decimal(str(pr.get("value")))
    except (InvalidOperation, TypeError):
        return None
    if not dec.is_finite() or dec < Decimal(0):
        return None
    return (name, _format_decimal_str(dec))


def _collect_group_project_lots(round_members: list[dict], project_id: str, round_idx: int) -> tuple[list[dict], set[str], bool]:
    """Merge confirmed explicit lots within one active chronological round and return (lots, amend_only_lot_ids, amended_lot_budget)."""
    # Preserve deterministic insertion order across tender -> amendment -> candidate -> award
    grouped: dict[str, dict] = {}
    touching: dict[str, list[dict]] = {}
    single_lot_discs: dict[str, str] = {}
    any_multi_lot = False
    for m in round_members:
        m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
        if len(m_lots) > 1:
            any_multi_lot = True
        elif len(m_lots) == 1:
            if disc := _extract_explicit_lot_discriminator(m):
                single_lot_discs[m["id"]] = disc
    phase_discs = {d for d in single_lot_discs.values() if d.startswith(("phase:", "zone:"))}
    non_phase_discs = {d for d in single_lot_discs.values() if not d.startswith(("phase:", "zone:"))}
    pruned_single_phase = len(phase_discs) == 1 and bool(non_phase_discs)
    if pruned_single_phase:
        single_lot_discs = {mid: d for mid, d in single_lot_discs.items() if not d.startswith(("phase:", "zone:"))}
    if not any_multi_lot:
        sub_stems = _extract_subproject_stems(round_members)
        if sub_stems:
            shared_single_prefix = len(phase_discs) == 1 and not non_phase_discs and all(
                mid in sub_stems
                for mid, d in single_lot_discs.items()
                if d.startswith(("phase:", "zone:"))
            )
            for mid, stem_disc in sub_stems.items():
                prev_disc = single_lot_discs.get(mid)
                if prev_disc and prev_disc.startswith(("phase:", "zone:")):
                    single_lot_discs[mid] = stem_disc if shared_single_prefix else f"{prev_disc}|{stem_disc}"
                elif prev_disc is None:
                    single_lot_discs[mid] = stem_disc
    if not any_multi_lot and len(set(single_lot_discs.values())) == 1:
        sole_disc = next(iter(single_lot_discs.values()))
        has_unpart_disc_member = any(
            str(([l for l in (m.get("lots") or ()) if isinstance(l, dict)][0].get("lot_key") or "1")).strip() in _UNPARTITIONED_LOT_KEYS
            for m in round_members
            if m["id"] in single_lot_discs and any(isinstance(l, dict) for l in (m.get("lots") or ()))
        )
        if not sole_disc.startswith(("phase:", "zone:")) and has_unpart_disc_member:
            suf = sole_disc.split(":", 1)[1] if ":" in sole_disc else sole_disc
            norm_suf = suf.strip().lstrip("0") or "0"
            if norm_suf != "1":
                untagged_single = [
                    m for m in round_members
                    if len([l for l in (m.get("lots") or ()) if isinstance(l, dict)]) == 1
                    and m["id"] not in single_lot_discs
                    and m.get("notice_type") in ("tender", "award", "contract", "candidate")
                ]
                if untagged_single:
                    for m in untagged_single:
                        single_lot_discs[m["id"]] = "lot:1"
    split_by_title = len(set(single_lot_discs.values())) >= 2

    shared_member_budgets: set[str] = set()
    if split_by_title:
        budget_discs: dict[str, set[str]] = {}
        for m in round_members:
            disc = single_lot_discs.get(m["id"])
            b_dec = _cny_decimal(m.get("budget"), allow_multi_lot=True)
            if disc and b_dec is not None:
                budget_discs.setdefault(_format_decimal_str(b_dec), set()).add(disc)
        shared_member_budgets = {bstr for bstr, discs in budget_discs.items() if len(discs) >= 2}

    has_confirmed = split_by_title
    if not has_confirmed:
        for m in round_members:
            m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
            if any(_is_confirmed_notice_lot(l, len(m_lots)) for l in m_lots):
                has_confirmed = True
                break
    if not has_confirmed:
        return [], set(), False

    selected_title = ((_selected_title_member(round_members).get("title") or {}).get("value") or "") if round_members else ""
    collapse_single_lot = LotKeyCanonicalizer.should_collapse_to_single_lot(
        round_members,
        any_multi_lot=any_multi_lot,
        split_by_title=split_by_title,
        project_title=selected_title,
    )

    def _get_or_create_group(gkey: str, lot_key: str, raw_id: object) -> dict:
        entry = grouped.get(gkey)
        if entry is None:
            lot_id = raw_id if (isinstance(raw_id, str) and _LOT_ID_RE.fullmatch(raw_id)) else _deterministic_lot_id(
                f"{project_id}|{round_idx}|{gkey}"
            )
            entry = {
                "id": lot_id,
                "lot_key": lot_key,
                "_deadlines": {},
                "_candidates": [],
                "_cand_by_name": {},
                "_winners": [],
                "_win_seen": set(),
                "_win_by_name": {},
                "_flat_win_indices": set(),
                "_shortlist": [],
                "_short_seen": set(),
                "_notice_award": None,
                "_contract_amts": [],
                "_contract_amt_seen": set(),
                "_amended_budget": False,
            }
            grouped[gkey] = entry
            touching[gkey] = []
        return entry

    confirmed_discs: set[str] = set()
    disc_to_gkey: dict[str, tuple[str, str]] = {}
    numeric_lot_keys: dict[str, tuple[str, str]] = {}
    if not split_by_title and not any_multi_lot:
        for m in round_members:
            m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
            if len(m_lots) == 1:
                norm_key = str(m_lots[0].get("lot_key") or "1").strip() or "1"
                if _is_confirmed_notice_lot(m_lots[0], 1) and norm_key not in _UNPARTITIONED_LOT_KEYS and norm_key.isdigit():
                    numeric_lot_keys.setdefault(str(int(norm_key)), (f"k:{norm_key}", norm_key))
            if len(m_lots) == 1 and (disc := single_lot_discs.get(m["id"])):
                if _is_confirmed_notice_lot(m_lots[0], 1):
                    confirmed_discs.add(disc)
                    norm_key = str(m_lots[0].get("lot_key") or "1").strip() or "1"
                    if norm_key not in _UNPARTITIONED_LOT_KEYS and disc not in disc_to_gkey:
                        disc_to_gkey[disc] = (f"k:{norm_key}", norm_key)
        for disc in sorted(confirmed_discs):
            if disc not in disc_to_gkey and disc.startswith(("seg:", "lot:")):
                suf = disc.split(":", 1)[1]
                num_key = str(int(suf)) if suf.isdigit() else suf
                if num_key in numeric_lot_keys:
                    disc_to_gkey[disc] = numeric_lot_keys[num_key]

    non_amend_keys: set[str] = set()
    for m in round_members:
        if m.get("notice_type") in ("amendment", "clarification"):
            continue
        for l in m.get("lots") or ():
            if isinstance(l, dict):
                non_amend_keys.add(str(l.get("lot_key") or "1").strip() or "1")

    round_confirmed_lot_keys: list[str] = []
    for _rm in round_members:
        _rm_lots = [_rl for _rl in (_rm.get("lots") or ()) if isinstance(_rl, dict)]
        for _rl in _rm_lots:
            if not _is_confirmed_notice_lot(_rl, len(_rm_lots)):
                continue
            _rk = str(_rl.get("lot_key") or "1").strip() or "1"
            if not is_footnote_or_junk_lot_key(_rk):
                round_confirmed_lot_keys.append(_rk)

    unconfirmed_single_lots: list[tuple[dict, dict]] = []
    canon_to_gkey: dict[str, str] = {}
    for m in round_members:
        m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
        disc = single_lot_discs.get(m["id"])
        seen_ckeys_in_notice: set[str] = set()
        if len(m_lots) == 1:
            l = m_lots[0]
            raw_id = l.get("lot_id")
            has_explicit_id = isinstance(raw_id, str) and bool(_LOT_ID_RE.fullmatch(raw_id))
            norm_key = str(l.get("lot_key") or "1").strip() or "1"
            if (
                m.get("notice_type") in ("amendment", "clarification")
                and not has_explicit_id
                and _LOT_RANGE_KEY_RE.search(norm_key)
                and norm_key not in non_amend_keys
            ):
                continue
            is_default_amend = (
                disc is None
                and not has_explicit_id
                and norm_key in _UNPARTITIONED_LOT_KEYS
                and m.get("notice_type") in ("amendment", "clarification")
            )
            if is_default_amend:
                unconfirmed_single_lots.append((m, l))
                continue
            if collapse_single_lot:
                if is_footnote_or_junk_lot_key(norm_key):
                    continue
                entry = _get_or_create_group("k:1", "1", raw_id if has_explicit_id else None)
                _merge_lot_member_fields(
                    entry,
                    touching["k:1"],
                    m,
                    l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=disc,
                )
                continue
            if disc is not None and not has_explicit_id and (split_by_title or (not any_multi_lot and disc in confirmed_discs)):
                clean_disc_key = disc.split(":", 1)[1] if disc.startswith("code:") else disc
                if split_by_title:
                    gkey, lot_key = f"title:{disc}", clean_disc_key
                elif disc in disc_to_gkey:
                    gkey, lot_key = disc_to_gkey[disc]
                else:
                    lot_key = norm_key if norm_key not in _UNPARTITIONED_LOT_KEYS else clean_disc_key
                    gkey = f"title:{disc}"
                ckey = _canonical_lot_key(disc if disc.startswith(("phase:", "zone:", "sub:")) else lot_key)
                has_sub = disc.startswith("sub:") or "|sub:" in disc
                if not has_sub and ckey in canon_to_gkey:
                    gkey = canon_to_gkey[ckey]
                elif not has_sub:
                    gkey = f"k:{ckey}"
                    canon_to_gkey[ckey] = gkey
                entry = _get_or_create_group(gkey, lot_key, raw_id)
                _merge_lot_member_fields(
                    entry, touching[gkey], m, l,
                    shared_member_budgets=shared_member_budgets, member_disc=disc,
                )
                continue
            m_type = m.get("notice_type")
            has_award_winner = m_type in ("award", "contract") and (
                any(
                    isinstance(br, dict)
                    and br.get("result_kind") != "framework_shortlist"
                    and br.get("is_winner") is not False
                    and (br.get("stage") == "award" or br.get("is_winner") is True)
                    for br in (l.get("bid_results") or ())
                )
                or (m_type == "contract" and isinstance(m.get("contract"), dict))
            )
            if has_award_winner and not has_explicit_id:
                cand_ckey = _canonical_lot_key(norm_key)
                is_flat_def_s = (
                    norm_key in _UNPARTITIONED_LOT_KEYS
                    and disc is None
                    and sum(
                        1 for br in (l.get("bid_results") or ())
                        if isinstance(br, dict) and br.get("stage") == "award"
                        and br.get("result_kind") != "framework_shortlist" and br.get("is_winner", True)
                    ) >= 2
                )
                # Do NOT mint a brand-new k:1 lot when this single-lot unnumbered award/contract's winner
                # matches 1 sibling lot OR matches >=2 sibling lots whose amounts sum (full/unique subset)
                # to the notice amount (Pass 2b absorbs it; closes R34-P0 1.5x-2.0x double-count).
                def _unnumbered_award_matches_sibling() -> bool:
                    if norm_key not in _UNPARTITIONED_LOT_KEYS or len(grouped) < 2:
                        return False
                    aw_keys = {
                        _normalize_buyer_key_name(((br.get("bidder") or {}).get("name_raw") or "").strip())
                        for br in (l.get("bid_results") or ())
                        if isinstance(br, dict) and br.get("is_winner", True)
                    }
                    if m_type == "contract" and isinstance(m.get("contract"), dict):
                        sn = ((m["contract"].get("supplier") or {}).get("name_raw") or "").strip()
                        if sn:
                            aw_keys.add(_normalize_buyer_key_name(sn))
                    aw_keys.discard("")
                    if not aw_keys:
                        return False
                    matched_gkeys: list[str] = []
                    lot_award_map: dict[str, object] = {}
                    for gk, ge in grouped.items():
                        sib_keys = {
                            _normalize_buyer_key_name(((br.get("bidder") or {}).get("name_raw") or "").strip())
                            for br in (*ge.get("_candidates", ()), *ge.get("_winners", ()))
                            if isinstance(br, dict)
                        }
                        sib_keys.discard("")
                        if aw_keys & sib_keys:
                            matched_gkeys.append(gk)
                            win_sum = Decimal(0)
                            win_hit = False
                            for wb in (ge.get("_winners") or ()):
                                if isinstance(wb, dict) and isinstance(wb.get("price"), dict) and wb["price"].get("value") is not None:
                                    try:
                                        wd = Decimal(str(wb["price"]["value"]).strip())
                                        if wd > 0:
                                            win_sum += wd
                                            win_hit = True
                                    except (InvalidOperation, ValueError):
                                        pass
                            if win_hit:
                                lot_award_map[gk] = win_sum
                            elif isinstance(ge.get("_notice_award"), dict):
                                lot_award_map[gk] = ge["_notice_award"]
                            elif ge.get("_contract_amts"):
                                lot_award_map[gk] = ge["_contract_amts"][0][1]
                    if len(matched_gkeys) == 1:
                        return True
                    if len(matched_gkeys) >= 2:
                        n_amt = ProjectLotLedger.extract_notice_money_amount(m, l)
                        absorbed = ProjectLotLedger.match_unnumbered_contract_to_lots(
                            notice_type=str(m_type or ""),
                            notice_amount=n_amt,
                            candidate_lot_keys=matched_gkeys,
                            lot_award_amounts=lot_award_map,
                        )
                        return bool(absorbed)
                    return False

                if _unnumbered_award_matches_sibling():
                    unconfirmed_single_lots.append((m, l))
                    continue
                if f"k:{cand_ckey}" not in grouped and LotKeyCanonicalizer.should_preserve_lot1_award(
                    cand_ckey, [ge.get("lot_key") for ge in grouped.values()] + round_confirmed_lot_keys
                ):
                    gkey = f"k:{cand_ckey}"
                    canon_to_gkey[cand_ckey] = gkey
                    entry = _get_or_create_group(gkey, cand_ckey, raw_id)
                    _merge_lot_member_fields(
                        entry, touching[gkey], m, l,
                        shared_member_budgets=shared_member_budgets,
                        member_disc=disc,
                        is_flattened_default_award=is_flat_def_s,
                    )
                    continue
                if cand_ckey == "1" and "k:1" in grouped and disc is None:
                    # When N>=2 lots exist (multi-lot award/tender), do NOT blindly merge an unlabelled
                    # contract into Lot 1 unless its supplier matches Lot 1's winner/candidate.
                    if m_type == "contract" and (len(grouped) >= 2 or any_multi_lot):
                        c_sup_keys = {
                            _normalize_buyer_key_name(((br.get("bidder") or {}).get("name_raw") or "").strip())
                            for br in (l.get("bid_results") or ())
                            if isinstance(br, dict) and br.get("is_winner", True)
                        }
                        if isinstance(m.get("contract"), dict):
                            sn = ((m["contract"].get("supplier") or {}).get("name_raw") or "").strip()
                            if sn:
                                c_sup_keys.add(_normalize_buyer_key_name(sn))
                        c_sup_keys.discard("")
                        k1_keys = {
                            _normalize_buyer_key_name(((br.get("bidder") or {}).get("name_raw") or "").strip())
                            for br in (*grouped["k:1"].get("_winners", ()), *grouped["k:1"].get("_candidates", ()))
                            if isinstance(br, dict)
                        }
                        k1_keys.discard("")
                        if k1_keys and (not c_sup_keys or not (c_sup_keys & k1_keys)):
                            unconfirmed_single_lots.append((m, l))
                            continue
                    m_dt = _valid_pub_dt(m)
                    term_blocks = False
                    for tm in touching["k:1"]:
                        if tm.get("notice_type") not in ("termination", "failure"):
                            continue
                        tm_dt = _valid_pub_dt(tm)
                        if tm_dt is None or m_dt is None:
                            continue
                        if tm_dt > m_dt:
                            term_blocks = True
                            break
                        if tm_dt == m_dt:
                            tm_title = (((tm.get("title") or {}).get("value") or "") if isinstance(tm.get("title"), dict) else "")
                            tm_lots = [tl for tl in (tm.get("lots") or ()) if isinstance(tl, dict)]
                            if (
                                bool(re.search(r"(?:第?\s*0*[1-9]\s*(?:标段|标包|采购包|包件|分包|包)|(?:标段|标包|采购包|包件|分包|包)\s*0*[1-9])", tm_title))
                                or any(str(tl.get("lot_key") or "1").strip() not in ("", "1", "all") for tl in tm_lots)
                            ):
                                term_blocks = True
                                break
                    if not term_blocks:
                        _merge_lot_member_fields(
                            grouped["k:1"], touching["k:1"], m, l,
                            shared_member_budgets=shared_member_budgets,
                            member_disc=disc,
                            is_flattened_default_award=is_flat_def_s,
                        )
                        continue
            if (
                m_type in _TENDER_STAGE_TYPES
                and norm_key in _UNPARTITIONED_LOT_KEYS
                and disc is None
                and "k:1" in grouped
                and len(grouped) >= 2
                and all(
                    _derive_lot_status(touching[gk], grouped[gk].get("ending")) in ("failed", "terminated")
                    for gk in grouped
                    if gk != "k:1"
                )
            ):
                _merge_lot_member_fields(
                    grouped["k:1"], touching["k:1"], m, l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=disc,
                )
                continue
            if not _is_confirmed_notice_lot(l, 1):
                unconfirmed_single_lots.append((m, l))
                continue
        for l in m_lots:
            if not _is_confirmed_notice_lot(l, len(m_lots)):
                continue
            raw_id = l.get("lot_id")
            norm_key = str(l.get("lot_key") or "1").strip() or "1"
            if is_footnote_or_junk_lot_key(norm_key):
                continue
            has_explicit_id = isinstance(raw_id, str) and bool(_LOT_ID_RE.fullmatch(raw_id))
            ckey = _canonical_lot_key(norm_key)
            if ckey not in seen_ckeys_in_notice and ckey in canon_to_gkey:
                gkey = canon_to_gkey[ckey]
            else:
                gkey = raw_id if has_explicit_id else (f"k:{ckey}" if ckey not in seen_ckeys_in_notice else f"k:{ckey}#{len(seen_ckeys_in_notice)}")
                if ckey not in seen_ckeys_in_notice:
                    canon_to_gkey.setdefault(ckey, gkey)
            seen_ckeys_in_notice.add(ckey)
            is_flat_def = (
                len(m_lots) == 1
                and norm_key in _UNPARTITIONED_LOT_KEYS
                and disc is None
                and sum(
                    1 for br in (l.get("bid_results") or ())
                    if isinstance(br, dict) and br.get("stage") == "award"
                    and br.get("result_kind") != "framework_shortlist" and br.get("is_winner", True)
                ) >= 2
            )
            entry = _get_or_create_group(gkey, norm_key, raw_id)
            _merge_lot_member_fields(
                entry, touching[gkey], m, l,
                shared_member_budgets=shared_member_budgets,
                member_disc=disc if len(m_lots) == 1 else None,
                is_flattened_default_award=is_flat_def,
            )

    # Pass 2: if the active round has exactly one confirmed lot, merge nameless/default-1
    # member updates (e.g., amendment/award/candidate/contract notices omitting lot_name) into that unique lot.
    if len(grouped) == 1 and unconfirmed_single_lots:
        only_gkey, only_entry = next(iter(grouped.items()))
        only_raw_key = str(only_entry.get("lot_key") or "1").strip()
        if ":" in only_raw_key and only_raw_key.split(":", 1)[0] in ("seg", "lot", "phase", "zone"):
            only_raw_key = only_raw_key.split(":", 1)[1]
        only_key_norm = _normalize_lot_num(only_raw_key)
        if any(tm.get("notice_type") not in ("amendment", "clarification") for tm in touching[only_gkey]):
            for m, l in unconfirmed_single_lots:
                m_disc = single_lot_discs.get(m["id"]) if len(m.get("lots") or ()) == 1 else _extract_explicit_lot_discriminator(m)
                if pruned_single_phase and isinstance(m_disc, str) and m_disc.startswith(("phase:", "zone:")):
                    m_disc = None
                m_disc_val = m_disc.split(":", 1)[1] if isinstance(m_disc, str) and ":" in m_disc else m_disc
                if isinstance(m_disc_val, str) and m_disc_val and _normalize_lot_num(m_disc_val) != only_key_norm:
                    continue
                _merge_lot_member_fields(
                    only_entry, touching[only_gkey], m, l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=single_lot_discs.get(m["id"]),
                )

    # Pass 2b: in multi-lot projects, match unconfirmed single-lot candidate/award/contract notices into a lot
    # whose Rank-1 candidate or winner uniquely matches the bidder/winner organization.
    if len(grouped) >= 2 and unconfirmed_single_lots:
        def _lot_cand_rank1_keys(gentry: dict) -> set[str]:
            keys: set[str] = set()
            for br in (*gentry.get("_candidates", ()), *gentry.get("_winners", ())):
                bn = ((br.get("bidder") or {}).get("name_raw") or "").strip()
                if bn:
                    keys.add(_normalize_buyer_key_name(bn))
            return keys

        def _notice_win_keys(m_item: dict, l_item: dict) -> set[str]:
            keys: set[str] = set()
            nt_item = m_item.get("notice_type")
            if nt_item == "candidate":
                cand_brs = [
                    br for br in (l_item.get("bid_results") or ())
                    if isinstance(br, dict) and br.get("stage") == "candidate"
                ]
                rank1_brs = [br for br in cand_brs if br.get("rank") == 1]
                for br in (rank1_brs or cand_brs):
                    bn = ((br.get("bidder") or {}).get("name_raw") or "").strip()
                    if bn:
                        keys.add(_normalize_buyer_key_name(bn))
                return keys
            for br in l_item.get("bid_results") or ():
                if isinstance(br, dict) and br.get("is_winner", True):
                    bn = ((br.get("bidder") or {}).get("name_raw") or "").strip()
                    if bn:
                        keys.add(_normalize_buyer_key_name(bn))
            ctr = m_item.get("contract") if isinstance(m_item.get("contract"), dict) else None
            if nt_item == "contract" and ctr and isinstance(ctr.get("supplier"), dict):
                sn = (ctr["supplier"].get("name_raw") or "").strip()
                if sn:
                    keys.add(_normalize_buyer_key_name(sn))
            return keys

        def _is_cand_amend(m_item: dict, l_item: dict) -> bool:
            if m_item.get("notice_type") != "amendment":
                return False
            if any(isinstance(br, dict) and br.get("stage") == "candidate" for br in (l_item.get("bid_results") or ())):
                return True
            return any(
                isinstance(ch, dict)
                and ch.get("field_path") == "/lots/0/bid_results"
                and isinstance(ch.get("before"), dict)
                and ch["before"].get("status") == "disqualified"
                for ch in ((m_item.get("amendment") or {}).get("changes") or ())
            )

        def _lot_blocks_result_merge(gentry: dict, gtouch: list[dict], notice_m: dict) -> bool:
            if notice_m.get("notice_type") not in ("candidate", "award", "contract"):
                return False
            lstatus = _derive_lot_status(gtouch, gentry.get("ending"))
            if lstatus not in ("terminated", "failed"):
                return False
            term_pairs = [
                (dt, tm)
                for tm in gtouch
                if tm.get("notice_type") in ("termination", "failure")
                and (dt := _valid_pub_dt(tm)) is not None
            ]
            m_dt = _valid_pub_dt(notice_m)
            if term_pairs and m_dt is not None:
                max_t = max(dt for dt, _ in term_pairs)
                if m_dt > max_t:
                    return False
                if m_dt == max_t and notice_m.get("notice_type") in ("award", "contract"):
                    latest_tms = [tm for dt, tm in term_pairs if dt == max_t]
                    if all(
                        not bool(re.search(
                            r"(?:第?\s*0*[1-9]\s*(?:标段|标包|采购包|包件|分包|包)|(?:标段|标包|采购包|包件|分包|包)\s*0*[1-9])",
                            (((tm.get("title") or {}).get("value") or "") if isinstance(tm.get("title"), dict) else ""),
                        ))
                        and not any(str(tl.get("lot_key") or "1").strip() not in ("", "1", "all") for tl in (tm.get("lots") or ()) if isinstance(tl, dict))
                        for tm in latest_tms
                    ):
                        return False
            return True

        matched_unconfirmed_ids: set[str] = set()
        for m, l in list(unconfirmed_single_lots):
            if m.get("notice_type") not in ("candidate", "award", "contract") and not _is_cand_amend(m, l):
                continue
            wkeys = _notice_win_keys(m, l)
            if not wkeys:
                continue
            matched_gkeys = [
                gk for gk, ge in grouped.items()
                if (wkeys & _lot_cand_rank1_keys(ge))
                and not _lot_blocks_result_merge(ge, touching[gk], m)
            ]
            if len(matched_gkeys) == 1:
                tgkey = matched_gkeys[0]
                _merge_lot_member_fields(
                    grouped[tgkey], touching[tgkey], m, l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=single_lot_discs.get(m["id"]),
                )
                matched_unconfirmed_ids.add(m["id"])
            elif len(matched_gkeys) >= 2 and m.get("notice_type") in ("contract", "award"):
                lot_award_map: dict[str, object] = {}
                for gk in matched_gkeys:
                    ge = grouped[gk]
                    win_sum = Decimal(0)
                    win_hit = False
                    for wb in (ge.get("_winners") or ()):
                        if isinstance(wb, dict) and isinstance(wb.get("price"), dict) and wb["price"].get("value") is not None:
                            try:
                                wd = Decimal(str(wb["price"]["value"]).strip())
                                if wd > 0:
                                    win_sum += wd
                                    win_hit = True
                            except (InvalidOperation, ValueError):
                                pass
                    if win_hit:
                        lot_award_map[gk] = win_sum
                    elif isinstance(ge.get("_notice_award"), dict):
                        lot_award_map[gk] = ge["_notice_award"]
                    elif ge.get("_contract_amts"):
                        lot_award_map[gk] = ge["_contract_amts"][0][1]
                n_amt = ProjectLotLedger.extract_notice_money_amount(m, l)
                absorbed_gkeys = ProjectLotLedger.match_unnumbered_contract_to_lots(
                    notice_type=str(m.get("notice_type") or ""),
                    notice_amount=n_amt,
                    candidate_lot_keys=matched_gkeys,
                    lot_award_amounts=lot_award_map,
                )
                if absorbed_gkeys:
                    for tgkey in absorbed_gkeys:
                        t_list = touching[tgkey]
                        if not any(tm.get("id") == m.get("id") for tm in t_list):
                            t_list.append(m)
                    matched_unconfirmed_ids.add(m["id"])

        # Pass 2c: retain consolidated single-lot candidate/award/contract results when multi-lot tender
        # lacks matching bidder names in tender lots (e.g., 12-lot tender + 1 consolidated candidate notice).
        cand_num_counts: dict[str, list[str]] = {}
        for gk, ge in grouped.items():
            raw_lk = str(ge.get("lot_key") or "").strip()
            nk = _normalize_lot_num(raw_lk.split(":", 1)[1] if ":" in raw_lk else raw_lk)
            if nk:
                cand_num_counts.setdefault(nk, []).append(gk)
        unique_num_gkeys = {nk: gks[0] for nk, gks in cand_num_counts.items() if len(gks) == 1}

        for m, l in list(unconfirmed_single_lots):
            if m["id"] in matched_unconfirmed_ids:
                continue
            m_nt = m.get("notice_type")
            if m_nt not in ("candidate", "award", "contract") and not _is_cand_amend(m, l):
                continue
            has_results = bool(l.get("bid_results")) or _is_cand_amend(m, l) or (
                m_nt == "contract" and isinstance(m.get("contract"), dict)
            )
            if not has_results:
                continue
            m_disc = single_lot_discs.get(m["id"])
            matched_gk: str | None = None
            if isinstance(m_disc, str) and m_disc:
                m_val = m_disc.split(":", 1)[1] if ":" in m_disc else m_disc
                for cand_gk in (f"k:{m_disc}", f"k:{m_val}"):
                    if cand_gk in grouped:
                        matched_gk = cand_gk
                        break
                if matched_gk is None:
                    matched_gk = unique_num_gkeys.get(_normalize_lot_num(m_val))
            if matched_gk is not None and not _lot_blocks_result_merge(grouped[matched_gk], touching[matched_gk], m):
                _merge_lot_member_fields(
                    grouped[matched_gk],
                    touching[matched_gk],
                    m,
                    l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=m_disc,
                )
                matched_unconfirmed_ids.add(m["id"])
                continue
            has_unwon_lot = any(not ge.get("_winners") and not ge.get("ending") for ge in grouped.values())
            need_cand_fb = m_nt == "candidate" and has_unwon_lot and not any(ge.get("_candidates") for ge in grouped.values())
            has_real_award_val = m_nt in ("award", "contract") and bool(
                any(
                    isinstance(br, dict)
                    and br.get("result_kind") != "framework_shortlist"
                    and br.get("is_winner") is not False
                    and (br.get("stage") == "award" or br.get("is_winner") is True)
                    for br in (l.get("bid_results") or ())
                )
                or (m_nt == "contract" and isinstance(m.get("contract"), dict))
            )
            need_win_fb = m_nt in ("award", "contract") and has_unwon_lot and not any(ge.get("_winners") for ge in grouped.values())
            if need_cand_fb or need_win_fb:
                unscoped = _get_or_create_group("k:all", "all", None)
                _merge_lot_member_fields(
                    unscoped,
                    touching["k:all"],
                    m,
                    l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=None,
                )
                matched_unconfirmed_ids.add(m["id"])
            elif has_real_award_val:
                # Guard against double-counting mirror/summary awards: only materialize a fallback lot
                # if at least one normalized winner name in this notice is not already represented in grouped.
                existing_win_names = {
                    _normalize_buyer_key_name((w.get("bidder") or {}).get("name_raw") or "")
                    for ge in grouped.values()
                    for w in (ge.get("_winners") or ())
                    if isinstance(w, dict)
                }
                existing_win_names.discard("")
                notice_win_names: set[str] = set()
                for br in (l.get("bid_results") or ()):
                    if (
                        isinstance(br, dict)
                        and br.get("result_kind") != "framework_shortlist"
                        and br.get("is_winner") is not False
                        and (br.get("stage") == "award" or br.get("is_winner") is True)
                    ):
                        nm = _normalize_buyer_key_name((br.get("bidder") or {}).get("name_raw") or "")
                        if nm:
                            notice_win_names.add(nm)
                if m_nt == "contract" and isinstance(m.get("contract"), dict):
                    supp = m["contract"].get("supplier") if isinstance(m["contract"].get("supplier"), dict) else {}
                    nm = _normalize_buyer_key_name(supp.get("name_raw") or "")
                    if nm:
                        notice_win_names.add(nm)
                if notice_win_names and not (notice_win_names <= existing_win_names):
                    # Never silently drop an unmatched award/contract notice carrying a real winner.
                    fallback_lk = _canonical_lot_key(
                        (m_disc.split(":", 1)[1] if (isinstance(m_disc, str) and ":" in m_disc) else (l.get("lot_key") or "all"))
                    )
                    target_gkey = f"k:{fallback_lk}" if fallback_lk and f"k:{fallback_lk}" not in grouped else "k:all"
                    target_lk = fallback_lk if target_gkey != "k:all" else "all"
                    fb_entry = _get_or_create_group(target_gkey, target_lk, None)
                    _merge_lot_member_fields(
                        fb_entry,
                        touching[target_gkey],
                        m,
                        l,
                        shared_member_budgets=shared_member_budgets,
                        member_disc=m_disc,
                    )
                    matched_unconfirmed_ids.add(m["id"])

    # Pass 3: if all confirmed lot structures live on default-1 single-lot amendments while the
    # underlying tender omitted lot_name, synthesize one canonical lot "1" instead of returning lots=[].
    if len(grouped) == 0 and unconfirmed_single_lots:
        if any(_is_confirmed_notice_lot(l, 1) for _, l in unconfirmed_single_lots):
            only_entry = _get_or_create_group("k:1", "1", None)
            for m, l in unconfirmed_single_lots:
                _merge_lot_member_fields(
                    only_entry, touching["k:1"], m, l,
                    shared_member_budgets=shared_member_budgets,
                    member_disc=single_lot_discs.get(m["id"]),
                )

    if not any_multi_lot and not split_by_title and len(grouped) == 2 and "k:1" in grouped:
        other_gkey = next((gk for gk in grouped if gk != "k:1"), None)
        if other_gkey and other_gkey != "k:all":
            other_lk = str(grouped[other_gkey].get("lot_key") or "").strip().upper()
            has_explicit_lot1 = any(
                (single_lot_discs.get(tm["id"]) or "") in ("seg:1", "lot:1", "phase:1")
                or bool(re.search(
                    r"(?:^|[\s(\[（【\-—_:：])(?:第?\s*0*[1一Ⅰ]\s*(?:采购包|标段|标包|分包|包件|标项|包)|(?:采购包|标段|标包|分包|包件|标项|包)\s*0*[1一Ⅰ](?![0-9A-Za-z]))",
                    (((tm.get("lots") or [{}])[0].get("name") or {}).get("value") or "")
                    if isinstance(tm.get("lots"), list) and tm.get("lots") and isinstance(tm["lots"][0], dict)
                    else "",
                ))
                for tm in touching["k:1"]
            )
            if not has_explicit_lot1 and re.fullmatch(r"[A-Z][A-Z0-9_-]*\d+[A-Z0-9_-]*", other_lk):
                k1_entry = grouped.pop("k:1")
                k1_touching = touching.pop("k:1", [])
                other_entry = grouped[other_gkey]
                touch_seen = {tm.get("id") for tm in touching[other_gkey]}
                for tm in k1_touching:
                    if tm.get("id") not in touch_seen:
                        touch_seen.add(tm.get("id"))
                        touching[other_gkey].append(tm)
                for dk, dv in k1_entry["_deadlines"].items():
                    other_entry["_deadlines"].setdefault(dk, dv)
                for k_field in (
                    "procurement_category", "budget", "max_price", "consortium_allowed", "authorization_required",
                    "conditions", "project_name", "project_code", "project_owner", "estimated_contract_amount",
                    "items", "requirements", "ending",
                ):
                    if k_field not in other_entry and k_field in k1_entry:
                        other_entry[k_field] = k1_entry[k_field]
                for c_item in k1_entry["_candidates"]:
                    BidderMergePolicy.merge_candidate_row(
                        other_entry["_candidates"],
                        other_entry["_cand_by_name"],
                        c_item,
                        source_notice_id=str(c_item.get("_source_notice_id") or ""),
                        orig_lot_key=str(c_item.get("_orig_lot_key") or "1"),
                    )
                for w_item in k1_entry["_winners"]:
                    BidderMergePolicy.merge_winner_row(
                        other_entry["_winners"],
                        other_entry["_win_by_name"],
                        other_entry["_win_seen"],
                        other_entry["_flat_win_indices"],
                        w_item,
                    )
                if other_entry["_notice_award"] is None and k1_entry["_notice_award"] is not None:
                    other_entry["_notice_award"] = k1_entry["_notice_award"]
                for c_amt, c_dec in k1_entry["_contract_amts"]:
                    amt_k = (c_amt.get("currency"), _format_decimal_str(c_dec))
                    if amt_k not in other_entry["_contract_amt_seen"]:
                        other_entry["_contract_amt_seen"].add(amt_k)
                        other_entry["_contract_amts"].append((c_amt, c_dec))
                if k1_entry["_amended_budget"]:
                    other_entry["_amended_budget"] = True

    if len(grouped) >= 2:
        for fgkey, fentry in grouped.items():
            flat_idxs = fentry["_flat_win_indices"]
            if not flat_idxs:
                continue
            other_pairs = {
                pair
                for ok, oentry in grouped.items()
                if ok != fgkey
                for w in oentry["_winners"]
                if (pair := _win_dedupe_pair(w)) is not None
            }
            if other_pairs:
                before_cnt = len(fentry["_winners"])
                fentry["_winners"] = [
                    w for idx, w in enumerate(fentry["_winners"])
                    if not (idx in flat_idxs and _win_dedupe_pair(w) in other_pairs)
                ]
                if before_cnt > 0 and not fentry["_winners"]:
                    fentry["_notice_award"] = None

        # Repeated multi-winner broadcast suppression: when >=2 separate single-lot award notices
        # embed the identical multi-winner table, disambiguate via candidates or collapse once into k:all.
        sig_to_gkeys: dict[frozenset[tuple[str, str]], list[str]] = {}
        for gk, ge in grouped.items():
            if gk == "k:all" or len(ge["_winners"]) < 2:
                continue
            aw_members = [tm for tm in touching[gk] if tm.get("notice_type") in ("award", "contract")]
            if not aw_members:
                continue
            pairs = {p for w in ge["_winners"] if (p := _win_dedupe_pair(w)) is not None}
            if len(pairs) >= 2:
                sig_to_gkeys.setdefault(frozenset(pairs), []).append(gk)
        for sig, dup_gkeys in sig_to_gkeys.items():
            if len(dup_gkeys) < 2:
                continue
            remaining_dups: list[str] = []
            for gk in dup_gkeys:
                ge = grouped[gk]
                cand_names = set(ge["_cand_by_name"])
                if cand_names:
                    matched = [
                        w for w in ge["_winners"]
                        if _normalize_buyer_key_name((w.get("bidder") or {}).get("name_raw") or "") in cand_names
                    ]
                    if 1 <= len(matched) < len(ge["_winners"]):
                        ge["_winners"] = matched
                        continue
                remaining_dups.append(gk)
            if len(remaining_dups) >= 2:
                rep_entry = grouped[remaining_dups[0]]
                unscoped = _get_or_create_group("k:all", "all", None)
                if not touching["k:all"] and touching[remaining_dups[0]]:
                    touching["k:all"].extend(touching[remaining_dups[0]])
                for w in rep_entry["_winners"]:
                    BidderMergePolicy.merge_winner_row(
                        unscoped["_winners"],
                        unscoped["_win_by_name"],
                        unscoped["_win_seen"],
                        unscoped["_flat_win_indices"],
                        w,
                    )
                for gk in remaining_dups:
                    ge = grouped[gk]
                    if unscoped["_notice_award"] is None and ge["_notice_award"] is not None:
                        unscoped["_notice_award"] = ge["_notice_award"]
                    for c_amt, c_dec in ge["_contract_amts"]:
                        amt_k = (c_amt.get("currency"), _format_decimal_str(c_dec))
                        if amt_k not in unscoped["_contract_amt_seen"]:
                            unscoped["_contract_amt_seen"].add(amt_k)
                            unscoped["_contract_amts"].append((c_amt, c_dec))
                    ge["_winners"] = []
                    ge["_notice_award"] = None
                    ge["_contract_amts"].clear()
                    ge["_contract_amt_seen"].clear()

    if len(grouped) >= 2 and "k:1" in grouped:
        k1_entry = grouped["k:1"]
        other_real_gkeys = [gk for gk in grouped if gk not in ("k:1", "k:all")]
        has_explicit_lot1_cue = any(
            (single_lot_discs.get(tm["id"]) or "") in ("seg:1", "lot:1", "phase:1")
            or bool(re.search(
                r"(?:^|[\s(\[（【\-—_:：])(?:第?\s*0*[1一Ⅰ]\s*(?:采购包|标段|标包|分包|包件|标项|包)|(?:采购包|标段|标包|分包|包件|标项|包)\s*0*[1一Ⅰ](?![0-9A-Za-z]))",
                (((tm.get("lots") or [{}])[0].get("name") or {}).get("value") or "")
                if isinstance(tm.get("lots"), list) and tm.get("lots") and isinstance(tm["lots"][0], dict)
                else "",
            ))
            for tm in touching["k:1"]
        )
        k1_is_tender_shell_only = (
            not k1_entry["_winners"]
            and not k1_entry["_candidates"]
            and not k1_entry["_shortlist"]
            and not k1_entry.get("ending")
            and all(
                tm.get("notice_type") in (_TENDER_STAGE_TYPES | {"amendment", "clarification"})
                for tm in touching["k:1"]
            )
            and any(
                grouped[ok]["_winners"] or grouped[ok]["_candidates"] or grouped[ok]["_shortlist"] or grouped[ok].get("ending")
                for ok in other_real_gkeys
            )
            and not any(
                _canonical_lot_key(str(grouped[ok].get("lot_key") or "").strip()) == "2"
                for ok in other_real_gkeys
            )
        )
        if not has_explicit_lot1_cue and k1_is_tender_shell_only and other_real_gkeys:
            k1_popped = grouped.pop("k:1")
            k1_touching = touching.pop("k:1", [])
            if len(other_real_gkeys) == 1:
                only_ok = other_real_gkeys[0]
                other_entry = grouped[only_ok]
                touch_seen = {tm.get("id") for tm in touching[only_ok]}
                for tm in k1_touching:
                    if tm.get("id") not in touch_seen:
                        touch_seen.add(tm.get("id"))
                        touching[only_ok].append(tm)
                for dk, dv in k1_popped["_deadlines"].items():
                    other_entry["_deadlines"].setdefault(dk, dv)
                for k_field in (
                    "procurement_category", "budget", "max_price", "consortium_allowed", "authorization_required",
                    "conditions", "project_name", "project_code", "project_owner", "estimated_contract_amount",
                    "items", "requirements", "ending",
                ):
                    if k_field not in other_entry and k_field in k1_popped:
                        other_entry[k_field] = k1_popped[k_field]

    out: list[dict] = []
    amend_only_ids: set[str] = set()
    amended_lot_budget = False
    total_active = len(grouped)
    round_proc_cat = next(
        (m.get("procurement_category") for m in round_members if isinstance(m.get("procurement_category"), str) and m.get("procurement_category")),
        None,
    )
    has_named_award_or_contract = any(
        k != "k:all" and (bool(e.get("_winners")) or bool(e.get("_contract_amts")))
        for k, e in grouped.items()
    )
    for gkey, entry in grouped.items():
        ddls = list(entry.pop("_deadlines").values())
        cands = _fold_same_rank_candidate_consortiums(entry.pop("_candidates"))
        entry.pop("_cand_by_name")
        wins = entry.pop("_winners")
        entry.pop("_win_seen")
        entry.pop("_win_by_name")
        entry.pop("_flat_win_indices")
        shorts = entry.pop("_shortlist")
        entry.pop("_short_seen")
        notice_award = entry.pop("_notice_award")
        contract_amts = entry.pop("_contract_amts")
        entry.pop("_contract_amt_seen")
        if entry.pop("_amended_budget"):
            amended_lot_budget = True
        contract_award = _sum_distinct_contract_awards(contract_amts)
        eff_notice_award = notice_award if notice_award is not None else contract_award
        if total_active == 1 and len(wins) >= 2:
            lot_has_contract_pricing = any(
                isinstance((l.get("conditions") or {}).get("contract_pricing"), dict)
                for m in touching[gkey]
                for l in (m.get("lots") or ())
                if isinstance(l, dict)
            )
            wins = BidderMergePolicy.fold_single_lot_award_consortiums(
                wins,
                title=selected_title,
                procurement_category=round_proc_cat,
                total_lots=total_active,
                notice_award_amount=eff_notice_award,
                has_contract_pricing=lot_has_contract_pricing,
            )
        status = _derive_lot_status(touching[gkey], entry.get("ending"))
        if status is not None:
            entry["status"] = status
        is_ended_lot = status in ("terminated", "failed")
        if ddls:
            entry["deadlines"] = ddls
        if cands and not is_ended_lot:
            entry["candidates"] = cands
        wins = BidderMergePolicy.strip_internal_winner_keys(wins)
        if wins and not is_ended_lot:
            entry["winners"] = wins
        if shorts and not is_ended_lot:
            entry["shortlisted_suppliers"] = shorts
        if not is_ended_lot:
            lot_contract_award = None if (gkey == "k:all" and has_named_award_or_contract) else contract_award
            award_amt = _lot_award_amount(
                wins,
                total_active,
                notice_award,
                contract_award=lot_contract_award,
                has_multi_distinct_contracts=(len(contract_amts) >= 2 and lot_contract_award is not None),
            )
            if award_amt is not None:
                entry["award_amount"] = award_amt
        if all(m.get("notice_type") in ("amendment", "clarification") for m in touching[gkey]):
            amend_only_ids.add(entry["id"])
        out.append(entry)
    if _is_duplicate_all_lot(out):
        named_winners = {
            _normalize_buyer_key_name((w.get("bidder") or {}).get("name_raw") or "")
            for entry in out
            if str(entry.get("lot_key") or "").strip().lower() != "all"
            for w in (entry.get("winners") or ())
            if isinstance(w, dict) and w.get("is_winner") is not False
        }
        named_winners.discard("")
        deduped_out: list[dict] = []
        for entry in out:
            if str(entry.get("lot_key") or "").strip().lower() == "all":
                entry_winners = {
                    _normalize_buyer_key_name((w.get("bidder") or {}).get("name_raw") or "")
                    for w in (entry.get("winners") or ())
                    if isinstance(w, dict) and w.get("is_winner") is not False
                }
                entry_winners.discard("")
                entry.pop("award_amount", None)
                if not entry_winners or entry_winners <= named_winners:
                    continue
            deduped_out.append(entry)
        out = deduped_out
    multilot_backed_keys = {
        str(entry.get("lot_key") or "1").strip()
        for gkey, entry in grouped.items()
        if any(
            isinstance(tm, dict)
            and tm.get("notice_type") == "award"
            and len([tl for tl in (tm.get("lots") or ()) if isinstance(tl, dict)]) >= 2
            for tm in touching.get(gkey, ())
        )
    }
    redundant_idxs = set(
        ProjectLotLedger.find_redundant_unpartitioned_contract_keys(
            out,
            unpartitioned_keys=LotKeyCanonicalizer.UNPARTITIONED_LOT_KEYS,
            protected_lot_keys=frozenset(multilot_backed_keys),
        )
    )
    if redundant_idxs:
        out = [entry for idx, entry in enumerate(out) if idx not in redundant_idxs]
    return out, amend_only_ids, amended_lot_budget


def _group_project_lots(round_members: list[dict], project_id: str, round_idx: int) -> tuple[list[dict], set[str]]:
    """Merge confirmed explicit lots within one active chronological round and return (lots, amend_only_lot_ids)."""
    lots, amend_only_ids, _ = _collect_group_project_lots(round_members, project_id, round_idx)
    return lots, amend_only_ids


def _merge_project_lots(round_members: list[dict], project_id: str, round_idx: int) -> list[dict]:
    """Merge confirmed explicit lots within one active chronological round."""
    lots, _ = _group_project_lots(round_members, project_id, round_idx)
    return lots


def _sum_lot_budgets(
    merged_lots: list[dict],
    *,
    amend_only_lot_ids: set[str] | None = None,
) -> tuple[dict | None, Decimal | None, str | None]:
    real_lots = [l for l in merged_lots if isinstance(l, dict) and l.get("lot_key") != "all"]
    if len(real_lots) < 2:
        return None, None, None
    if amend_only_lot_ids and any(l.get("id") in amend_only_lot_ids for l in real_lots):
        return None, None, None
    currencies = {(l.get("budget") or {}).get("currency") for l in real_lots if isinstance(l.get("budget"), dict)}
    if len(real_lots) != sum(1 for l in real_lots if isinstance(l.get("budget"), dict)):
        return None, None, None
    if len(currencies) != 1 or None in currencies:
        return None, None, None
    cur = next(iter(currencies))
    total = Decimal(0)
    try:
        for l in real_lots:
            val = Decimal(str(l["budget"]["value"]))
            if not val.is_finite() or val < Decimal(0):
                return None, None, None
            total += val
    except (InvalidOperation, KeyError, TypeError):
        return None, None, None
    val_str = format(total.normalize(), "f")
    if "." in val_str:
        val_str = val_str.rstrip("0").rstrip(".") or "0"
    out = {"value": val_str, "currency": cur}
    first_prov = real_lots[0]["budget"].get("prov")
    if isinstance(first_prov, dict):
        out["prov"] = first_prov
    return out, total, cur


def _normalize_budget_dict(b: dict) -> dict:
    b = _repair_spaced_decimal_money(b) or b
    raw_text = b.get("raw")
    if isinstance(raw_text, str) and b.get("currency") == "CNY":
        multi = parse_multi_lot_money_cny(raw_text)
        if multi is not None and multi > Decimal(0):
            return {**b, "value": _format_decimal_str(multi)}
    return b


def _is_whole_project_amendment(m: dict, merged_lots: list[dict] | None) -> bool:
    if m.get("notice_type") not in ("amendment", "clarification"):
        return False
    if not merged_lots or len(merged_lots) <= 1:
        return True
    if _extract_explicit_lot_discriminator(m) is not None:
        return False
    m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
    if len(m_lots) == 1:
        lk = str(m_lots[0].get("lot_key") or "1").strip() or "1"
        if lk not in _UNPARTITIONED_LOT_KEYS:
            return False
    return True


def _pick_project_budget(
    members: list[dict],
    selected_id: str,
    merged_lots: list[dict] | None = None,
    *,
    amend_only_lot_ids: set[str] | None = None,
    amended_lot_budget: bool = False,
) -> dict | None:
    """Prefer latest amendment and main tender-stage notices ahead of ancillary notices when picking budget."""
    def _rank_key(n: dict) -> tuple:
        is_inf = 1 if (_is_inflated_member_budget(n) or _is_inflated_notice_budget_vs_lot(n)) else 0
        is_anc = 1 if _is_pure_ancillary_title(((n.get("title") or {}).get("value") or "")) else 0
        is_amd = _is_whole_project_amendment(n, merged_lots)
        stage_bucket = 0 if is_amd else (1 if n.get("notice_type") in _TENDER_STAGE_TYPES else 2)
        dt = _member_order_dt(n)
        neg_ts = -(dt.timestamp()) if (is_amd and dt is not None) else 0.0
        return (is_inf, is_anc, stage_bucket, neg_ts, 0 if n["id"] == selected_id else 1, n["id"])

    ranked = sorted(members, key=_rank_key)
    non_inflated_candidates = [
        _normalize_budget_dict(m["budget"]) for m in ranked
        if isinstance(m.get("budget"), dict)
        and not _is_inflated_member_budget(m)
        and not _is_inflated_notice_budget_vs_lot(m)
        and (m["budget"].get("currency", "CNY") != "CNY" or _derive_budget_cny(m) is not None)
    ]
    if merged_lots and len(merged_lots) == 1 and isinstance(merged_lots[0].get("budget"), dict):
        if amended_lot_budget or not non_inflated_candidates:
            return _normalize_budget_dict(merged_lots[0]["budget"])
    lot_sum_dict, lot_sum_dec, lot_cur = _sum_lot_budgets(
        merged_lots or [],
        amend_only_lot_ids=amend_only_lot_ids,
    )
    if lot_sum_dict is not None and lot_sum_dec is not None and lot_cur is not None:
        if amended_lot_budget:
            return lot_sum_dict
        has_covering_notice = False
        for m in members:
            if _is_pure_ancillary_title(((m.get("title") or {}).get("value") or "")) or _is_inflated_member_budget(m):
                continue
            b = m.get("budget")
            if isinstance(b, dict) and b.get("currency") == lot_cur:
                b_dec = _cny_decimal(b, allow_multi_lot=True) if lot_cur == "CNY" else None
                if b_dec is not None:
                    if b_dec >= lot_sum_dec:
                        has_covering_notice = True
                        break
                else:
                    try:
                        if Decimal(str(b.get("value"))) >= lot_sum_dec:
                            has_covering_notice = True
                            break
                    except (InvalidOperation, TypeError):
                        pass
        if not has_covering_notice:
            return lot_sum_dict
    if non_inflated_candidates:
        return non_inflated_candidates[0]
    for m in ranked:
        if _is_inflated_notice_budget_vs_lot(m):
            return _normalize_budget_dict(m["lots"][0]["budget"])
    return None


def _is_duplicate_all_lot(lots: list[dict]) -> bool:
    """Return True only when priced lot_key='all' duplicates priced named lot(s) rather than holding distinct lots."""
    all_key_val = Decimal(0)
    non_all_sum = Decimal(0)
    non_all_priced_cnt = 0
    all_winners: set[str] = set()
    named_winners: set[str] = set()
    for l in lots:
        if not isinstance(l, dict):
            continue
        la = l.get("award_amount")
        if not isinstance(la, dict) or la.get("value") is None:
            continue
        if la.get("currency", "CNY") != "CNY":
            return False
        try:
            dv = Decimal(str(la["value"]))
        except (InvalidOperation, ValueError):
            continue
        if dv <= 0:
            continue
        is_all = str(l.get("lot_key") or "").strip().lower() == "all"
        lot_w = {
            _normalize_buyer_key_name((w.get("bidder") or {}).get("name_raw") or "")
            for w in (l.get("winners") or ())
            if isinstance(w, dict) and w.get("is_winner") is not False
        }
        lot_w.discard("")
        if is_all:
            all_key_val += dv
            all_winners.update(lot_w)
        else:
            non_all_sum += dv
            non_all_priced_cnt += 1
            named_winners.update(lot_w)
    if not (all_key_val > 0 and non_all_sum > 0 and non_all_priced_cnt >= 1):
        return False
    dup_tol = max(Decimal("1.0"), non_all_sum * Decimal("0.01"))
    if abs(all_key_val - non_all_sum) > dup_tol:
        return False
    return (
        non_all_priced_cnt >= 2
        or not all_winners
        or not named_winners
        or bool(all_winners & named_winners)
    )


def _pick_project_award_amount(round_main: list[dict], merged_lots: list[dict]) -> dict | None:
    if merged_lots:
        redundant_idxs = set(
            ProjectLotLedger.find_redundant_unpartitioned_contract_keys(
                merged_lots,
                unpartitioned_keys=LotKeyCanonicalizer.UNPARTITIONED_LOT_KEYS,
            )
        )
        dup_all = _is_duplicate_all_lot(merged_lots)
        lot_awards: list[dict] = []
        seen_multi_winner_sigs: set[frozenset[tuple[str, str]]] = set()
        for idx, l in enumerate(merged_lots):
            if idx in redundant_idxs:
                continue
            aw = l.get("award_amount")
            if not isinstance(aw, dict):
                continue
            if dup_all and str(l.get("lot_key") or "").strip().lower() == "all":
                continue
            if len(merged_lots) >= 2:
                sig = frozenset(
                    pair
                    for w in (l.get("winners") or ())
                    if isinstance(w, dict) and (pair := _win_dedupe_pair(w)) is not None
                )
                if len(sig) >= 2:
                    if sig in seen_multi_winner_sigs:
                        continue
                    seen_multi_winner_sigs.add(sig)
            lot_awards.append(aw)
        if not lot_awards:
            return None
        summed = _sum_money_dicts(lot_awards)
        has_unpriced_non_terminal = any(
            idx not in redundant_idxs
            and str(l.get("lot_key") or "").strip().lower() != "all"
            and l.get("status") not in ("failed", "terminated")
            and not isinstance(l.get("award_amount"), dict)
            for idx, l in enumerate(merged_lots)
        )
        if has_unpriced_non_terminal and summed is not None:
            sum_d = _cny_decimal(summed)
            best_top: dict | None = None
            best_top_d = sum_d or Decimal(0)
            for m in round_main:
                top_aw = m.get("award_amount") if isinstance(m, dict) else None
                if not isinstance(top_aw, dict):
                    continue
                top_d = _cny_decimal(top_aw)
                if top_d is not None and top_d <= MAX_CNY_AMOUNT and top_d > best_top_d:
                    best_top = top_aw
                    best_top_d = top_d
            if best_top is not None:
                return best_top
        return summed
    chron_main = sorted(
        round_main,
        key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
    )
    win_entries: list[tuple[str, dict]] = []
    for m in chron_main:
        notice_bidders: dict[str, list[dict]] = {}
        anon_idx = 0
        for l in m.get("lots") or ():
            if not isinstance(l, dict):
                continue
            for br in l.get("bid_results") or ():
                if (
                    isinstance(br, dict)
                    and br.get("stage") == "award"
                    and br.get("result_kind") != "framework_shortlist"
                    and br.get("is_winner", True)
                    and br.get("price_kind") == "total"
                    and isinstance(br.get("price"), dict)
                ):
                    norm_name = re.sub(r"[\s()（）]+", "", ((br.get("bidder") or {}).get("name_raw") or "").strip())
                    if norm_name:
                        bkey = f"n:{norm_name}"
                    else:
                        bkey = f"a:{br.get('id') or anon_idx}|{br['price'].get('value') or ''}"
                        anon_idx += 1
                    notice_bidders.setdefault(bkey, []).append(_repair_spaced_decimal_money(br["price"]) or br["price"])
        if notice_bidders:
            updated_keys = set(notice_bidders)
            win_entries = [(k, p) for k, p in win_entries if k not in updated_keys]
            for bkey, prices in notice_bidders.items():
                for pr in prices:
                    win_entries.append((bkey, pr))
    if win_entries:
        deduped_prices: list[dict] = []
        seen_wp: set[tuple[str, str]] = set()
        for bkey, pr in win_entries:
            pdec = _cny_decimal(pr)
            if pdec is not None and bkey.startswith("n:"):
                sig = (bkey, _format_decimal_str(pdec))
                if sig in seen_wp:
                    continue
                seen_wp.add(sig)
            deduped_prices.append(pr)
        if summed := _sum_money_dicts(deduped_prices):
            return summed
    for m in reversed(chron_main):
        if m.get("notice_type") == "award" and isinstance(m.get("award_amount"), dict):
            return _repair_spaced_decimal_money(m["award_amount"]) or m["award_amount"]
    contract_amts: list[tuple[dict, Decimal]] = []
    contract_seen: set[tuple[str, object, str]] = set()
    for m in chron_main:
        contract = m.get("contract")
        if m.get("notice_type") == "contract" and isinstance(contract, dict):
            m_awd_raw = m.get("award_amount")
            m_awd_rep = _repair_spaced_decimal_money(m_awd_raw) if isinstance(m_awd_raw, dict) else None
            m_awd_dec = _cny_decimal(m_awd_rep) if isinstance(m_awd_rep, dict) and not _is_implausible_cny_money(m_awd_rep) else None
            if isinstance(m_awd_rep, dict) and m_awd_dec is not None and m_awd_dec > Decimal(0):
                c_amt, c_dec = m_awd_rep, m_awd_dec
            elif contract.get("amount_kind") not in ("ceiling", "estimated"):
                c_amt = contract.get("amount")
                c_dec = _cny_decimal(c_amt)
            else:
                c_amt, c_dec = None, None
            if isinstance(c_amt, dict) and c_dec is not None and c_dec > Decimal(0):
                sup_raw = contract.get("supplier")
                if isinstance(sup_raw, dict):
                    sup_nm = _normalize_buyer_key_name(str(sup_raw.get("name_raw") or sup_raw.get("name") or ""))
                elif isinstance(sup_raw, list) and sup_raw and isinstance(sup_raw[0], dict):
                    sup_nm = _normalize_buyer_key_name(str(sup_raw[0].get("name_raw") or sup_raw[0].get("name") or ""))
                else:
                    sup_nm = ""
                akey = (sup_nm, c_amt.get("currency"), _format_decimal_str(c_dec))
                if akey not in contract_seen:
                    contract_seen.add(akey)
                    contract_amts.append((c_amt, c_dec))
    return _sum_distinct_contract_awards(contract_amts)


def _pick_project_location(prio: list[dict]) -> dict | None:
    """Pick project location, upgrading province-level *0000 when same-province finer members unanimously agree."""
    base_loc: dict | None = None
    base_member: dict | None = None
    for m in prio:
        if isinstance(m.get("location"), dict):
            base_loc = m["location"]
            base_member = m
            break
    if base_loc is None or base_member is None:
        return None
    base_code = _canon.normalize_region_code6(base_loc.get("code")) or effective_region_code(base_member)
    if not (
        isinstance(base_code, str)
        and len(base_code) == 6
        and base_code.endswith("0000")
        and base_code not in ("000000", "100000")
    ):
        return base_loc

    finer_entries: list[tuple[str, dict | None]] = []
    for m in prio:
        m_loc = m.get("location") if isinstance(m.get("location"), dict) else None
        m_loc_code = _canon.normalize_region_code6(m_loc.get("code")) if m_loc else None
        if m_loc_code and m_loc_code[:2] == base_code[:2] and not m_loc_code.endswith("0000"):
            finer_entries.append((m_loc_code, m_loc))
        eff = effective_region_code(m)
        if eff and eff[:2] == base_code[:2] and not eff.endswith("0000"):
            matched_loc = m_loc if (m_loc is not None and m_loc_code and m_loc_code[:4] == eff[:4]) else None
            finer_entries.append((eff, matched_loc))
    prefs = {code[:4] for code, _ in finer_entries}
    if len(prefs) != 1 or not finer_entries:
        return base_loc
    districts = [(c, loc) for c, loc in finer_entries if not c.endswith("00")]
    best_code = (districts[0][0] if districts else finer_entries[0][0])
    for c, loc in finer_entries:
        if c == best_code and loc is not None:
            return loc
    for _, loc in finer_entries:
        if loc is not None:
            return {**loc, "code": best_code}
    return {**base_loc, "code": best_code}


def _valid_project_code_obj(obj: object) -> dict | None:
    if not isinstance(obj, dict):
        return None
    raw = obj.get("value")
    val = raw.strip() if isinstance(raw, str) else ""
    if not val or is_junk_project_code(val) or is_ndrc_approval_code(val) or len(val.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None
    return obj


def _build_project_body(members: list[dict], project_id: str, prev: dict | None = None) -> dict:
    ordered = sorted(
        {m["id"]: m for m in members}.values(),
        key=_notice_timeline_sort_key,
    )
    round_idx, round_members = _active_round_members_for(ordered)
    round_main = [
        m for m in round_members if not _is_pure_ancillary_title(((m.get("title") or {}).get("value") or ""))
    ] or round_members
    ord_main = [
        m for m in ordered if not _is_pure_ancillary_title(((m.get("title") or {}).get("value") or ""))
    ] or ordered
    selected = _selected_title_member(round_members)
    merged_lots, amend_only_all, amended_lot_budget = _collect_group_project_lots(round_main, project_id, round_idx)
    amend_only_lot_ids = amend_only_all if len(merged_lots) >= 2 else set()
    stage = compute_project_stage(round_main, merged_lots=merged_lots, has_prior_round=(round_idx > 0))

    # Reconcile stage, budget, and award_amount against single-truth ProjectLedgerReducer over ord_main.
    from ..domain.typed_project_codes import parse_dt_utc as _parse_dt_utc

    ledger_by_fid: dict[str, dict] = {}
    dup_by_fid: dict[str, bool] = {}
    for m in ord_main:
        fid_s = str(m["id"])
        dup_by_fid[fid_s] = bool(m.get("_is_content_dup"))
        ledger_by_fid[fid_s] = notice_fact_to_ledger_record(
            fid_s,
            str(m.get("_source_id") or m.get("source_id") or ""),
            m,
            source_tier=int(m.get("_source_tier") or 3),
            observed_at=m.get("_observed_at") or m.get("observed_at"),
        )
    max_term_dt = max(
        (
            dt
            for rec in ledger_by_fid.values()
            if str(rec.get("nt") or "") in ("failure", "termination")
            and (dt := _parse_dt_utc(rec.get("pub"))) is not None
        ),
        default=None,
    )
    non_dup_nts = {
        str(rec.get("nt") or "")
        for fid_s, rec in ledger_by_fid.items()
        if not dup_by_fid.get(fid_s, False)
    }
    ledger_records = [
        rec
        for fid_s, rec in ledger_by_fid.items()
        if not dup_by_fid.get(fid_s, False)
        or str(rec.get("nt") or "") not in non_dup_nts
        or (
            max_term_dt is not None
            and str(rec.get("nt") or "") in ("tender", "inquiry", "consultation", "negotiation")
            and (_parse_dt_utc(rec.get("pub")) is not None and _parse_dt_utc(rec.get("pub")) > max_term_dt)
        )
    ]
    reduced = ProjectLedgerReducer().reduce(project_id, ledger_records)
    ref_dt = max((_member_order_dt(m) for m in ord_main if _member_order_dt(m) is not None), default=datetime.now(timezone.utc))
    max_aw_dt = max(
        (
            dt
            for m in ord_main
            if _effective_member_type(m) in ("award", "contract")
            and (dt := (_valid_pub_dt(m) or _member_order_dt(m))) is not None
        ),
        default=None,
    )
    has_future_reopen = max_aw_dt is not None and any(
        _effective_member_type(m) in _ACTIVE_REOPEN_TYPES
        and (dt := (_valid_pub_dt(m) or _member_order_dt(m))) is not None
        and dt > max_aw_dt
        and _member_has_future_bid_deadline(m, ref_dt)
        for m in ord_main
    )
    has_later_tender = max_aw_dt is not None and any(
        _effective_member_type(m) in (_TENDER_STAGE_TYPES | {"amendment", "clarification"})
        and (dt := (_valid_pub_dt(m) or _member_order_dt(m))) is not None
        and dt > max_aw_dt
        for m in ord_main
    )
    def _money_dict_from_cover(
        cover: list[tuple[list[str], str, str]],
        target_total: Decimal | None,
        field_candidates: tuple[str, ...],
    ) -> dict | None:
        if not cover or target_total is None or target_total <= 0 or target_total > MAX_CNY_AMOUNT:
            return None
        by_id = {str(m["id"]): m for m in ordered}
        parts: list[dict] = []
        anchor_prov: dict | None = None
        for _cov, amt_s, fid_s in cover:
            amt_d = _cny_decimal({"value": amt_s, "currency": "CNY"})
            if amt_d is None or amt_d <= 0:
                continue
            mem = by_id.get(str(fid_s))
            matched_obj: dict | None = None
            if mem is not None:
                if anchor_prov is None and isinstance(mem.get("title"), dict) and isinstance(mem["title"].get("prov"), dict):
                    anchor_prov = mem["title"]["prov"]
                cands: list[dict] = []
                for fld in field_candidates:
                    if fld == "contract.amount" and isinstance(mem.get("contract"), dict):
                        cands.append(mem["contract"].get("amount"))
                    elif isinstance(mem.get(fld), dict):
                        cands.append(mem[fld])
                for lt in mem.get("lots") or ():
                    if not isinstance(lt, dict):
                        continue
                    for lf in ("budget", "max_price", "award_amount"):
                        if lf in field_candidates and isinstance(lt.get(lf), dict):
                            cands.append(lt[lf])
                    if "award_amount" in field_candidates:
                        for br in lt.get("bid_results") or ():
                            if not isinstance(br, dict):
                                continue
                            if isinstance(br.get("price"), dict):
                                cands.append(br["price"])
                            if isinstance(br.get("amount"), dict):
                                cands.append(br["amount"])
                        for w in lt.get("winners") or ():
                            if not isinstance(w, dict):
                                continue
                            if isinstance(w.get("price"), dict):
                                cands.append(w["price"])
                            if isinstance(w.get("amount"), dict):
                                cands.append(w["amount"])
                for cand in cands:
                    if not isinstance(cand, dict):
                        continue
                    rep = _repair_spaced_decimal_money(cand) or cand
                    cd = _cny_decimal(rep)
                    if cd is not None and abs(cd - amt_d) <= max(Decimal("1"), amt_d * Decimal("0.01")):
                        matched_obj = rep
                        if isinstance(rep.get("prov"), dict):
                            anchor_prov = rep["prov"]
                        break
            if matched_obj is not None:
                parts.append(matched_obj)
        if len(parts) == len(cover) and parts:
            summed = _sum_money_dicts(parts)
            if summed is not None:
                summed_d = _cny_decimal(summed)
                if summed_d is not None and abs(summed_d - target_total) <= max(Decimal("1"), target_total * Decimal("0.01")):
                    return summed
        if anchor_prov is None and isinstance(selected.get("title"), dict) and isinstance(selected["title"].get("prov"), dict):
            anchor_prov = selected["title"]["prov"]
        if anchor_prov is not None:
            return {
                "value": str(target_total.quantize(Decimal("0.01"))),
                "currency": "CNY",
                "prov": anchor_prov,
            }
        return None

    raw_award = _pick_project_award_amount(round_main, merged_lots)
    ledger_award = _money_dict_from_cover(reduced.award_cover, reduced.award_amount_cny, ("contract.amount", "award_amount"))
    cur_raw_aw_d = _cny_decimal(raw_award)
    has_positive_award = (
        (cur_raw_aw_d is not None and cur_raw_aw_d > 0)
        or (reduced.award_amount_cny is not None and reduced.award_amount_cny > 0)
    )
    real_lots_for_stage = [lt for lt in merged_lots if isinstance(lt, dict) and lt.get("lot_key") != "all"]
    preserve_unpriced_partial = (
        (not has_positive_award)
        and len(real_lots_for_stage) >= 2
        and (
            stage == "announced"
            and has_later_tender
            and any(lt.get("status") == "open" for lt in real_lots_for_stage)
        )
    )
    has_multilot_confirmed_award = (
        reduced.stage in ("awarded", "contracted")
        and not preserve_unpriced_partial
        and len(reduced.atomic_basis) >= 2
        and bool(reduced.active_winner_lines or reduced.award_cover)
    )
    reopened_retender = (
        None
        if has_multilot_confirmed_award
        else (_active_retender_after_award_stage(ord_main, merged_lots=merged_lots) if has_later_tender else None)
    )
    is_partial_subproject_cand = (
        stage == "candidate_published"
        and has_later_tender
        and len(real_lots_for_stage) >= 3
        and any(lt.get("status") == "awarded" for lt in real_lots_for_stage)
        and any(lt.get("status") == "candidate_published" for lt in real_lots_for_stage)
        and any(lt.get("status") == "open" for lt in real_lots_for_stage)
    )
    is_reopened_open = (
        stage in ("announced", "amended")
        and reopened_retender in ("announced", "amended")
    )
    if stage not in ("accepted", "partially_accepted", "acceptance_failed") and not preserve_unpriced_partial:
        if not is_reopened_open and not is_partial_subproject_cand and reduced.stage:
            stage = reduced.stage
    if stage in ("awarded", "contracted") and reopened_retender in ("announced", "amended"):
        stage = reopened_retender
    if stage in ("awarded", "contracted") and has_multilot_confirmed_award and not merged_lots and len(round_main) < len(ord_main):
        merged_lots, _, _ = _collect_group_project_lots(ord_main, project_id, 0)

    chron = sorted(
        ordered,
        key=_notice_timeline_sort_key,
    )
    round_ids = {m["id"] for m in round_members}
    prio = _prioritized_members(round_members, selected) + [
        m for m in _prioritized_members(ordered, selected) if m["id"] not in round_ids
    ]
    buyer = (
        _effective_buyer_opt(selected)
        or next((b for m in prio if (b := _effective_buyer_opt(m)) is not None), None)
        or (prev.get("buyer") if isinstance(prev, dict) else None)
    )
    project_code = (
        _valid_project_code_obj(selected.get("project_code"))
        or next((pc for m in prio if (pc := _valid_project_code_obj(m.get("project_code"))) is not None), None)
        or _valid_project_code_obj(prev.get("project_code") if isinstance(prev, dict) else None)
    )
    title_obj = selected["title"]
    if len(merged_lots) >= 2 and isinstance(title_obj, dict) and isinstance(title_obj.get("value"), str):
        stripped_title = _strip_single_lot_title_tag(title_obj["value"])
        if stripped_title and stripped_title != title_obj["value"]:
            title_obj = {**title_obj, "value": stripped_title}
    body: dict = {
        "stage": stage,
        "title": title_obj,
        "notice_ids": [n["id"] for n in chron],
        "notice_refs": [{"id": n["id"], "version": n["version"]} for n in chron],
    }
    if isinstance(buyer, dict) and buyer:
        body["buyer"] = buyer
    if project_code is not None:
        body["project_code"] = project_code
    first_pub = next(
        (n["published_at"] for n in chron if isinstance(n.get("published_at"), dict) and _valid_member_pub_dt(n) is not None),
        None,
    )
    if first_pub is not None:
        body["first_published_at"] = first_pub

    for field in ("trading_system", "method", "procurement_category", "approval_code", "agency", "project_owner", "location"):
        if field == "location":
            val = _pick_project_location(prio)
        else:
            val = next((m[field] for m in prio if m.get(field) is not None), None)
        if field == "method":
            title_v = (selected.get("title") or {}).get("value") or ""
            if _EMALL_SMALL_ORDER_RE.search(str(title_v)) and (
                val is None or val in ("comparison", "inquiry", "other", "direct")
            ):
                val = "e_mall"
        elif field == "procurement_category":
            title_v = (selected.get("title") or {}).get("value") or ""
            subj_v = [
                (sc.get("category") or {}).get("code")
                for sc in (selected.get("subject_categories") or ())
                if isinstance(sc, dict) and isinstance((sc.get("category") or {}).get("code"), str)
            ]
            val = _normalize_procurement_category(val if isinstance(val, str) else None, str(title_v), subj_v) or val
        if val is not None:
            body[field] = val

    # Budget: prefer main tender/amendment notices in active round; reconcile with ProjectLedgerReducer cover.
    budget = _pick_project_budget(
        round_main,
        selected["id"],
        merged_lots=merged_lots,
        amend_only_lot_ids=amend_only_lot_ids,
        amended_lot_budget=amended_lot_budget,
    )
    if budget is None and len(round_main) < len(ord_main):
        budget = _pick_project_budget(ord_main, selected["id"])
    if budget is None and len(ord_main) < len(ordered):
        budget = _pick_project_budget(ordered, selected["id"])
    ledger_budget = _money_dict_from_cover(reduced.budget_cover, reduced.budget_cny, ("budget",))
    if ledger_budget is not None and budget is not None and len(ord_main) >= 2:
        cur_b = _cny_decimal(budget)
        led_b = _cny_decimal(ledger_budget)
        if cur_b is not None and led_b is not None:
            if len(round_main) >= 2 and led_b < cur_b - max(Decimal("1"), led_b * Decimal("0.01")):
                budget = ledger_budget
            elif len(reduced.budget_cover) >= 2 and len(round_main) < len(ord_main) and led_b > cur_b * Decimal("1.05"):
                budget = ledger_budget
    elif (
        ledger_budget is not None
        and budget is None
        and len(reduced.budget_cover) >= 2
        and not any(_is_inflated_member_budget(m) or _is_inflated_notice_budget_vs_lot(m) for m in ordered)
    ):
        budget = ledger_budget
    if budget is not None:
        body["budget"] = budget

    # Reconcile per-lot max_price against ProjectLedgerReducer cover (never emit top-level max_price).
    if len(reduced.max_price_cover) == len(merged_lots) == 1:
        cov_lks, cov_mp_s, cov_fid = reduced.max_price_cover[0]
        if len(cov_lks) == 1 and isinstance(merged_lots[0].get("max_price"), dict):
            cur_lmp = _cny_decimal(merged_lots[0]["max_price"])
            led_lmp = _cny_decimal({"value": cov_mp_s, "currency": "CNY"})
            if cur_lmp is not None and led_lmp is not None and led_lmp < cur_lmp - max(Decimal("1"), led_lmp * Decimal("0.01")):
                rep_mp = _money_dict_from_cover([(cov_lks, cov_mp_s, cov_fid)], led_lmp, ("max_price",))
                if rep_mp is not None:
                    merged_lots[0]["max_price"] = rep_mp

    award_amount = raw_award
    if stage in ("announced", "amended", "intent", "failed", "terminated"):
        # Un-awarded or terminal project must never carry top-level award_amount > 0 (LAW-05b),
        # while preserving confirmed awarded/contracted sibling lot details on multi-lot non-terminal projects.
        award_amount = None
        real_lots_for_guard = [lt for lt in merged_lots if isinstance(lt, dict) and lt.get("lot_key") != "all"]
        keep_confirmed_lots = (
            stage not in ("failed", "terminated")
            and len(real_lots_for_guard) >= 2
            and any(lt.get("status") in ("awarded", "contracted") for lt in real_lots_for_guard)
        )
        for lot in merged_lots:
            if isinstance(lot, dict) and not (keep_confirmed_lots and lot.get("status") in ("awarded", "contracted")):
                lot.pop("winners", None)
                lot.pop("award_amount", None)
    elif stage in ("awarded", "contracted", "candidate_published"):
        if ledger_award is not None:
            cur_a = _cny_decimal(award_amount)
            led_a = _cny_decimal(ledger_award)
            aw_tol = (
                Decimal("1")
                if (len(merged_lots) >= 2 or len(reduced.award_cover) >= 2)
                else max(Decimal("1"), (led_a or Decimal(0)) * Decimal("0.01"))
            )
            has_content_dup_members = any(dup_by_fid.values())
            non_term_lot_cnt = sum(
                1 for lt in merged_lots
                if isinstance(lt, dict)
                and lt.get("lot_key") != "all"
                and lt.get("status") not in ("failed", "terminated")
                and (bool(lt.get("winners")) or lt.get("status") in ("awarded", "contracted"))
            )
            best_top_obj: dict | None = None
            best_top_d: Decimal | None = None
            for m in round_main:
                top_aw = m.get("award_amount") if isinstance(m, dict) else None
                if not isinstance(top_aw, dict):
                    continue
                top_d = _cny_decimal(top_aw)
                if top_d is not None and top_d <= MAX_CNY_AMOUNT and (best_top_d is None or top_d > best_top_d):
                    best_top_obj = top_aw
                    best_top_d = top_d
            has_unpriced_awarded_lot = any(
                isinstance(lt, dict)
                and lt.get("lot_key") != "all"
                and lt.get("status") not in ("failed", "terminated")
                and (bool(lt.get("winners")) or lt.get("status") in ("awarded", "contracted"))
                and _cny_decimal(lt.get("award_amount")) is None
                for lt in merged_lots
            )
            if (
                award_amount is None
                and not has_content_dup_members
                and len(merged_lots) >= 2
                and len(reduced.award_cover) < non_term_lot_cnt
                and best_top_obj is not None
                and best_top_d is not None
                and best_top_d > (led_a or Decimal(0))
            ):
                award_amount = best_top_obj
                cur_a = best_top_d
            partial_cover_shrink = (
                not has_content_dup_members
                and has_unpriced_awarded_lot
                and len(merged_lots) >= 2
                and len(reduced.award_cover) < non_term_lot_cnt
                and cur_a is not None
                and led_a is not None
                and best_top_d is not None
                and abs(cur_a - best_top_d) <= Decimal("1")
                and cur_a > led_a
            )
            if award_amount is None or cur_a is None or (not partial_cover_shrink and led_a is not None and abs(cur_a - led_a) > aw_tol):
                award_amount = ledger_award
    if award_amount is not None:
        body["award_amount"] = award_amount

    assigned_covers: dict[int, tuple[list[str], Decimal, str]] = {}
    if stage in ("awarded", "contracted") and ledger_award is not None:
        merged_lots = _reconcile_merged_lots_with_award_cover(
            merged_lots,
            reduced,
            {str(m["id"]): m for m in ordered},
            _cny_decimal,
            _money_dict_from_cover,
            out_assigned_covers=assigned_covers,
        )
    if stage in ("awarded", "contracted") and len(merged_lots) >= 2:
        all_lot_sum = Decimal(0)
        priced_cnt = 0
        unpriced_non_terminal = 0
        all_cny = True
        first_lot_prov = None
        for lt in merged_lots:
            if not isinstance(lt, dict):
                continue
            la = lt.get("award_amount")
            if not isinstance(la, dict) or la.get("value") is None:
                if lt.get("lot_key") != "all" and lt.get("status") not in ("failed", "terminated"):
                    unpriced_non_terminal += 1
                continue
            if la.get("currency", "CNY") != "CNY":
                all_cny = False
                break
            dv = _cny_decimal(la)
            if dv is not None and dv > 0:
                all_lot_sum += dv
                priced_cnt += 1
                if first_lot_prov is None and isinstance(la.get("prov"), dict):
                    first_lot_prov = la["prov"]
            elif lt.get("lot_key") != "all" and lt.get("status") not in ("failed", "terminated"):
                unpriced_non_terminal += 1
        cur_pp_aw = _cny_decimal(body.get("award_amount"))
        has_dup_mem = any(dup_by_fid.values())
        led_a_chk = _cny_decimal(ledger_award) if ledger_award is not None else None
        over_ledger = (
            led_a_chk is not None
            and all_lot_sum > led_a_chk * Decimal("1.01")
            and len(reduced.award_cover) < priced_cnt
        )
        if (
            all_cny
            and not has_dup_mem
            and not over_ledger
            and priced_cnt >= 2
            and all_lot_sum > 0
            and cur_pp_aw is not None
            and abs(cur_pp_aw - all_lot_sum) > Decimal("1.0")
            and (unpriced_non_terminal == 0 or cur_pp_aw < all_lot_sum)
        ):
            cur_aw_obj = body.get("award_amount")
            aw_prov = cur_aw_obj["prov"] if isinstance(cur_aw_obj, dict) and isinstance(cur_aw_obj.get("prov"), dict) else first_lot_prov
            if aw_prov is not None:
                body["award_amount"] = {
                    "value": str(all_lot_sum.quantize(Decimal("0.01"))),
                    "currency": "CNY",
                    "prov": aw_prov,
                }
    if stage in ("awarded", "contracted"):
        _reconcile_lot_winner_prices(
            merged_lots,
            reduced,
            _cny_decimal,
            assigned_cover_by_lt_id=assigned_covers,
        )

    has_open_lots = bool(
        stage not in ("announced", "amended", "intent", "failed", "terminated")
        and (
            reduced.has_open_lots
            or any(
                isinstance(lt, dict)
                and lt.get("lot_key") != "all"
                and lt.get("status") == "open"
                for lt in merged_lots
            )
        )
    )
    if has_open_lots:
        body["has_open_lots"] = True
    body["lots"] = merged_lots
    return body


def _norm_lot_dedup_stem(lot_key: str) -> str:
    raw = str(lot_key or "").strip().lower()
    if raw.startswith("sub:"):
        raw = raw[4:]
    return re.sub(r"[\s~～\-—_·•,，.。()（）\[\]【】]+", "", raw)


def _norm_lot_match_key(lot_key: str) -> str:
    raw = str(lot_key or "").strip().lower()
    for pref in ("sub:", "lot:", "seg:"):
        if raw.startswith(pref):
            raw = raw[len(pref):]
            break
    return raw.strip()


def _norm_winner_key_for_reconcile(name_raw: object) -> str:
    s = str(name_raw or "").strip()
    if not s:
        return ""
    cleaned = _canon.clean_org_name(s) or s
    return re.sub(r"[\s()（）]+", "", _canon.to_halfwidth_ascii(cleaned)).lower()


def _lot_winner_price_stats(lt: dict, cny_dec_fn) -> tuple[Decimal, int, set[str]]:
    wins = lt.get("winners")
    if not isinstance(wins, list) or not wins:
        return Decimal(0), 0, set()
    w_sum = Decimal(0)
    w_cnt = 0
    w_names: set[str] = set()
    for w in wins:
        if not isinstance(w, dict):
            continue
        bidder = w.get("bidder") if isinstance(w.get("bidder"), dict) else {}
        nm = _norm_winner_key_for_reconcile(bidder.get("name_raw") or w.get("name_raw"))
        if nm:
            w_names.add(nm)
        pr = w.get("price")
        if not isinstance(pr, dict) or pr.get("currency", "CNY") != "CNY":
            continue
        if w.get("price_kind") not in (None, "", "total"):
            continue
        dv = cny_dec_fn(pr)
        if dv is not None and dv > 0:
            w_sum += dv
            w_cnt += 1
    return w_sum, w_cnt, w_names


def _reconcile_merged_lots_with_award_cover(
    merged_lots: list[dict],
    reduced,
    by_id: dict[str, dict],
    cny_dec_fn,
    money_from_cover_fn,
    *,
    out_assigned_covers: dict[int, tuple[list[str], Decimal, str]] | None = None,
) -> list[dict]:
    """Ensure sum(lots[].award_amount) == reduced.award_amount_cny with no near-duplicate sub: lot keys or lot swaps."""
    if not merged_lots or not reduced.award_cover or reduced.award_amount_cny is None or reduced.award_amount_cny <= 0:
        return merged_lots

    # 1. Deduplicate near-identical sub: lot keys differing only by punctuation (~ vs -).
    deduped: list[dict] = []
    seen_sub_stems: dict[str, int] = {}
    for lt in merged_lots:
        if not isinstance(lt, dict):
            continue
        lk = str(lt.get("lot_key") or "").strip()
        if lk.startswith("sub:"):
            stem = _norm_lot_dedup_stem(lk)
            if stem and stem in seen_sub_stems:
                prev_idx = seen_sub_stems[stem]
                prev_lt = deduped[prev_idx]
                prev_aw = cny_dec_fn(prev_lt.get("award_amount")) or Decimal(0)
                cur_aw = cny_dec_fn(lt.get("award_amount")) or Decimal(0)
                if cur_aw > prev_aw:
                    deduped[prev_idx] = lt
                continue
            if stem:
                seen_sub_stems[stem] = len(deduped)
        deduped.append(lt)

    # 2. Check conservation across all priced CNY lots (and ensure no lot has swapped winner_price > award_amount).
    led_a = Decimal(str(reduced.award_amount_cny))
    priced_vals: list[Decimal] = []
    all_cny = True
    any_lot_over = False
    for lt in deduped:
        la = lt.get("award_amount")
        if not isinstance(la, dict) or la.get("value") is None:
            continue
        if la.get("currency", "CNY") != "CNY":
            all_cny = False
            break
        dv = cny_dec_fn(la)
        if dv is not None and dv > 0:
            priced_vals.append(dv)
            ow_sum, ow_cnt, _ = _lot_winner_price_stats(lt, cny_dec_fn)
            if ow_cnt > 0 and ow_sum > dv * Decimal("1.01") + Decimal("1.0"):
                any_lot_over = True
    single_lot_over = (
        len(priced_vals) == 1
        and len(reduced.award_cover) == 1
        and priced_vals[0] > led_a * Decimal("1.01") + Decimal("1.0")
    )
    if not all_cny or (len(priced_vals) < 2 and len(reduced.award_cover) < 2 and not single_lot_over):
        return deduped
    if priced_vals and abs(sum(priced_vals, Decimal(0)) - led_a) <= Decimal("1.0") and not any_lot_over:
        return deduped

    # Record original lot metrics BEFORE clearing/mutating award_amount.
    orig_meta: dict[int, tuple[Decimal, Decimal, set[str]]] = {}
    for lt in deduped:
        o_aw = cny_dec_fn(lt.get("award_amount")) or Decimal(0)
        o_wsum, _o_wcnt, o_wnames = _lot_winner_price_stats(lt, cny_dec_fn)
        orig_meta[id(lt)] = (o_aw, o_wsum, o_wnames)

    wl_by_flk: dict[tuple[str, str], list[dict]] = {}
    for wl in (getattr(reduced, "active_winner_lines", None) or ()):
        if isinstance(wl, dict):
            wl_by_flk.setdefault((str(wl.get("fid") or ""), str(wl.get("lk") or "")), []).append(wl)

    def _pick_best_lot(
        cands: list[dict],
        used_ids: set[int],
        cov_lks: list[str],
        amt_d: Decimal,
        fid_s: str,
        *,
        allow_free_fallback: bool,
    ) -> dict | None:
        cov_key = canonical_db_lot_key("+".join(sorted(str(x) for x in cov_lks if x)))
        cov_match = _norm_lot_match_key(cov_key)
        cov_raw_key = "+".join(sorted(str(x) for x in cov_lks if x))
        cov_wnames = {
            _norm_winner_key_for_reconcile(wl.get("wn"))
            for wl in wl_by_flk.get((fid_s, cov_raw_key), ())
            if wl.get("wn")
        }
        tol = max(Decimal("1.0"), amt_d * Decimal("0.01"))
        avail = [lt for lt in cands if id(lt) not in used_ids]
        if not avail:
            return None

        # Priority 1: exact canonical or stripped (sub:/lot:/seg:) lot_key match
        for lt in avail:
            lt_lk = str(lt.get("lot_key") or "").strip()
            lt_ck = canonical_db_lot_key(lt_lk or "1")
            if lt_ck == cov_key or lt_lk == cov_key or lt_lk.endswith(f":{cov_key}"):
                return lt
            if cov_match and _norm_lot_match_key(lt_lk) == cov_match:
                return lt

        # Priority 2: exact orig_aw OR orig_win_sum within tol of amt_d
        for lt in avail:
            o_aw, o_wsum, _ = orig_meta.get(id(lt), (Decimal(0), Decimal(0), set()))
            if (o_aw > 0 and abs(o_aw - amt_d) <= tol) or (o_wsum > 0 and abs(o_wsum - amt_d) <= tol):
                return lt

        # Priority 3: winner-name overlap with active_winner_lines for (fid_s, cov)
        if cov_wnames:
            best_lt: dict | None = None
            best_ov = 0
            for lt in avail:
                _, _, o_wnames = orig_meta.get(id(lt), (Decimal(0), Decimal(0), set()))
                ov = len(cov_wnames & o_wnames)
                if ov > best_ov:
                    best_ov = ov
                    best_lt = lt
            if best_lt is not None:
                return best_lt

        # Priority 4: free lot whose orig_win_sum == 0 or <= amt_d * 1.01 + 1.0
        if allow_free_fallback:
            for lt in avail:
                _, o_wsum, _ = orig_meta.get(id(lt), (Decimal(0), Decimal(0), set()))
                if o_wsum <= 0 or o_wsum <= amt_d * Decimal("1.01") + Decimal("1.0"):
                    return lt
        return None

    # 3. Reconcile lot award_amount entries strictly from reduced.award_cover.
    cover_items = list(reduced.award_cover)
    used_lt_ids: set[int] = set()
    assigned_local: dict[int, tuple[list[str], Decimal, str]] = {}
    if len(deduped) == len(cover_items):
        reconciled = True
        staged: list[tuple[dict, list[str], Decimal, str, dict]] = []
        for cov_lks, amt_s, fid_s in cover_items:
            amt_d = cny_dec_fn({"value": amt_s, "currency": "CNY"})
            if amt_d is None or amt_d <= 0:
                reconciled = False
                break
            target = _pick_best_lot(deduped, used_lt_ids, cov_lks, amt_d, str(fid_s), allow_free_fallback=False)
            if target is None:
                reconciled = False
                break
            m_obj = money_from_cover_fn([(cov_lks, amt_s, fid_s)], amt_d, ("contract.amount", "award_amount"))
            if m_obj is None:
                reconciled = False
                break
            used_lt_ids.add(id(target))
            staged.append((target, cov_lks, amt_d, str(fid_s), m_obj))
        if reconciled:
            for lt in deduped:
                if id(lt) not in used_lt_ids:
                    lt.pop("award_amount", None)
            for target, cov_lks, amt_d, fid_s, m_obj in staged:
                target["award_amount"] = m_obj
                assigned_local[id(target)] = (cov_lks, amt_d, fid_s)
            if out_assigned_covers is not None:
                out_assigned_covers.update(assigned_local)
            return deduped

    # Fallback: rebuild minimal lot award_amount map strictly from cover so sum(lots[].award_amount) == led_a.
    used_lt_ids = set()
    for lt in deduped:
        lt.pop("award_amount", None)
    unmatched_covers: list[tuple[list[str], str, str]] = []
    for cov_lks, amt_s, fid_s in cover_items:
        amt_d = cny_dec_fn({"value": amt_s, "currency": "CNY"})
        if amt_d is None or amt_d <= 0:
            continue
        m_obj = money_from_cover_fn([(cov_lks, amt_s, fid_s)], amt_d, ("contract.amount", "award_amount"))
        if m_obj is None:
            continue
        target = _pick_best_lot(deduped, used_lt_ids, cov_lks, amt_d, str(fid_s), allow_free_fallback=False)
        if target is not None:
            target["award_amount"] = m_obj
            used_lt_ids.add(id(target))
            assigned_local[id(target)] = (cov_lks, amt_d, str(fid_s))
        else:
            unmatched_covers.append((cov_lks, amt_s, fid_s))
    for cov_lks, amt_s, fid_s in unmatched_covers:
        amt_d = cny_dec_fn({"value": amt_s, "currency": "CNY"})
        if amt_d is None or amt_d <= 0:
            continue
        m_obj = money_from_cover_fn([(cov_lks, amt_s, fid_s)], amt_d, ("contract.amount", "award_amount"))
        if m_obj is None:
            continue
        target = _pick_best_lot(deduped, used_lt_ids, cov_lks, amt_d, str(fid_s), allow_free_fallback=True)
        if target is not None:
            target["award_amount"] = m_obj
            used_lt_ids.add(id(target))
            assigned_local[id(target)] = (cov_lks, amt_d, str(fid_s))
        else:
            cov_key = canonical_db_lot_key("+".join(sorted(str(x) for x in cov_lks if x)))
            src_mem = by_id.get(str(fid_s)) or {}
            t_obj = src_mem.get("title") if isinstance(src_mem.get("title"), dict) else None
            eff_lk = cov_key or str(len(deduped) + 1)
            new_lot: dict = {
                "id": _deterministic_lot_id(f"cover:{fid_s}:{eff_lk}"),
                "lot_key": eff_lk,
                "status": "contracted" if src_mem.get("notice_type") == "contract" else "awarded",
                "award_amount": m_obj,
            }
            if t_obj is not None:
                new_lot["name"] = t_obj
            deduped.append(new_lot)
            used_lt_ids.add(id(new_lot))
            assigned_local[id(new_lot)] = (cov_lks, amt_d, str(fid_s))
    if out_assigned_covers is not None:
        out_assigned_covers.update(assigned_local)
    return deduped


def _reconcile_lot_winner_prices(
    merged_lots: list[dict],
    reduced,
    cny_dec_fn,
    *,
    assigned_cover_by_lt_id: dict[int, tuple[list[str], Decimal, str]] | None = None,
) -> None:
    """Ensure sum(lot.winners[].price) <= lot.award_amount * 1.01 + 1.0 without fabricating splits."""
    if not merged_lots:
        return
    wl_by_flk: dict[tuple[str, str], list[dict]] = {}
    for wl in (getattr(reduced, "active_winner_lines", None) or ()):
        if isinstance(wl, dict):
            wl_by_flk.setdefault((str(wl.get("fid") or ""), str(wl.get("lk") or "")), []).append(wl)

    for lt in merged_lots:
        if not isinstance(lt, dict):
            continue
        aw = lt.get("award_amount")
        wins = lt.get("winners")
        if not isinstance(aw, dict) or aw.get("currency", "CNY") != "CNY" or not isinstance(wins, list) or not wins:
            continue
        aw_val = cny_dec_fn(aw)
        if aw_val is None or aw_val <= 0:
            continue
        lim = aw_val * Decimal("1.01") + Decimal("1.0")
        w_sum, w_cnt, _ = _lot_winner_price_stats(lt, cny_dec_fn)
        if w_cnt == 0 or w_sum <= lim:
            continue

        # 1. Align with active_winner_lines if this lot has an assigned cover entry.
        cov_entry = (assigned_cover_by_lt_id or {}).get(id(lt))
        if cov_entry is not None:
            cov_lks, _amt_d, fid_s = cov_entry
            cov_raw_key = "+".join(sorted(str(x) for x in cov_lks if x))
            matched_wls = wl_by_flk.get((str(fid_s), cov_raw_key), ())
            if matched_wls:
                share_by_name: dict[str, str] = {}
                wl_sum = Decimal(0)
                for wl in matched_wls:
                    nk = _norm_winner_key_for_reconcile(wl.get("wn"))
                    pr_s = wl.get("pr")
                    if nk and pr_s is not None:
                        share_by_name[nk] = str(pr_s)
                        pr_d = cny_dec_fn({"value": str(pr_s), "currency": "CNY"})
                        if pr_d is not None and pr_d > 0:
                            wl_sum += pr_d
                if share_by_name and wl_sum >= aw_val * Decimal("0.99"):
                    kept: list[dict] = []
                    for w in wins:
                        if not isinstance(w, dict):
                            continue
                        bidder = w.get("bidder") if isinstance(w.get("bidder"), dict) else {}
                        nk = _norm_winner_key_for_reconcile(bidder.get("name_raw") or w.get("name_raw"))
                        if nk in share_by_name:
                            nw = dict(w)
                            base_pr = nw.get("price") if isinstance(nw.get("price"), dict) else aw
                            nw["price"] = {
                                "value": share_by_name[nk],
                                "currency": "CNY",
                                **({"prov": base_pr["prov"]} if isinstance(base_pr.get("prov"), dict) else {}),
                            }
                            kept.append(nw)
                    if kept:
                        lt["winners"] = kept
                        wins = kept

        w_sum, w_cnt, _ = _lot_winner_price_stats(lt, cny_dec_fn)
        if w_cnt == 0 or w_sum <= lim:
            continue

        # 2. Deduplicate winners by normalized bidder name (prefer <= lim, else smallest positive price).
        best_by_nm: dict[str, tuple[tuple[int, Decimal], dict]] = {}
        order_keys: list[str] = []
        for idx_w, w in enumerate(wins):
            if not isinstance(w, dict):
                continue
            bidder = w.get("bidder") if isinstance(w.get("bidder"), dict) else {}
            nk = _norm_winner_key_for_reconcile(bidder.get("name_raw") or w.get("name_raw")) or f"__idx_{idx_w}"
            pr = w.get("price")
            pv = cny_dec_fn(pr) if (isinstance(pr, dict) and pr.get("currency", "CNY") == "CNY") else None
            score = (0 if (pv is not None and 0 < pv <= lim) else (1 if (pv is not None and pv > 0) else 2), pv if (pv is not None and pv > 0) else Decimal("1e30"))
            prev = best_by_nm.get(nk)
            if prev is None:
                order_keys.append(nk)
                best_by_nm[nk] = (score, w)
            elif score < prev[0]:
                best_by_nm[nk] = (score, w)
        dedup_wins = [best_by_nm[k][1] for k in order_keys]
        lt["winners"] = dedup_wins
        wins = dedup_wins

        w_sum, w_cnt, _ = _lot_winner_price_stats(lt, cny_dec_fn)
        if w_cnt == 0 or w_sum <= lim:
            continue

        # 3. Single winner -> align price to lot.award_amount; multi-winner -> strip conflicting per-winner prices.
        if len(wins) == 1 and isinstance(wins[0], dict):
            nw0 = dict(wins[0])
            nw0["price"] = dict(aw)
            lt["winners"] = [nw0]
        else:
            cleaned_wins: list[dict] = []
            for w in wins:
                if not isinstance(w, dict):
                    continue
                nw = dict(w)
                nw.pop("price", None)
                nw.pop("price_kind", None)
                nw.pop("price_kind_prov", None)
                cleaned_wins.append(nw)
            lt["winners"] = cleaned_wins


_SINGLE_LOT_TITLE_TAG_CORE = (
    r"(?:"
    r"\s*[（(\[【]\s*(?:第?\s*[一二三四五六七八九十0-9]+\s*(?:采购包|标段|标包|分包|包件|标项|包)|"
    r"(?:采购包|标段|标包|分包|包件|标项|包)\s*[0-9A-Za-z一二三四五六七八九十]+)\s*[）)\]】]"
    r"|\s*[-—_]\s*(?:第?\s*[一二三四五六七八九十0-9]+\s*(?:采购包|标段|标包|分包|包件|标项|包)|"
    r"(?:采购包|标段|标包|分包|包件|标项|包)\s*[0-9A-Za-z一二三四五六七八九十]+)"
    r")"
)
_SINGLE_LOT_TITLE_STRIP_RE = re.compile(
    rf"{_SINGLE_LOT_TITLE_TAG_CORE}"
    r"(?=(?:的)?(?:(?:公开|邀请)?(?:招标|采购|竞争性磋商|竞争性谈判|询价|单一来源|中标候选人|成交候选人|候选人|中标结果|成交结果|中标|成交|结果|更正|变更|澄清|合同)(?:公告|公示|通知|信息)?)?$)"
)


def _strip_single_lot_title_tag(title: str) -> str:
    """Strip single-lot tag from a multi-lot project title without corrupting notice-type suffix."""
    cleaned = _SINGLE_LOT_TITLE_STRIP_RE.sub("", title.strip()).strip()
    return cleaned if len(cleaned) >= 4 else title


def _emit(conn, name, notice, project_id, rights_tags, **extra):
    name = f"tendering.{name}.v1"
    data = {"project_id": project_id, "notice_id": notice["id"], "fact_version": notice["version"],
            "rights_tags": rights_tags, **extra}
    payloads.validator(name, {}).validate(data)
    writer.append(conn, outbox.Event(type=name, subject=notice["id"], partition_key=project_id or notice["id"], data=data))


def _normalize_buyer_key_name(name: str) -> str:
    """Normalize buyer name with unified halfwidth parentheses within one source namespace."""
    cleaned = _canon.clean_org_name(name)
    if not cleaned:
        cleaned = re.sub(r"\s+", " ", _canon.to_halfwidth_ascii(name).strip())
    return cleaned


def _legacy_buyer_key(buyer_key: str) -> str | None:
    if buyer_key.startswith("name:") and ("(" in buyer_key or ")" in buyer_key):
        return buyer_key.replace("(", "（").replace(")", "）")
    return None


def _effective_buyer_opt(notice: dict) -> dict | None:
    """Return buyer OrgRef, falling back to project_owner when buyer is missing or junk."""
    for field_k in ("buyer", "project_owner"):
        org = notice.get(field_k)
        if not isinstance(org, dict) or not org.get("prov"):
            continue
        raw_nm = str(org.get("name_raw") or "").strip()
        if raw_nm and not _canon.is_junk_org(raw_nm) and not _canon.is_bare_generic_org_suffix(raw_nm):
            return org
    return None


def _effective_buyer(notice: dict) -> dict:
    return _effective_buyer_opt(notice) or {}


def _lot_codes_compatible(notice_code: str, lot_code: str) -> bool:
    if not lot_code or is_junk_project_code(lot_code) or lot_code == notice_code:
        return True
    n_norm, n_base, _, _ = normalize_project_code(notice_code)
    l_norm, l_base, _, _ = normalize_project_code(lot_code)
    if not n_norm or not l_norm:
        return False
    if l_norm == n_norm:
        return True
    if n_base and l_base and l_base == n_base:
        return True
    return l_norm.startswith(n_norm + "-") or l_norm.startswith(n_norm + "/") or l_norm.startswith(n_norm + "_")


def _notice_code_for_identity(notice: dict) -> tuple[str | None, str | None]:
    """Extract primary valid project_code or error status for strict Tier-1 identity."""
    code = notice.get("project_code", {})
    if not code.get("value", "").strip() or not code.get("prov"):
        return None, "pending_project_code"
    code_value = code["value"].strip()  # Keep exact case & hyphens for Tier 1 exact identity
    if is_junk_project_code(code_value) or len(code_value.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
        return None, "pending_project_code"
    if any(
        not _lot_codes_compatible(code_value, (lot.get("project_code", {}).get("value") or "").strip())
        for lot in notice.get("lots", [])
        if isinstance(lot, dict)
    ):
        return None, "pending_conflicting_code"
    return code_value, None


def _identity(revision, notice, *, buyer_uscc_override: str | None = None):
    namespace = NAMESPACES.get(revision.source_id)
    buyer = _effective_buyer(notice)
    if namespace is None:
        return None, "pending_namespace"
    if notice["notice_type"] not in PROJECT_ELIGIBLE_NOTICE_TYPES:
        return None, "pending_notice_type"
    code_value, code_err = _notice_code_for_identity(notice)
    if code_err is not None:
        return None, code_err
    if not buyer.get("name_raw", "").strip() or not buyer.get("prov"):
        return None, "pending_buyer"
    buyer_name = buyer["name_raw"].strip()
    effective_uscc = (buyer.get("uscc") or buyer_uscc_override or "").strip()
    if not effective_uscc and len(buyer_name.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
        return None, "pending_buyer"
    buyer_key = "uscc:" + effective_uscc if effective_uscc else "name:" + _normalize_buyer_key_name(buyer_name)
    scope = classify_project_scope(((notice.get("title") or {}).get("value") or ""))
    scoped_code = code_value if scope == "main" else f"{code_value}|scope:{scope}"
    return (namespace, buyer_key, scoped_code), "confirmed"


def _candidate_buyer_keys(buyer: object, primary_buyer_key: str) -> list[str]:
    out: list[str] = [primary_buyer_key]
    if not isinstance(buyer, dict):
        return out
    name_raw = (buyer.get("name_raw") or "").strip()
    if not name_raw:
        return out
    for cand_name in (_normalize_buyer_key_name(name_raw), normalize_buyer_equiv_name(name_raw) or ""):
        if not cand_name:
            continue
        nk = "name:" + cand_name
        if nk not in out:
            out.append(nk)
        if legacy := _legacy_buyer_key(nk):
            if legacy not in out:
                out.append(legacy)
    if legacy_p := _legacy_buyer_key(primary_buyer_key):
        if legacy_p not in out:
            out.append(legacy_p)
    return out


_BENIGN_ABSENT_PROJECT_CODES = frozenset({"", "无", "暂无", "无编号", "暂无编号", "未编号"})


_NON_REVIVABLE_PROJECT_RETRACTION_REASONS = frozenset({"project_consolidated", "orphan_project_retracted"})


def _resolve_active_consolidated_project_id(conn, project_id: str | None) -> str | None:
    """Follow consolidated project retractions to the surviving pp_ without reviving swallowed projects."""
    cur_pid = project_id
    seen: set[str] = set()
    for _ in range(4):
        if not isinstance(cur_pid, str) or not cur_pid or cur_pid in seen:
            return None
        seen.add(cur_pid)
        ret_row = conn.execute(
            text("""
                SELECT fr.reason_code
                FROM dom_facts f
                JOIN dom_fact_retractions fr
                  ON fr.fact_id = f.id AND fr.fact_version >= f.current_version
                WHERE f.id = :p
            """),
            {"p": cur_pid},
        ).first()
        if ret_row is None:
            return cur_pid
        if ret_row[0] not in _NON_REVIVABLE_PROJECT_RETRACTION_REASONS:
            return cur_pid
        successor = conn.execute(
            text("""
                SELECT project_id
                FROM dom_notice_link_resolutions
                WHERE status = 'confirmed'
                  AND project_id IS NOT NULL
                  AND reason->>'from_project_id' = :p
                ORDER BY recorded_at DESC
                LIMIT 1
            """),
            {"p": cur_pid},
        ).scalar_one_or_none()
        if not successor:
            successor = conn.execute(
                text("""
                    SELECT cur.project_id
                    FROM dom_project_dependencies d
                    JOIN dom_facts pf ON pf.id = d.project_id AND pf.current_version = d.project_version
                    JOIN dom_proc_notices_current cur ON cur.fact_id = d.notice_id
                    WHERE d.project_id = :p
                      AND cur.project_id IS NOT NULL
                      AND cur.project_id <> :p
                    ORDER BY cur.fact_id ASC
                    LIMIT 1
                """),
                {"p": cur_pid},
            ).scalar_one_or_none()
        if not successor:
            return None
        cur_pid = str(successor)
    return None


def _active_project_dependency_members(conn, project_id: str, project_version: int, *, is_retracted: bool) -> list[dict]:
    """Load current active member notices for a project, unioning dependencies and linked current notices."""
    if is_retracted:
        return []
    return list(
        conn.execute(
            text("""
                SELECT v.content
                FROM (
                    SELECT d.notice_id AS fact_id, d.notice_version AS fact_version
                    FROM dom_project_dependencies d
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = d.notice_id
                    WHERE d.project_id = :p
                      AND d.project_version = :v
                      AND (cur.fact_id IS NULL OR cur.project_id = :p)
                    UNION
                    SELECT cur.fact_id, cur.current_version AS fact_version
                    FROM dom_proc_notices_current cur
                    WHERE cur.project_id = :p
                ) members
                JOIN dom_facts mf ON mf.id = members.fact_id
                JOIN dom_fact_versions v ON v.fact_id = members.fact_id AND v.version = members.fact_version
                WHERE NOT EXISTS (
                    SELECT 1 FROM dom_fact_retractions fr
                    WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                )
            """),
            {"p": project_id, "v": project_version},
        ).scalars().all()
    )


def _lookup_project_keys(conn, namespace: str, cand_bks: list[str], code: str) -> list:
    return conn.execute(
        text("""
            SELECT buyer_key, project_id, 0 AS src_prio
            FROM dom_project_key_aliases
            WHERE namespace = :n AND buyer_key = ANY(:bks) AND project_code = :c
            UNION ALL
            SELECT buyer_key, project_id, 1 AS src_prio
            FROM dom_project_keys
            WHERE namespace = :n AND buyer_key = ANY(:bks) AND project_code = :c
        """),
        {"n": namespace, "bks": cand_bks, "c": code},
    ).all()


def _record_project_key_alias(conn, namespace: str, buyer_key: str, code: str, project_id: str) -> None:
    conn.execute(
        text("""
            INSERT INTO dom_project_key_aliases (namespace, buyer_key, project_code, project_id, rule_version)
            VALUES (:n, :b, :c, :p, :r)
            ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
        """),
        {"n": namespace, "b": buyer_key, "c": code, "p": project_id, "r": RULE},
    )


def _title_fallback_identity(
    revision,
    notice: dict,
    *,
    buyer_uscc_override: str | None = None,
    allow_explicit_code: bool = False,
) -> tuple[tuple[str, str, str] | None, str | None]:
    """Build deterministic single-source (namespace, buyer_key, title:<scope>:<sha16>) identity for code-less notices."""
    namespace = NAMESPACES.get(revision.source_id)
    if namespace is None:
        return None, "pending_namespace"
    if notice.get("notice_type") not in PROJECT_ELIGIBLE_NOTICE_TYPES:
        return None, "pending_notice_type"
    if not allow_explicit_code:
        raw_pc = ((notice.get("project_code") or {}).get("value") or "").strip() if isinstance(notice.get("project_code"), dict) else ""
        if raw_pc and not is_junk_project_code(raw_pc):
            return None, "pending_project_code"
    buyer = _effective_buyer(notice)
    if not isinstance(buyer, dict) or not (buyer.get("name_raw") or "").strip() or not buyer.get("prov"):
        return None, "pending_buyer"
    buyer_name = buyer["name_raw"].strip()
    if _canon.is_junk_org(buyer_name) or not _canon.clean_org_name(buyer_name):
        return None, "pending_buyer"
    effective_uscc = (buyer.get("uscc") or buyer_uscc_override or "").strip()
    if not effective_uscc and len(buyer_name.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
        return None, "pending_buyer"
    title_val = ((notice.get("title") or {}).get("value") or "").strip()
    core_title = normalize_core_title(title_val)
    if len(core_title) < 8:
        return None, "pending_project_code"
    buyer_key = "uscc:" + effective_uscc if effective_uscc else "name:" + _normalize_buyer_key_name(buyer_name)
    scope = classify_project_scope(title_val)
    sub_tok = extract_subproject_or_lot_token(None, title_val)
    key_material = f"{core_title}|{sub_tok}" if sub_tok else core_title
    title_code = f"title:{scope}:{hashlib.sha256(key_material.encode('utf-8')).hexdigest()[:16]}"
    return (namespace, buyer_key, title_code), "confirmed"


def _find_pending_title_siblings(
    conn,
    source_id: str,
    notice: dict,
    *,
    title_id: tuple[str, str, str],
    cand_bks: list[str],
    inferred_uscc: str | None = None,
) -> list[dict]:
    """Find unlinked same-namespace code-less siblings sharing (namespace, cand_bks, title:<scope>:<sha16>)."""
    ns_t, _, t_code = title_id
    ns_sids = sorted({sid for sid, ns in NAMESPACES.items() if ns == ns_t} | {source_id})
    cand_rows = conn.execute(
        text("""
            SELECT v.content
            FROM dom_facts f
            JOIN dom_fact_versions v
              ON v.fact_id = f.id AND v.version = f.current_version
            WHERE f.info_domain = 'INF-PROC'
              AND f.object_type = 'tendering.notice'
              AND f.source_id = ANY(:sids)
              AND f.id <> :fid
              AND EXISTS (
                  SELECT 1 FROM dom_notice_links nl0
                  WHERE nl0.notice_id = f.id
                    AND nl0.notice_version = f.current_version
                    AND nl0.status = 'pending_project_code'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_notice_links nl
                  WHERE nl.notice_id = f.id
                    AND nl.status = 'confirmed'
                    AND nl.project_id IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_notice_link_resolutions nlr
                  WHERE nlr.notice_id = f.id
                    AND nlr.status = 'confirmed'
                    AND nlr.project_id IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
              )
            ORDER BY v.recorded_at DESC
            LIMIT 200
        """),
        {"sids": ns_sids, "fid": notice["id"]},
    ).scalars().all()
    if not cand_rows:
        return []

    cand_bk_set = set(cand_bks)
    notice_cls = notice.get("classification")
    notice_tags = sorted(notice.get("rights_tags") or ())
    notice_buyer = notice.get("buyer") if isinstance(notice.get("buyer"), dict) else {}
    notice_uscc = (notice_buyer.get("uscc") or inferred_uscc or "").strip()
    notice_dt = _member_order_dt(notice)

    out: list[dict] = []
    for sib in cand_rows:
        if not isinstance(sib, dict):
            continue
        if sib.get("classification") != notice_cls or sorted(sib.get("rights_tags") or ()) != notice_tags:
            continue
        sib_buyer = sib.get("buyer") if isinstance(sib.get("buyer"), dict) else {}
        sib_uscc = (sib_buyer.get("uscc") or "").strip()
        if not sib_uscc:
            sib_reg = effective_region_code(sib)
            sib_ppref = sib_reg[:2] if sib_reg and len(sib_reg) >= 2 and sib_reg != "000000" else ""
            sib_uscc = resolve_buyer_uscc(
                conn,
                norm_name=normalize_buyer_equiv_name(sib_buyer.get("name_raw")),
                province_prefix=sib_ppref,
            ) or ""
        if notice_uscc and sib_uscc and notice_uscc != sib_uscc:
            continue
        sib_src = ((sib.get("source_id") if isinstance(sib.get("source_id"), str) else None) or source_id)
        sib_id, sib_err = _title_fallback_identity(
            SimpleNamespace(source_id=sib_src),
            sib,
            buyer_uscc_override=sib_uscc or None,
        )
        if sib_id is None or sib_err != "confirmed":
            continue
        s_ns, s_bk, s_code = sib_id
        if s_ns != ns_t or s_code != t_code:
            continue
        sib_cand_bks = _candidate_buyer_keys(sib_buyer, s_bk)
        if not (cand_bk_set & set(sib_cand_bks)):
            continue
        sib_dt = _member_order_dt(sib)
        if notice_dt is not None and sib_dt is not None:
            if abs((notice_dt - sib_dt).total_seconds()) / 86400.0 > 180.0:
                continue
        out.append(sib)
    return out


def _find_pending_buyer_siblings(
    conn,
    source_id: str,
    notice: dict,
    *,
    namespace: str,
    anchor_project: dict,
    inferred_uscc: str | None = None,
) -> list[dict]:
    """Find unlinked same-namespace pending_buyer siblings matching this confirmed notice's project."""
    ns_sids = sorted({sid for sid, ns in NAMESPACES.items() if ns == namespace} | {source_id})
    use_ck = bool(
        notice.get("classification") == "public"
        and sorted(notice.get("rights_tags") or ()) == [f"public:{source_id}"]
    )
    title_val = ((notice.get("title") or {}).get("value") or "").strip()
    notice_scope = classify_project_scope(title_val)
    core_title = normalize_core_title(title_val)
    raw_code = ((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip()
    code_norm, code_base_norm, _, is_he = normalize_project_code(raw_code)

    cand_rows: list[dict] = []
    if use_ck:
        cand_map: dict[str, dict] = {}
        probe_sqls: list[tuple[str, dict]] = []
        base_filter = """
            JOIN dom_facts f ON f.id = k.fact_id
            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
            WHERE k.source_id = ANY(:sids)
              AND k.fact_id <> :fid
              AND k.scope = :scope
              AND EXISTS (
                  SELECT 1 FROM dom_notice_links nl0
                  WHERE nl0.notice_id = f.id
                    AND nl0.notice_version = f.current_version
                    AND nl0.status = 'pending_buyer'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_notice_links nl
                  WHERE nl.notice_id = f.id AND nl.status = 'confirmed' AND nl.project_id IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_notice_link_resolutions nlr
                  WHERE nlr.notice_id = f.id AND nlr.status = 'confirmed' AND nlr.project_id IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
              )
        """
        if is_he and code_norm:
            probe_sqls.append((
                f"SELECT v.content FROM dom_notice_canonical_keys k {base_filter} AND k.code_norm = :cn LIMIT 64",
                {"sids": ns_sids, "fid": notice["id"], "scope": notice_scope, "cn": code_norm},
            ))
        if is_he and code_base_norm and len(code_base_norm) >= 8:
            probe_sqls.append((
                f"SELECT v.content FROM dom_notice_canonical_keys k {base_filter} AND (k.code_norm = :cb OR k.code_base_norm = :cb) LIMIT 64",
                {"sids": ns_sids, "fid": notice["id"], "scope": notice_scope, "cb": code_base_norm},
            ))
        if len(core_title) >= 12:
            probe_sqls.append((
                f"SELECT v.content FROM dom_notice_canonical_keys k {base_filter} AND k.core_title_norm = :ct LIMIT 64",
                {"sids": ns_sids, "fid": notice["id"], "scope": notice_scope, "ct": core_title},
            ))
        probe_sqls.append((
            f"""
            SELECT v.content
            FROM dom_project_cluster_members m1
            JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
            JOIN dom_notice_canonical_keys k ON k.fact_id = m2.fact_id
            {base_filter}
              AND m1.fact_id = :fid
              AND m2.source_id = ANY(:sids)
            LIMIT 32
            """,
            {"sids": ns_sids, "fid": notice["id"], "scope": notice_scope},
        ))
        for sql_q, params_q in probe_sqls:
            for sib in conn.execute(text(sql_q), params_q).scalars().all():
                if isinstance(sib, dict) and isinstance(sib.get("id"), str) and sib["id"] not in cand_map:
                    cand_map[sib["id"]] = sib
        cand_rows = list(cand_map.values())

    if not use_ck:
        cand_rows = list(
            conn.execute(
                text("""
                    SELECT v.content
                    FROM dom_facts f
                    JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.source_id = ANY(:sids)
                      AND f.id <> :fid
                      AND EXISTS (
                          SELECT 1 FROM dom_notice_links nl0
                          WHERE nl0.notice_id = f.id
                            AND nl0.notice_version = f.current_version
                            AND nl0.status = 'pending_buyer'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_notice_links nl
                          WHERE nl.notice_id = f.id AND nl.status = 'confirmed' AND nl.project_id IS NOT NULL
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_notice_link_resolutions nlr
                          WHERE nlr.notice_id = f.id AND nlr.status = 'confirmed' AND nlr.project_id IS NOT NULL
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                    ORDER BY v.recorded_at DESC
                    LIMIT 200
                """),
                {"sids": ns_sids, "fid": notice["id"]},
            ).scalars().all()
        )
    if not cand_rows:
        return []

    same_cluster_fids: set[str] = set()
    if use_ck:
        same_cluster_fids = set(
            conn.execute(
                text("""
                    SELECT m2.fact_id
                    FROM dom_project_cluster_members m1
                    JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
                    WHERE m1.fact_id = :fid AND m2.fact_id <> :fid AND m2.source_id = ANY(:sids)
                    LIMIT 32
                """),
                {"fid": notice["id"], "sids": ns_sids},
            ).scalars().all()
        )

    notice_cls = notice.get("classification")
    notice_tags = sorted(notice.get("rights_tags") or ())
    notice_buyer = _effective_buyer(notice)
    notice_uscc = (notice_buyer.get("uscc") or inferred_uscc or "").strip()

    out: list[dict] = []
    for sib in cand_rows:
        if not isinstance(sib, dict):
            continue
        if sib.get("notice_type") not in PROJECT_ELIGIBLE_NOTICE_TYPES:
            continue
        if sib.get("classification") != notice_cls or sorted(sib.get("rights_tags") or ()) != notice_tags:
            continue
        _, sib_code_err = _notice_code_for_identity(sib)
        if sib_code_err == "pending_conflicting_code":
            continue
        sib_buyer = _effective_buyer(sib)
        sib_uscc = (sib_buyer.get("uscc") or "").strip()
        if notice_uscc and sib_uscc and notice_uscc != sib_uscc:
            continue
        sib_title = ((sib.get("title") or {}).get("value") or "").strip()
        sib_core = normalize_core_title(sib_title)
        sib_raw_code = ((sib.get("project_code") or {}).get("value") or (sib.get("notice_code") or {}).get("value") or "").strip()
        s_cn, s_cb, s_sub, s_he = normalize_project_code(sib_raw_code)
        s_lot_sub = s_sub or extract_subproject_or_lot_token(s_cn, sib_title)

        in_cluster = sib.get("id") in same_cluster_fids
        exact_he = bool(is_he and s_he and code_norm and s_cn == code_norm)
        t_dice = dice_3gram(core_title, sib_core) if (core_title and sib_core) else 0.0
        t_contained = bool(core_title and sib_core and min(len(core_title), len(sib_core)) >= 10 and (core_title in sib_core or sib_core in core_title))
        base_he = bool(
            is_he
            and s_he
            and code_base_norm
            and s_cb
            and len(code_base_norm) >= 8
            and code_base_norm == s_cb
            and (code_norm == code_base_norm or s_cn == s_cb)
            and (t_dice >= 0.55 or t_contained or in_cluster)
        )
        long_title_match = bool(
            len(core_title) >= 12
            and sib_core == core_title
            and not (is_he and s_he and code_norm != s_cn and code_base_norm != s_cb)
        )
        if not (exact_he or base_he or in_cluster or long_title_match):
            continue
        max_days = 365.0 if (exact_he or base_he or in_cluster) else 180.0
        if not _is_project_compatible_for_stitch(
            anchor_project,
            sib,
            notice_scope=notice_scope,
            notice_sub=s_lot_sub,
            max_days=max_days,
        ):
            continue
        out.append(sib)
    return out


def _confirm_reverse_linked_siblings(
    conn,
    siblings: list[dict],
    *,
    source_id: str,
    identity: tuple[str, str, str] | None,
    project_id: str,
    active_project: dict | None,
    eff_rule: str,
    fallback_rule: str,
) -> None:
    if not active_project or not siblings:
        return
    sib_fids: list[str] = []
    for sib in siblings:
        if isinstance(sib.get("id"), str):
            sib_fids.append(sib["id"])
        sib_reason = {
            "rule": eff_rule,
            "source_id": source_id,
            "identity": identity,
            "project_code": sib.get("project_code"),
            "buyer": sib.get("buyer"),
            "project_version": active_project["version"],
            "lots": "unconfirmed: no cross-notice lot evidence",
            "fallback_rule": fallback_rule,
        }
        ins_res = conn.execute(
            text("""
                INSERT INTO dom_notice_link_resolutions
                    (notice_id, notice_version, rule_version, project_id, status, reason)
                VALUES (:n, :v, :r, :p, 'confirmed', CAST(:reason AS jsonb))
                ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
            """),
            {
                "n": sib["id"],
                "v": int(sib["version"]),
                "r": eff_rule,
                "p": project_id,
                "reason": json.dumps(sib_reason, ensure_ascii=False),
            },
        )
        if ins_res.rowcount == 0:
            # 审计 P1-1 修复：若该版本已在相同 eff_rule 下写入过 pending_buyer (project_id IS NULL)，
            # 由于 dom_notice_link_resolutions 不可变触发器阻止 UPDATE，使用 `#reverse` 规则版本落盘确认并补发事件。
            already_confirmed = conn.execute(
                text("""
                    SELECT 1 FROM dom_notice_link_resolutions
                    WHERE notice_id = :n AND notice_version = :v
                      AND status = 'confirmed' AND project_id IS NOT NULL
                """),
                {"n": sib["id"], "v": int(sib["version"])},
            ).first() is not None
            if not already_confirmed:
                ins_res = conn.execute(
                    text("""
                        INSERT INTO dom_notice_link_resolutions
                            (notice_id, notice_version, rule_version, project_id, status, reason)
                        VALUES (:n, :v, :r, :p, 'confirmed', CAST(:reason AS jsonb))
                        ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
                    """),
                    {
                        "n": sib["id"],
                        "v": int(sib["version"]),
                        "r": f"{eff_rule}#reverse",
                        "p": project_id,
                        "reason": json.dumps({**sib_reason, "rule": f"{eff_rule}#reverse"}, ensure_ascii=False),
                    },
                )
        if ins_res.rowcount > 0:
            _emit(
                conn,
                "project.linked",
                sib,
                project_id,
                active_project["rights_tags"],
                method="attribute_match" if "title" in fallback_rule else "project_code",
                confidence=0.90 if "title" in fallback_rule else 0.95,
                status="confirmed",
            )
            if sib.get("notice_type") == "award":
                _emit(
                    conn,
                    "result.published",
                    sib,
                    project_id,
                    active_project["rights_tags"],
                    stage="award",
                    lot_ids=[],
                )
    if sib_fids:
        conn.execute(
            text("""
                UPDATE dom_notice_canonical_keys
                SET project_id = :pid, updated_at = now()
                WHERE fact_id = ANY(:fids) AND project_id IS NULL
            """),
            {"pid": project_id, "fids": sib_fids},
        )


def lock_identities(conn, *revisions):
    keys = set()
    for revision in revisions:
        for fact in revision.facts:
            buyer = _effective_buyer(fact)
            reg = effective_region_code(fact)
            ppref = reg[:2] if reg and len(reg) >= 2 and reg != "000000" else ""
            inferred_uscc = None
            if not (buyer.get("uscc") or "").strip():
                inferred_uscc = resolve_buyer_uscc(
                    conn, norm_name=normalize_buyer_equiv_name(buyer.get("name_raw")), province_prefix=ppref
                )
            identity, _ = _identity(revision, fact, buyer_uscc_override=inferred_uscc)
            if identity:
                namespace, buyer_key, code = identity
                keys.add(json.dumps(identity, ensure_ascii=False))
                for alt_bk in _candidate_buyer_keys(buyer, buyer_key):
                    keys.add(json.dumps((namespace, alt_bk, code), ensure_ascii=False))
            title_id, _ = _title_fallback_identity(
                revision, fact, buyer_uscc_override=inferred_uscc, allow_explicit_code=(identity is not None)
            )
            if title_id:
                ns_t, bk_t, code_t = title_id
                keys.add(json.dumps(title_id, ensure_ascii=False))
                for alt_bk in _candidate_buyer_keys(buyer, bk_t):
                    keys.add(json.dumps((ns_t, alt_bk, code_t), ensure_ascii=False))
            raw_code_lk = ((fact.get("project_code") or {}).get("value") or (fact.get("notice_code") or {}).get("value") or "").strip()
            if raw_code_lk:
                code_norm_lk, _, _, is_he_lk = normalize_project_code(raw_code_lk)
                if is_he_lk and code_norm_lk and len(code_norm_lk) >= 8:
                    scope_lk = classify_project_scope(((fact.get("title") or {}).get("value") or "").strip())
                    keys.add(f"he:{scope_lk}:{code_norm_lk}")
    if keys:
        conn.execute(
            text("""
                SELECT pg_advisory_xact_lock(h)
                FROM (
                    SELECT DISTINCT hashtext('pp:' || k) AS h
                    FROM unnest(CAST(:ks AS text[])) AS k
                    ORDER BY h
                ) t
            """),
            {"ks": list(keys)},
        )


def _confirmed_prior_project_id(conn, notice_id: str) -> str | None:
    return conn.execute(text("""
        SELECT project_id FROM (
            SELECT project_id, 1 AS prio, notice_version AS seq, NULL::timestamptz AS recorded_at
            FROM dom_notice_links
            WHERE notice_id = :n AND status = 'confirmed' AND project_id IS NOT NULL
            UNION ALL
            SELECT project_id, 0 AS prio, notice_version AS seq, recorded_at
            FROM dom_notice_link_resolutions
            WHERE notice_id = :n AND status = 'confirmed' AND project_id IS NOT NULL
        ) t
        ORDER BY prio ASC, seq DESC, recorded_at DESC NULLS LAST
        LIMIT 1
    """), {"n": notice_id}).scalar_one_or_none()


def _has_confirmed_prior_link(conn, notice_id: str) -> bool:
    return _confirmed_prior_project_id(conn, notice_id) is not None


def _has_any_prior_link_row(conn, notice_id: str, version: int) -> bool:
    return bool(conn.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM dom_notice_links WHERE notice_id = :n AND notice_version < :v
            UNION ALL
            SELECT 1 FROM dom_notice_link_resolutions WHERE notice_id = :n AND notice_version < :v
        )
    """), {"n": notice_id, "v": version}).scalar_one())


_SENSITIVE_INHERIT_CATEGORIES = frozenset({
    "security_weak_current",
    "medical_consumables",
    "medical_equipment",
    "it_software",
})
_NAMED_SUBLOT_SUBJECT_RE = re.compile(
    r"([一-龥A-Za-z]{2,14})(?:标段|标包|分包|包件)(?![一-龥])"
)
_GENERIC_SUBLOT_LABELS = frozenset({
    "第", "本项目", "该", "本", "采购", "招标", "中标", "成交", "全部", "所有", "对应", "其他", "综合",
})


def _extract_named_sublot_subject(title: str) -> str | None:
    if not title:
        return None
    m = _NAMED_SUBLOT_SUBJECT_RE.search(title)
    if not m:
        return None
    subj = m.group(1).strip()
    if len(subj) < 2 or subj in _GENERIC_SUBLOT_LABELS:
        return None
    return subj


def _filtered_member_inherited_categories(
    mem: dict,
    proj_union_cats: list[str],
    donor_titles_by_cat: dict[str, list[str]],
) -> list[str]:
    if not proj_union_cats:
        return []
    m_title = ""
    if isinstance(mem.get("title"), dict):
        m_title = str(mem["title"].get("value") or "").strip()
    m_pcat = _member_norm_proc_cat(mem)
    m_subj = _extract_named_sublot_subject(m_title)
    candidates: list[str] = []
    for cat in proj_union_cats:
        if cat in _SENSITIVE_INHERIT_CATEGORIES and m_subj:
            donor_titles = donor_titles_by_cat.get(cat) or ()
            if donor_titles and all(m_subj not in dt for dt in donor_titles):
                continue
        candidates.append(cat)
    if not candidates:
        return []
    return _canon.filter_blocked_categories(candidates, m_title, procurement_category=m_pcat)


def _sync_notices_current_project(
    conn,
    project_id: str,
    project: dict,
    *,
    members: list[dict] | tuple[dict, ...] | None = None,
) -> None:
    notice_ids = list(project.get("notice_ids") or ())
    if not notice_ids:
        return
    from ..domain.notice_projection import collapsed_project_notice_count, extract_search_metadata_fields
    notice_cnt = collapsed_project_notice_count(members) if members else len(notice_ids)
    proj_union_cats: list[str] = []
    donor_titles_by_cat: dict[str, list[str]] = {}
    member_by_id: dict[str, dict] = {}
    if members:
        cat_set: set[str] = set()
        for mem in members:
            if not isinstance(mem, dict):
                continue
            mid = str(mem.get("id") or "")
            if mid:
                member_by_id[mid] = mem
            m_title = str((mem.get("title") or {}).get("value") or "").strip() if isinstance(mem.get("title"), dict) else ""
            for cat in extract_search_metadata_fields(mem).get("categories") or ():
                cat_set.add(cat)
                if m_title:
                    donor_titles_by_cat.setdefault(cat, []).append(m_title)
        proj_union_cats = sorted(cat_set)
    proj_region = resolve_cluster_finer_region(project, members or ())
    finer_proj_region = (
        proj_region
        if isinstance(proj_region, str)
        and len(proj_region) == 6
        and proj_region.isdigit()
        and not proj_region.endswith("0000")
        and proj_region not in ("000000", "100000")
        else None
    )
    conn.execute(
        text("""
            UPDATE dom_proc_notices_current
            SET project_id = :pid,
                project_stage = :stage,
                project_notice_count = :cnt,
                region_code = CASE
                    WHEN CAST(:preg AS text) IS NOT NULL
                         AND region_code IS NOT NULL
                         AND char_length(region_code) = 6
                         AND right(region_code, 4) = '0000'
                         AND region_code NOT IN ('000000', '100000')
                         AND left(region_code, 2) = left(CAST(:preg AS text), 2)
                    THEN CAST(:preg AS text)
                    ELSE region_code
                END
            WHERE fact_id = ANY(:ids)
        """),
        {"pid": project_id, "stage": project["stage"], "cnt": notice_cnt, "ids": notice_ids, "preg": finer_proj_region},
    )
    if proj_union_cats and member_by_id:
        for fid in notice_ids:
            mem = member_by_id.get(str(fid))
            if mem is None:
                continue
            inherited = _filtered_member_inherited_categories(mem, proj_union_cats, donor_titles_by_cat)
            if inherited:
                conn.execute(
                    text("""
                        UPDATE dom_proc_notices_current
                        SET categories = CAST(:pcats AS text[])
                        WHERE fact_id = :fid
                          AND cardinality(categories) = 0
                    """),
                    {"fid": fid, "pcats": inherited},
                )
    AwardLineProjectSyncService.sync_project_metadata_for_notices(
        conn,
        notice_ids=notice_ids,
        project_id=project_id,
        project_stage=project.get("stage"),
        project_region=finer_proj_region,
    )
    if project.get("stage"):
        conn.execute(
            text("""
                UPDATE dom_project_clusters AS c
                SET cluster_stage = :stage, updated_at = now()
                WHERE c.cluster_id IN (
                    SELECT DISTINCT m.cluster_id
                    FROM dom_project_cluster_members m
                    WHERE m.fact_id = ANY(:ids)
                )
                  AND c.cluster_stage IS DISTINCT FROM :stage
                  AND NOT EXISTS (
                      SELECT 1
                      FROM dom_project_cluster_members m2
                      JOIN dom_proc_notices_current cur2 ON cur2.fact_id = m2.fact_id
                      JOIN dom_facts df2 ON df2.id = m2.fact_id
                      WHERE m2.cluster_id = c.cluster_id
                        AND cur2.project_id IS DISTINCT FROM :pid
                        AND NOT EXISTS (
                            SELECT 1 FROM dom_fact_retractions fr2
                            WHERE fr2.fact_id = df2.id AND fr2.fact_version >= df2.current_version
                        )
                  )
            """),
            {"ids": notice_ids, "pid": project_id, "stage": project["stage"]},
        )
    conn.execute(
        text("""
            UPDATE dom_notice_canonical_keys
            SET project_id = :pid, updated_at = now()
            WHERE fact_id = ANY(:ids)
              AND project_id IS DISTINCT FROM :pid
        """),
        {"pid": project_id, "ids": notice_ids},
    )
    if members and project.get("stage") not in TERMINAL_PROJECT_STAGES:
        eff_deadlines = derive_project_effective_deadlines(project.get("stage"), members)
        eff_bid_str = eff_deadlines.get("bid_submission_at")
        if eff_bid_str:
            eff_bid_dt = datetime.fromisoformat(eff_bid_str.replace("Z", "+00:00"))
            is_amended = project.get("stage") == "amended"
            conn.execute(
                text("""
                    UPDATE dom_proc_notices_current
                    SET bid_submission_at = :eff_bid
                    WHERE fact_id = ANY(:ids)
                      AND (bid_submission_at IS NULL OR :is_amended)
                      AND notice_type <> ALL(:term_types)
                """),
                {
                    "eff_bid": eff_bid_dt,
                    "ids": notice_ids,
                    "is_amended": is_amended,
                    "term_types": list(TERMINAL_DEADLINE_NOTICE_TYPES),
                },
            )


def _no_conflicting_uscc(conn, project_id: str, notice: dict) -> bool:
    notice_uscc = (_effective_buyer(notice).get("uscc") or "").strip()
    if not notice_uscc:
        return True
    prev = fact_version(conn, project_id)
    if not prev:
        return True
    prev_uscc = (_effective_buyer(prev).get("uscc") or "").strip()
    if prev_uscc and prev_uscc != notice_uscc:
        return False
    member_usccs = conn.execute(
        text("""
            SELECT DISTINCT COALESCE(
                NULLIF(v.content->'buyer'->>'uscc', ''),
                NULLIF(v.content->'project_owner'->>'uscc', '')
            )
            FROM dom_project_dependencies d
            JOIN dom_facts mf ON mf.id = d.notice_id
            JOIN dom_fact_versions v ON v.fact_id = d.notice_id AND v.version = d.notice_version
            WHERE d.project_id = :p
              AND d.project_version = :v
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
              )
              AND COALESCE(
                  NULLIF(v.content->'buyer'->>'uscc', ''),
                  NULLIF(v.content->'project_owner'->>'uscc', '')
              ) IS NOT NULL
        """),
        {"p": project_id, "v": prev["version"]},
    ).scalars().all()
    return all(u == notice_uscc for u in member_usccs)


def _member_or_project_dt(obj: dict) -> datetime | None:
    dt = _member_order_dt(obj)
    if dt is not None:
        return dt
    fp = obj.get("first_published_at")
    if isinstance(fp, dict):
        return _instant_dt(fp)
    return _instant_dt(obj.get("observed_at"))


def _is_project_compatible_for_stitch(
    prev: dict | None,
    notice: dict,
    *,
    notice_scope: str,
    notice_sub: str | None,
    max_days: float,
    allow_cross_source_public: bool = False,
) -> bool:
    if prev is None:
        return False
    prev_cls = prev.get("classification")
    new_cls = notice.get("classification")
    if prev_cls and new_cls and prev_cls != new_cls:
        return False
    prev_tags = sorted(t for t in (prev.get("rights_tags") or ()) if isinstance(t, str))
    new_tags = sorted(t for t in (notice.get("rights_tags") or ()) if isinstance(t, str))
    if prev_tags and new_tags:
        prev_restricted = [t for t in prev_tags if not t.startswith(("public:", "corpus:"))]
        new_restricted = [t for t in new_tags if not t.startswith(("public:", "corpus:"))]
        if prev_restricted != new_restricted:
            return False
        prev_pub_sources = {t for t in prev_tags if t.startswith("public:")}
        new_pub_sources = {t for t in new_tags if t.startswith("public:")}
        if prev_pub_sources != new_pub_sources:
            both_public_only = (
                prev_cls == "public"
                and new_cls == "public"
                and not prev_restricted
                and not new_restricted
                and bool(prev_pub_sources)
                and bool(new_pub_sources)
            )
            if not (both_public_only and (allow_cross_source_public or new_pub_sources.issubset(prev_pub_sources))):
                return False
    prev_code = ((prev.get("project_code") or {}).get("value") or (prev.get("notice_code") or {}).get("value") or "").strip()
    prev_title = ((prev.get("title") or {}).get("value") or "").strip()
    if prev_code:
        if is_junk_project_code(prev_code):
            return False
    elif len(normalize_core_title(prev_title)) < 8:
        return False
    if classify_project_scope(prev_title) != notice_scope:
        return False
    prev_sub = extract_subproject_or_lot_token(prev_code, prev_title)
    if prev_sub and notice_sub and prev_sub != notice_sub:
        p_cn_s, p_cb_s, _, p_he_s = normalize_project_code(prev_code)
        n_raw_s = ((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip()
        n_cn_s, n_cb_s, _, n_he_s = normalize_project_code(n_raw_s)
        same_seg_he = bool(
            prev_sub.startswith("seg:")
            and notice_sub.startswith("seg:")
            and p_he_s
            and n_he_s
            and (
                (p_cn_s and p_cn_s == n_cn_s)
                or (p_cb_s and len(p_cb_s) >= 8 and p_cb_s == n_cb_s)
            )
        )
        if not same_seg_he:
            return False
    prev_seq = _extract_sequence_batch_token(normalize_core_title(prev_title))
    new_title_val = ((notice.get("title") or {}).get("value") or "").strip()
    new_seq = _extract_sequence_batch_token(normalize_core_title(new_title_val))
    prev_buyer_for_subj = _effective_buyer(prev)
    new_buyer_for_subj = _effective_buyer(notice)
    p_subj_buyer = _canon.clean_org_name(prev_buyer_for_subj.get("name_raw") or "") or (prev_buyer_for_subj.get("name_raw") or "")
    n_subj_buyer = _canon.clean_org_name(new_buyer_for_subj.get("name_raw") or "") or (new_buyer_for_subj.get("name_raw") or "")
    if prev_seq and new_seq and prev_seq != new_seq:
        p_norm, _, _, p_he = normalize_project_code(prev_code)
        n_raw = ((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip()
        n_norm, _, _, n_he = normalize_project_code(n_raw)
        same_coherent_he = bool(
            p_he
            and n_he
            and p_norm
            and p_norm == n_norm
            and ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                prev_title,
                new_title_val,
                buyer_a=p_subj_buyer,
                buyer_b=n_subj_buyer,
                code_a=prev_code,
                code_b=n_raw,
                cat_a=prev.get("procurement_category"),
                cat_b=notice.get("procurement_category"),
            )
        )
        if not same_coherent_he:
            return False
    orig_ref_val = (
        (((notice.get("amendment") or {}).get("original_reference") or {}).get("value") or "")
        if notice.get("notice_type") in ("amendment", "clarification")
        else ""
    )
    prev_code_norm = normalize_project_code(prev_code)[0] if prev_code else ""
    explicit_amend_ref = bool(
        prev_code_norm
        and orig_ref_val
        and prev_code_norm.upper() in re.sub(r"\s+", "", orig_ref_val).upper()
    )
    if not explicit_amend_ref and not ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
        prev_title,
        new_title_val,
        buyer_a=p_subj_buyer,
        buyer_b=n_subj_buyer,
        code_a=prev_code,
        code_b=((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip(),
        cat_a=prev.get("procurement_category"),
        cat_b=notice.get("procurement_category"),
        min_subject_len=6,
    ):
        return False
    prev_buyer = _effective_buyer(prev)
    new_buyer = _effective_buyer(notice)
    prev_uscc = (prev_buyer.get("uscc") or "").strip()
    new_uscc = (new_buyer.get("uscc") or "").strip()
    if prev_uscc and new_uscc and prev_uscc != new_uscc:
        return False
    p_reg = effective_region_code(prev)
    n_reg = effective_region_code(notice)
    p_cn, _, _, p_he = normalize_project_code(prev_code)
    n_raw_c = ((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip()
    n_cn, _, _, n_he = normalize_project_code(n_raw_c)
    exact_he_match = bool(p_he and n_he and p_cn and len(p_cn) >= 8 and p_cn == n_cn)
    if allow_cross_source_public:
        same_uscc = bool(prev_uscc and new_uscc and prev_uscc == new_uscc)
        if not same_uscc:
            p_raw = prev_buyer.get("name_raw")
            n_raw = new_buyer.get("name_raw")
            p_pk = _canon.org_profile_key(p_raw)
            n_pk = _canon.org_profile_key(n_raw)
            same_canon_org = bool(p_pk and n_pk and p_pk == n_pk)
            if not same_canon_org:
                p_aliases = {normalize_buyer_equiv_name(a) for a in _canon.expand_org_aliases(p_raw)} - {""}
                n_aliases = {normalize_buyer_equiv_name(a) for a in _canon.expand_org_aliases(n_raw)} - {""}
                same_canon_org = bool(p_aliases and n_aliases and (p_aliases & n_aliases))
            if not same_canon_org:
                p_bn = normalize_buyer_equiv_name(p_raw)
                n_bn = normalize_buyer_equiv_name(n_raw)
                if p_bn and n_bn and p_bn != n_bn and p_bn not in n_bn and n_bn not in p_bn and dice_3gram(p_bn, n_bn) < 0.55:
                    if not (exact_he_match and dice_3gram(normalize_core_title(prev_title), normalize_core_title(new_title_val)) >= 0.70):
                        return False
    if not region_compatible(
        p_reg,
        n_reg,
        allow_central_cross_province=(allow_cross_source_public or exact_he_match),
    ):
        same_prov = bool(
            p_reg
            and n_reg
            and len(p_reg) >= 2
            and len(n_reg) >= 2
            and p_reg[:2] == n_reg[:2]
        )
        prev_raw_loc = str((prev.get("location") or {}).get("code") or "").strip()
        new_raw_loc = str((notice.get("location") or {}).get("code") or "").strip()
        same_raw_loc = bool(allow_cross_source_public and prev_raw_loc and prev_raw_loc == new_raw_loc)
        p_raw_name = prev_buyer.get("name_raw")
        n_raw_name = new_buyer.get("name_raw")
        p_pk_reg = _canon.org_profile_key(p_raw_name)
        n_pk_reg = _canon.org_profile_key(n_raw_name)
        p_bn_reg = normalize_buyer_equiv_name(p_raw_name)
        n_bn_reg = normalize_buyer_equiv_name(n_raw_name)
        same_exact_buyer = bool(
            (prev_uscc and new_uscc and prev_uscc == new_uscc)
            or (p_pk_reg and n_pk_reg and p_pk_reg == n_pk_reg)
            or (p_bn_reg and n_bn_reg and p_bn_reg == n_bn_reg)
        )
        p_core = normalize_core_title(prev_title)
        n_core = normalize_core_title(new_title_val)
        same_exact_title = bool(p_core and p_core == n_core and len(p_core) >= 10)
        if not (
            (exact_he_match and (same_prov or same_raw_loc or same_exact_buyer))
            or (allow_cross_source_public and same_exact_buyer and same_exact_title)
        ):
            return False
    d_prev = _member_or_project_dt(prev)
    d_new = _member_order_dt(notice)
    if d_prev is not None and d_new is not None:
        if abs((d_new - d_prev).total_seconds()) / 86400.0 > max_days:
            return False
    return True


def resolve_same_source_cluster_siblings(conn, source_id: str, notice: dict, *, same_source: bool = True) -> list[str]:
    """Return distinct confirmed project_ids from same-source or cross-source sibling notices in the same cluster."""
    src_op = "=" if same_source else "<>"
    rows = conn.execute(
        text(
            f"""
            SELECT DISTINCT COALESCE(
                cur.project_id,
                (
                    SELECT nl.project_id
                    FROM dom_notice_links nl
                    WHERE nl.notice_id = m2.fact_id
                      AND nl.status = 'confirmed'
                      AND nl.project_id IS NOT NULL
                    ORDER BY nl.notice_version DESC
                    LIMIT 1
                ),
                (
                    SELECT nlr.project_id
                    FROM dom_notice_link_resolutions nlr
                    WHERE nlr.notice_id = m2.fact_id
                      AND nlr.status = 'confirmed'
                      AND nlr.project_id IS NOT NULL
                    ORDER BY nlr.recorded_at DESC
                    LIMIT 1
                )
            ) AS project_id
            FROM dom_project_cluster_members m1
            JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m2.fact_id
            WHERE m1.fact_id = :fid
              AND m2.fact_id <> :fid
              AND m2.source_id {src_op} :sid
            LIMIT 16
            """
        ),
        {"fid": notice["id"], "sid": source_id},
    ).scalars().all()
    return [pid for pid in rows if pid]


def _resolve_fallback_project_id(
    conn,
    source_id: str,
    notice: dict,
    status: str,
) -> tuple[str, str, float, str] | None:
    """Single-source Tier 2/3/4 conservative fallback stitching for pending notices."""
    if source_id not in NAMESPACES or notice.get("notice_type") not in PROJECT_ELIGIBLE_NOTICE_TYPES:
        return None
    if status not in ("pending_buyer", "pending_project_code", "pending_conflicting_code"):
        return None

    title_val = ((notice.get("title") or {}).get("value") or "").strip()
    notice_scope = classify_project_scope(title_val)
    raw_code = (notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value")
    code_norm, code_base_norm, sub_tok, is_he = normalize_project_code(raw_code)
    notice_sub = sub_tok or extract_subproject_or_lot_token(code_norm, title_val)
    buyer = _effective_buyer(notice)
    notice_uscc = (buyer.get("uscc") or "").strip()
    fid = notice["id"]
    core_title = normalize_core_title(title_val)
    reg_code = effective_region_code(notice)
    province_prefix = reg_code[:2] if reg_code and len(reg_code) >= 2 and reg_code != "000000" else ""

    def _pick_unique(
        candidate_pids: list[str],
        *,
        max_days: float,
        require_whole_vs_lot_base: bool = False,
        allow_cross_source_public: bool = False,
    ) -> str | None:
        seen: list[str] = []
        for pid in candidate_pids:
            if pid and pid not in seen:
                seen.append(pid)
        valid: list[str] = []
        for pid in seen:
            prev = fact_version(conn, pid)
            if prev is None:
                continue
            if conn.execute(
                text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                {"p": pid, "v": prev["version"]},
            ).first() is not None:
                continue
            if not (
                _is_project_compatible_for_stitch(
                    prev,
                    notice,
                    notice_scope=notice_scope,
                    notice_sub=notice_sub,
                    max_days=max_days,
                    allow_cross_source_public=allow_cross_source_public,
                )
                and _no_conflicting_uscc(conn, pid, notice)
            ):
                continue
            if require_whole_vs_lot_base and isinstance(prev, dict):
                p_raw = ((prev.get("project_code") or {}).get("value") or "").strip()
                p_cn, p_cb, _, p_he = normalize_project_code(p_raw)
                if not (p_he and p_cb and code_base_norm and p_cb == code_base_norm and (p_cn == p_cb or code_norm == code_base_norm)):
                    continue
                p_core = normalize_core_title(((prev.get("title") or {}).get("value") or "").strip())
                t_dice = dice_3gram(p_core, core_title) if (p_core and core_title) else 0.0
                t_cont = bool(p_core and core_title and min(len(p_core), len(core_title)) >= 10 and (p_core in core_title or core_title in p_core))
                if not (t_dice >= 0.55 or t_cont):
                    continue
            valid.append(pid)
        return valid[0] if len(valid) == 1 else None

    use_ck = bool(
        notice.get("classification") == "public"
        and sorted(notice.get("rights_tags") or ()) == [f"public:{source_id}"]
    )
    norm_buyer = normalize_buyer_equiv_name(buyer.get("name_raw"))
    buyer_bqs = [
        bq
        for bq in (
            f"uscc:{notice_uscc}" if notice_uscc else None,
            f"name:{norm_buyer}" if norm_buyer else None,
        )
        if bq
    ]

    # Tier 2: Missing buyer + exact or normalized high-entropy project_code within same source
    if status == "pending_buyer":
        code_value, code_err = _notice_code_for_identity(notice)
        if code_err is None and is_he and code_norm:
            exact_pids = conn.execute(
                text("""
                    SELECT DISTINCT project_id
                    FROM dom_proc_notices_current
                    WHERE source_id = :sid
                      AND project_id IS NOT NULL
                      AND fact_id <> :fid
                      AND project_code = :raw
                    LIMIT 10
                """),
                {"sid": source_id, "fid": fid, "raw": code_value},
            ).scalars().all()
            if (pid := _pick_unique(list(exact_pids), max_days=365.0)) is not None:
                return pid, "project_code", 0.95, "tier2_same_source_high_entropy_code"
            if use_ck:
                norm_pids = conn.execute(
                    text("""
                        SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND k.scope = :scope
                          AND k.code_norm = :cn
                        LIMIT 32
                    """),
                    {"sid": source_id, "fid": fid, "scope": notice_scope, "cn": code_norm},
                ).scalars().all()
            else:
                recent_rows = conn.execute(
                    text("""
                        SELECT project_id, project_code
                        FROM dom_proc_notices_current
                        WHERE source_id = :sid
                          AND project_id IS NOT NULL
                          AND fact_id <> :fid
                          AND project_code IS NOT NULL
                        ORDER BY published_at DESC NULLS LAST
                        LIMIT 300
                    """),
                    {"sid": source_id, "fid": fid},
                ).all()
                norm_pids = [
                    r.project_id
                    for r in recent_rows
                    if normalize_project_code(r.project_code)[0] == code_norm
                ]
            if (pid := _pick_unique(list(norm_pids), max_days=365.0)) is not None:
                return pid, "project_code", 0.95, "tier2_same_source_high_entropy_code"
            if code_base_norm and len(code_base_norm) >= 8:
                if use_ck:
                    base_pids = conn.execute(
                        text("""
                            SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                            FROM dom_notice_canonical_keys k
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                            WHERE k.source_id = :sid
                              AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                              AND k.fact_id <> :fid
                              AND k.scope = :scope
                              AND (k.code_norm = :cb OR k.code_base_norm = :cb)
                            LIMIT 32
                        """),
                        {"sid": source_id, "fid": fid, "scope": notice_scope, "cb": code_base_norm},
                    ).scalars().all()
                else:
                    recent_rows = conn.execute(
                        text("""
                            SELECT project_id, project_code
                            FROM dom_proc_notices_current
                            WHERE source_id = :sid
                              AND project_id IS NOT NULL
                              AND fact_id <> :fid
                              AND project_code IS NOT NULL
                            ORDER BY published_at DESC NULLS LAST
                            LIMIT 300
                        """),
                        {"sid": source_id, "fid": fid},
                    ).all()
                    base_pids = [
                        r.project_id
                        for r in recent_rows
                        if code_base_norm in normalize_project_code(r.project_code)[:2]
                    ]
                if (pid := _pick_unique(list(base_pids), max_days=365.0, require_whole_vs_lot_base=True)) is not None:
                    return pid, "project_code", 0.93, "tier2_same_source_he_code_base"
            if use_ck and len(code_norm) >= 8 and status != "pending_buyer":
                cross_pids = [
                    pid_c
                    for pid_c in conn.execute(
                        text("""
                            SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                            FROM dom_notice_canonical_keys k
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                            WHERE k.source_id <> :sid
                              AND (
                                  :prov = ''
                                  OR :prov = '10'
                                  OR k.province_prefix IN ('', '10')
                                  OR k.province_prefix = :prov
                              )
                              AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                              AND k.fact_id <> :fid
                              AND k.scope = :scope
                              AND k.code_high_entropy IS TRUE
                              AND k.code_norm = :cn
                            LIMIT 32
                        """),
                        {
                            "sid": source_id,
                            "prov": province_prefix or "",
                            "fid": fid,
                            "scope": notice_scope,
                            "cn": code_norm,
                        },
                    ).scalars().all()
                    if _is_public_only_project(fact_version(conn, pid_c))
                ]
                if (pid := _pick_unique(cross_pids, max_days=365.0, allow_cross_source_public=True)) is not None:
                    return pid, "project_code", 0.95, "tier2_cross_source_high_entropy_code"

    ref_dt = _member_order_dt(notice) or datetime.now(timezone.utc)
    win_low = ref_dt - timedelta(days=185)
    win_high = ref_dt + timedelta(days=185)

    # Tier 4: Amendment / clarification explicit original_reference
    if notice.get("notice_type") in ("amendment", "clarification"):
        orig_ref_code, orig_ref_title = _extract_orig_ref_hints(notice)
        if orig_ref_code:
            if use_ck:
                ref_pids = list(
                    conn.execute(
                        text("""
                            SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                            FROM dom_notice_canonical_keys k
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                            WHERE k.source_id = :sid
                              AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                              AND k.fact_id <> :fid
                              AND k.scope = :scope
                              AND (k.code_norm = :orc OR k.code_base_norm = :orc)
                            LIMIT 32
                        """),
                        {"sid": source_id, "fid": fid, "scope": notice_scope, "orc": orig_ref_code},
                    ).scalars().all()
                )
            else:
                code_rows = conn.execute(
                    text("""
                        SELECT project_id, project_code
                        FROM dom_proc_notices_current
                        WHERE source_id = :sid
                          AND project_id IS NOT NULL
                          AND fact_id <> :fid
                          AND project_code IS NOT NULL
                        ORDER BY published_at DESC NULLS LAST
                        LIMIT 300
                    """),
                    {"sid": source_id, "fid": fid},
                ).all()
                ref_pids = [
                    r.project_id
                    for r in code_rows
                    if orig_ref_code in normalize_project_code(r.project_code)[:2]
                ]
            if (pid := _pick_unique(ref_pids, max_days=365.0)) is not None:
                return pid, "explicit_reference", 0.95, "tier4_amendment_orig_code"
        if orig_ref_title and len(orig_ref_title) >= 10:
            cand_rows: list = []
            if use_ck:
                seen_k_pids: set[str] = set()
                t4_queries: list[tuple[str, dict]] = [
                    (
                        """
                        SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id,
                               cur.title, cur.buyer_name, k.core_title_norm, k.buyer_equiv_key
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND k.scope = :scope
                          AND k.core_title_norm = :ort
                        LIMIT 32
                        """,
                        {"sid": source_id, "fid": fid, "scope": notice_scope, "ort": orig_ref_title},
                    ),
                ]
                if buyer_bqs:
                    t4_queries.append((
                        """
                        SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                               cur.title, cur.buyer_name, k.core_title_norm, k.buyer_equiv_key
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND k.scope = :scope
                          AND (k.buyer_equiv_key = ANY(:bqs) OR (:nb <> '' AND k.buyer_name_norm = :nb))
                          AND k.effective_pub_at BETWEEN :low AND :high
                        ORDER BY k.effective_pub_at DESC
                        LIMIT 250
                        """,
                        {
                            "sid": source_id,
                            "fid": fid,
                            "scope": notice_scope,
                            "bqs": buyer_bqs,
                            "nb": norm_buyer or "",
                            "low": win_low,
                            "high": win_high,
                        },
                    ))
                else:
                    t4_queries.append((
                        """
                        SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                               cur.title, cur.buyer_name, k.core_title_norm, k.buyer_equiv_key
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND k.scope = :scope
                          AND k.effective_pub_at BETWEEN :low AND :high
                        ORDER BY k.effective_pub_at DESC
                        LIMIT 250
                        """,
                        {
                            "sid": source_id,
                            "fid": fid,
                            "scope": notice_scope,
                            "low": win_low,
                            "high": win_high,
                        },
                    ))
                for sql_k, params_k in t4_queries:
                    for r in conn.execute(text(sql_k), params_k).all():
                        if r.project_id not in seen_k_pids:
                            seen_k_pids.add(r.project_id)
                            cand_rows.append(r)
            else:
                cand_rows = conn.execute(
                    text("""
                        SELECT project_id, title, buyer_name
                        FROM dom_proc_notices_current
                        WHERE source_id = :sid
                          AND project_id IS NOT NULL
                          AND fact_id <> :fid
                          AND published_at BETWEEN :low AND :high
                        ORDER BY published_at DESC NULLS LAST
                        LIMIT 250
                    """),
                    {"sid": source_id, "fid": fid, "low": win_low, "high": win_high},
                ).all()
            title_pids: list[str] = []
            for r in cand_rows:
                if norm_buyer and r.buyer_name:
                    rb = normalize_buyer_equiv_name(r.buyer_name) or ""
                    if rb and rb != norm_buyer and dice_3gram(rb, norm_buyer) < 0.85:
                        continue
                rt = getattr(r, "core_title_norm", None) or normalize_core_title(r.title)
                if len(rt) >= 10 and (rt == orig_ref_title or dice_3gram(rt, orig_ref_title) >= 0.88):
                    title_pids.append(r.project_id)
            if (pid := _pick_unique(title_pids, max_days=180.0)) is not None:
                return pid, "explicit_reference", 0.90, "tier4_amendment_orig_title"

    # Tier 2a: Same-source cluster sibling deterministically linked to a unique compatible project_id
    if (cluster_pids := resolve_same_source_cluster_siblings(conn, source_id, notice)):
        if (pid := _pick_unique(cluster_pids, max_days=365.0)) is not None:
            return pid, "attribute_match", 0.95, "tier2_same_source_cluster_sibling"

    # Tier 1b-cross: Buyerless high-entropy statutory project_code -> existing public-only pp_ across sources
    if status == "pending_buyer" and use_ck and is_he and code_norm and len(code_norm) >= 12:
        code_pids = [
            p
            for p in conn.execute(
                text("""
                    SELECT DISTINCT project_id
                    FROM dom_notice_canonical_keys
                    WHERE scope = :sc
                      AND code_norm = :cn
                      AND project_id IS NOT NULL
                    LIMIT 16
                """),
                {"sc": notice_scope, "cn": code_norm},
            ).scalars().all()
            if p and _is_public_only_project(fact_version(conn, p))
        ]
        if (pid := _pick_unique(code_pids, max_days=365.0, allow_cross_source_public=True)) is not None:
            return pid, "project_code", 0.94, "tier1b_cross_source_high_entropy_code"

    # Tier 2a-cross: Pure-public notice sharing a cluster with a unique public-only pp_
    if use_ck and (len(core_title) >= 12 or is_he):
        cross_cl_pids = [
            p
            for p in resolve_same_source_cluster_siblings(conn, source_id, notice, same_source=False)
            if _is_public_only_project(fact_version(conn, p))
        ]
        if (pid := _pick_unique(cross_cl_pids, max_days=365.0, allow_cross_source_public=True)) is not None:
            return pid, "attribute_match", 0.92, "tier2_cross_source_cluster_sibling"

    # Tier 3: Missing project_code + same buyer + long normalized title (len >= 10)
    if status == "pending_project_code" and (buyer.get("name_raw") or "").strip() and buyer.get("prov"):
        core_title = normalize_core_title(title_val)
        if norm_buyer and len(core_title) >= 10:
            cand_rows = []
            if use_ck:
                seen_t3_pids: set[str] = set()
                t3_queries: list[tuple[str, dict]] = [
                    (
                        """
                        SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                               cur.title, cur.buyer_name, cur.buyer_uscc, k.core_title_norm
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND k.scope = :scope
                          AND k.core_title_norm = :ct
                        LIMIT 64
                        """,
                        {"sid": source_id, "fid": fid, "scope": notice_scope, "ct": core_title},
                    ),
                ]
                if buyer_bqs:
                    t3_queries.append((
                        """
                        SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                               cur.title, cur.buyer_name, cur.buyer_uscc, k.core_title_norm
                        FROM dom_notice_canonical_keys k
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                        WHERE k.source_id = :sid
                          AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                          AND k.fact_id <> :fid
                          AND (k.buyer_equiv_key = ANY(:bqs) OR (:nb <> '' AND k.buyer_name_norm = :nb))
                          AND k.scope = :scope
                          AND k.effective_pub_at BETWEEN :low AND :high
                        ORDER BY k.effective_pub_at DESC
                        LIMIT 128
                        """,
                        {
                            "sid": source_id,
                            "fid": fid,
                            "bqs": buyer_bqs,
                            "nb": norm_buyer or "",
                            "scope": notice_scope,
                            "low": win_low,
                            "high": win_high,
                        },
                    ))
                for sql_t3, params_t3 in t3_queries:
                    for r in conn.execute(text(sql_t3), params_t3).all():
                        if r.project_id not in seen_t3_pids:
                            seen_t3_pids.add(r.project_id)
                            cand_rows.append(r)
            else:
                cand_rows = conn.execute(
                    text("""
                        SELECT project_id, title, buyer_name, buyer_uscc
                        FROM dom_proc_notices_current
                        WHERE source_id = :sid
                          AND project_id IS NOT NULL
                          AND fact_id <> :fid
                          AND published_at BETWEEN :low AND :high
                        ORDER BY published_at DESC NULLS LAST
                        LIMIT 300
                    """),
                    {"sid": source_id, "fid": fid, "low": win_low, "high": win_high},
                ).all()
            tier3_pids: list[str] = []
            for r in cand_rows:
                buyer_ok = False
                if notice_uscc and r.buyer_uscc and notice_uscc == r.buyer_uscc:
                    buyer_ok = True
                elif r.buyer_name:
                    rb = normalize_buyer_equiv_name(r.buyer_name) or ""
                    if rb and (rb == norm_buyer or dice_3gram(rb, norm_buyer) >= 0.85):
                        buyer_ok = True
                if not buyer_ok:
                    continue
                rt = getattr(r, "core_title_norm", None) or normalize_core_title(r.title)
                if len(rt) >= 10 and (rt == core_title or dice_3gram(rt, core_title) >= 0.85):
                    tier3_pids.append(r.project_id)
            if (pid := _pick_unique(tier3_pids, max_days=180.0)) is not None:
                return pid, "attribute_match", 0.90, "tier3_same_source_buyer_title"

    # Tier 2b: Missing buyer follow-up notice (candidate/award/amendment/contract/termination) with long core title (>=12 chars)
    if (
        (status == "pending_buyer" or (status == "pending_project_code" and not ((buyer.get("name_raw") or "").strip() and buyer.get("prov"))))
        and notice.get("notice_type") in ("candidate", "award", "amendment", "clarification", "contract", "termination", "failure")
        and len(core_title) >= 12
    ):
        if use_ck:
            t2b_rows = conn.execute(
                text("""
                    SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                           k.core_title_norm, cur.title, cur.project_code
                    FROM dom_notice_canonical_keys k
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    WHERE k.source_id = :sid
                      AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                      AND k.fact_id <> :fid
                      AND k.scope = :scope
                      AND k.core_title_norm = :ct
                    LIMIT 32
                """),
                {"sid": source_id, "fid": fid, "scope": notice_scope, "ct": core_title},
            ).all()
        else:
            t2b_rows = conn.execute(
                text("""
                    SELECT project_id, title, project_code
                    FROM dom_proc_notices_current
                    WHERE source_id = :sid
                      AND project_id IS NOT NULL
                      AND fact_id <> :fid
                      AND published_at BETWEEN :low AND :high
                    ORDER BY published_at DESC NULLS LAST
                    LIMIT 300
                """),
                {"sid": source_id, "fid": fid, "low": win_low, "high": win_high},
            ).all()
        t2b_pids: list[str] = []
        for r in t2b_rows:
            rt = getattr(r, "core_title_norm", None) or normalize_core_title(r.title)
            if len(rt) < 12 or not (rt == core_title or dice_3gram(rt, core_title) >= 0.90):
                continue
            rc_cn, rc_cb, _, rc_he = normalize_project_code(getattr(r, "project_code", None))
            if is_he and rc_he and code_norm != rc_cn and (not code_base_norm or code_base_norm != rc_cb):
                continue
            t2b_pids.append(r.project_id)
        if (pid := _pick_unique(t2b_pids, max_days=180.0)) is not None:
            return pid, "attribute_match", 0.90, "tier2b_same_source_title_for_pending_buyer"
        if use_ck and province_prefix:
            t2b_cross_rows = conn.execute(
                text("""
                    SELECT COALESCE(k.project_id, cur.project_id) AS project_id,
                           k.core_title_norm, cur.title, cur.project_code
                    FROM dom_notice_canonical_keys k
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                    WHERE k.source_id <> :sid
                      AND k.province_prefix = :prov
                      AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                      AND k.fact_id <> :fid
                      AND k.scope = :scope
                      AND k.core_title_norm = :ct
                    LIMIT 32
                """),
                {"sid": source_id, "prov": province_prefix, "fid": fid, "scope": notice_scope, "ct": core_title},
            ).all()
            t2b_cross_pids: list[str] = []
            for r in t2b_cross_rows:
                rt = getattr(r, "core_title_norm", None) or normalize_core_title(r.title)
                if len(rt) < 12 or not (rt == core_title or dice_3gram(rt, core_title) >= 0.90):
                    continue
                rc_cn, rc_cb, _, rc_he = normalize_project_code(getattr(r, "project_code", None))
                if is_he and rc_he and code_norm != rc_cn and (not code_base_norm or code_base_norm != rc_cb):
                    continue
                if _is_public_only_project(fact_version(conn, r.project_id)):
                    t2b_cross_pids.append(r.project_id)
            if (pid := _pick_unique(t2b_cross_pids, max_days=180.0, allow_cross_source_public=True)) is not None:
                return pid, "attribute_match", 0.90, "tier2b_cross_source_title_for_pending_buyer"

    return None


_PROJECT_BOOTSTRAP_CLUSTER_STAGE_TYPES = PROJECT_ELIGIBLE_NOTICE_TYPES


def _cluster_member_attrs(content: dict, source_id: str, fact_id: str, linked_pid: str | None = None) -> dict:
    title_val = ((content.get("title") or {}).get("value") or "").strip()
    raw_code = (content.get("project_code") or {}).get("value") or (content.get("notice_code") or {}).get("value")
    code_norm, _code_base_norm, sub_tok, _is_he = normalize_project_code(raw_code)
    buyer_obj = _effective_buyer(content)
    return {
        "fact_id": fact_id,
        "source_id": source_id,
        "content": content,
        "linked_pid": linked_pid,
        "title_val": title_val,
        "code_norm": code_norm,
        "eff_sub": sub_tok or extract_subproject_or_lot_token(code_norm, title_val),
        "seq_tok": _extract_sequence_batch_token(title_val),
        "scope": classify_project_scope(title_val),
        "is_anc": _is_pure_ancillary_title(title_val),
        "reg": effective_region_code(content),
        "uscc": (buyer_obj.get("uscc") or "").strip(),
        "buyer_name_raw": (buyer_obj.get("name_raw") or "").strip(),
        "dt": _member_order_dt(content),
    }


def _cluster_buyers_compatible(a: dict, b: dict) -> bool:
    if a["uscc"] and b["uscc"]:
        return a["uscc"] == b["uscc"]
    p_raw, n_raw = a["buyer_name_raw"], b["buyer_name_raw"]
    if not (p_raw and n_raw):
        return True
    p_pk = _canon.org_profile_key(p_raw)
    n_pk = _canon.org_profile_key(n_raw)
    if p_pk and n_pk and p_pk == n_pk:
        return True
    p_aliases = {normalize_buyer_equiv_name(x) for x in _canon.expand_org_aliases(p_raw)} - {""}
    n_aliases = {normalize_buyer_equiv_name(x) for x in _canon.expand_org_aliases(n_raw)} - {""}
    if p_aliases and n_aliases and (p_aliases & n_aliases):
        return True
    p_bn = normalize_buyer_equiv_name(p_raw)
    n_bn = normalize_buyer_equiv_name(n_raw)
    if not (p_bn and n_bn):
        return True
    if p_bn == n_bn or p_bn in n_bn or n_bn in p_bn:
        return True
    return dice_3gram(p_bn, n_bn) >= 0.55


def _next_unused_resolution_rule(conn, notice_id: str, notice_version: int, base_rule: str) -> str:
    existing = set(
        conn.execute(
            text("""
                SELECT rule_version FROM dom_notice_link_resolutions
                WHERE notice_id = :n AND notice_version = :v
            """),
            {"n": notice_id, "v": notice_version},
        ).scalars().all()
    )
    if base_rule not in existing:
        return base_rule
    idx = 1
    while f"{base_rule}#r{idx}" in existing:
        idx += 1
    return f"{base_rule}#r{idx}"


def _bootstrap_core_title(title_val: str, notice_type: str | None) -> str:
    core = normalize_core_title(title_val)
    if (
        len(core) < 8
        and notice_type in (
            "tender", "candidate", "award", "contract",
            "prequalification", "inquiry", "consultation", "negotiation", "single_source",
        )
        and ("【" in title_val or "[" in title_val)
    ):
        unwrapped = title_val.replace("【", "").replace("】", "").replace("[", "").replace("]", "")
        cand = normalize_core_title(unwrapped)
        if len(cand) > len(core):
            return cand
    return core


def _bootstrap_cluster_project(
    conn,
    revision,
    notice: dict,
    *,
    resolution_rule: str | None = None,
    allow_singleton_optional_buyer: bool = False,
) -> tuple[str, dict | None, bool] | None:
    """Attach to or bootstrap a public multi-member project when cluster cohesion holds without a full identity key."""
    source_id = revision.source_id
    if source_id not in NAMESPACES or notice.get("notice_type") not in PROJECT_ELIGIBLE_NOTICE_TYPES:
        return None
    notice_tags = sorted(t for t in (notice.get("rights_tags") or ()) if isinstance(t, str))
    if notice.get("classification") != "public" or notice_tags != [f"public:{source_id}"]:
        return None

    cluster_ids = conn.execute(
        text("""
            SELECT cluster_id FROM dom_project_cluster_members
            WHERE fact_id = :fid
            ORDER BY cluster_id
            LIMIT 8
        """),
        {"fid": notice["id"]},
    ).scalars().all()
    if not cluster_ids:
        return None

    n_attrs = _cluster_member_attrs(notice, source_id, notice["id"])

    for cluster_id in cluster_ids:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"pp:cluster:{cluster_id}"})
        rows = conn.execute(
            text("""
                SELECT m.fact_id, m.source_id, v.content,
                       COALESCE(
                           cur.project_id,
                           (
                               SELECT nl.project_id FROM dom_notice_links nl
                               WHERE nl.notice_id = m.fact_id AND nl.status = 'confirmed' AND nl.project_id IS NOT NULL
                               ORDER BY nl.notice_version DESC LIMIT 1
                           ),
                           (
                               SELECT nlr.project_id FROM dom_notice_link_resolutions nlr
                               WHERE nlr.notice_id = m.fact_id AND nlr.status = 'confirmed' AND nlr.project_id IS NOT NULL
                               ORDER BY nlr.recorded_at DESC LIMIT 1
                           )
                       ) AS linked_pid
                FROM dom_project_cluster_members m
                JOIN dom_facts f ON f.id = m.fact_id
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                WHERE m.cluster_id = :cid
                ORDER BY m.fact_id
                LIMIT 64
            """),
            {"cid": cluster_id},
        ).all()

        cohort: list[dict] = []
        for r in rows:
            content = notice if r.fact_id == notice["id"] else r.content
            if not isinstance(content, dict) or r.source_id not in NAMESPACES:
                continue
            if content.get("notice_type") not in PROJECT_ELIGIBLE_NOTICE_TYPES:
                continue
            tags = sorted(t for t in (content.get("rights_tags") or ()) if isinstance(t, str))
            if content.get("classification") != "public" or tags != [f"public:{r.source_id}"]:
                continue
            resolved_linked_pid = _resolve_active_consolidated_project_id(conn, r.linked_pid) if r.linked_pid else None
            m = _cluster_member_attrs(content, r.source_id, r.fact_id, resolved_linked_pid)
            if (m["eff_sub"] or "") != (n_attrs["eff_sub"] or ""):
                continue
            if (m["seq_tok"] or "") != (n_attrs["seq_tok"] or ""):
                continue
            if m["scope"] and n_attrs["scope"] and m["scope"] != n_attrs["scope"]:
                continue
            if m["is_anc"] != n_attrs["is_anc"]:
                continue
            if not region_compatible(m["reg"], n_attrs["reg"]):
                continue
            if m["dt"] is not None and n_attrs["dt"] is not None:
                if abs((n_attrs["dt"] - m["dt"]).total_seconds()) / 86400.0 > 365.0:
                    continue
            if not _cluster_buyers_compatible(m, n_attrs):
                continue
            cohort.append(m)

        if not any(m["fact_id"] == notice["id"] for m in cohort):
            cohort.append(n_attrs)
        if len(cohort) == 1 and allow_singleton_optional_buyer:
            raw_buyer_name = n_attrs["buyer_name_raw"]
            raw_uscc = n_attrs["uscc"]
            raw_code_str = ((notice.get("project_code") or {}).get("value") or "").strip()
            valid_code = _valid_project_code_obj(notice.get("project_code"))
            core_title = _bootstrap_core_title(n_attrs["title_val"], notice.get("notice_type"))
            if raw_buyer_name and not raw_uscc and len(raw_buyer_name.encode("utf-8")) > MAX_BUYER_NAME_BYTES:
                continue
            if raw_code_str and len(raw_code_str.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
                continue
            has_clean_named_buyer = bool(
                raw_buyer_name
                and not _canon.is_junk_org(raw_buyer_name)
                and _canon.clean_org_name(raw_buyer_name)
            )
            min_core_title_len = (
                4
                if has_clean_named_buyer and notice.get("notice_type") in ("tender", "candidate", "award", "contract")
                else 8
            )
            if valid_code is None and len(core_title) < min_core_title_len:
                continue
            if notice.get("notice_type") in ("amendment", "clarification") and valid_code is None and len(core_title) < 12:
                continue
        elif len(cohort) < 2:
            continue
        if not any(m["content"].get("notice_type") in _PROJECT_BOOTSTRAP_CLUSTER_STAGE_TYPES for m in cohort):
            continue

        # Pairwise buyer/USCC sanity across the entire cohort (prevents a buyerless member bridging two buyers).
        usccs = {m["uscc"] for m in cohort if m["uscc"]}
        if len(usccs) > 1:
            continue
        pairwise_ok = True
        for i in range(len(cohort)):
            for j in range(i + 1, len(cohort)):
                if not _cluster_buyers_compatible(cohort[i], cohort[j]):
                    pairwise_ok = False
                    break
            if not pairwise_ok:
                break
        if not pairwise_ok:
            continue

        existing_pids = sorted({
            pid
            for m in cohort
            if m["linked_pid"]
            for pid in (_resolve_active_consolidated_project_id(conn, m["linked_pid"]),)
            if pid
        })
        if len(existing_pids) > 1:
            continue

        target_pid: str | None = None
        if len(existing_pids) == 1:
            cand_pid = _resolve_active_consolidated_project_id(conn, existing_pids[0])
            if not cand_pid:
                continue
            cand_prev = fact_version(conn, cand_pid)
            if (
                _is_public_only_project(cand_prev)
                and _no_conflicting_uscc(conn, cand_pid, notice)
                and _is_project_compatible_for_stitch(
                    cand_prev,
                    notice,
                    notice_scope=n_attrs["scope"],
                    notice_sub=n_attrs["eff_sub"],
                    max_days=365.0,
                    allow_cross_source_public=True,
                )
            ):
                target_pid = cand_pid
            else:
                continue

        ns_key = "cluster"
        bk_key = f"pcl:{cluster_id}:{n_attrs['eff_sub'] or ''}:{n_attrs['seq_tok'] or ''}"
        anchor = sorted(
            cohort,
            key=lambda m: (
                0 if (m["uscc"] or m["buyer_name_raw"]) else 1,
                0 if m["code_norm"] else 1,
                _NOTICE_TYPE_TITLE_PRIORITY.get(m["content"].get("notice_type") or "", 9),
                m["fact_id"],
            ),
        )[0]
        raw_cot = (
            anchor["code_norm"]
            or _bootstrap_core_title(anchor["title_val"], anchor["content"].get("notice_type"))
            or anchor["fact_id"]
        )
        if len(raw_cot.encode("utf-8")) > MAX_PROJECT_CODE_BYTES:
            raw_cot = "h:" + hashlib.sha256(raw_cot.encode("utf-8")).hexdigest()[:32]
        code_or_title_key = raw_cot
        orphan_key_redirect = False
        if target_pid is None:
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"pp:ckey:{ns_key}:{bk_key}:{code_or_title_key}"},
            )
            key_matches = sorted(
                _lookup_project_keys(conn, ns_key, [bk_key], code_or_title_key),
                key=lambda r: getattr(r, "src_prio", 1),
            )
            if key_matches:
                ex_pid = None
                for km in key_matches:
                    cand_ex = _resolve_active_consolidated_project_id(conn, km.project_id)
                    if cand_ex:
                        ex_pid = cand_ex
                        break
                if not ex_pid:
                    orphan_key_redirect = True
                else:
                    ex_prev = fact_version(conn, ex_pid)
                    if (
                        _is_public_only_project(ex_prev)
                        and _no_conflicting_uscc(conn, ex_pid, notice)
                        and _is_project_compatible_for_stitch(
                            ex_prev,
                            notice,
                            notice_scope=n_attrs["scope"],
                            notice_sub=n_attrs["eff_sub"],
                            max_days=365.0,
                            allow_cross_source_public=True,
                        )
                    ):
                        target_pid = ex_pid
                    else:
                        continue

        if target_pid is not None:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + target_pid})
            prev = fact_version(conn, target_pid)
            proj_row = conn.execute(text("SELECT source_id, source_key FROM dom_facts WHERE id=:p"), {"p": target_pid}).first()
            if prev is None or proj_row is None:
                continue
            target_retracted = bool(
                conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                    {"p": target_pid, "v": prev["version"]},
                ).first()
            )
            members = _active_project_dependency_members(
                conn, target_pid, int(prev["version"]), is_retracted=target_retracted
            )
            members = [m for m in members if m["id"] != notice["id"]] + [notice]
            written = _write_project(
                conn,
                revision,
                notice,
                target_pid,
                members,
                prev,
                proj_row.source_id,
                proj_row.source_key,
                body_prev=None if target_retracted else prev,
                force_write=target_retracted,
                extra_derivation_key={"revive": revision.id, "from_version": prev["version"]} if target_retracted else None,
            )
            active = written or prev
            _sync_notices_current_project(conn, target_pid, active, members=members)
            if written and prev.get("stage") != written.get("stage"):
                _emit(conn, "project.stage_changed", notice, target_pid, written["rights_tags"],
                      **{"from": prev.get("stage"), "to": written["stage"]})
            return target_pid, active, False

        proj_source_id = NAMESPACES.get(anchor["source_id"]) or f"{anchor['source_id']}:buyer-project-code"
        proj_source_key = f"{bk_key}:{code_or_title_key}"
        cohort_contents = [m["content"] for m in cohort]
        target_pid = ids.new("pp")
        written = _write_project(conn, revision, notice, target_pid, cohort_contents, None, proj_source_id, proj_source_key)
        conn.execute(
            text("""
                INSERT INTO dom_project_keys VALUES (:n, :b, :c, :p, :r)
                ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
            """),
            {"n": ns_key, "b": bk_key, "c": code_or_title_key, "p": target_pid, "r": RULE},
        )
        if orphan_key_redirect:
            _record_project_key_alias(conn, ns_key, bk_key, code_or_title_key, target_pid)
        _sync_notices_current_project(conn, target_pid, written, members=cohort_contents)
        base_res_rule = resolution_rule or RULE
        for m in cohort:
            if m["fact_id"] == notice["id"]:
                continue
            sib = m["content"]
            conn.execute(
                text("""
                    UPDATE dom_notice_canonical_keys
                    SET project_id = :pid, updated_at = now()
                    WHERE fact_id = :fid AND project_id IS NULL
                """),
                {"pid": target_pid, "fid": sib["id"]},
            )
            already_sib = conn.execute(
                text("""
                    SELECT 1 FROM dom_notice_link_resolutions
                    WHERE notice_id = :n AND status = 'confirmed' AND project_id = :p
                    LIMIT 1
                """),
                {"n": sib["id"], "p": target_pid},
            ).first() is not None
            if not already_sib:
                sib_rule = _next_unused_resolution_rule(conn, sib["id"], int(sib["version"]), base_res_rule)
                sib_reason = {
                    "rule": sib_rule,
                    "source_id": m["source_id"],
                    "identity": None,
                    "project_code": sib.get("project_code"),
                    "buyer": sib.get("buyer"),
                    "project_version": written["version"],
                    "lots": "unconfirmed: no cross-notice lot evidence",
                    "fallback_rule": "tier2c_cluster_bootstrap",
                }
                conn.execute(
                    text("""
                        INSERT INTO dom_notice_link_resolutions
                            (notice_id, notice_version, rule_version, project_id, status, reason)
                        VALUES (:n, :v, :r, :p, 'confirmed', CAST(:reason AS jsonb))
                        ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
                    """),
                    {
                        "n": sib["id"],
                        "v": int(sib["version"]),
                        "r": sib_rule,
                        "p": target_pid,
                        "reason": json.dumps(sib_reason, ensure_ascii=False),
                    },
                )
            _emit(conn, "project.linked", sib, target_pid, written["rights_tags"],
                  method="attribute_match", confidence=0.88, status="confirmed")
            if sib.get("notice_type") == "award":
                _emit(conn, "result.published", sib, target_pid, written["rights_tags"], stage="award", lot_ids=[])
        return target_pid, written, True
    return None


def aggregate_notice(
    conn,
    revision,
    notice,
    *,
    resolution_rule: str | None = None,
    allow_singleton_optional_buyer: bool = False,
):
    buyer_obj = _effective_buyer(notice)
    reg_code = effective_region_code(notice)
    province_prefix = reg_code[:2] if reg_code and len(reg_code) >= 2 and reg_code != "000000" else ""
    inferred_uscc: str | None = None
    if (buyer_obj.get("uscc") or "").strip():
        upsert_buyer_alias(conn, buyer=buyer_obj, province_prefix=province_prefix, fact_id=notice["id"])
    else:
        inferred_uscc = resolve_buyer_uscc(
            conn,
            norm_name=normalize_buyer_equiv_name(buyer_obj.get("name_raw")),
            province_prefix=province_prefix,
        )

    identity, status = _identity(revision, notice, buyer_uscc_override=inferred_uscc)
    project_id, project, active_project = None, None, None
    stage_refreshed = False
    link_method = "project_code"
    link_confidence: float | int = 1
    fallback_rule: str | None = None
    if notice["version"] > 1:
        prior_pid = _confirmed_prior_project_id(conn, notice["id"])
        if prior_pid is not None:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + prior_pid})
            prev = fact_version(conn, prior_pid)
            proj_row = conn.execute(text("SELECT source_id, source_key FROM dom_facts WHERE id=:p"), {"p": prior_pid}).first()
            prior_retracted = bool(
                prev is not None
                and conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                    {"p": prior_pid, "v": prev["version"]},
                ).first()
            )
            if prev and proj_row and not has_junk_project_code(prev):
                members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d
                    JOIN dom_facts mf ON mf.id = d.notice_id
                    JOIN dom_fact_versions v ON v.fact_id=d.notice_id AND v.version=d.notice_version
                    WHERE d.project_id=:p AND d.project_version=:v
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                      )"""),
                    {"p": prior_pid, "v": prev["version"]}).scalars().all()
                notice_in_members = notice["id"] in {m["id"] for m in members}
                was_in_prior_dep = notice_in_members or bool(
                    conn.execute(
                        text("SELECT 1 FROM dom_project_dependencies WHERE project_id = :p AND notice_id = :n LIMIT 1"),
                        {"p": prior_pid, "n": notice["id"]},
                    ).first()
                )
                if (was_in_prior_dep or prior_retracted or not members) and _no_conflicting_uscc(conn, prior_pid, notice):
                    updated_members = [m for m in members if m["id"] != notice["id"]] + [notice]
                    stage_diff = compute_project_stage(updated_members) != prev.get("stage")
                    prev_code = ((prev.get("project_code") or {}).get("value") or "").strip()
                    new_code = ((notice.get("project_code") or {}).get("value") or "").strip()
                    conflicting_code = bool(prev_code and new_code and prev_code != new_code)
                    cur_ext = str(getattr(revision, "extractor", "") or "")
                    is_llm_clean = (
                        cur_ext.startswith(("proc.llm-cleaner@", "proc.overlay-v3."))
                        or ".overlay-v3@" in cur_ext
                    )
                    old_member = next((m for m in members if m.get("id") == notice["id"]), None)
                    old_ext = ""
                    if isinstance(old_member, dict):
                        for fld in ("title", "buyer", "budget", "award_amount"):
                            v = old_member.get(fld)
                            if isinstance(v, dict) and isinstance((v.get("prov") or {}).get("extractor"), str):
                                old_ext = v["prov"]["extractor"]
                                break
                    is_rule_upgrade = (
                        "@" in cur_ext
                        and "@" in old_ext
                        and cur_ext.split("@", 1)[0] == old_ext.split("@", 1)[0]
                        and cur_ext != old_ext
                    )
                    old_has_amount = isinstance(old_member, dict) and any(
                        old_member.get(k) is not None for k in ("budget", "max_price", "award_amount")
                    )
                    new_has_amount = any(
                        notice.get(k) is not None for k in ("budget", "max_price", "award_amount")
                    )
                    old_snap = old_member.get("snapshot_ref") if isinstance(old_member, dict) else None
                    new_snap = notice.get("snapshot_ref")
                    is_detail_fill = (
                        isinstance(old_member, dict)
                        and bool(old_snap)
                        and bool(new_snap)
                        and old_snap != new_snap
                        and (
                            (not old_has_amount and new_has_amount)
                            or (not _has_buyer(old_member) and _has_buyer(notice))
                            or (not _has_explicit_lots(old_member) and _has_explicit_lots(notice))
                            or (not _has_winners(old_member) and _has_winners(notice))
                        )
                    )
                    rejoin_or_revive = prior_retracted or not notice_in_members
                    if rejoin_or_revive or stage_diff or (not conflicting_code and (is_llm_clean or is_rule_upgrade or is_detail_fill)):
                        project = _write_project(
                            conn, revision, notice, prior_pid, updated_members, prev, proj_row.source_id, proj_row.source_key,
                            body_prev=None if prior_retracted else prev,
                            force_write=rejoin_or_revive,
                            extra_derivation_key={"revive": revision.id, "from_version": prev["version"]} if rejoin_or_revive else None,
                        )
                        active_project = project or prev
                        project_id = prior_pid
                        identity, status = None, "confirmed"
                        stage_refreshed = True
                        if active_project:
                            _sync_notices_current_project(conn, project_id, active_project, members=updated_members)
                        if project and prev.get("stage") != project["stage"]:
                            _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                                  **{"from": prev.get("stage"), "to": project["stage"]})
            if not stage_refreshed:
                identity, status = None, "pending_revision"
        elif resolution_rule is None and not _has_any_prior_link_row(conn, notice["id"], notice["version"]):
            # 保留已确认聚合依据不变；无前序关联行的历史v2补回填亦保守保持 pending_revision。
            identity, status = None, "pending_revision"
    if identity and not stage_refreshed:
        namespace, buyer_key, code = identity
        lock = json.dumps(identity, ensure_ascii=False)
        cand_bks = _candidate_buyer_keys(buyer_obj, buyer_key)
        lock_keys = [json.dumps((namespace, bk, code), ensure_ascii=False) for bk in cand_bks]
        title_id_hint, _ = _title_fallback_identity(
            revision, notice, buyer_uscc_override=inferred_uscc, allow_explicit_code=True
        )
        if title_id_hint:
            ns_t, bk_t, t_code = title_id_hint
            for bk in _candidate_buyer_keys(buyer_obj, bk_t):
                lock_keys.append(json.dumps((ns_t, bk, t_code), ensure_ascii=False))
        conn.execute(
            text("""
                SELECT pg_advisory_xact_lock(h)
                FROM (
                    SELECT DISTINCT hashtext('pp:' || k) AS h
                    FROM unnest(CAST(:ks AS text[])) AS k
                    ORDER BY h
                ) t
            """),
            {"ks": lock_keys},
        )
        prio_idx = {bk: i for i, bk in enumerate(cand_bks)}
        base_code_only = code.split("|", 1)[0]
        is_bs_code = (not code.startswith("title:")) and is_batch_serial_project_code(base_code_only)
        notice_title_chk = ((notice.get("title") or {}).get("value") or "").strip()
        notice_buyer_chk = (buyer_obj.get("name_raw") or "").strip()
        if is_bs_code:
            subj_h = ProjectCodeEntropyAndCoherencePolicy.subject_hash(
                notice_title_chk, buyer=notice_buyer_chk, code=base_code_only
            )
            if subj_h:
                subj_code = f"{code}|subj:{subj_h}"
                subj_rows = _lookup_project_keys(conn, namespace, cand_bks, subj_code)
                for sr in sorted(subj_rows, key=lambda row: (prio_idx.get(row.buyer_key, 999), getattr(row, "src_prio", 1))):
                    resolved_pid = _resolve_active_consolidated_project_id(conn, sr.project_id)
                    if resolved_pid and _no_conflicting_uscc(conn, resolved_pid, notice):
                        project_id = resolved_pid
                        code = subj_code
                        identity = (namespace, buyer_key, code)
                        break
        if project_id is None:
            key_rows = _lookup_project_keys(conn, namespace, cand_bks, code)
            incoherent_batch_collision = False
            for r in sorted(key_rows, key=lambda row: (prio_idx.get(row.buyer_key, 999), getattr(row, "src_prio", 1))):
                resolved_pid = _resolve_active_consolidated_project_id(conn, r.project_id)
                if not resolved_pid or not _no_conflicting_uscc(conn, resolved_pid, notice):
                    continue
                if not code.startswith("title:") and (is_bs_code or not normalize_project_code(base_code_only)[3]):
                    prev_p = fact_version(conn, resolved_pid)
                    if prev_p is not None and not ProjectCodeEntropyAndCoherencePolicy.subjects_coherent(
                        ((prev_p.get("title") or {}).get("value") or "").strip(),
                        notice_title_chk,
                        buyer_a=(_effective_buyer(prev_p).get("name_raw") or "").strip(),
                        buyer_b=notice_buyer_chk,
                        code_a=base_code_only,
                        code_b=base_code_only,
                        cat_a=prev_p.get("procurement_category"),
                        cat_b=notice.get("procurement_category"),
                        min_subject_len=6,
                    ):
                        incoherent_batch_collision = True
                        continue
                project_id = resolved_pid
                break
            if project_id is None and incoherent_batch_collision:
                subj_h = ProjectCodeEntropyAndCoherencePolicy.subject_hash(
                    notice_title_chk, buyer=notice_buyer_chk, code=base_code_only
                )
                if subj_h:
                    code = f"{code}|subj:{subj_h}"
                    identity = (namespace, buyer_key, code)
                    subj_rows = _lookup_project_keys(conn, namespace, cand_bks, code)
                    for sr in sorted(subj_rows, key=lambda row: (prio_idx.get(row.buyer_key, 999), getattr(row, "src_prio", 1))):
                        resolved_pid = _resolve_active_consolidated_project_id(conn, sr.project_id)
                        if resolved_pid and _no_conflicting_uscc(conn, resolved_pid, notice):
                            project_id = resolved_pid
                            break
        if project_id is None:
            # 2A-Safe-v2: adopt existing code-less title:<scope>:<hash> project or same-source dual-code sibling
            # via append-only dom_project_key_aliases instead of minting a split pp_*.
            adopt_candidates: list[tuple[str, str]] = []
            if title_id_hint:
                ns_t, bk_t, t_code = title_id_hint
                t_bks = _candidate_buyer_keys(buyer_obj, bk_t)
                t_prio = {bk: i for i, bk in enumerate(t_bks)}
                for tr in sorted(_lookup_project_keys(conn, ns_t, t_bks, t_code), key=lambda row: t_prio.get(row.buyer_key, 999)):
                    adopt_candidates.append((tr.project_id, "title_key_adoption"))
            fb_adopt = _resolve_fallback_project_id(conn, revision.source_id, notice, "pending_project_code")
            if fb_adopt is not None:
                adopt_candidates.append((fb_adopt[0], fb_adopt[3]))
            title_val = ((notice.get("title") or {}).get("value") or "").strip()
            notice_scope = classify_project_scope(title_val)
            raw_code_val = ((notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value") or "").strip()
            code_norm_n, code_base_norm_n, sub_tok_n, is_he_n = normalize_project_code(raw_code_val)
            use_ck = bool(
                notice.get("classification") == "public"
                and sorted(notice.get("rights_tags") or ()) == [f"public:{revision.source_id}"]
            )
            if use_ck:
                for same_pid in resolve_same_source_cluster_siblings(conn, revision.source_id, notice, same_source=True):
                    adopt_candidates.append((same_pid, "tier2_same_source_cluster_sibling"))
                for cross_pid in resolve_same_source_cluster_siblings(conn, revision.source_id, notice, same_source=False):
                    adopt_candidates.append((cross_pid, "tier2_cross_source_cluster_sibling"))
            if is_he_n and code_norm_n:
                if use_ck:
                    he_rows = conn.execute(
                        text("""
                            SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                            FROM dom_notice_canonical_keys k
                            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                            WHERE k.source_id = :sid
                              AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                              AND k.fact_id <> :fid
                              AND k.scope = :scope
                              AND k.code_norm = :cn
                            LIMIT 16
                        """),
                        {"sid": revision.source_id, "fid": notice["id"], "scope": notice_scope, "cn": code_norm_n},
                    ).scalars().all()
                    for hp in he_rows:
                        adopt_candidates.append((hp, "tier2_same_source_he_code_norm"))
                    if len(code_norm_n) >= 8:
                        he_cross_rows = conn.execute(
                            text("""
                                SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                                FROM dom_notice_canonical_keys k
                                JOIN dom_facts df ON df.id = k.fact_id
                                JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                                WHERE k.source_id <> :sid
                                  AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                                  AND k.fact_id <> :fid
                                  AND k.scope = :scope
                                  AND k.code_high_entropy IS TRUE
                                  AND k.code_norm = :cn
                                  AND mv.content->>'classification' = 'public'
                                  AND mv.rights_tags = jsonb_build_array('public:' || k.source_id)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_fact_retractions fr
                                      WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                                  )
                                LIMIT 16
                            """),
                            {"sid": revision.source_id, "fid": notice["id"], "scope": notice_scope, "cn": code_norm_n},
                        ).scalars().all()
                        for hp in he_cross_rows:
                            adopt_candidates.append((hp, "tier2_cross_source_he_code_norm"))
                    if code_base_norm_n and len(code_base_norm_n) >= 8:
                        hb_rows = conn.execute(
                            text("""
                                SELECT DISTINCT COALESCE(k.project_id, cur.project_id) AS project_id
                                FROM dom_notice_canonical_keys k
                                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                                WHERE k.source_id = :sid
                                  AND COALESCE(k.project_id, cur.project_id) IS NOT NULL
                                  AND k.fact_id <> :fid
                                  AND k.scope = :scope
                                  AND (k.code_norm = :cb OR k.code_base_norm = :cb)
                                LIMIT 16
                            """),
                            {"sid": revision.source_id, "fid": notice["id"], "scope": notice_scope, "cb": code_base_norm_n},
                        ).scalars().all()
                        for hp in hb_rows:
                            adopt_candidates.append((hp, "tier2_same_source_he_code_base"))
            notice_sub = sub_tok_n or extract_subproject_or_lot_token(code_norm_n, title_val)
            core_title_n = normalize_core_title(title_val)
            seen_adopt: set[tuple[str, str]] = set()
            for cand_pid, cand_rule in adopt_candidates:
                cand_pid = _resolve_active_consolidated_project_id(conn, cand_pid)
                if not cand_pid or (cand_pid, cand_rule) in seen_adopt:
                    continue
                seen_adopt.add((cand_pid, cand_rule))
                prev_cand = fact_version(conn, cand_pid)
                if prev_cand is None or not _no_conflicting_uscc(conn, cand_pid, notice):
                    continue
                is_cross_cand = cand_rule in (
                    "tier2_cross_source_cluster_sibling",
                    "tier2_cross_source_he_code_norm",
                )
                if is_cross_cand:
                    p_tags = [t for t in (prev_cand.get("rights_tags") or ()) if isinstance(t, str)]
                    if prev_cand.get("classification") != "public" or not p_tags or any(
                        not t.startswith(("public:", "corpus:")) for t in p_tags
                    ):
                        continue
                max_days = 365.0 if cand_rule in (
                    "tier2_same_source_cluster_sibling",
                    "tier2_same_source_he_code_norm",
                    "tier2_same_source_he_code_base",
                    "tier2_cross_source_cluster_sibling",
                    "tier2_cross_source_he_code_norm",
                ) else 180.0
                if not _is_project_compatible_for_stitch(
                    prev_cand,
                    notice,
                    notice_scope=notice_scope,
                    notice_sub=notice_sub,
                    max_days=max_days,
                    allow_cross_source_public=is_cross_cand,
                ):
                    continue
                _compact_code = lambda s: re.sub(r"[-_—–\s/]+", "", s).upper()
                prev_pc_valid = _valid_project_code_obj(prev_cand.get("project_code"))
                prev_pc_val = (prev_pc_valid.get("value") or "").strip() if prev_pc_valid else ""
                prev_core = normalize_core_title(((prev_cand.get("title") or {}).get("value") or "").strip())
                cur_nt = notice.get("notice_type") or ""
                d_p = _member_or_project_dt(prev_cand)
                d_n = _member_order_dt(notice)
                max_cluster_days = 365.0 if cur_nt in ("award", "contract", "acceptance") else 180.0
                same_cluster_adopt = bool(
                    cand_rule in ("tier2_same_source_cluster_sibling", "tier2_cross_source_cluster_sibling")
                    and prev_pc_val
                    and raw_code_val
                    and d_p is not None
                    and d_n is not None
                    and abs((d_n - d_p).total_seconds()) / 86400.0 <= max_cluster_days
                    and (
                        _compact_code(prev_pc_val) == _compact_code(raw_code_val)
                        or (
                            core_title_n
                            and prev_core
                            and len(core_title_n) >= 8
                            and (prev_core == core_title_n or dice_3gram(prev_core, core_title_n) >= 0.85)
                        )
                    )
                )
                prev_meta = extract_search_metadata_fields(prev_cand)
                cur_meta = extract_search_metadata_fields(notice)
                prev_bgt = prev_meta.get("budget_cny")
                cur_bgt = cur_meta.get("budget_cny")
                prev_aw = prev_meta.get("award_amount_cny") if prev_meta.get("award_amount_cny") is not None else prev_meta.get("effective_amount_cny")
                cur_aw = cur_meta.get("award_amount_cny") if cur_meta.get("award_amount_cny") is not None else cur_meta.get("effective_amount_cny")
                amounts_compatible = True
                if isinstance(prev_bgt, (int, float)) and isinstance(cur_bgt, (int, float)) and prev_bgt > 0 and cur_bgt > 0:
                    if max(prev_bgt, cur_bgt) / min(prev_bgt, cur_bgt) > 2.5:
                        amounts_compatible = False
                elif isinstance(prev_aw, (int, float)) and isinstance(cur_aw, (int, float)) and prev_aw > 0 and cur_aw > 0:
                    if max(prev_aw, cur_aw) / min(prev_aw, cur_aw) > 2.5:
                        amounts_compatible = False

                cur_sb = _STAGE_BUCKET_BY_TYPE.get(cur_nt, cur_nt)
                prev_member_types = conn.execute(
                    text("""
                        SELECT DISTINCT mv.content->>'notice_type'
                        FROM dom_project_dependencies d
                        JOIN dom_facts mf ON mf.id = d.notice_id
                        JOIN dom_fact_versions mv ON mv.fact_id = d.notice_id AND mv.version = d.notice_version
                        WHERE d.project_id = :pid AND d.project_version = :ver
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                          )
                    """),
                    {"pid": cand_pid, "ver": prev_cand["version"]},
                ).scalars().all()
                prev_member_sbs = {_STAGE_BUCKET_BY_TYPE.get(mt, mt) for mt in prev_member_types if isinstance(mt, str) and mt}
                is_cross_stage = bool(prev_member_sbs) and (cur_sb not in prev_member_sbs)
                days_diff = abs((d_n - d_p).total_seconds()) / 86400.0 if (d_p is not None and d_n is not None) else None

                same_stage_dual_code = bool(
                    cand_rule in ("tier2_same_source_cluster_sibling", "tier3_same_source_buyer_title")
                    and prev_pc_val
                    and raw_code_val
                    and _compact_code(prev_pc_val) != _compact_code(raw_code_val)
                    and core_title_n
                    and prev_core == core_title_n
                    and len(core_title_n) >= 14
                    and days_diff is not None
                    and days_diff <= 14.0
                )
                prev_b_obj = _effective_buyer(prev_cand)
                prev_b_norm = normalize_buyer_equiv_name(prev_b_obj.get("name_raw")) or ""
                cur_b_norm = normalize_buyer_equiv_name(buyer_obj.get("name_raw")) or ""
                b_dice = dice_3gram(prev_b_norm, cur_b_norm) if (prev_b_norm and cur_b_norm) else 0.0
                buyer_equiv_ok = bool(
                    not prev_b_norm
                    or not cur_b_norm
                    or prev_b_norm == cur_b_norm
                    or prev_b_norm in cur_b_norm
                    or cur_b_norm in prev_b_norm
                    or b_dice >= 0.55
                )
                t_dice_stage = dice_3gram(prev_core, core_title_n) if (prev_core and core_title_n) else 0.0
                t_cont_stage = bool(
                    prev_core
                    and core_title_n
                    and min(len(prev_core), len(core_title_n)) >= 10
                    and (prev_core in core_title_n or core_title_n in prev_core)
                )
                same_source_stage_dual_code = bool(
                    cand_rule in ("tier2_same_source_cluster_sibling", "tier3_same_source_buyer_title")
                    and is_cross_stage
                    and prev_pc_val
                    and raw_code_val
                    and _compact_code(prev_pc_val) != _compact_code(raw_code_val)
                    and core_title_n
                    and prev_core
                    and len(core_title_n) >= 12
                    and (prev_core == core_title_n or (buyer_equiv_ok and len(prev_core) >= 12 and (t_dice_stage >= 0.88 or t_cont_stage)))
                    and amounts_compatible
                    and days_diff is not None
                    and days_diff <= 180.0
                )
                prev_stage = prev_cand.get("stage")
                is_award_contract_pair = (
                    (cur_nt == "contract" and prev_stage in ("awarded", "award"))
                    or (cur_nt == "award" and prev_stage in ("contracted", "contract"))
                )
                award_contract_dual_code = False
                if (
                    cand_rule in ("tier2_same_source_cluster_sibling", "tier3_same_source_buyer_title")
                    and is_award_contract_pair
                    and prev_pc_val
                    and raw_code_val
                    and _compact_code(prev_pc_val) != _compact_code(raw_code_val)
                    and d_p is not None
                    and d_n is not None
                ):
                    aw_dt, ct_dt = (d_n, d_p) if cur_nt == "award" else (d_p, d_n)
                    if -7.0 <= (ct_dt - aw_dt).total_seconds() / 86400.0 <= 180.0:
                        title_ok = bool(
                            core_title_n
                            and prev_core
                            and (
                                (prev_core == core_title_n and len(core_title_n) >= 12)
                                or dice_3gram(prev_core, core_title_n) >= 0.85
                            )
                        )
                        pw_set = {_canon.clean_org_name(w) for w in (prev_meta.get("winners") or ()) if _canon.clean_org_name(w)}
                        cw_set = {_canon.clean_org_name(w) for w in (cur_meta.get("winners") or ()) if _canon.clean_org_name(w)}
                        winner_amt_ok = bool(
                            pw_set
                            and cw_set
                            and (pw_set & cw_set)
                            and isinstance(prev_aw, (int, float))
                            and isinstance(cur_aw, (int, float))
                            and prev_aw > 0
                            and cur_aw > 0
                            and abs(prev_aw - cur_aw) / max(prev_aw, cur_aw) <= 0.01
                        )
                        award_contract_dual_code = title_ok or winner_amt_ok

                same_source_dual_code = same_stage_dual_code or same_source_stage_dual_code or award_contract_dual_code
                prev_cn, prev_cb, _, prev_he = normalize_project_code(prev_pc_val)
                t_dice_he = dice_3gram(prev_core, core_title_n) if (prev_core and core_title_n) else 0.0
                t_cont_he = bool(
                    prev_core and core_title_n and min(len(prev_core), len(core_title_n)) >= 10
                    and (prev_core in core_title_n or core_title_n in prev_core)
                )
                same_source_he_code_adopt = bool(
                    (buyer_equiv_ok or (not prev_b_norm or not cur_b_norm))
                    and prev_he
                    and is_he_n
                    and (days_diff is None or days_diff <= 365.0)
                    and (
                        (
                            cand_rule in (
                                "tier2_same_source_he_code_norm",
                                "tier2_same_source_cluster_sibling",
                                "tier2_cross_source_he_code_norm",
                                "tier2_cross_source_cluster_sibling",
                            )
                            and prev_cn
                            and prev_cn == code_norm_n
                            and (b_dice >= 0.55 or prev_b_norm in cur_b_norm or cur_b_norm in prev_b_norm or t_dice_he >= 0.50 or t_cont_he)
                        )
                        or (
                            cand_rule in ("tier2_same_source_he_code_base", "tier2_same_source_cluster_sibling")
                            and prev_cb
                            and code_base_norm_n
                            and len(prev_cb) >= 8
                            and prev_cb == code_base_norm_n
                            and (
                                prev_cn == prev_cb
                                or code_norm_n == code_base_norm_n
                                or (t_dice_he >= 0.80)
                            )
                            and (b_dice >= 0.65 or prev_b_norm in cur_b_norm or cur_b_norm in prev_b_norm or t_dice_he >= 0.60 or t_cont_he)
                        )
                    )
                )
                if prev_pc_valid is None or same_cluster_adopt or same_source_dual_code or same_source_he_code_adopt:
                    project_id = cand_pid
                    _record_project_key_alias(conn, namespace, buyer_key, code, project_id)
                    if cand_rule == "title_key_adoption":
                        fallback_rule = "tier2a_safe_late_code_adopted"
                    elif same_source_he_code_adopt:
                        fallback_rule = cand_rule
                    break
        if project_id is None:
            project_id = ids.new("pp")
            ins = conn.execute(
                text("""
                    INSERT INTO dom_project_keys VALUES (:n, :b, :c, :p, :r)
                    ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
                """),
                {"n": namespace, "b": buyer_key, "c": code, "p": project_id, "r": RULE},
            )
            if ins.rowcount == 0:
                existing_pid = conn.execute(
                    text("""
                        SELECT project_id FROM dom_project_keys
                        WHERE namespace = :n AND buyer_key = :b AND project_code = :c
                        LIMIT 1
                    """),
                    {"n": namespace, "b": buyer_key, "c": code},
                ).scalar_one_or_none()
                if existing_pid:
                    resolved_existing = _resolve_active_consolidated_project_id(conn, existing_pid)
                    project_id = resolved_existing or existing_pid
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + project_id})
        prev = fact_version(conn, project_id)
        proj_retracted = bool(
            prev is not None
            and conn.execute(
                text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                {"p": project_id, "v": prev["version"]},
            ).first()
        )
        existing_sk = conn.execute(text("SELECT source_key FROM dom_facts WHERE id=:p"), {"p": project_id}).scalar_one_or_none()
        members = (
            _active_project_dependency_members(conn, project_id, int(prev["version"]), is_retracted=proj_retracted)
            if prev
            else []
        )
        anchor_proj = (None if proj_retracted else prev) or {
            "id": project_id,
            "title": notice.get("title"),
            "buyer": _effective_buyer_opt(notice),
            "project_code": notice.get("project_code"),
            "location": notice.get("location"),
            "observed_at": notice.get("observed_at"),
            "first_published_at": notice.get("published_at"),
        }
        pending_buyer_sibs = _find_pending_buyer_siblings(
            conn,
            revision.source_id,
            notice,
            namespace=namespace,
            anchor_project=anchor_proj,
            inferred_uscc=inferred_uscc,
        )
        combined_members = [*members, *pending_buyer_sibs]
        project = _write_project(
            conn,
            revision,
            notice,
            project_id,
            combined_members,
            prev,
            namespace,
            existing_sk or lock,
            body_prev=None if proj_retracted else prev,
            force_write=proj_retracted,
            extra_derivation_key={"revive": revision.id, "from_version": prev["version"]} if proj_retracted else None,
        )
        active_project = project or prev
        if active_project:
            if pending_buyer_sibs:
                _confirm_reverse_linked_siblings(
                    conn,
                    pending_buyer_sibs,
                    source_id=revision.source_id,
                    identity=identity,
                    project_id=project_id,
                    active_project=active_project,
                    eff_rule=resolution_rule or RULE,
                    fallback_rule="reverse_link_pending_buyer",
                )
            merged_members = list({m["id"]: m for m in [*combined_members, notice]}.values())
            _sync_notices_current_project(conn, project_id, active_project, members=merged_members)
        if project and (not prev or prev["stage"] != project["stage"]):
            _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                  **{"from": prev["stage"] if prev else None, "to": project["stage"]})
    elif not stage_refreshed and status in ("pending_buyer", "pending_project_code", "pending_conflicting_code"):
        fb = _resolve_fallback_project_id(conn, revision.source_id, notice, status)
        if fb is not None:
            fb_pid, cand_method, cand_conf, cand_rule = fb
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + fb_pid})
            prev = fact_version(conn, fb_pid)
            fb_retracted = bool(
                prev is not None
                and conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                    {"p": fb_pid, "v": prev["version"]},
                ).first()
            )
            proj_row = conn.execute(text("SELECT source_id, source_key FROM dom_facts WHERE id=:p"), {"p": fb_pid}).first()
            title_val = ((notice.get("title") or {}).get("value") or "").strip()
            raw_code = (notice.get("project_code") or {}).get("value") or (notice.get("notice_code") or {}).get("value")
            code_norm, _, sub_tok, _ = normalize_project_code(raw_code)
            notice_sub = sub_tok or extract_subproject_or_lot_token(code_norm, title_val)
            max_days = 365.0 if cand_method == "project_code" or cand_rule in ("tier4_amendment_orig_code", "tier2_cross_source_cluster_sibling") else 180.0
            if prev and not fb_retracted and proj_row and _is_project_compatible_for_stitch(
                prev,
                notice,
                notice_scope=classify_project_scope(title_val),
                notice_sub=notice_sub,
                max_days=max_days,
                allow_cross_source_public=(cand_rule in ("tier1b_cross_source_high_entropy_code", "tier2_cross_source_high_entropy_code", "tier2b_cross_source_title_for_pending_buyer", "tier2_cross_source_cluster_sibling")),
            ) and _no_conflicting_uscc(conn, fb_pid, notice):
                members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d
                    JOIN dom_facts mf ON mf.id = d.notice_id
                    JOIN dom_fact_versions v ON v.fact_id=d.notice_id AND v.version=d.notice_version
                    WHERE d.project_id=:p AND d.project_version=:v
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                      )"""),
                    {"p": fb_pid, "v": prev["version"]}).scalars().all()
                project = _write_project(conn, revision, notice, fb_pid, members, prev, proj_row.source_id, proj_row.source_key)
                active_project = project or prev
                project_id = fb_pid
                status = "confirmed"
                link_method = cand_method
                link_confidence = cand_conf
                fallback_rule = cand_rule
                if active_project:
                    merged_members = list({m["id"]: m for m in [*members, notice]}.values())
                    _sync_notices_current_project(conn, project_id, active_project, members=merged_members)
                if project and (not prev or prev["stage"] != project["stage"]):
                    _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                          **{"from": prev["stage"] if prev else None, "to": project["stage"]})
        elif status == "pending_project_code":
            title_id, _ = _title_fallback_identity(revision, notice, buyer_uscc_override=inferred_uscc)
            if title_id is not None:
                ns_t, bk_t, t_code = title_id
                t_lock = json.dumps(title_id, ensure_ascii=False)
                cand_t_bks = _candidate_buyer_keys(buyer_obj, bk_t)
                t_lock_keys = [json.dumps((ns_t, bk, t_code), ensure_ascii=False) for bk in cand_t_bks]
                conn.execute(
                    text("""
                        SELECT pg_advisory_xact_lock(h)
                        FROM (
                            SELECT DISTINCT hashtext('pp:' || k) AS h
                            FROM unnest(CAST(:ks AS text[])) AS k
                            ORDER BY h
                        ) t
                    """),
                    {"ks": t_lock_keys},
                )
                title_val = ((notice.get("title") or {}).get("value") or "").strip()
                notice_scope = classify_project_scope(title_val)
                notice_sub = extract_subproject_or_lot_token(None, title_val)
                t_rows = _lookup_project_keys(conn, ns_t, cand_t_bks, t_code)
                t_prio = {bk: i for i, bk in enumerate(cand_t_bks)}
                matched_t_pid: str | None = None
                at_cap = False
                for r in sorted(t_rows, key=lambda row: t_prio.get(row.buyer_key, 999)):
                    resolved_t_pid = _resolve_active_consolidated_project_id(conn, r.project_id)
                    if not resolved_t_pid:
                        continue
                    prev_t = fact_version(conn, resolved_t_pid)
                    if _no_conflicting_uscc(conn, resolved_t_pid, notice) and _is_project_compatible_for_stitch(
                        prev_t,
                        notice,
                        notice_scope=notice_scope,
                        notice_sub=notice_sub,
                        max_days=180.0,
                    ):
                        if (
                            isinstance(prev_t, dict)
                            and _valid_project_code_obj(prev_t.get("project_code")) is None
                            and len(prev_t.get("notice_ids") or ()) >= 20
                        ):
                            at_cap = True
                            continue
                        matched_t_pid = resolved_t_pid
                        break
                pending_siblings: list[dict] = []
                if matched_t_pid is None and not at_cap:
                    for raw_cl_pid in resolve_same_source_cluster_siblings(conn, revision.source_id, notice):
                        cl_pid = _resolve_active_consolidated_project_id(conn, raw_cl_pid)
                        if not cl_pid:
                            continue
                        prev_cl = fact_version(conn, cl_pid)
                        if _no_conflicting_uscc(conn, cl_pid, notice) and _is_project_compatible_for_stitch(
                            prev_cl,
                            notice,
                            notice_scope=notice_scope,
                            notice_sub=notice_sub,
                            max_days=180.0,
                        ):
                            matched_t_pid = cl_pid
                            _record_project_key_alias(conn, ns_t, bk_t, t_code, cl_pid)
                            break
                is_pure_public = (
                    notice.get("classification") == "public"
                    and sorted(notice.get("rights_tags") or ()) == [f"public:{revision.source_id}"]
                )
                if matched_t_pid is None and not at_cap and is_pure_public:
                    for raw_cl_pid in resolve_same_source_cluster_siblings(conn, revision.source_id, notice, same_source=False):
                        cl_pid = _resolve_active_consolidated_project_id(conn, raw_cl_pid)
                        if not cl_pid:
                            continue
                        prev_cl = fact_version(conn, cl_pid)
                        if (
                            _is_public_only_project(prev_cl)
                            and _no_conflicting_uscc(conn, cl_pid, notice)
                            and _is_project_compatible_for_stitch(
                                prev_cl,
                                notice,
                                notice_scope=notice_scope,
                                notice_sub=notice_sub,
                                max_days=180.0,
                                allow_cross_source_public=True,
                            )
                        ):
                            matched_t_pid = cl_pid
                            _record_project_key_alias(conn, ns_t, bk_t, t_code, cl_pid)
                            break
                if matched_t_pid is None and not at_cap:
                    pending_siblings = _find_pending_title_siblings(
                        conn,
                        revision.source_id,
                        notice,
                        title_id=title_id,
                        cand_bks=cand_t_bks,
                        inferred_uscc=inferred_uscc,
                    )
                if matched_t_pid is not None or not at_cap:
                    if matched_t_pid is None:
                        matched_t_pid = ids.new("pp")
                        ins_t = conn.execute(
                            text("""
                                INSERT INTO dom_project_keys VALUES (:n, :b, :c, :p, :r)
                                ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
                            """),
                            {"n": ns_t, "b": bk_t, "c": t_code, "p": matched_t_pid, "r": RULE},
                        )
                        if ins_t.rowcount == 0:
                            existing_t = conn.execute(
                                text("""
                                    SELECT project_id FROM dom_project_keys
                                    WHERE namespace = :n AND buyer_key = :b AND project_code = :c
                                    LIMIT 1
                                """),
                                {"n": ns_t, "b": bk_t, "c": t_code},
                            ).scalar_one_or_none()
                            if existing_t:
                                matched_t_pid = _resolve_active_consolidated_project_id(conn, existing_t) or existing_t
                    project_id = matched_t_pid
                    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + project_id})
                    prev = fact_version(conn, project_id)
                    proj_t_retracted = bool(
                        prev is not None
                        and conn.execute(
                            text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                            {"p": project_id, "v": prev["version"]},
                        ).first()
                    )
                    existing_sk = conn.execute(text("SELECT source_key FROM dom_facts WHERE id=:p"), {"p": project_id}).scalar_one_or_none()
                    members = (
                        _active_project_dependency_members(
                            conn, project_id, int(prev["version"]), is_retracted=proj_t_retracted
                        )
                        if prev
                        else []
                    )
                    anchor_t = (None if proj_t_retracted else prev) or {
                        "id": project_id,
                        "title": notice.get("title"),
                        "buyer": _effective_buyer_opt(notice),
                        "project_code": notice.get("project_code"),
                        "location": notice.get("location"),
                        "observed_at": notice.get("observed_at"),
                        "first_published_at": notice.get("published_at"),
                    }
                    extra_buyer_sibs = _find_pending_buyer_siblings(
                        conn,
                        revision.source_id,
                        notice,
                        namespace=ns_t,
                        anchor_project=anchor_t,
                        inferred_uscc=inferred_uscc,
                    )
                    sib_title_ids = {s["id"] for s in pending_siblings if isinstance(s, dict) and s.get("id")}
                    extra_buyer_sibs = [s for s in extra_buyer_sibs if isinstance(s, dict) and s.get("id") not in sib_title_ids]
                    combined_members = [*members, *pending_siblings, *extra_buyer_sibs]
                    project = _write_project(
                        conn,
                        revision,
                        notice,
                        project_id,
                        combined_members,
                        prev,
                        ns_t,
                        existing_sk or t_lock,
                        body_prev=None if proj_t_retracted else prev,
                        force_write=proj_t_retracted,
                        extra_derivation_key={"revive": revision.id, "from_version": prev["version"]} if proj_t_retracted else None,
                    )
                    active_project = project or prev
                    status = "confirmed"
                    link_method = "attribute_match"
                    link_confidence = 0.90
                    fallback_rule = "tier2a_safe_title_key"
                    if active_project:
                        eff_rule = resolution_rule or RULE
                        _confirm_reverse_linked_siblings(
                            conn,
                            pending_siblings,
                            source_id=revision.source_id,
                            identity=title_id,
                            project_id=project_id,
                            active_project=active_project,
                            eff_rule=eff_rule,
                            fallback_rule="tier2a_safe_title_key_sibling",
                        )
                        _confirm_reverse_linked_siblings(
                            conn,
                            extra_buyer_sibs,
                            source_id=revision.source_id,
                            identity=title_id,
                            project_id=project_id,
                            active_project=active_project,
                            eff_rule=eff_rule,
                            fallback_rule="reverse_link_pending_buyer",
                        )
                        merged_members = list({m["id"]: m for m in [*combined_members, notice]}.values())
                        _sync_notices_current_project(conn, project_id, active_project, members=merged_members)
                    if project and (not prev or prev["stage"] != project["stage"]):
                        _emit(conn, "project.stage_changed", notice, project_id, project["rights_tags"],
                              **{"from": prev["stage"] if prev else None, "to": project["stage"]})
    if project_id is None and status in ("pending_buyer", "pending_project_code", "pending_conflicting_code"):
        boot = _bootstrap_cluster_project(
            conn,
            revision,
            notice,
            resolution_rule=resolution_rule,
            allow_singleton_optional_buyer=allow_singleton_optional_buyer,
        )
        if boot is not None:
            project_id, active_project, created_via_cluster = boot
            project = active_project if created_via_cluster else None
            status = "confirmed"
            link_method = "attribute_match"
            link_confidence = 0.88
            fallback_rule = "tier2c_cluster_bootstrap"

    reason = {"rule": resolution_rule or RULE, "source_id": revision.source_id, "identity": identity,
              "project_code": notice.get("project_code"), "buyer": notice.get("buyer"),
              "project_version": active_project["version"] if active_project else None,
              "lots": "unconfirmed: no cross-notice lot evidence"}
    if fallback_rule is not None:
        reason["fallback_rule"] = fallback_rule
    if resolution_rule is not None:
        conn.execute(text("""
            INSERT INTO dom_notice_link_resolutions (notice_id, notice_version, rule_version, project_id, status, reason)
            VALUES (:n, :v, :r, :p, :s, CAST(:reason AS jsonb))
            ON CONFLICT (notice_id, notice_version, rule_version) DO NOTHING
        """), {"n": notice["id"], "v": notice["version"], "r": resolution_rule,
               "p": project_id, "s": status, "reason": json.dumps(reason, ensure_ascii=False)})
        if project_id:
            conn.execute(
                text("""
                    UPDATE dom_notice_canonical_keys
                    SET project_id = :pid, updated_at = now()
                    WHERE fact_id = :fid AND project_id IS NULL
                """),
                {"pid": project_id, "fid": notice["id"]},
            )
            _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                  method=link_method, confidence=link_confidence, status="confirmed")
            if notice["notice_type"] == "award":
                _emit(conn, "result.published", notice, project_id, active_project["rights_tags"], stage="award", lot_ids=[])
    else:
        conn.execute(text("INSERT INTO dom_notice_links VALUES (:n,:v,:p,:s,CAST(:r AS jsonb))"),
                     {"n": notice["id"], "v": notice["version"], "p": project_id, "s": status,
                      "r": json.dumps(reason, ensure_ascii=False)})
        if notice["version"] == 1:
            event_rights = active_project["rights_tags"] if active_project else notice["rights_tags"]
            _emit(conn, "notice.published", notice, project_id, event_rights, notice_type=notice["notice_type"])
            if project_id:
                _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                      method=link_method, confidence=link_confidence, status="confirmed")
            if notice["notice_type"] == "award":
                _emit(conn, "result.published", notice, project_id, event_rights, stage="award", lot_ids=[])
        elif project_id:
            _emit(conn, "project.linked", notice, project_id, active_project["rights_tags"],
                  method=link_method, confidence=link_confidence, status="confirmed")


def _synth_project_members(members: list[dict]) -> list[dict]:
    """Filter out staged/revoked members when >=1 active member exists, preserving pure-staged clusters."""
    excluded_sources = load_default_excluded_sources()
    excluded_tags = {f"public:{s}" for s in excluded_sources}
    if not excluded_tags:
        return members
    active_members = [m for m in members if not (set(m.get("rights_tags") or ()) & excluded_tags)]
    return active_members if active_members and len(active_members) < len(members) else members


def _attach_portal_published_dates(
    conn,
    members: list[dict],
    *,
    revision=None,
    notice_id: str | None = None,
) -> list[dict]:
    """Attach portal_list publication dates as transient _portal_published_at on undated members only."""
    undated_ids = sorted({
        m["id"]
        for m in members
        if isinstance(m, dict) and _valid_pub_dt(m) is None and isinstance(m.get("id"), str)
    })
    if not undated_ids:
        return members
    portal_map: dict[str, datetime] = {}
    rows = conn.execute(
        text("""
            SELECT fact_id, published_at
            FROM dom_proc_notices_current
            WHERE fact_id = ANY(:fids)
              AND published_at_source = 'portal_list'
              AND published_at IS NOT NULL
        """),
        {"fids": undated_ids},
    ).all()
    for r in rows:
        dt = r.published_at
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            portal_map[str(r.fact_id)] = dt
    if notice_id and notice_id in undated_ids and notice_id not in portal_map and revision is not None:
        rev_pub = getattr(revision, "published_on", None)
        if rev_pub is not None:
            try:
                from datetime import date as _date
                if isinstance(rev_pub, datetime):
                    d_obj = rev_pub.date()
                elif isinstance(rev_pub, _date):
                    d_obj = rev_pub
                else:
                    d_obj = _date.fromisoformat(str(rev_pub).strip()[:10])
                portal_map[notice_id] = datetime(
                    d_obj.year, d_obj.month, d_obj.day, tzinfo=timezone(timedelta(hours=8))
                ).astimezone(timezone.utc)
            except (TypeError, ValueError):
                pass
    if not portal_map:
        return members
    out: list[dict] = []
    for m in members:
        if isinstance(m, dict) and (pdt := portal_map.get(str(m.get("id") or ""))) is not None:
            out.append({**m, "_portal_published_at": pdt.isoformat()})
        else:
            out.append(m)
    return out


def _attach_member_ledger_meta(conn, members: list[dict]) -> list[dict]:
    """Attach transient _is_content_dup/_source_tier/_source_id/_observed_at for ProjectLedgerReducer parity."""
    missing_fids = sorted({
        str(m["id"])
        for m in members
        if isinstance(m, dict)
        and isinstance(m.get("id"), str)
        and ("_is_content_dup" not in m or "_source_tier" not in m)
    })
    if not missing_fids:
        return members
    meta_rows = conn.execute(
        text("""
            SELECT df.id AS fact_id,
                   COALESCE(m.is_content_dup, false) AS is_content_dup,
                   COALESCE(k.source_tier, 3) AS source_tier,
                   COALESCE(cur.source_id, df.source_id) AS cur_source_id,
                   cur.first_observed_at AS cur_observed_at
            FROM dom_facts df
            LEFT JOIN dom_project_cluster_members m ON m.fact_id = df.id
            LEFT JOIN dom_notice_canonical_keys k ON k.fact_id = df.id
            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = df.id
            WHERE df.id = ANY(:fids)
        """),
        {"fids": missing_fids},
    ).mappings().all()
    meta_map = {str(r["fact_id"]): r for r in meta_rows}
    if not meta_map:
        return members
    out: list[dict] = []
    for m in members:
        if isinstance(m, dict) and (r := meta_map.get(str(m.get("id") or ""))) is not None and (
            "_is_content_dup" not in m or "_source_tier" not in m
        ):
            extras: dict[str, object] = {
                "_is_content_dup": bool(r["is_content_dup"]),
                "_source_tier": int(r["source_tier"] or 3),
                "_source_id": str(r["cur_source_id"] or ""),
            }
            if r["cur_observed_at"] is not None:
                odt = r["cur_observed_at"]
                if isinstance(odt, datetime):
                    if odt.tzinfo is None:
                        odt = odt.replace(tzinfo=timezone.utc)
                    extras["_observed_at"] = odt.isoformat()
                else:
                    extras["_observed_at"] = str(odt)
            out.append({**m, **extras})
        else:
            out.append(m)
    return out


def _write_project(
    conn,
    revision,
    notice,
    project_id,
    members,
    prev,
    source_id,
    source_key,
    *,
    body_prev: dict | None | object = ...,
    force_write: bool = False,
    extra_derivation_key: object = None,
):
    """唯一采购投影写入原语；refs是同次写入deps的公开投影。"""
    members = _attach_portal_published_dates(
        conn,
        list({m["id"]: m for m in [*members, notice]}.values()),
        revision=revision,
        notice_id=notice["id"],
    )
    members = _attach_member_ledger_meta(conn, members)
    members = sorted(
        members,
        key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
    )
    synth_members = _synth_project_members(members)
    eff_body_prev = prev if body_prev is ... else body_prev
    body = _build_project_body(synth_members, project_id, prev=eff_body_prev)
    rights = sorted({tag for n in synth_members for tag in n["rights_tags"]})
    deriv_parts: list[object] = [
        RULE,
        [(n["id"], n["version"]) for n in synth_members],
        fingerprint({"body": body, "rights_tags": rights}),
    ]
    if extra_derivation_key is not None:
        deriv_parts.append(extra_derivation_key)
    derivation = hashlib.sha256(
        json.dumps(deriv_parts, sort_keys=True).encode()
    ).hexdigest()
    if prev is not None and conn.execute(
        text("""
            SELECT 1 FROM dom_fact_versions
            WHERE fact_id = :f AND revision_ref = :exr AND derivation_key = :dk
            LIMIT 1
        """),
        {"f": project_id, "exr": revision.id, "dk": derivation},
    ).first() is not None:
        deriv_parts.append({"from_version": prev["version"]})
        derivation = hashlib.sha256(
            json.dumps(deriv_parts, sort_keys=True).encode()
        ).hexdigest()
    project = write_version(conn, revision, body, fact_id=project_id, version=prev["version"] if prev else 0,
                            prev=prev, object_type=PROJECT_TYPE, model=models.ProcurementProject,
                            schema_version="1.4.0" if "buyer" in body else "1.5.0", source_id=source_id, source_key=source_key,
                            derivation_key=derivation, rights_tags=rights, compare_evidence=True, defer_closure=True,
                            force_write=force_write)
    if project:
        for member in synth_members:
            conn.execute(text("INSERT INTO dom_project_dependencies VALUES (:p,:v,:n,:nv)"),
                         {"p": project_id, "v": project["version"], "n": member["id"], "nv": member["version"]})
        from . import requirements
        from miaoqia.evidence.api import Unbound
        try:
            _TRANSIENT_MEMBER_KEYS = ("_portal_published_at", "_is_content_dup", "_source_tier", "_source_id", "_observed_at")
            closure_members = [
                ({k: v for k, v in m.items() if k not in _TRANSIENT_MEMBER_KEYS} if any(tk in m for tk in _TRANSIENT_MEMBER_KEYS) else m)
                for m in synth_members
            ]
            closure = requirements.members(conn, closure_members)
        except Unbound:
            pass  # Legacy members stay local-only until explicit, proven backfill.
        else:
            requirements.put(conn, project, closure)
        ac_val = (body.get("approval_code") or {}).get("value") if isinstance(body.get("approval_code"), dict) else None
        if not (isinstance(ac_val, str) and len(ac_val.strip()) >= 10):
            for _m in synth_members:
                if not isinstance(_m, dict):
                    continue
                for _fld in ("approval_code", "project_code", "notice_code"):
                    _cand = (_m.get(_fld) or {}).get("value") if isinstance(_m.get(_fld), dict) else None
                    if isinstance(_cand, str) and is_ndrc_approval_code(_cand.strip()):
                        ac_val = _cand.strip()
                        break
                if isinstance(ac_val, str) and len(ac_val.strip()) >= 10:
                    break
        if isinstance(ac_val, str) and len(ac_val.strip()) >= 10:
            conn.execute(
                text("""
                    INSERT INTO public.dom_project_approval_codes (project_id, approval_code)
                    VALUES (:pid, :ac)
                    ON CONFLICT (project_id) DO UPDATE
                    SET approval_code = EXCLUDED.approval_code,
                        recorded_at = now()
                    WHERE dom_project_approval_codes.approval_code IS DISTINCT FROM EXCLUDED.approval_code
                """),
                {"pid": project_id, "ac": ac_val.strip()},
            )
        else:
            conn.execute(
                text("DELETE FROM public.dom_project_approval_codes WHERE project_id = :pid"),
                {"pid": project_id},
            )
    return project


def retract_or_shrink_project(
    conn,
    project_id: str,
    *,
    reason_code: str = "project_consolidated",
) -> str:
    """Retract an emptied pp_ project or shrink a partially vacated pp_ project in-transaction.

    Caller must already hold pg_advisory_xact_lock('pp-id:' || project_id).
    Returns one of: 'retracted', 'shrunk', 'already_retracted', 'missing'.
    """
    proj_row = conn.execute(
        text("SELECT id, current_version, source_id, source_key FROM dom_facts WHERE id = :p AND object_type = :t"),
        {"p": project_id, "t": PROJECT_TYPE},
    ).one_or_none()
    if proj_row is None:
        return "missing"
    already_retracted = conn.execute(
        text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
        {"p": project_id, "v": proj_row.current_version},
    ).scalar_one_or_none()
    if already_retracted is not None:
        return "already_retracted"
    prev_row = conn.execute(
        text("""
            SELECT version, snapshot_ref, revision_ref, content
            FROM dom_fact_versions
            WHERE fact_id = :p AND version = :v
        """),
        {"p": project_id, "v": proj_row.current_version},
    ).one_or_none()
    if prev_row is None:
        return "missing"
    prev = prev_row.content

    remaining_members = sorted(
        conn.execute(
            text("""
                SELECT v.content
                FROM dom_proc_notices_current cur
                JOIN dom_facts mf ON mf.id = cur.fact_id
                JOIN dom_fact_versions v ON v.fact_id = mf.id AND v.version = mf.current_version
                WHERE cur.project_id = :p
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                  )
            """),
            {"p": project_id},
        ).scalars().all(),
        key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
    )
    if not remaining_members:
        conn.execute(
            text("""
                INSERT INTO dom_fact_retractions (fact_id, fact_version, snapshot_ref, revision_ref, reason_code)
                VALUES (:fid, :fv, :sr, :rr, :rc)
                ON CONFLICT (fact_id) DO UPDATE
                SET fact_version = EXCLUDED.fact_version,
                    snapshot_ref = EXCLUDED.snapshot_ref,
                    revision_ref = EXCLUDED.revision_ref,
                    reason_code = EXCLUDED.reason_code,
                    retracted_at = now()
            """),
            {
                "fid": project_id,
                "fv": int(prev_row.version),
                "sr": prev_row.snapshot_ref,
                "rr": prev_row.revision_ref,
                "rc": reason_code,
            },
        )
        conn.execute(
            text("DELETE FROM public.dom_project_approval_codes WHERE project_id = :pid"),
            {"pid": project_id},
        )
        ev_data = {
            "info_domain": "INF-PROC",
            "fact_id": project_id,
            "fact_version": int(prev_row.version),
            "object_type": PROJECT_TYPE,
            "snapshot_ref": prev_row.snapshot_ref,
            "revision_ref": prev_row.revision_ref,
            "reason_code": reason_code,
        }
        payloads.validator(FACT_RETRACTED, {}).validate(ev_data)
        writer.append(
            conn,
            outbox.Event(
                type=FACT_RETRACTED,
                subject=project_id,
                partition_key=project_id,
                data=ev_data,
            ),
        )
        return "retracted"

    selected = _selected_title_member(remaining_members)
    rights = sorted({tag for m in remaining_members for tag in (m.get("rights_tags") or ())})
    obs_dt = _instant_dt(selected.get("observed_at")) or datetime.now(timezone.utc)
    rev_proxy = SimpleNamespace(
        id=selected["revision_ref"],
        pack_id="INF-PROC",
        snapshot_ref=selected["snapshot_ref"],
        observed_at=obs_dt,
        rights_tags=rights,
    )
    project = _write_project(
        conn,
        rev_proxy,
        selected,
        project_id,
        remaining_members,
        prev,
        proj_row.source_id,
        proj_row.source_key,
        body_prev=None,
        force_write=True,
        extra_derivation_key={"shrink": reason_code, "remaining": len(remaining_members), "from_version": prev["version"]},
    )
    active = project or prev
    _sync_notices_current_project(conn, project_id, active, members=remaining_members)
    if project and prev.get("stage") != project.get("stage"):
        _emit(
            conn,
            "project.stage_changed",
            selected,
            project_id,
            project["rights_tags"],
            **{"from": prev.get("stage"), "to": project["stage"]},
        )
    return "shrunk"


def converge_projects_on_notice_retraction(
    conn,
    *,
    notice_fact_id: str,
    revision_ref: str,
    reason_code: str,
) -> list[str]:
    """Converge all current procurement projects referencing a retracted notice."""
    pids = list(
        conn.execute(
            text("""
                SELECT DISTINCT df.id AS project_id
                FROM dom_project_dependencies d
                JOIN dom_facts df
                  ON df.id = d.project_id
                 AND df.current_version = d.project_version
                WHERE d.notice_id = :nid
                  AND df.info_domain = 'INF-PROC'
                  AND df.object_type = 'tendering.procurement_project'
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                  )
                ORDER BY df.id
            """),
            {"nid": notice_fact_id},
        ).scalars().all()
    )
    if not pids:
        return []
    for pid in pids:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + pid})

    affected: list[str] = []
    for pid in pids:
        proj_row = conn.execute(
            text("SELECT id, current_version, source_id, source_key FROM dom_facts WHERE id = :p"),
            {"p": pid},
        ).one_or_none()
        if proj_row is None:
            continue
        already_retracted = conn.execute(
            text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
            {"p": pid, "v": proj_row.current_version},
        ).scalar_one_or_none()
        if already_retracted is not None:
            continue
        prev_row = conn.execute(
            text("""
                SELECT version, snapshot_ref, content
                FROM dom_fact_versions
                WHERE fact_id = :p AND version = :v
            """),
            {"p": pid, "v": proj_row.current_version},
        ).one_or_none()
        if prev_row is None:
            continue
        prev = prev_row.content

        remaining_members = sorted(
            conn.execute(
                text("""
                    SELECT DISTINCT ON (d.notice_id) v.content
                    FROM dom_project_dependencies d
                    JOIN dom_facts mf ON mf.id = d.notice_id
                    JOIN dom_fact_versions v ON v.fact_id = mf.id AND v.version = mf.current_version
                    WHERE d.project_id = :p
                      AND d.project_version = :v
                      AND d.notice_id <> :nid
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
                      )
                    ORDER BY d.notice_id, d.notice_version DESC
                """),
                {"p": pid, "v": prev["version"], "nid": notice_fact_id},
            ).scalars().all(),
            key=lambda n: (_member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc), n["id"]),
        )
        affected.append(pid)

        if not remaining_members:
            conn.execute(
                text("""
                    INSERT INTO dom_fact_retractions (fact_id, fact_version, snapshot_ref, revision_ref, reason_code)
                    VALUES (:fid, :fv, :sr, :rr, :rc)
                    ON CONFLICT (fact_id) DO UPDATE
                    SET fact_version = EXCLUDED.fact_version,
                        snapshot_ref = EXCLUDED.snapshot_ref,
                        revision_ref = EXCLUDED.revision_ref,
                        reason_code = EXCLUDED.reason_code,
                        retracted_at = now()
                """),
                {
                    "fid": pid,
                    "fv": prev["version"],
                    "sr": prev_row.snapshot_ref,
                    "rr": revision_ref,
                    "rc": reason_code,
                },
            )
            conn.execute(
                text("DELETE FROM public.dom_project_approval_codes WHERE project_id = :pid"),
                {"pid": pid},
            )
            ev_data = {
                "info_domain": "INF-PROC",
                "fact_id": pid,
                "fact_version": prev["version"],
                "object_type": PROJECT_TYPE,
                "snapshot_ref": prev_row.snapshot_ref,
                "revision_ref": revision_ref,
                "reason_code": reason_code,
            }
            payloads.validator(FACT_RETRACTED, {}).validate(ev_data)
            writer.append(
                conn,
                outbox.Event(
                    type=FACT_RETRACTED,
                    subject=pid,
                    partition_key=pid,
                    data=ev_data,
                ),
            )
            continue

        selected = _selected_title_member(remaining_members)
        rights = sorted({tag for m in remaining_members for tag in (m.get("rights_tags") or ())})
        obs_dt = _instant_dt(selected.get("observed_at")) or datetime.now(timezone.utc)
        rev_proxy = SimpleNamespace(
            id=selected["revision_ref"],
            pack_id="INF-PROC",
            snapshot_ref=selected["snapshot_ref"],
            observed_at=obs_dt,
            rights_tags=rights,
        )
        project = _write_project(
            conn,
            rev_proxy,
            selected,
            pid,
            remaining_members,
            prev,
            proj_row.source_id,
            proj_row.source_key,
            body_prev=None,
            force_write=True,
            extra_derivation_key={"retract": revision_ref, "from_version": prev["version"]},
        )
        active = project or prev
        _sync_notices_current_project(conn, pid, active, members=remaining_members)
        if project and prev.get("stage") != project.get("stage"):
            _emit(
                conn,
                "project.stage_changed",
                selected,
                pid,
                project["rights_tags"],
                **{"from": prev.get("stage"), "to": project["stage"]},
            )
    return affected


def refresh_enriched_member(conn, revision, notice, receipt):
    """只从本事务已持久化receipt读取source-base；不接受请求传入trusted布尔值。"""
    proof = conn.execute(text("SELECT * FROM dom_enrichment_receipts WHERE run_key=:r AND notice_id=:n AND output_version=:v"),
                         {"r": receipt, "n": notice["id"], "v": notice["version"]}).mappings().one()
    base = fact_version(conn, notice["id"], proof["source_base_version"])
    root_link = conn.execute(text("SELECT * FROM dom_notice_links WHERE notice_id=:n AND notice_version=:v"),
                             {"n": notice["id"], "v": base["version"]}).mappings().one_or_none()
    if root_link is None or root_link["status"] != "confirmed":
        res_link = conn.execute(text("""
            SELECT project_id, status FROM dom_notice_link_resolutions
            WHERE notice_id=:n AND notice_version=:v AND status='confirmed'
            ORDER BY recorded_at DESC LIMIT 1
        """), {"n": notice["id"], "v": base["version"]}).mappings().first()
        if res_link is not None:
            root_link = res_link
    identity_fields = lambda n: (n["notice_type"], n.get("project_code", {}).get("value"),
                                n.get("buyer", {}).get("name_raw"), n.get("buyer", {}).get("uscc"))
    if identity_fields(base) != identity_fields(notice) or base["revision_ref"] != notice["revision_ref"]:
        raise ValueError("增强不得改变来源身份")
    project_id, project = None, None
    if root_link and root_link["status"] == "confirmed" and root_link["project_id"]:
        project_id = root_link["project_id"]
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "pp-id:" + project_id})
        prev = fact_version(conn, project_id)
        # 正常聚合和刷新还需共用同一个身份锁，调用方已先持有source→identity锁。
        row = conn.execute(text("SELECT source_id,source_key FROM dom_facts WHERE id=:p"), {"p": project_id}).one()
        members = conn.execute(text("""SELECT v.content FROM dom_project_dependencies d
            JOIN dom_facts mf ON mf.id = d.notice_id
            JOIN dom_fact_versions v ON v.fact_id=d.notice_id AND v.version=d.notice_version
            WHERE d.project_id=:p AND d.project_version=:v
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = mf.id AND fr.fact_version >= mf.current_version
              )"""),
            {"p": project_id, "v": prev["version"]}).scalars().all()
        if notice["id"] not in {m["id"] for m in members}:
            raise ValueError("source-base不是已接受项目成员")
        project = _write_project(conn, revision, notice, project_id, members, prev, row.source_id, row.source_key)
        active = project or prev
        if active:
            merged_members = list({m["id"]: m for m in [*members, notice]}.values())
            _sync_notices_current_project(conn, project_id, active, members=merged_members)
    reason = {"rule": RULE, "enrichment_receipt": receipt, "source_base_version": base["version"],
              "project_version": project["version"] if project else None}
    conn.execute(text("INSERT INTO dom_notice_links VALUES (:n,:v,:p,:s,CAST(:r AS jsonb))"),
                 {"n": notice["id"], "v": notice["version"], "p": project_id,
                  "s": "confirmed" if project_id else "pending_revision", "r": json.dumps(reason)})
