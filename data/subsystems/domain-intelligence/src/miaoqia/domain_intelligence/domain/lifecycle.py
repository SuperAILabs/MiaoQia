"""Single deterministic lifecycle stage policy shared across clustering, projection, and project materialization.

Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 pure).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import extract_explicit_lot_key
from miaoqia.sdk.title_parser import is_ancillary_utility_sublot_title

from .project_lots import LotKeyCanonicalizer
from .stage_classification import DEFAULT_STAGE_CLASSIFIER, StageClassificationInput

RESULT_AMEND_TITLE_RE = re.compile(r"(?:中标|成交|采购)结果(?:变更|更正)公告|中标变更公告")
_AWARD_AMEND_SUBSTRINGS: tuple[str, ...] = (
    "中标结果变更",
    "中标结果更正",
    "成交结果变更",
    "成交结果更正",
    "采购结果变更",
    "采购结果更正",
    "中标变更公告",
    "结果更正公告",
    "结果变更公告",
    "中标（成交）结果更正",
    "中标(成交)结果更正",
)


def is_award_amendment(member: dict | None = None, *, title: str = "") -> bool:
    """Single SSOT determining whether an amendment notice amends an award/result stage."""
    t = title
    if isinstance(member, dict):
        if not t:
            t_obj = member.get("title")
            t = str(t_obj.get("value") or "") if isinstance(t_obj, dict) else str(t_obj or "")
        if member.get("amended_stage") == "award":
            return True
        for lot in member.get("lots") or ():
            if isinstance(lot, dict):
                for br in lot.get("bid_results") or ():
                    if isinstance(br, dict) and br.get("stage") == "award" and br.get("is_winner") is not False:
                        return True
    if not t:
        return False
    return any(sub in t for sub in _AWARD_AMEND_SUBSTRINGS) or bool(RESULT_AMEND_TITLE_RE.search(t))
REBID_TITLE_RE = re.compile(r"二次|三次|四次|五次|第[二三四五2-9]次|重新招标|重新采购|重招|重发|再次")
_FIRST_ROUND_TITLE_RE = re.compile(r"第[1一]次|首次|初次|一次(?:招标|采购|磋商|谈判|询价|废标|终止|流标)")
_REBID_ROUND_TOKENS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (9, ("第9次", "第九次", "九次")),
    (8, ("第8次", "第八次", "八次")),
    (7, ("第7次", "第七次", "七次")),
    (6, ("第6次", "第六次", "六次")),
    (5, ("第5次", "第五次", "五次")),
    (4, ("第4次", "第四次", "四次")),
    (3, ("第3次", "第三次", "三次")),
    (2, ("第2次", "第二次", "二次")),
    (1, ("第1次", "第一次", "首次", "初次")),
)


def extract_rebid_round(title: str | None) -> int | None:
    """Return explicit rebid round ordinal 1..9 using plain substring matching (zero new regex)."""
    t = str(title or "")
    if not t:
        return None
    for num, toks in _REBID_ROUND_TOKENS:
        if any(tok in t for tok in toks):
            return num
    return None


def is_higher_rebid_round(cand_title: str | None, term_title: str | None) -> bool:
    """Return True when cand_title represents a strictly later rebid round than term_title."""
    ct = str(cand_title or "")
    tt = str(term_title or "")
    c_rebid = bool(REBID_TITLE_RE.search(ct))
    t_rebid = bool(REBID_TITLE_RE.search(tt))
    if c_rebid and not t_rebid:
        return True
    c_r = extract_rebid_round(ct)
    t_r = extract_rebid_round(tt)
    return c_r is not None and t_r is not None and c_r > t_r
MIN_VALID_PUBLISHED_AT = datetime(2010, 1, 1, tzinfo=timezone.utc)

ACTIVE_REOPEN_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
    "amendment", "clarification", "candidate",
})
TENDER_STAGE_TYPES = frozenset({
    "tender", "prequalification", "inquiry", "consultation",
    "negotiation", "single_source", "framework", "price_limit",
})
NOTICE_TYPE_TITLE_PRIORITY = {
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


def stage_from_notice_type(
    notice_type: str | None,
    *,
    title: str = "",
    acceptance_result: str = "",
) -> str:
    """Map a notice's own notice_type (+ acceptance result / result-amend title) to its canonical lifecycle stage."""
    decision = DEFAULT_STAGE_CLASSIFIER.classify(
        StageClassificationInput(
            notice_type=(notice_type or "").strip().lower(),
            title=title,
            acceptance_result=acceptance_result.strip().lower() or None,
        ),
        is_award_amend=lambda t, amd_stg, has_win: bool(t and is_award_amendment(title=t)),
    )
    return decision.lifecycle_stage


def _instant_dt(raw: object) -> datetime | None:
    s = raw.get("value") if isinstance(raw, dict) else (raw if isinstance(raw, str) else None)
    if not isinstance(s, str) or not s.strip():
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _cny_dec(obj: object) -> Decimal | None:
    if not isinstance(obj, dict):
        return None
    cur = obj.get("currency")
    if cur is not None and cur != "CNY":
        return None
    val = obj.get("value")
    if isinstance(val, bool) or val is None:
        return None
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() and d > Decimal(0) else None


def valid_pub_dt(m: dict) -> datetime | None:
    """Return parsed published_at (or _portal_published_at) ONLY when valid historical timestamp (never observed_at)."""
    obs_dt = _instant_dt(m.get("observed_at"))
    for key in ("published_at", "_portal_published_at"):
        raw = m.get(key)
        pub_raw = raw.get("value") if isinstance(raw, dict) else raw
        pub_dt = _instant_dt(pub_raw)
        if pub_dt is not None:
            if pub_dt >= MIN_VALID_PUBLISHED_AT and (obs_dt is None or pub_dt <= obs_dt + timedelta(hours=24)):
                return pub_dt
    return None


def member_order_dt(m: dict) -> datetime | None:
    pub_dt = valid_pub_dt(m)
    if pub_dt is not None:
        return pub_dt
    return _instant_dt(m.get("observed_at"))


_CST_TZ = timezone(timedelta(hours=8))
_NOTICE_STAGE_ORDER: dict[str, int] = {
    "intent": 0,
    "plan": 0,
    "supplier_enrollment": 0,
    "prequalification": 1,
    "tender": 1,
    "inquiry": 1,
    "consultation": 1,
    "negotiation": 1,
    "single_source": 1,
    "framework": 1,
    "price_limit": 1,
    "amendment": 2,
    "clarification": 2,
    "candidate": 3,
    "award": 4,
    "contract": 5,
    "acceptance": 6,
    "failure": 7,
    "termination": 7,
}


def notice_timeline_sort_key(m: dict) -> tuple:
    """Deterministic chronological timeline sort key with CST day bucket + lifecycle stage tie-break."""
    dt = member_order_dt(m)
    if dt is None:
        dt = datetime.max.replace(tzinfo=timezone.utc)
        cst_day = dt.date()
    else:
        cst_day = dt.astimezone(_CST_TZ).date()
    stage = _NOTICE_STAGE_ORDER.get(str(m.get("notice_type") or ""), 4)
    return (cst_day, stage, dt, str(m.get("id") or ""))


def effective_member_type(m: dict) -> str | None:
    nt = m.get("notice_type")
    if nt is None:
        return None
    decision = DEFAULT_STAGE_CLASSIFIER.classify(
        StageClassificationInput.from_fact(m),
        is_award_amend=lambda t, _amd_stg, _has_win: is_award_amendment(m, title=t),
    )
    return decision.effective_member_type if decision.effective_member_type in ("other", "award") else nt


def selected_title_member(members) -> dict:
    """Prefer main execution/works/goods notices ahead of ancillary consulting and utility sub-lot notices."""
    return min(
        members,
        key=lambda n: (
            1 if _canon.is_ancillary_engineering_split_title(((n.get("title") or {}).get("value") or "")) else 0,
            1 if is_ancillary_utility_sublot_title(((n.get("title") or {}).get("value") or "")) else 0,
            NOTICE_TYPE_TITLE_PRIORITY.get(n.get("notice_type"), 5),
            member_order_dt(n) or datetime.max.replace(tzinfo=timezone.utc),
            n["id"],
        ),
    )


def member_has_future_bid_deadline(m: dict, ref_dt: datetime) -> bool:
    for lot in m.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for ddl in lot.get("deadlines") or ():
            if not isinstance(ddl, dict) or ddl.get("type") not in ("bid_submission", "doc_obtain_end"):
                continue
            dt = _instant_dt(ddl.get("at"))
            if dt is not None and dt > ref_dt:
                return True
    return False


def _notice_has_explicit_lot(n: dict) -> bool:
    t_title = (((n.get("title") or {}).get("value") or "") if isinstance(n.get("title"), dict) else "")
    t_lots = [l for l in (n.get("lots") or ()) if isinstance(l, dict)]
    ending = n.get("ending") if isinstance(n.get("ending"), dict) else {}
    if ending.get("lot_keys"):
        return True
    if "部分" in t_title and any(k in t_title for k in ("流标", "废标", "终止", "失败")):
        return True
    return (
        extract_explicit_lot_key(t_title, None, None) is not None
        or any(str(l.get("lot_key") or "1").strip() not in ("", "1", "all") for l in t_lots)
    )


def _notice_explicit_lot_key_norm(n: dict) -> str | None:
    t_title = (((n.get("title") or {}).get("value") or "") if isinstance(n.get("title"), dict) else "")
    t_lots = [l for l in (n.get("lots") or ()) if isinstance(l, dict)]
    ending = n.get("ending") if isinstance(n.get("ending"), dict) else {}
    k = extract_explicit_lot_key(t_title, None, None)
    if not k and isinstance(ending.get("lot_keys"), list) and len(ending["lot_keys"]) == 1:
        k = str(ending["lot_keys"][0] or "").strip() or None
    if not k and len(t_lots) == 1:
        raw_lk = str(t_lots[0].get("lot_key") or "").strip()
        if raw_lk and raw_lk.lower() not in ("1", "0", "all", "default", "unpartitioned"):
            k = raw_lk
    if not k:
        return None
    norm = LotKeyCanonicalizer.canonical_lot_key(k)
    return norm if norm else None


def active_retender_after_award_stage(members: list[dict], *, merged_lots: list[dict] | None = None) -> str | None:
    """Return reopened stage ('announced'/'amended'/'candidate_published') when a strictly newer active re-tender follows an award."""
    res_dts = [
        dt
        for m in members
        if effective_member_type(m) in ("award", "contract", "acceptance")
        and (dt := member_order_dt(m)) is not None
    ]
    if not res_dts:
        return None
    t_res = max(res_dts)
    awarded_keys: set[str] = set()
    real_lots = [l for l in (merged_lots or ()) if isinstance(l, dict) and l.get("lot_key") != "all"]
    if len(real_lots) >= 2:
        for l in real_lots:
            if l.get("status") in ("awarded", "contracted"):
                awarded_keys.add(LotKeyCanonicalizer.canonical_lot_key(str(l.get("lot_key") or "1")))
        if awarded_keys and not any(l.get("status") in ("open", "candidate_published") for l in real_lots):
            return None
    awarded_explicit_lot_norms: set[str] = set()
    has_multilot_award_member = len(real_lots) >= 2 and any(
        l.get("status") in ("awarded", "contracted") for l in real_lots
    )
    if not awarded_keys:
        def _add_explicit_lot(raw_key: object, raw_name: object, raw_title: str = "") -> None:
            if raw_title:
                tlk = extract_explicit_lot_key(raw_title, None, None)
                if tlk:
                    tlk_norm = LotKeyCanonicalizer.canonical_lot_key(str(tlk))
                    if tlk_norm and tlk_norm != "all":
                        awarded_explicit_lot_norms.add(tlk_norm)
            key_norm = LotKeyCanonicalizer.canonical_lot_key(str(raw_key or ""))
            if key_norm and key_norm not in ("1", "all"):
                awarded_explicit_lot_norms.add(key_norm)
            if isinstance(raw_name, dict):
                raw_name = raw_name.get("value")
            name_norm = LotKeyCanonicalizer.canonical_lot_key(str(raw_name or ""))
            if name_norm and name_norm not in ("1", "all"):
                awarded_explicit_lot_norms.add(name_norm)

        for l in real_lots:
            if l.get("status") in ("awarded", "contracted"):
                _add_explicit_lot(l.get("lot_key"), l.get("name"))
        for m in members:
            if effective_member_type(m) not in ("award", "contract"):
                continue
            m_lots_aw = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
            if len(m_lots_aw) >= 2:
                has_multilot_award_member = True
            m_title_aw = str(((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "")
            if m_title_aw:
                _add_explicit_lot("", "", m_title_aw)
            for l in m_lots_aw:
                _add_explicit_lot(l.get("lot_key"), l.get("name"))
    reopen_dts: list[datetime] = []
    reopened_awarded_keys: set[str] = set()
    for m in members:
        nt = effective_member_type(m)
        title = (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "").strip()
        is_rebid_cand = nt == "candidate" and bool(REBID_TITLE_RE.search(title))
        if nt not in (TENDER_STAGE_TYPES | {"amendment", "clarification"}) and not is_rebid_cand:
            continue
        mdt = valid_pub_dt(m)
        if mdt is None or mdt <= t_res:
            continue
        matched_key: str | None = None
        if awarded_keys:
            m_lk = _notice_explicit_lot_key_norm(m)
            if m_lk is None:
                m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
                lot0_norm = (
                    LotKeyCanonicalizer.canonical_lot_key(str(m_lots[0].get("lot_key") or "1"))
                    if len(m_lots) == 1
                    else ("1" if not m_lots else "")
                )
                if not (awarded_keys == {"1"} and len(m_lots) <= 1 and lot0_norm == "1"):
                    continue
                matched_key = "1"
            elif m_lk not in awarded_keys:
                continue
            else:
                matched_key = m_lk
        else:
            m_lk = _notice_explicit_lot_key_norm(m)
            if m_lk:
                if awarded_explicit_lot_norms and m_lk not in awarded_explicit_lot_norms:
                    continue
                if not awarded_explicit_lot_norms and m_lk not in ("1", "all"):
                    continue
            if awarded_explicit_lot_norms or has_multilot_award_member:
                m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
                if has_multilot_award_member and len(m_lots) <= 1:
                    continue
                if len(m_lots) == 1:
                    raw_name = m_lots[0].get("name")
                    lot_name = raw_name.get("value") if isinstance(raw_name, dict) else raw_name
                    lot_name_norm = LotKeyCanonicalizer.canonical_lot_key(str(lot_name or ""))
                    if lot_name_norm and lot_name_norm not in ("1", "all") and awarded_explicit_lot_norms and lot_name_norm not in awarded_explicit_lot_norms:
                        continue
        if is_rebid_cand or REBID_TITLE_RE.search(title) or member_has_future_bid_deadline(m, t_res):
            reopen_dts.append(mdt)
            if matched_key is not None:
                reopened_awarded_keys.add(matched_key)
    if not reopen_dts:
        return None
    if len(real_lots) >= 2 and awarded_keys and not awarded_keys.issubset(reopened_awarded_keys):
        return None
    t_reopen = max(reopen_dts)
    if any(
        (
            (effective_member_type(m) in ("award", "contract", "acceptance") and dt >= t_reopen)
            or (
                effective_member_type(m) in ("termination", "failure")
                and (
                    dt > t_reopen
                    or (
                        dt == t_reopen
                        and bool(
                            REBID_TITLE_RE.search(
                                (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "").strip()
                            )
                        )
                    )
                )
            )
        )
        for m in members
        if (dt := member_order_dt(m)) is not None
    ):
        return None
    if any(
        effective_member_type(m) == "candidate"
        and (dt := member_order_dt(m)) is not None
        and dt >= t_reopen
        for m in members
    ):
        return "candidate_published"
    if any(
        effective_member_type(m) in ("amendment", "clarification")
        and (dt := member_order_dt(m)) is not None
        and dt >= t_reopen
        for m in members
    ):
        return "amended"
    return "announced"


def derive_lot_status(touching_notices: list[dict], lot_ending: dict | None) -> str | None:
    """Derive canonical per-lot lifecycle status from its touching round notices."""
    types = {effective_member_type(n) for n in touching_notices}
    term_notices = [n for n in touching_notices if n.get("notice_type") in ("termination", "failure")]
    post_term_reopened = False
    if term_notices:
        term_valid = [(dt, n) for n in term_notices if (dt := valid_pub_dt(n)) is not None]
        if term_valid:
            t_end, t_end_notice = max(term_valid, key=lambda item: (item[0], str(item[1].get("id") or "")))
            t_end_title = (((t_end_notice.get("title") or {}).get("value") or "") if isinstance(t_end_notice.get("title"), dict) else "")
            t_end_is_rebid = bool(REBID_TITLE_RE.search(t_end_title))
            res_valid = [
                dt
                for n in touching_notices
                if effective_member_type(n) in ("acceptance", "contract", "award")
                and (dt := valid_pub_dt(n)) is not None
            ]
            reopen_valid = [
                dt
                for n in touching_notices
                if effective_member_type(n) in ACTIVE_REOPEN_TYPES
                and (dt := valid_pub_dt(n)) is not None
                and (
                    dt > t_end
                    or (
                        dt == t_end
                        and is_higher_rebid_round(
                            (((n.get("title") or {}).get("value") or "") if isinstance(n.get("title"), dict) else ""),
                            t_end_title,
                        )
                    )
                )
            ]
            if reopen_valid or (res_valid and max(res_valid) > t_end):
                post_term_reopened = True
            elif not res_valid or t_end > max(res_valid):
                return "terminated" if t_end_notice.get("notice_type") == "termination" else "failed"
            elif res_valid and t_end == max(res_valid):
                # Same-day untagged failure must not erase a same-day award on an explicit lot;
                # only mark terminated/failed when the termination explicitly names a lot or is later.
                if _notice_has_explicit_lot(t_end_notice):
                    return "terminated" if t_end_notice.get("notice_type") == "termination" else "failed"
                post_term_reopened = True
        else:
            term_obs_max = max((dt for n in term_notices if (dt := member_order_dt(n)) is not None), default=None)
            if term_obs_max is not None:
                if any(
                    (
                        (effective_member_type(n) in ACTIVE_REOPEN_TYPES and bool(REBID_TITLE_RE.search(((n.get("title") or {}).get("value") or "") if isinstance(n.get("title"), dict) else "")))
                        or effective_member_type(n) in ("award", "contract", "acceptance")
                    )
                    and (dt := member_order_dt(n)) is not None
                    and dt > term_obs_max
                    for n in touching_notices
                ):
                    post_term_reopened = True
    if "acceptance" in types:
        results = {((n.get("acceptance") or {}).get("result") or "") for n in touching_notices if n.get("notice_type") == "acceptance"}
        if "failed" in results:
            return "acceptance_failed"
        if "partial" in results:
            return "partially_accepted"
        return "accepted"
    if "contract" in types:
        return "contracted"
    if isinstance(lot_ending, dict) and not post_term_reopened:
        et = lot_ending.get("ending_type")
        if et in ("cancelled", "terminated"):
            return "terminated"
        if et in ("failed_bid", "abandoned", "failed", "voided"):
            return "failed"
    if "award" in types:
        if (reopened := active_retender_after_award_stage(touching_notices)) is not None:
            return "candidate_published" if reopened == "candidate_published" else "open"
        award_brs = [
            br
            for n in touching_notices
            if n.get("notice_type") == "award"
            for l in (n.get("lots") or ())
            if isinstance(l, dict)
            for br in (l.get("bid_results") or ())
            if isinstance(br, dict)
        ]
        if award_brs and all(br.get("result_kind") == "framework_shortlist" for br in award_brs):
            return "shortlisted"
        return "awarded"
    if "termination" in types and not post_term_reopened:
        return "terminated"
    if "failure" in types and not post_term_reopened:
        return "failed"
    if "candidate" in types:
        return "candidate_published"
    if types & TENDER_STAGE_TYPES or types & {"amendment", "clarification"}:
        return "open"
    return None


def _post_outcome_terminal_stage(
    eff_members: list[dict],
    *,
    merged_lots: list[dict] | None,
    is_contract: bool,
) -> str | None:
    """Return 'terminated'/'failed' when a valid post-outcome termination/failure supersedes award/contract."""
    term_members = [m for m in eff_members if m.get("notice_type") in ("termination", "failure")]
    if not term_members:
        return None
    outcome_type = "contract" if is_contract else "award"
    res_members = [m for m in eff_members if effective_member_type(m) == outcome_type]
    res_valid_dts = [dt for m in res_members if (dt := valid_pub_dt(m)) is not None]
    if not res_valid_dts:
        res_valid_dts = [dt for m in res_members if (dt := member_order_dt(m)) is not None]
    term_valid_pairs = [
        (dt, m) for m in term_members if (dt := valid_pub_dt(m)) is not None
    ]
    used_obs_fallback = False
    if not term_valid_pairs and res_valid_dts:
        t_res_probe = max(res_valid_dts)
        res_lots_probe = {
            (str(l.get("lot_key") or "").strip() if isinstance(l, dict) else "")
            for m in res_members
            for l in (m.get("lots") or ())
            if str(l.get("lot_key") or "").strip()
        }
        term_valid_pairs = [
            (obs, m)
            for m in term_members
            if (obs := member_order_dt(m)) is not None
            and obs > t_res_probe + timedelta(days=2)
            and (
                (tl := _notice_explicit_lot_key_norm(m)) is None
                or (res_lots_probe and tl in {LotKeyCanonicalizer.canonical_lot_key(x) for x in res_lots_probe})
            )
        ]
        used_obs_fallback = bool(term_valid_pairs)
    if not res_valid_dts or not term_valid_pairs:
        return None
    t_res = max(res_valid_dts)
    t_end = max(dt for dt, _ in term_valid_pairs)
    if t_end <= t_res:
        return None
    term_at_end = [m for dt, m in term_valid_pairs if dt == t_end]
    has_project_wide_term = any(
        _notice_explicit_lot_key_norm(tm) is None and not _notice_has_explicit_lot(tm)
        for tm in term_at_end
    )
    real_lots = [l for l in (merged_lots or ()) if isinstance(l, dict) and l.get("lot_key") != "all"]
    if real_lots and all(l.get("status") in ("terminated", "failed") for l in real_lots):
        return "terminated" if any(l.get("status") == "terminated" for l in real_lots) else "failed"
    # If any non-terminal real lot remains active on a multi-lot project with lot-scoped termination,
    # do not flip whole project to terminal (unless a post-fallback-term rebid reopened it).
    if len(real_lots) >= 2 and not has_project_wide_term and not used_obs_fallback and any(
        l.get("status") in ("awarded", "contracted", "shortlisted", "open", "candidate_published")
        for l in real_lots
    ):
        return None
    # If an intermediate rebid tender exists between contract and termination with merged_lots=None,
    # preserve existing direct compute_project_stage contract-retention tests.
    if is_contract and merged_lots is None and not used_obs_fallback:
        has_mid_rebid = any(
            effective_member_type(m) in ACTIVE_REOPEN_TYPES
            and (dt := valid_pub_dt(m)) is not None
            and dt >= t_res
            for m in eff_members
        )
        if has_mid_rebid:
            return None
        res_lots = {_notice_explicit_lot_key_norm(m) for m in res_members}
        if res_lots and all(
            (tl := _notice_explicit_lot_key_norm(tm)) is not None and tl not in res_lots
            for tm in term_at_end
        ):
            return None
    # Check if any active reopen or outcome strictly follows t_end.
    for m in eff_members:
        nt = effective_member_type(m)
        if nt not in (ACTIVE_REOPEN_TYPES | {"award", "contract"}):
            continue
        mdt = valid_pub_dt(m)
        if mdt is not None and mdt > t_end:
            return None
        if used_obs_fallback and mdt is None and nt in ACTIVE_REOPEN_TYPES:
            m_title = (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "")
            m_obs = member_order_dt(m)
            if REBID_TITLE_RE.search(m_title) and m_obs is not None and m_obs >= t_end:
                return "candidate_published" if nt == "candidate" else "announced"
    return "terminated" if any(m.get("notice_type") == "termination" for m in term_at_end) else "failed"


def compute_project_stage(
    members,
    *,
    merged_lots: list[dict] | None = None,
    has_prior_round: bool = False,
) -> str:
    """Compute order-independent canonical project stage across all linked notices."""
    main = [
        m for m in members if not _canon.is_ancillary_engineering_split_title(((m.get("title") or {}).get("value") or ""))
    ]
    eff_members = main or list(members)
    types = {effective_member_type(m) for m in eff_members}
    if "acceptance" in types:
        results = {
            ((m.get("acceptance") or {}).get("result") or "")
            for m in eff_members if m.get("notice_type") == "acceptance"
        }
        if "failed" in results:
            return "acceptance_failed"
        if "partial" in results:
            return "partially_accepted"
        return "accepted"
    if "contract" in types:
        if (reopened := active_retender_after_award_stage(eff_members, merged_lots=merged_lots)) is not None:
            return reopened
        if (term_stage := _post_outcome_terminal_stage(eff_members, merged_lots=merged_lots, is_contract=True)) is not None:
            return term_stage
        return "contracted"
    if "award" in types:
        if (reopened := active_retender_after_award_stage(eff_members, merged_lots=merged_lots)) is not None:
            return reopened
        if (term_stage := _post_outcome_terminal_stage(eff_members, merged_lots=merged_lots, is_contract=False)) is not None:
            return term_stage
        award_brs = [
            br
            for m in eff_members
            if m.get("notice_type") == "award"
            for l in (m.get("lots") or ())
            if isinstance(l, dict)
            for br in (l.get("bid_results") or ())
            if isinstance(br, dict)
        ]
        if award_brs and all(br.get("result_kind") == "framework_shortlist" for br in award_brs):
            return "shortlisted"
        real_lots = [l for l in (merged_lots or ()) if isinstance(l, dict) and l.get("lot_key") != "all"]
        if real_lots and all(l.get("status") in ("terminated", "failed") for l in real_lots):
            return "terminated" if any(l.get("status") == "terminated" for l in real_lots) else "failed"
        if len(real_lots) >= 2:
            lot_statuses = {l.get("status") for l in real_lots}
            has_all_awarded = any(
                l.get("lot_key") == "all" and l.get("status") in ("awarded", "contracted")
                for l in (merged_lots or ())
                if isinstance(l, dict)
            )
            proj_title = ((selected_title_member(eff_members).get("title") or {}).get("value") or "") if eff_members else ""
            has_terminal_real_lot = any(
                l.get("status") in ("awarded", "contracted", "shortlisted", "failed", "terminated")
                for l in real_lots
            )
            if "candidate_published" in lot_statuses:
                all_cand_echo = all(
                    LotKeyCanonicalizer.is_unpartitioned_or_title_echo_lot_key(l.get("lot_key"), project_title=proj_title, total_lots=1)
                    for l in real_lots
                    if l.get("status") == "candidate_published"
                )
                if not (has_all_awarded or (all_cand_echo and has_terminal_real_lot)):
                    return "candidate_published"
            if "open" in lot_statuses:
                all_open_echo = all(
                    LotKeyCanonicalizer.is_unpartitioned_or_title_echo_lot_key(l.get("lot_key"), project_title=proj_title, total_lots=1)
                    for l in real_lots
                    if l.get("status") == "open"
                )
                all_real_open = all(l.get("status") == "open" for l in real_lots)
                has_awarded_real_lot = any(
                    l.get("status") in ("awarded", "contracted")
                    for l in real_lots
                )
                open_real_lots = [l for l in real_lots if l.get("status") == "open"]
                all_open_are_rebid = False
                if has_awarded_real_lot and open_real_lots:
                    all_open_are_rebid = True
                    for ol in open_real_lots:
                        ol_name = str(((ol.get("name") or {}).get("value") or "") if isinstance(ol.get("name"), dict) else "")
                        if REBID_TITLE_RE.search(ol_name):
                            continue
                        ol_ckey = LotKeyCanonicalizer.canonical_lot_key(str(ol.get("lot_key") or ""))
                        ol_tenders = [
                            m for m in eff_members
                            if effective_member_type(m) in TENDER_STAGE_TYPES
                            and _notice_explicit_lot_key_norm(m) == ol_ckey
                        ]
                        if not ol_tenders or not any(
                            REBID_TITLE_RE.search(str(((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else ""))
                            for m in ol_tenders
                        ):
                            all_open_are_rebid = False
                            break
                if all_open_are_rebid:
                    return "awarded"
                if not (has_all_awarded or (all_open_echo and has_terminal_real_lot) or all_real_open):
                    award_total = Decimal("0")
                    for m in eff_members:
                        if m.get("notice_type") == "award" and isinstance(m.get("award_amount"), dict):
                            aw = _cny_dec(m.get("award_amount"))
                            if aw is not None and aw > award_total:
                                award_total = aw
                    lot_aw_sum = Decimal("0")
                    for l in (merged_lots or ()):
                        if isinstance(l, dict) and l.get("lot_key") != "all":
                            aw = _cny_dec(l.get("award_amount"))
                            if aw is not None:
                                lot_aw_sum += aw
                    eff_award = max(award_total, lot_aw_sum)
                    tender_budget = Decimal("0")
                    for m in eff_members:
                        if m.get("notice_type") in ("tender", "amendment") and isinstance(m.get("budget"), dict):
                            b = _cny_dec(m.get("budget"))
                            if b is not None and b > tender_budget:
                                tender_budget = b
                    if len(real_lots) >= 2 and tender_budget > Decimal("0") and eff_award >= tender_budget * Decimal("0.9"):
                        return "awarded"
                    return "amended" if (types & {"amendment", "clarification"}) else "announced"
        return "awarded"
    if types & {"termination", "failure"}:
        term_notices_all = [m for m in eff_members if m.get("notice_type") in ("termination", "failure")]
        any_valid_term_pub = any(valid_pub_dt(m) is not None for m in term_notices_all)
        term_pairs = [
            (dt, _instant_dt(m.get("observed_at")), bool(REBID_TITLE_RE.search(((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "")), m)
            for m in term_notices_all
            if (dt := (valid_pub_dt(m) if any_valid_term_pub else member_order_dt(m))) is not None
        ]
        term_at_end = term_notices_all
        t_end_val: datetime | None = None
        if term_pairs:
            t_end = max(dt for dt, _, _, _ in term_pairs)
            t_end_val = t_end
            t_end_obs = max((obs for dt, obs, _, _ in term_pairs if dt == t_end and obs is not None), default=None)
            term_at_end = [m for dt, _, _, m in term_pairs if dt == t_end]
            t_end_is_rebid = any(is_rb for dt, _, is_rb, _ in term_pairs if dt == t_end)
            t_end_titles = [
                (((tm.get("title") or {}).get("value") or "") if isinstance(tm.get("title"), dict) else "")
                for tm in term_at_end
            ]
            t_end_is_explicit_r1 = any(bool(_FIRST_ROUND_TITLE_RE.search(tt)) for tt in t_end_titles)
            has_prior_non_term = any(
                effective_member_type(pm) in (ACTIVE_REOPEN_TYPES | {"award", "contract"})
                and (pdt := valid_pub_dt(pm)) is not None
                and pdt < t_end
                for pm in eff_members
            )
            reopened_types: set[str] = set()
            for m in eff_members:
                nt = effective_member_type(m)
                if nt not in (ACTIVE_REOPEN_TYPES | {"award", "contract"}):
                    continue
                m_title = (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "")
                is_rebid_m = bool(REBID_TITLE_RE.search(m_title))
                mdt = valid_pub_dt(m)
                if mdt is None:
                    if is_rebid_m and (not t_end_is_rebid or not any_valid_term_pub):
                        m_ord = member_order_dt(m)
                        if m_ord is not None and m_ord > t_end:
                            reopened_types.add(nt)
                    continue
                if mdt > t_end:
                    reopened_types.add(nt)
                elif mdt == t_end and any(is_higher_rebid_round(m_title, tt) for tt in t_end_titles):
                    m_obs = _instant_dt(m.get("observed_at"))
                    if (
                        m_obs is not None
                        and t_end_obs is not None
                        and m_obs < t_end_obs
                        and not t_end_is_explicit_r1
                        and not has_prior_non_term
                        and not has_prior_round
                    ):
                        continue
                    reopened_types.add(nt)
            if reopened_types:
                if "contract" in reopened_types:
                    return "contracted"
                if "award" in reopened_types:
                    return "awarded"
                if "candidate" in reopened_types:
                    return "candidate_published"
                if reopened_types & {"amendment", "clarification"}:
                    return "amended"
                return "announced"
        term_lot_keys_end = {_notice_explicit_lot_key_norm(tm) for tm in term_at_end}
        term_lot_keys_end.discard(None)
        non_term_members = [m for m in eff_members if m.get("notice_type") not in ("termination", "failure")]
        all_non_term_scoped_to_term_lot = bool(term_lot_keys_end) and bool(non_term_members) and all(
            (tlk := extract_explicit_lot_key(
                (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else ""),
                None,
                None,
            )) is not None
            and LotKeyCanonicalizer.canonical_lot_key(tlk) in term_lot_keys_end
            for m in non_term_members
        )
        has_project_wide_term = any(
            _notice_explicit_lot_key_norm(tm) is None and not _notice_has_explicit_lot(tm)
            for tm in term_at_end
        ) or all_non_term_scoped_to_term_lot
        real_lots = [l for l in (merged_lots or ()) if isinstance(l, dict) and l.get("lot_key") != "all"]
        if len(real_lots) >= 2:
            lot_statuses = {l.get("status") for l in real_lots}
            if "contracted" in lot_statuses:
                return "contracted"
            if "awarded" in lot_statuses:
                return "awarded"
            if "candidate_published" in lot_statuses:
                return "candidate_published"
            if "open" in lot_statuses and not has_project_wide_term:
                return "amended" if (types & {"amendment", "clarification"}) else "announced"
        elif real_lots and not has_project_wide_term and any(
            l.get("status") == "candidate_published"
            and LotKeyCanonicalizer.canonical_lot_key(str(l.get("lot_key") or "")) not in term_lot_keys_end
            for l in real_lots
        ):
            return "candidate_published"
        if not has_project_wide_term and t_end_val is not None:
            term_lot_keys = {_notice_explicit_lot_key_norm(tm) for tm in term_at_end}
            term_lot_keys.discard(None)
            if term_lot_keys:
                other_lot_active_types: set[str] = set()
                for m in eff_members:
                    nt = effective_member_type(m)
                    if nt not in ("candidate", *TENDER_STAGE_TYPES):
                        continue
                    m_lk = _notice_explicit_lot_key_norm(m) or "1"
                    if m_lk in term_lot_keys:
                        continue
                    m_dt = valid_pub_dt(m) if any_valid_term_pub else member_order_dt(m)
                    if (
                        nt == "candidate"
                        or (m_dt is not None and m_dt.astimezone(_CST_TZ).date() >= t_end_val.astimezone(_CST_TZ).date())
                        or member_has_future_bid_deadline(m, t_end_val)
                    ):
                        other_lot_active_types.add(nt)
                if "candidate" in other_lot_active_types:
                    return "candidate_published"
                if other_lot_active_types:
                    return "announced"
        if "termination" in types:
            return "terminated"
        return "failed"
    if "candidate" in types:
        return "candidate_published"
    if types & {"amendment", "clarification"}:
        return "amended"
    if types & TENDER_STAGE_TYPES:
        return "announced"
    return "intent"


def resolve_reopened_cluster_stage(
    best_stage: str,
    approved: list[dict],
    *,
    stage_fn,
    pub_ts_fn,
    has_future_bid_deadline_fn,
    member_title_fn,
) -> str:
    """Single SSOT chronological reopening resolver shared by clustering representative election."""
    amend_types = frozenset({"amendment", "clarification"})
    if best_stage in ("terminated", "failed"):
        end_ts = max(
            (pub_ts_fn(m) for m in approved if stage_fn(m) in ("terminated", "failed")),
            default=float("-inf"),
        )
        reopened = [
            m
            for m in approved
            if (m.get("notice_type") or "") in (TENDER_STAGE_TYPES | amend_types)
            and m.get("has_valid_pub_at", True)
            and (
                pub_ts_fn(m) > end_ts
                or (pub_ts_fn(m) == end_ts and bool(REBID_TITLE_RE.search(member_title_fn(m))))
            )
        ]
        if reopened:
            latest_reopen_ts = max(pub_ts_fn(m) for m in reopened)
            awards_after = [
                m
                for m in approved
                if stage_fn(m) == "awarded" and pub_ts_fn(m) >= latest_reopen_ts and pub_ts_fn(m) > end_ts
            ]
            cands_after = [
                m
                for m in approved
                if (m.get("notice_type") or "") == "candidate" and pub_ts_fn(m) >= latest_reopen_ts and pub_ts_fn(m) > end_ts
            ]
            if awards_after:
                return "awarded"
            if cands_after:
                return "candidate_published"
            latest_reopened = max(
                reopened,
                key=lambda m: (pub_ts_fn(m), 1 if (m.get("notice_type") or "") in amend_types else 0),
            )
            return "amended" if (latest_reopened.get("notice_type") or "") in amend_types else "announced"
    elif best_stage == "awarded":
        award_members = [m for m in approved if stage_fn(m) == "awarded"]
        award_ts = max(
            (pub_ts_fn(m) for m in award_members),
            default=float("-inf"),
        )
        has_multilot_award = any(int(m.get("lot_count") or 1) >= 2 for m in award_members)
        awarded_explicit_lots: set[str] = set()
        for am in award_members:
            for cand_lk in (
                str(am.get("lot0_key") or ""),
                str(extract_explicit_lot_key(member_title_fn(am), None, None) or ""),
                str(extract_explicit_lot_key(str(am.get("lot0_name") or ""), None, None) or ""),
            ):
                cn = LotKeyCanonicalizer.canonical_lot_key(cand_lk) if cand_lk else ""
                if cn and cn not in ("1", "all"):
                    awarded_explicit_lots.add(cn)
            if (am_tlk := extract_explicit_lot_key(member_title_fn(am), None, None)) is not None:
                cn_t = LotKeyCanonicalizer.canonical_lot_key(str(am_tlk))
                if cn_t and cn_t != "all":
                    awarded_explicit_lots.add(cn_t)

        def _retender_matches_awarded_lots(rm: dict) -> bool:
            if has_multilot_award and int(rm.get("lot_count") or 1) <= 1:
                return False
            r_tlk = extract_explicit_lot_key(member_title_fn(rm), None, None)
            r_nlk = extract_explicit_lot_key(str(rm.get("lot0_name") or ""), None, None)
            r_raw = str(rm.get("lot0_key") or "")
            r_cn = ""
            if r_tlk:
                r_cn = LotKeyCanonicalizer.canonical_lot_key(str(r_tlk))
            elif r_nlk:
                r_cn = LotKeyCanonicalizer.canonical_lot_key(str(r_nlk))
            elif r_raw and r_raw not in ("1", "all"):
                r_cn = LotKeyCanonicalizer.canonical_lot_key(r_raw)
            if r_cn and (
                (awarded_explicit_lots and r_cn not in awarded_explicit_lots)
                or (not awarded_explicit_lots and r_cn not in ("1", "all"))
            ):
                return False
            return True

        retenders = [
            m
            for m in approved
            if (m.get("notice_type") or "") in TENDER_STAGE_TYPES
            and m.get("has_valid_pub_at", True)
            and (
                pub_ts_fn(m) > award_ts
                or (pub_ts_fn(m) == award_ts and bool(REBID_TITLE_RE.search(member_title_fn(m))))
            )
            and (bool(REBID_TITLE_RE.search(member_title_fn(m))) or has_future_bid_deadline_fn(m))
            and _retender_matches_awarded_lots(m)
        ]
        if retenders:
            latest_retender_ts = max(pub_ts_fn(m) for m in retenders)
            cands_after = [
                m
                for m in approved
                if (m.get("notice_type") or "") == "candidate" and pub_ts_fn(m) >= latest_retender_ts and pub_ts_fn(m) > award_ts
            ]
            if cands_after:
                return "candidate_published"
            if any(
                (m.get("notice_type") or "") in amend_types and m.get("has_valid_pub_at", True) and pub_ts_fn(m) > latest_retender_ts
                for m in approved
            ):
                return "amended"
            return "announced"
    return best_stage


def _is_other_lot_partial_rebid(reopen_disc: str | None, seen_tender_discs: set[str], *, has_prior_award: bool) -> bool:
    if not has_prior_award or not reopen_disc or reopen_disc in seen_tender_discs:
        return False
    norm = reopen_disc.split(":", 1)[1] if ":" in reopen_disc else reopen_disc
    norm = norm.strip().lstrip("0") or "0"
    return norm != "1"


def split_active_round(ordered: list[dict], *, extract_lot_disc=None) -> tuple[int, list[dict]]:
    """Split chronologically sorted members at reopened termination/failure or re-tender boundaries."""
    round_start = 0
    round_idx = 0
    last_term_idx = -1
    last_term_dt: datetime | None = None
    last_term_pub_dt: datetime | None = None
    last_term_obs: datetime | None = None
    last_term_is_rebid = False
    last_award_dt: datetime | None = None
    last_tender_dt: datetime | None = None
    last_tender_title = ""
    last_tender_is_rebid = False
    seen_tender_discs: set[str] = set()
    has_multi_lot_award = False
    round_max_lots = 0
    _disc = extract_lot_disc or (lambda _m: None)
    all_distinct_discs = {d for om in ordered if (d := _disc(om)) is not None}
    cluster_has_multiple_lots = len(all_distinct_discs) >= 2 or any(
        sum(1 for l in (om.get("lots") or ()) if isinstance(l, dict)) >= 2 for om in ordered
    )
    for idx, m in enumerate(ordered):
        nt = effective_member_type(m)
        mdt = member_order_dt(m)
        pub_dt = valid_pub_dt(m)
        m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
        if nt in (TENDER_STAGE_TYPES | {"award", "contract", "acceptance"}):
            if len(m_lots) > round_max_lots:
                round_max_lots = len(m_lots)
        title = (((m.get("title") or {}).get("value") or "") if isinstance(m.get("title"), dict) else "").strip()
        is_rebid = bool(REBID_TITLE_RE.search(title))
        if nt in ("award", "contract", "acceptance") and mdt is not None:
            a_disc = _disc(m)
            if (
                nt in ("award", "contract")
                and last_term_idx >= 0
                and last_term_dt is not None
                and pub_dt is not None
                and pub_dt > last_term_dt
                and not _is_other_lot_partial_rebid(
                    a_disc, seen_tender_discs, has_prior_award=(last_award_dt is not None)
                )
                and (a_disc is None or not seen_tender_discs or a_disc in seen_tender_discs)
            ):
                round_start = last_term_idx + 1
                round_idx += 1
                last_term_idx = -1
                last_term_dt = None
                last_term_pub_dt = None
                last_term_obs = None
                last_term_is_rebid = False
                last_tender_dt = None
                last_tender_title = ""
                last_tender_is_rebid = False
                seen_tender_discs = set()
                has_multi_lot_award = False
                round_max_lots = len(m_lots)
            if last_award_dt is None or mdt > last_award_dt:
                last_award_dt = mdt
            if a_disc:
                seen_tender_discs.add(a_disc)
            if (
                len(m_lots) >= 2
                or any(str(l.get("lot_key") or "").strip().lower() not in ("", "1", "01", "all") for l in m_lots)
                or len(seen_tender_discs) >= 2
                or (round_max_lots >= 2 and len(m_lots) < round_max_lots)
            ):
                has_multi_lot_award = True
        elif nt in ("termination", "failure") and mdt is not None:
            t_disc = _disc(m)
            if (
                not has_multi_lot_award
                and not _is_other_lot_partial_rebid(
                    t_disc, seen_tender_discs, has_prior_award=(last_award_dt is not None)
                )
                and (t_disc is None or not seen_tender_discs or t_disc in seen_tender_discs)
            ):
                last_term_idx = idx
                last_term_dt = mdt
                last_term_pub_dt = pub_dt
                last_term_obs = _instant_dt(m.get("observed_at"))
                last_term_is_rebid = is_rebid
        elif last_term_idx >= 0 and last_term_dt is not None and nt in ACTIVE_REOPEN_TYPES and (
            pub_dt is not None or (is_rebid and not last_term_is_rebid and mdt is not None and mdt > last_term_dt)
        ):
            m_obs = _instant_dt(m.get("observed_at"))
            reopen_disc = _disc(m)
            undated_rebid_reopen = bool(pub_dt is None and is_rebid and not last_term_is_rebid and mdt is not None and mdt > last_term_dt)
            same_day_rebid = bool(
                pub_dt is not None
                and pub_dt.date() == last_term_dt.date()
                and is_rebid
                and not (pub_dt == last_term_dt and m_obs is not None and last_term_obs is not None and m_obs < last_term_obs)
            )
            non_rebid_post_award_amend = bool(
                last_award_dt is not None
                and nt in ("amendment", "clarification")
                and not is_rebid
                and not member_has_future_bid_deadline(m, last_award_dt)
            )
            if (
                not has_multi_lot_award
                and not non_rebid_post_award_amend
                and (undated_rebid_reopen or (pub_dt is not None and pub_dt > last_term_dt) or same_day_rebid)
                and not _is_other_lot_partial_rebid(
                    reopen_disc, seen_tender_discs, has_prior_award=(last_award_dt is not None)
                )
            ):
                round_start = last_term_idx + 1
                round_idx += 1
                last_term_idx = -1
                last_term_dt = None
                last_term_pub_dt = None
                last_term_obs = None
                last_term_is_rebid = False
                last_award_dt = None
                last_tender_dt = None
                last_tender_title = ""
                last_tender_is_rebid = False
                seen_tender_discs = set()
                has_multi_lot_award = False
                round_max_lots = len(m_lots) if nt in TENDER_STAGE_TYPES else 0
                if nt in TENDER_STAGE_TYPES:
                    last_tender_dt = pub_dt
                    last_tender_title = title
                    last_tender_is_rebid = is_rebid
                    if disc := reopen_disc:
                        seen_tender_discs.add(disc)
                continue
        if nt in (TENDER_STAGE_TYPES | {"amendment", "clarification"}) and pub_dt is not None:
            disc = _disc(m)
            other_lot_partial = _is_other_lot_partial_rebid(
                disc, seen_tender_discs, has_prior_award=(last_award_dt is not None)
            )
            is_multi_lot_partial_rebid = bool((has_multi_lot_award or cluster_has_multiple_lots) and len(m_lots) <= 1 and disc is not None)
            if has_multi_lot_award and len(m_lots) <= 1:
                is_multi_lot_partial_rebid = True
            reopened_after_tender = (
                nt in TENDER_STAGE_TYPES
                and last_tender_dt is not None
                and is_rebid
                and pub_dt > last_tender_dt
                and (disc is None or disc in seen_tender_discs)
                and (not last_tender_is_rebid or title != last_tender_title)
                and not is_multi_lot_partial_rebid
            )
            reopened_after_award = (
                last_award_dt is not None
                and pub_dt > last_award_dt
                and (is_rebid or member_has_future_bid_deadline(m, last_award_dt))
                and not other_lot_partial
                and not is_multi_lot_partial_rebid
                and (disc is None or not seen_tender_discs or disc in seen_tender_discs)
            )
            if reopened_after_tender or reopened_after_award:
                round_start = idx
                round_idx += 1
                last_term_idx = -1
                last_term_dt = None
                last_award_dt = None
                seen_tender_discs = set()
                has_multi_lot_award = False
                round_max_lots = len(m_lots) if nt in TENDER_STAGE_TYPES else 0
            if nt in TENDER_STAGE_TYPES and not other_lot_partial and not is_multi_lot_partial_rebid:
                last_tender_dt = pub_dt
                last_tender_title = title
                last_tender_is_rebid = is_rebid
                if disc is not None:
                    seen_tender_discs.add(disc)
    return round_idx, ordered[round_start:] or ordered


def split_active_round_for(ordered: list[dict], *, extract_lot_disc=None) -> tuple[int, list[dict]]:
    """Chronologically sort ordered members and return (round_idx, active_round_members)."""
    chron = sorted(ordered, key=notice_timeline_sort_key)
    return split_active_round(chron, extract_lot_disc=extract_lot_disc)


class LifecycleStagePolicy:
    """Facade exposing single deterministic lifecycle stage transitions."""

    stage_from_notice_type = staticmethod(stage_from_notice_type)
    compute_project_stage = staticmethod(compute_project_stage)
    derive_lot_status = staticmethod(derive_lot_status)
    active_retender_after_award_stage = staticmethod(active_retender_after_award_stage)
    selected_title_member = staticmethod(selected_title_member)
    valid_pub_dt = staticmethod(valid_pub_dt)
    resolve_reopened_cluster_stage = staticmethod(resolve_reopened_cluster_stage)
    split_active_round = staticmethod(split_active_round)
    split_active_round_for = staticmethod(split_active_round_for)


ProjectLifecycleRoundResolver = LifecycleStagePolicy
