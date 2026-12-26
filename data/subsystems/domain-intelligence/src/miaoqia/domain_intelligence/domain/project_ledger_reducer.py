"""Single pure-function ProjectLedgerReducer (canonical lot basis, disjoint set-cover, round state machine).

R5-pure domain module: zero sqlalchemy/psycopg/kernel imports.
Implements the Stage E0 V1-Pass 8 verified ledger semantics plus P7_06 subproject ordinal backup.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
import re
from typing import Any

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    _CORE_TITLE_BRACKET_RE,
    _CORE_TITLE_STAGE_SUFFIX_RE,
    _PUNCT_SPACE_RE,
    dice_3gram,
)

from .lifecycle import (
    REBID_TITLE_RE,
    RESULT_AMEND_TITLE_RE,
    _AWARD_AMEND_SUBSTRINGS,
    _FIRST_ROUND_TITLE_RE,
    is_award_amendment as _lc_is_award_amendment,
)
from .bidder_merge import BidderMergePolicy
from .notice_projection import (
    _cny_decimal,
    _is_budget_mismatch_tiny_amount,
    _is_implausible_service_budget,
    _is_implausible_small_facility_amount,
    _is_implausible_tiny_unit_rate,
    _works_bid_floor,
)
from .typed_project_codes import (
    MAX_CNY_AMOUNT,
    ONE_CENT,
    ZERO,
    clean_code_raw,
    compute_lcp_lcs_residuals,
    extract_notice_code_profile,
    parse_cn_or_int,
    parse_dt_utc,
    parse_money_decimal,
    strip_subject_strict,
    to_halfwidth,
    within_rel,
)

# At most 3 new compiled regexes (well under repo budget <= 510 after Phase 1 -16 deletions).
_LOT_UNIT = r"(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包|标)"
_ENUM_LIST_RE = re.compile(
    rf"(?:第\s*)?{_LOT_UNIT}?\s*([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)(?:\s*(?:{_LOT_UNIT})?\s*[、,，及和与/]\s*(?:第\s*)?(?:{_LOT_UNIT})?\s*([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+))+\s*{_LOT_UNIT}?"
)
_ENUM_ITEM_RE = re.compile(
    r"(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包|标)\s*([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)|([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)"
)
_SINGLE_ORD_LOT_RE = re.compile(
    r"(?:第?\s*([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)|(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)\s*([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)(?![0-9A-Za-z]))"
)

_WHOLE_SCOPE_KEYS = frozenset({
    "", "1", "0", "all", "default", "lot-default", "unpartitioned",
    "默认", "默认标段", "默认标包", "无", "不分包", "不分标段", "整包",
    "本项目", "全部", "全标段", "总承包", "epc", "epc总承包", "施工总承包",
    "工程总承包", "设计采购施工总承包", "设计施工总承包", "勘察设计施工总承包",
})
_SINGLE_MODALITY_NAMES = frozenset({
    "建设实施代建标", "代建标", "施工标", "监理标", "设计标", "勘察标", "检测标", "监测标",
    "采购标", "货物标", "服务标", "设备标", "机电标", "土建标", "绿化标", "信息化标", "软件标",
})
_MODALITY_ROOTS = (
    "建设实施代建", "代建", "勘察设计施工总承包", "设计施工总承包", "工程总承包", "施工总承包", "epc总承包", "总承包",
    "施工", "监理", "设计", "勘察", "检测", "监测", "采购", "服务", "货物", "设备",
)
_ALNUM_LOT_PREFIXES = ("JL", "SG", "TJ", "BD", "JD", "LM", "QL", "SD", "FZ", "JA", "ZB", "GC", "ZCB", "EPC")
_ROMAN_ASCII = {"VIII": 8, "VII": 7, "III": 3, "II": 2, "IV": 4, "IX": 9, "VI": 6, "I": 1, "V": 5, "X": 10}
_VOID_ENDINGS = frozenset({"voided", "failed_bid", "abandoned", "failed", "cancelled", "terminated"})
_VOID_WORDS = ("废标", "流标", "终止", "失败", "取消", "不足三家")
_AMEND_WORDS = ("更正", "变更", "调整")
_MULTI_SEPS = ("、", ",", "，", "及", "和", "与", "/")
_RANGE_SEPS = ("-", "~", "—", "至", "到")
_LOT_UNIT_WORDS = ("采购包", "合同包", "品目包", "子包", "标段", "标包", "分包", "包件", "标项", "包", "标")
_AWARD_AMEND_CUES = _AWARD_AMEND_SUBSTRINGS + (
    "中标公告更正", "成交公告更正", "中标结果澄清", "成交结果澄清",
    "中标结果补充", "成交结果补充", "中标更正", "成交更正",
)


def is_award_amendment(title: str | None, amended_stage: str | None = None) -> bool:
    """Single-truth classifier for amendment notices modifying an award/result stage."""
    if _lc_is_award_amendment({"amended_stage": amended_stage}, title=title or ""):
        return True
    t = title or ""
    if not t:
        return False
    return any(cue in t for cue in _AWARD_AMEND_CUES)


def build_cluster_org_uscc_map(notices_or_rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Build strictly unambiguous cluster-scoped norm_name -> 18-char USCC bijection."""
    candidates: dict[str, set[str]] = defaultdict(set)

    def _record(name: object, uscc: object) -> None:
        if not isinstance(name, str) or not isinstance(uscc, str):
            return
        u = uscc.strip().upper()
        if len(u) != 18:
            return
        cleaned = _canon.clean_org_name(name) or name.strip()
        nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned)).lower()
        if len(nk) >= 4:
            candidates[nk].add(u)

    for obj in notices_or_rows:
        if not isinstance(obj, Mapping):
            continue
        # Award-line dict shape
        if "winner_name" in obj or "winner_uscc" in obj:
            _record(obj.get("winner_name"), obj.get("winner_uscc"))
        if "buyer_name" in obj or "buyer_uscc" in obj:
            _record(obj.get("buyer_name"), obj.get("buyer_uscc"))
        # Ledger record shape
        _record(obj.get("bn"), obj.get("bu"))
        ctr = obj.get("ctr")
        if isinstance(ctr, Mapping):
            sup = ctr.get("sup")
            if isinstance(sup, Mapping):
                _record(sup.get("n"), sup.get("u"))
        for lot in obj.get("lots") or ():
            if not isinstance(lot, Mapping):
                continue
            for br in lot.get("br") or ():
                if not isinstance(br, Mapping):
                    continue
                b = br.get("b")
                if isinstance(b, Mapping):
                    _record(b.get("n"), b.get("u"))
                for cm in br.get("cm") or ():
                    if isinstance(cm, Mapping):
                        _record(cm.get("n"), cm.get("u"))
            for w in lot.get("ws") or ():
                if isinstance(w, Mapping):
                    b = w.get("b")
                    if isinstance(b, Mapping):
                        _record(b.get("n"), b.get("u"))

    return {nk: next(iter(us)) for nk, us in candidates.items() if len(us) == 1}


def _norm_whole_scope_token(tok: str) -> str:
    s = (tok or "").strip().lower()
    for suf in ("标段", "标包", "分包", "包件", "标项", "项目", "工程"):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)].strip()
    return s
_INLINE_CONSORTIUM_CUES = (
    "联合体成员方", "联合体成员", "成员方", "成员单位", "成员",
)
_LEAD_ROLE_PREFIXES = (
    "牵头人", "牵头方", "牵头单位", "主办方",
    "联合体牵头人", "联合体牵头方", "投标联合体", "联合体",
)
_STAGE_MAP = {
    "tender": ("tender", 0),
    "prequalification": ("tender", 0),
    "intent": ("tender", 0),
    "plan": ("tender", 0),
    "inquiry": ("tender", 0),
    "consultation": ("tender", 0),
    "negotiation": ("tender", 0),
    "single_source": ("tender", 0),
    "framework": ("tender", 0),
    "price_limit": ("tender", 0),
    "supplier_enrollment": ("tender", 0),
    "amendment": ("tender", 0),
    "clarification": ("tender", 0),
    "candidate": ("candidate", 1),
    "award": ("award", 2),
    "contract": ("contract", 3),
    "acceptance": ("contract", 3),
    "failure": ("ending", -1),
    "termination": ("ending", -1),
}
_ORD_CHARS = set("0123456789一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ")


@dataclass(frozen=True)
class LotRef:
    raw_key: str
    raw_name: str
    ordinals: frozenset[int]
    modality: str | None
    code_key: str | None
    is_whole_scope: bool
    is_unindexed: bool


@dataclass
class WinnerLine:
    winner_name: str
    winner_key: str
    uscc: str | None
    is_lead: bool
    consortium_size: int
    full_lot_award_cny: Decimal | None
    pro_rata_amount_cny: Decimal | None
    allocation_method: str


@dataclass
class CellObs:
    fact_id: str
    source_id: str
    source_tier: int
    notice_type: str
    stage: str
    stage_rank: int
    pub_dt: datetime | None
    obs_dt: datetime | None
    lot_ref: LotRef
    coverage: frozenset[str]
    budget_cny: Decimal | None
    max_price_cny: Decimal | None
    award_cny: Decimal | None
    is_explicit_lot_budget: bool
    is_explicit_lot_max_price: bool
    is_ending: bool
    ending_type: str | None
    title: str
    winners: list[WinnerLine] = field(default_factory=list)
    winner_keys: frozenset[str] = frozenset()
    lead_key: str | None = None
    is_rebid: bool = False
    is_first_round: bool = False
    is_shortlist: bool = False


@dataclass
class ReducedProject:
    cluster_id: str
    member_fids: list[str]
    atomic_basis: list[str]
    stage: str
    budget_cny: Decimal | None
    max_price_cny: Decimal | None
    award_amount_cny: Decimal | None
    lot_statuses: dict[str, str]
    active_winner_lines: list[dict[str, Any]]
    budget_cover: list[tuple[list[str], str, str]]
    max_price_cover: list[tuple[list[str], str, str]]
    award_cover: list[tuple[list[str], str, str]]
    cell_lot_keys: dict[str, str] = field(default_factory=dict)


def split_dec(total: Decimal, k: int) -> list[Decimal]:
    if k <= 0:
        return []
    if k == 1:
        return [total.quantize(ONE_CENT)]
    share = (total / Decimal(k)).quantize(ONE_CENT, rounding=ROUND_DOWN)
    rem = (total - share * k).quantize(ONE_CENT)
    return [share + rem] + [share] * (k - 1)


def _strip_code_prefix(raw_key: str, code_stems: frozenset[str]) -> str:
    s = to_halfwidth(raw_key).strip()
    su = s.upper()
    for st in sorted(code_stems, key=len, reverse=True):
        if st and su.startswith(st) and len(su) > len(st):
            rest = s[len(st):].lstrip("-_/:： ")
            if rest:
                return rest
    return s


def _is_modality_single_label(s: str) -> bool:
    t = s.strip().lower()
    if t.startswith(("工程", "项目")):
        t = t[2:]
    for suf in ("标段", "标包", "标", "包"):
        if t.endswith(suf):
            t = t[: -len(suf)]
            break
    return t in _MODALITY_ROOTS


def _extract_range_ordinals(s: str) -> set[int]:
    out: set[int] = set()
    for sep in _RANGE_SEPS:
        idx = 0
        while True:
            pos = s.find(sep, idx)
            if pos < 0:
                break
            idx = pos + len(sep)
            # Scan left digits
            l = pos
            while l > 0 and s[l - 1] == " ":
                l -= 1
            le = l
            while l > 0 and s[l - 1].isascii() and s[l - 1].isdigit():
                l -= 1
            # Scan right digits
            r = pos + len(sep)
            while r < len(s) and s[r] == " ":
                r += 1
            rs = r
            while r < len(s) and s[r].isascii() and s[r].isdigit():
                r += 1
            if l < le and rs < r:
                left_ctx = s[max(0, l - 4) : l]
                right_ctx = s[r : min(len(s), r + 4)].lstrip()
                has_unit = any(u in left_ctx for u in _LOT_UNIT_WORDS) or any(right_ctx.startswith(u) for u in _LOT_UNIT_WORDS)
                if has_unit:
                    a, b = int(s[l:le]), int(s[rs:r])
                    if 1 <= a < b <= 50 and (b - a) <= 20:
                        out.update(range(a, b + 1))
    return out


def _scan_alnum_lot_code(s: str) -> str | None:
    su = s.upper()
    for pref in _ALNUM_LOT_PREFIXES:
        idx = 0
        while True:
            pos = su.find(pref, idx)
            if pos < 0:
                break
            idx = pos + 1
            if pos > 0 and su[pos - 1].isascii() and su[pos - 1].isalnum():
                continue
            p = pos + len(pref)
            if p < len(su) and su[p] in "-_":
                p += 1
            dig_start = p
            while p < len(su) and su[p].isascii() and su[p].isdigit():
                p += 1
            if p > dig_start and (p - dig_start) <= 3:
                if p < len(su) and su[p].isascii() and su[p].isalpha():
                    p += 1
                tail = su[p : min(len(su), p + 4)].lstrip()
                if any(tail.startswith(u) for u in ("标段", "标包", "包件", "分包", "标项")):
                    return su[pos:p].replace("_", "-")
    return None


def _is_bare_alnum_lot_key(s: str) -> bool:
    su = s.strip().upper()
    if len(su) == 1 and su.isascii() and su.isalpha():
        return True
    for pref in _ALNUM_LOT_PREFIXES:
        if su.startswith(pref):
            rest = su[len(pref):].lstrip("-_/")
            if rest and rest[:-1].isdigit() and (rest[-1].isdigit() or rest[-1].isalpha()) and len(rest) <= 4:
                return True
    # e.g. L1, B1, P2
    p = 0
    while p < len(su) and su[p].isascii() and su[p].isalpha():
        p += 1
    if 1 <= p <= 4:
        rest = su[p:].lstrip("-_")
        if rest.isascii() and rest.isdigit() and 1 <= len(rest) <= 2:
            return True
    return False


def _scan_roman_lot_ords(s: str) -> set[int]:
    hits: set[int] = set()
    for rom, val in _ROMAN_ASCII.items():
        idx = 0
        while True:
            pos = s.find(rom, idx)
            if pos < 0:
                break
            idx = pos + len(rom)
            if pos > 0 and s[pos - 1].isascii() and s[pos - 1].isalpha():
                continue
            tail = s[pos + len(rom) :].lstrip()
            if any(tail.startswith(u) for u in ("标段", "标包", "包件", "分包", "标项", "包")):
                hits.add(val)
    return hits


def _scan_letter_lot_code(s: str) -> str | None:
    for i, ch in enumerate(s):
        if ch in "ABCDEFGH":
            if i > 0 and s[i - 1].isascii() and s[i - 1].isalnum():
                continue
            tail = s[i + 1 :].lstrip()
            for u in ("采购包", "合同包", "品目包", "子包", "标段", "标包", "分包", "包件", "标项", "包"):
                if tail.startswith(u):
                    after = tail[len(u) : len(u) + 1]
                    if after not in ("准", "志", "明", "识", "的", "装", "括", "含"):
                        return ch
    return None


def _extract_ord_tokens(seg: str) -> list[str]:
    out: list[str] = []
    cur: list[str] = []
    for ch in seg:
        if ch in _ORD_CHARS:
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur.clear()
    if cur:
        out.append("".join(cur))
    return out


def extract_ordinals_from_text(text: str) -> frozenset[int]:
    """Parse single ordinal, enumerations ('采购包1、采购包2、采购包3'), or ranges ('1-2标段').

    Rule C: trailing standalone lot designation beats echoed umbrella enumeration prefix.
    """
    if not text:
        return frozenset()
    s = to_halfwidth(text).strip()
    ords: set[int] = _extract_range_ordinals(s)
    if any(sep in s for sep in _MULTI_SEPS):
        m_blk = _ENUM_LIST_RE.search(s)
        if m_blk:
            for tok in _extract_ord_tokens(m_blk.group(0)):
                v = parse_cn_or_int(tok)
                if v is not None:
                    ords.add(v)
        items = _ENUM_ITEM_RE.findall(s)
        if len(items) >= 2:
            for g1, g2 in items:
                v = parse_cn_or_int(g1 or g2)
                if v is not None:
                    ords.add(v)
    if ords:
        if len(ords) >= 2:
            s_clean = _CORE_TITLE_BRACKET_RE.sub("", _CORE_TITLE_STAGE_SUFFIX_RE.sub("", s).strip()).strip()
            enum_end = -1
            if m_blk_end := _ENUM_LIST_RE.search(s_clean):
                enum_end = m_blk_end.end()
            all_singles = list(_SINGLE_ORD_LOT_RE.finditer(s_clean))
            if all_singles:
                last_m = all_singles[-1]
                last_v = parse_cn_or_int(last_m.group(1) or last_m.group(2))
                if last_v is not None and last_v in ords:
                    before_ch = s_clean[last_m.start() - 1] if last_m.start() > 0 else " "
                    after_tail = s_clean[last_m.end():].lstrip()
                    is_enum_member = before_ch in _MULTI_SEPS or (after_tail[:1] in _MULTI_SEPS)
                    if (not is_enum_member) and (
                        (enum_end > 0 and last_m.start() >= enum_end)
                        or (len(all_singles) >= 3 and last_m.end() >= len(s_clean) - 6)
                    ):
                        return frozenset({last_v})
        return frozenset(ords)

    hits: set[int] = set()
    for m in _SINGLE_ORD_LOT_RE.finditer(s):
        tok = m.group(1) or m.group(2)
        if tok in ("标", "包"):
            continue
        if m.start() > 0 and s[m.start() - 1] in ("承", "总", "打", "发", "外", "转", "全", "整", "单"):
            continue
        if tok.isascii() and tok.isdigit() and len(tok) >= 4:
            continue
        if m.group(1) == "一" and m.start() > 0 and s[m.start() - 1] in ("唯", "统", "某", "每"):
            continue
        if m.group(2) is not None:
            if m.start() > 0 and s[m.start() - 1] in "ABCDEFGH":
                continue
            after_ch = s[m.end() : m.end() + 1]
            if after_ch in ("次", "轮", "回", "期", "批", "年", "月", "日", "天", "周", "个", "项", "家", "台", "套"):
                continue
        v = parse_cn_or_int(tok)
        if v is not None:
            hits.add(v)
    if not hits:
        hits.update(_scan_roman_lot_ords(s))
    return frozenset(hits)


def parse_lot_ref(raw_key: Any, raw_name: Any, *, notice_title: str, total_lots: int, code_stems: frozenset[str]) -> LotRef:
    rk = to_halfwidth(str(raw_key or "")).strip()
    rn = to_halfwidth(str(raw_name or "")).strip()
    rk_stripped = _strip_code_prefix(rk, code_stems) if rk else ""
    rk_low = rk_stripped.lower().strip()

    if rk_low in _WHOLE_SCOPE_KEYS and total_lots == 1:
        for src_text in (notice_title, rn):
            if not src_text:
                continue
            st_norm = src_text.strip()
            if st_norm in _SINGLE_MODALITY_NAMES:
                return LotRef(rk, rn, frozenset(), st_norm, None, False, False)
            ck = _scan_alnum_lot_code(src_text)
            if ck:
                return LotRef(rk, rn, frozenset(), None, ck, False, False)
            ords = extract_ordinals_from_text(src_text)
            if ords:
                return LotRef(rk, rn, ords, None, None, False, False)
            lk = _scan_letter_lot_code(src_text)
            if lk:
                return LotRef(rk, rn, frozenset(), None, lk, False, False)
        return LotRef(rk, rn, frozenset(), None, None, True, True)

    if rk_stripped.isascii() and rk_stripped.isdigit():
        v = int(rk_stripped)
        if 1 <= v <= 100:
            if total_lots == 1 and not rn and notice_title:
                title_lk = _scan_letter_lot_code(notice_title)
                if title_lk and not extract_ordinals_from_text(notice_title) and (ord(title_lk) - ord("A") + 1) != v:
                    return LotRef(rk, rn, frozenset(), None, title_lk, False, False)
            return LotRef(rk, rn, frozenset({v}), None, None, False, False)

    if rk_low in _WHOLE_SCOPE_KEYS or _is_modality_single_label(rk_low):
        if rk_stripped in _SINGLE_MODALITY_NAMES:
            return LotRef(rk, rn, frozenset(), rk_stripped, None, False, False)
        return LotRef(rk, rn, frozenset(), None, None, True, True)

    ords = extract_ordinals_from_text(rk_stripped)
    if ords:
        return LotRef(rk, rn, ords, None, None, False, False)

    # Trailing hyphenated lot ordinal (e.g. HYPH-7, B2-07, CODE-3) when prefix is not a year/date.
    if "-" in rk_stripped or "_" in rk_stripped:
        sep = "-" if "-" in rk_stripped else "_"
        prefix, tail = rk_stripped.rsplit(sep, 1)
        tail_s = tail.strip()
        pref_s = prefix.strip()
        if (
            tail_s.isascii()
            and tail_s.isdigit()
            and 1 <= len(tail_s) <= 2
            and 1 <= int(tail_s) <= 100
            and pref_s
            and not (len(pref_s) == 4 and pref_s.isdigit() and pref_s[:2] in ("19", "20"))
            and not (len(pref_s) >= 8 and pref_s[-8:].isdigit() and pref_s[-8:-6] in ("19", "20"))
        ):
            return LotRef(rk, rn, frozenset({int(tail_s)}), None, None, False, False)

    if _is_bare_alnum_lot_key(rk_stripped):
        return LotRef(rk, rn, frozenset(), None, rk_stripped.upper(), False, False)

    if rk_stripped in _SINGLE_MODALITY_NAMES:
        return LotRef(rk, rn, frozenset(), rk_stripped, None, False, False)

    if total_lots == 1:
        if notice_title and dice_3gram(rk_stripped, notice_title) >= 0.72:
            ords_t = extract_ordinals_from_text(rn or notice_title)
            if ords_t:
                return LotRef(rk, rn, ords_t, None, None, False, False)
            return LotRef(rk, rn, frozenset(), None, None, True, True)
        ords_rn = extract_ordinals_from_text(rn)
        if ords_rn:
            return LotRef(rk, rn, ords_rn, None, None, False, False)

    norm_desc = _PUNCT_SPACE_RE.sub("", rk_stripped).lower()
    if norm_desc and norm_desc not in _WHOLE_SCOPE_KEYS:
        alnum_rk = _scan_alnum_lot_code(rk_stripped)
        if alnum_rk:
            return LotRef(rk, rn, frozenset(), None, alnum_rk, False, False)
        if total_lots == 1:
            alnum_rn = _scan_alnum_lot_code(rn or notice_title)
            if alnum_rn:
                return LotRef(rk, rn, frozenset(), None, alnum_rn, False, False)
        if len(norm_desc) <= 24:
            return LotRef(rk, rn, frozenset(), norm_desc, None, False, False)
        if total_lots >= 2:
            return LotRef(rk, rn, frozenset(), f"{norm_desc[:24]}_{abs(hash(norm_desc)) % 10000}", None, False, False)
        return LotRef(rk, rn, frozenset(), None, None, True, True)
    return LotRef(rk, rn, frozenset(), None, None, True, True)


def _dedup_cell_winners(
    raw_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]],
    cell_award_fallback: Decimal | None,
    *,
    is_notice_level_award: bool = False,
) -> tuple[list[WinnerLine], frozenset[str], str | None]:
    if not raw_entries:
        return [], frozenset(), None
    folded: list[tuple[list[tuple[str, str | None, str]], Decimal | None]] = []
    for members, price in raw_entries:
        m_keys = {m[2] for m in members}
        merged_idx = None
        for idx, (f_members, _fp) in enumerate(folded):
            if m_keys & {m[2] for m in f_members}:
                merged_idx = idx
                break
        if merged_idx is not None:
            f_members, f_price = folded[merged_idx]
            base_m, extra_m = (members, f_members) if len(members) > len(f_members) else (f_members, members)
            seen_k = {m[2] for m in base_m}
            combined = list(base_m) + [m for m in extra_m if m[2] not in seen_k]
            if price is not None and f_price is not None:
                best_p = max(price, f_price) if within_rel(price, f_price, Decimal("0.0001")) else (price + f_price).quantize(ONE_CENT)
            else:
                best_p = f_price if f_price is not None else price
            folded[merged_idx] = (combined, best_p)
        else:
            folded.append((members, price))

    priced = [p for _, p in folded if p is not None and p > ZERO]
    all_priced = len(priced) == len(folded) and len(folded) > 0
    if cell_award_fallback is not None and len(folded) == 1:
        ep = folded[0][1]
        if (
            ep is None
            or ep > cell_award_fallback * Decimal("1.05")
            or (cell_award_fallback >= Decimal("1000") and ep < cell_award_fallback * Decimal("0.05"))
        ):
            folded[0] = (folded[0][0], cell_award_fallback)
            priced = [cell_award_fallback]
            all_priced = True

    if all_priced:
        cell_total = sum(priced, ZERO).quantize(ONE_CENT)
        fb_is_single_row = (
            cell_award_fallback is not None
            and len({str(p.quantize(ONE_CENT)) for p in priced}) >= 2
            and any(within_rel(cell_award_fallback, p, Decimal("0.005")) for p in priced)
        )
        if cell_award_fallback is not None and len(folded) >= 2 and cell_total > cell_award_fallback * Decimal("1.05"):
            if is_notice_level_award:
                tight_tol = max(Decimal("1.00"), cell_award_fallback * Decimal("0.001"))
                exact_matches = [
                    (m, p) for m, p in folded
                    if p is not None and abs(p - cell_award_fallback) <= tight_tol
                ]
                if not exact_matches:
                    wide_tol = max(Decimal("1.00"), cell_award_fallback * Decimal("0.01"))
                    exact_matches = [
                        (m, p) for m, p in folded
                        if p is not None and abs(p - cell_award_fallback) <= wide_tol
                    ]
                if len(exact_matches) == 1 and exact_matches[0][1] is not None:
                    folded = exact_matches
                    cell_total = exact_matches[0][1].quantize(ONE_CENT)
                    alloc_method = "consortium_pro_rata" if len(folded[0][0]) > 1 else "lot_total"
                    entry_shares = [cell_total]
                else:
                    cell_total = cell_award_fallback
                    alloc_method = "equal_split"
                    entry_shares = split_dec(cell_total, len(folded))
            elif not fb_is_single_row:
                cell_total = cell_award_fallback
                alloc_method = "equal_split"
                entry_shares = split_dec(cell_total, len(folded))
            else:
                alloc_method = "consortium_pro_rata" if any(len(m) > 1 for m, _ in folded) else "lot_total"
                entry_shares = [p if p is not None else ZERO for _, p in folded]
        else:
            alloc_method = "consortium_pro_rata" if any(len(m) > 1 for m, _ in folded) else "lot_total"
            entry_shares = [p if p is not None else ZERO for _, p in folded]
    elif cell_award_fallback is not None:
        cell_total = cell_award_fallback
        alloc_method = "equal_split" if len(folded) > 1 else ("consortium_pro_rata" if len(folded[0][0]) > 1 else "lot_total")
        entry_shares = split_dec(cell_total, len(folded))
    else:
        cell_total = None
        alloc_method = "unallocated"
        entry_shares = []

    out_lines: list[WinnerLine] = []
    all_keys: set[str] = set()
    lead_key: str | None = None
    for idx, (members, _) in enumerate(folded):
        k_sz = len(members)
        e_share = entry_shares[idx] if entry_shares else None
        m_shares = split_dec(e_share, k_sz) if e_share is not None else [None] * k_sz
        for m_idx, (nm, us, wk) in enumerate(members):
            all_keys.add(wk)
            if idx == 0 and m_idx == 0:
                lead_key = wk
            out_lines.append(WinnerLine(
                winner_name=nm,
                winner_key=wk,
                uscc=us,
                is_lead=(m_idx == 0),
                consortium_size=k_sz,
                full_lot_award_cny=cell_total,
                pro_rata_amount_cny=m_shares[m_idx],
                allocation_method=alloc_method,
            ))
    return out_lines, frozenset(all_keys), lead_key


def disjoint_max_refinement_cover(
    items: list[tuple[frozenset[str], Decimal, tuple, str]],
) -> tuple[Decimal | None, list[tuple[frozenset[str], Decimal, str]]]:
    """Select pairwise-disjoint subsets maximizing (coverage_size, subset_count, priority_sum)."""
    if not items:
        return None, []
    best_by_cov: dict[frozenset[str], tuple[Decimal, tuple, str]] = {}
    for cov, amt, prio, fid in items:
        if not cov or amt <= ZERO:
            continue
        prev = best_by_cov.get(cov)
        if prev is None or prio > prev[1]:
            best_by_cov[cov] = (amt, prio, fid)
    if not best_by_cov:
        return None, []

    cands = [(cov, amt, prio, fid) for cov, (amt, prio, fid) in best_by_cov.items()]
    cands.sort(key=lambda x: (len(x[0]), tuple(-v if isinstance(v, (int, float)) else 0 for v in x[2]), x[3]))

    if len(cands) <= 16:
        best_score: tuple[int, int, Any] = (-1, -1, None)
        best_pick: list[int] = []
        n = len(cands)

        def dfs(idx: int, used: frozenset[str], picked: list[int], cov_sz: int, cnt: int) -> None:
            nonlocal best_score, best_pick
            if idx == n:
                if best_score[0] < 0 or (cov_sz, cnt) > (best_score[0], best_score[1]):
                    best_score = (cov_sz, cnt, tuple(cands[i][2] for i in picked))
                    best_pick = list(picked)
                return
            rem_union = set(used)
            for j in range(idx, n):
                if cands[j][0].isdisjoint(used):
                    rem_union.update(cands[j][0])
            if len(rem_union) < best_score[0]:
                return
            cov_i = cands[idx][0]
            if cov_i.isdisjoint(used):
                picked.append(idx)
                dfs(idx + 1, used | cov_i, picked, cov_sz + len(cov_i), cnt + 1)
                picked.pop()
            dfs(idx + 1, used, picked, cov_sz, cnt)

        dfs(0, frozenset(), [], 0, 0)
        chosen = [(cands[i][0], cands[i][1], cands[i][3]) for i in best_pick]
    else:
        used_s: set[str] = set()
        chosen = []
        for cov, amt, _prio, fid in cands:
            if cov.isdisjoint(used_s):
                used_s.update(cov)
                chosen.append((cov, amt, fid))

    seen: set[str] = set()
    for cov, _, _ in chosen:
        assert cov.isdisjoint(seen), f"Overlap violation in cover: {cov} & {seen}"
        seen.update(cov)
    total = sum((amt for _, amt, _ in chosen), ZERO).quantize(ONE_CENT)
    return total, chosen


def _subset_sum_match(target: Decimal, candidates: list[tuple[str, Decimal]], rel_tol: Decimal) -> list[str] | None:
    if not candidates or len(candidates) > 12:
        return None
    single_hits = [k for k, amt in candidates if within_rel(target, amt, rel_tol)]
    if len(single_hits) == 1:
        return single_hits
    full_sum = sum((amt for _, amt in candidates), ZERO)
    if len(candidates) >= 2 and within_rel(target, full_sum, rel_tol):
        return [k for k, _ in candidates]
    hits: list[list[str]] = []
    max_lim = target + max(Decimal("1.00"), target * rel_tol)

    def dfs(idx: int, chosen: list[str], acc: Decimal) -> None:
        if len(hits) >= 2:
            return
        if chosen and within_rel(acc, target, rel_tol):
            hits.append(list(chosen))
            return
        if idx >= len(candidates) or acc > max_lim:
            return
        k, amt = candidates[idx]
        chosen.append(k)
        dfs(idx + 1, chosen, acc + amt)
        chosen.pop()
        dfs(idx + 1, chosen, acc)

    dfs(0, [], ZERO)
    return hits[0] if len(hits) == 1 else None


def _basis_sort_key(x: str) -> tuple[int, int, str]:
    if x.startswith("L"):
        p = 1
        while p < len(x) and x[p].isascii() and x[p].isdigit():
            p += 1
        num = int(x[1:p]) if p > 1 else 0
        return (0, num, x)
    return (1 if x.startswith("C:") else 2, 0, x)


def _default_org_key(name: str | None, uscc: str | None = None) -> str | None:
    u = (uscc or "").strip().upper()
    if len(u) == 18:
        return f"uscc:{u}"
    s = to_halfwidth(name or "")
    for cut in ("(成员方", "成员方:", "成员方：", "(成员:", "(成员：", "成员:", "成员："):
        pos = s.find(cut)
        if pos >= 2:
            s = s[:pos]
    for tag in (
        "(联合体主牵头人)", "(联合体牵头人)", "(联合体牵头方)", "(联合体成员)", "(联合体)",
        "(非联合体)", "非联合体", "(独立投标人)", "(牵头人)", "(牵头方)",
        "(成员方)", "(成员)", "(本部)",
    ):
        s = s.replace(tag, "")
    nk = _PUNCT_SPACE_RE.sub("", s).lower()
    return f"name:{nk}" if len(nk) >= 2 else None


def _default_split_members(raw: str | None) -> list[str]:
    if not raw or not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text:
        return []

    def _split_flat(seg_text: str) -> list[str]:
        buf: list[str] = []
        out_parts: list[str] = []
        for ch in seg_text:
            if ch in "、,，;；/／|":
                seg = "".join(buf).strip()
                if seg:
                    out_parts.append(seg)
                buf.clear()
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            out_parts.append(tail)
        return out_parts

    def _strip_role_prefix(s: str) -> str:
        t = s.strip()
        for pref in (*_LEAD_ROLE_PREFIXES, *_INLINE_CONSORTIUM_CUES):
            if t.startswith(pref):
                rest = t[len(pref):].lstrip(":： ")
                if rest:
                    return rest
        return t

    def _split_consortium_hyphens(s: str) -> list[str]:
        if "联合体" not in s:
            return [s]
        cleaned = s
        dp_idx = cleaned.find("对项目")
        if dp_idx > 0:
            cleaned = cleaned[:dp_idx].strip()
        for suf in ("投标联合体", "联合体"):
            if cleaned.endswith(suf) and len(cleaned) > len(suf):
                cleaned = cleaned[:-len(suf)].strip()
        org_suffixes = ("公司", "院", "局", "中心", "集团", "所", "厂")
        chunks: list[str] = []
        start = 0
        for idx, ch in enumerate(cleaned):
            if ch == "-" and idx > start and cleaned[:idx].endswith(org_suffixes):
                seg = cleaned[start:idx].strip()
                if seg:
                    chunks.append(seg)
                start = idx + 1
        tail = cleaned[start:].strip()
        if tail:
            chunks.append(tail)
        return chunks if chunks else [s]

    # Handle inline parenthetical consortium lists: "A公司（联合体成员：B公司、C公司）"
    # or "（牵头人：A公司，成员：B公司、C公司）" while keeping lead contractor first.
    open_idx = -1
    close_idx = -1
    for op, cl in (("（", "）"), ("(", ")")):
        oi = text.find(op)
        ci = text.rfind(cl)
        if oi >= 0 and ci > oi:
            inner = text[oi + 1:ci]
            if any(cue in inner for cue in _INLINE_CONSORTIUM_CUES):
                open_idx, close_idx = oi, ci
                break
    if open_idx >= 0 and close_idx > open_idx:
        outer = text[:open_idx].strip()
        inner = text[open_idx + 1:close_idx].strip()
        lead_parts = [_strip_role_prefix(p) for p in _split_flat(outer)] if outer else []
        member_parts: list[str] = []
        # Find earliest member cue inside parens so any leading "牵头人：X" precedes members.
        cue_pos = -1
        cue_len = 0
        for cue in _INLINE_CONSORTIUM_CUES:
            idx = inner.find(cue)
            if idx >= 0 and (cue_pos < 0 or idx < cue_pos):
                cue_pos = idx
                cue_len = len(cue)
        if cue_pos >= 0:
            before_cue = inner[:cue_pos].strip(" ，,、;；")
            after_cue = inner[cue_pos + cue_len:].lstrip(":： ")
            if before_cue:
                lead_parts.extend(_strip_role_prefix(p) for p in _split_flat(before_cue))
            member_parts.extend(_strip_role_prefix(p) for p in _split_flat(after_cue))
        else:
            member_parts.extend(_strip_role_prefix(p) for p in _split_flat(inner))
        combined = [p for p in (*lead_parts, *member_parts) if p]
        if combined:
            return combined

    parts: list[str] = []
    for seg in _split_flat(text):
        for sub in _split_consortium_hyphens(seg):
            st = _strip_role_prefix(sub)
            if st:
                parts.append(st)
    return parts if parts else [text]


def _strip_inline_code_label(text: str) -> str:
    s = text
    for cue in ("项目编号", "招标编号", "采购编号", "编号"):
        idx = s.find(cue)
        if idx >= 0:
            j = idx + len(cue)
            while j < len(s) and s[j] in ":： ":
                j += 1
            k = j
            while k < len(s) and (s[k].isascii() and (s[k].isalnum() or s[k] in "-_[]()")):
                k += 1
            if k > j:
                s = s[:idx] + s[k:]
    return s


def _alnum_code_tokens(s: str) -> set[str]:
    out: set[str] = set()
    cur: list[str] = []
    for ch in s:
        if ch.isascii() and (ch.isalnum() or ch == "-"):
            cur.append(ch)
        elif cur:
            tok = "".join(cur)
            if len(tok) >= 4 and any(c.isdigit() for c in tok):
                out.add(tok)
            cur.clear()
    if cur:
        tok = "".join(cur)
        if len(tok) >= 4 and any(c.isdigit() for c in tok):
            out.add(tok)
    return out


class ProjectLedgerReducer:
    """Single pure-function project/lot/winner/stage/money ledger reducer."""

    def __init__(
        self,
        *,
        canonical_org_key: Callable[[str | None, str | None], str | None] | None = None,
        split_org_members: Callable[[str | None], list[str]] | None = None,
    ) -> None:
        self._canon_org_key = canonical_org_key or _default_org_key
        self._split_members = split_org_members or _default_split_members

    def reduce(self, cluster_id: str, notices: Sequence[Mapping[str, Any]]) -> ReducedProject:
        notice_list = list(notices)
        cluster_uscc_map = build_cluster_org_uscc_map(notice_list)

        def _ck(name: str | None, uscc: str | None) -> str | None:
            u = str(uscc or "").strip().upper()
            if len(u) != 18 and isinstance(name, str) and name.strip():
                cleaned = _canon.clean_org_name(name) or name.strip()
                nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned)).lower()
                u = cluster_uscc_map.get(nk, "")
            return self._canon_org_key(name, u or None)

        code_stems: set[str] = set()
        for rec in notice_list:
            prof = extract_notice_code_profile(rec)  # type: ignore[arg-type]
            code_stems.update(prof.statutory_stems)
            code_stems.update(prof.batch_codes)
        f_stems = frozenset(code_stems)

        raw_cells: list[CellObs] = []
        distinct_modalities: set[str] = set()
        distinct_ordinals: set[int] = set()
        distinct_codes: set[str] = set()
        notice_level_budgets: list[tuple[Decimal, str, int, float]] = []
        notice_level_max_prices: list[tuple[Decimal, str, int, float]] = []
        ctr_meta_by_fid: dict[str, tuple[int | None, bool]] = {}
        aw_annual_fids: set[str] = set()

        unindexed_ctr_keys: set[str] = set()
        ctr_code_by_fid: dict[str, str] = {}
        for rec in notice_list:
            if rec.get("nt") == "contract":
                ctr_d = rec.get("ctr") if isinstance(rec.get("ctr"), dict) else {}
                ccode = clean_code_raw(ctr_d.get("code"))
                if not ccode:
                    nc_raw = clean_code_raw(rec.get("nc"))
                    if nc_raw and nc_raw not in f_stems:
                        ccode = nc_raw
                if ccode:
                    ctr_code_by_fid[rec["fid"]] = ccode
                td_raw = ctr_d.get("td")
                td_val = int(td_raw) if isinstance(td_raw, (int, float)) else None
                ctr_meta_by_fid[str(rec["fid"])] = (td_val, bool(ctr_d.get("ann")))
                sup_n = (ctr_d.get("sup") or {}).get("n") if isinstance(ctr_d.get("sup"), dict) else None
                sup_u = (ctr_d.get("sup") or {}).get("u") if isinstance(ctr_d.get("sup"), dict) else None
                sup_k = _ck(sup_n, sup_u) if sup_n else None
                camt = str(parse_money_decimal(ctr_d.get("amt")) or parse_money_decimal(rec.get("aw")) or "")
                ckey = ccode or (f"{sup_k}:{camt}" if sup_k else (f"{rec['fid']}:{camt}" if camt else rec["fid"]))
                unindexed_ctr_keys.add(ckey)
        has_multi_distinct_contracts = len(unindexed_ctr_keys) >= 2

        # Phase A: Parse notice lots into CellObs
        for rec in notice_list:
            fid = str(rec["fid"])
            sid = str(rec.get("sid") or "")
            ck = rec.get("ck") if isinstance(rec.get("ck"), dict) else {}
            stier = int(ck.get("tier") or 3)
            nt = str(rec.get("nt") or "tender")
            stage, srank = _STAGE_MAP.get(nt, ("tender", 0))
            title = str(rec.get("t") or "")
            if rec.get("ann_aw"):
                aw_annual_fids.add(fid)
            if nt in ("award", "contract") and _canon.is_non_award_rejection_title(title):
                stage, srank = ("other", -1)
            amd_info = rec.get("amd") if isinstance(rec.get("amd"), dict) else None
            if nt == "amendment" and is_award_amendment(title, amd_info.get("amended_stage") if amd_info is not None else None):
                stage, srank = ("award", 3)
            pub_dt = parse_dt_utc(rec.get("pub"))
            obs_dt = parse_dt_utc(rec.get("fobs") or rec.get("obs"))
            is_rebid = bool(REBID_TITLE_RE.search(title))
            is_r1 = bool(_FIRST_ROUND_TITLE_RE.search(title))

            n_budget = parse_money_decimal(rec.get("b"))
            n_max_price = parse_money_decimal(rec.get("mp"))
            n_award = None if stage == "other" else parse_money_decimal(rec.get("aw"))
            n_ts = pub_dt.timestamp() if pub_dt else (obs_dt.timestamp() if obs_dt else 0.0)
            if n_budget is not None and stage != "ending":
                if not (n_max_price is not None and n_max_price > ZERO and n_budget >= n_max_price * Decimal("10")):
                    st_p = 3 if nt == "amendment" else (2 if stage == "tender" else 1)
                    notice_level_budgets.append((n_budget, fid, st_p * 10 - stier, n_ts))
            if n_max_price is not None and stage != "ending":
                st_p = 3 if nt == "amendment" else (2 if stage == "tender" else 1)
                notice_level_max_prices.append((n_max_price, fid, st_p * 10 - stier, n_ts))

            ctr = rec.get("ctr")
            ctr_amt = None
            ctr_members: list[tuple[str, str | None, str]] = []
            if isinstance(ctr, dict) and stage != "other":
                if str(ctr.get("kind") or "").lower() not in ("ceiling", "estimated"):
                    ctr_amt = parse_money_decimal(ctr.get("amt"))
                sup = ctr.get("sup")
                if isinstance(sup, dict) and sup.get("n"):
                    raw_names = self._split_members(sup["n"])
                    su = (str(sup.get("u") or "").strip().upper()) or None
                    for nm in raw_names:
                        wk = _ck(nm, su if len(raw_names) == 1 else None)
                        if wk:
                            ctr_members.append((nm, su if len(raw_names) == 1 else None, wk))

            lots = list(rec.get("lots") or [])
            if not lots:
                lots = [{"k": "1", "n": None, "b": None, "mp": None, "aw": None, "end": None, "br": None, "ws": None}]
            total_lots = len(lots)
            title_has_lot_marker = bool(extract_ordinals_from_text(title) or _scan_alnum_lot_code(title))

            for lot_idx, lot in enumerate(lots):
                lref = parse_lot_ref(lot.get("k"), lot.get("n"), notice_title=title, total_lots=total_lots, code_stems=f_stems)
                if total_lots >= 2 and lref.is_unindexed:
                    lref = LotRef(lref.raw_key, lref.raw_name, frozenset({lot_idx + 1}), None, None, False, False)
                if lref.ordinals:
                    distinct_ordinals.update(lref.ordinals)
                if lref.modality:
                    distinct_modalities.add(lref.modality)
                if lref.code_key:
                    distinct_codes.add(lref.code_key)

                lb = parse_money_decimal(lot.get("b"))
                lmp = parse_money_decimal(lot.get("mp"))
                law = parse_money_decimal(lot.get("aw"))
                law_explicit = law
                is_exp_b = lb is not None
                is_exp_mp = lmp is not None
                whole_single_ok = (
                    total_lots == 1
                    and lref.ordinals <= frozenset({1})
                    and not lref.code_key
                    and not lref.modality
                    and not title_has_lot_marker
                )
                if whole_single_ok and lb is not None and n_budget is not None and Decimal("1.15") * lb <= n_budget <= Decimal("8.0") * lb:
                    is_exp_b = False
                    lb = n_budget
                elif total_lots == 1 and lb is None:
                    lb = n_budget
                if whole_single_ok and lmp is not None and n_max_price is not None and Decimal("1.15") * lmp <= n_max_price <= Decimal("8.0") * lmp:
                    is_exp_mp = False
                    lmp = n_max_price
                if total_lots == 1:
                    if lmp is None:
                        lmp = n_max_price
                    if law is None:
                        law = n_award if stage == "award" else (ctr_amt if stage == "contract" else n_award)

                if lb is not None and lmp is not None and lmp > ZERO and lb >= lmp * Decimal("10"):
                    lb = None

                end_type = lot.get("end")
                is_end = (stage == "ending") or (end_type in _VOID_ENDINGS)

                raw_win_entries: list[tuple[list[tuple[str, str | None, str]], Decimal | None]] = []
                br_dicts = [br for br in (lot.get("br") or ()) if isinstance(br, dict)]
                is_shortlist = (
                    stage == "award"
                    and not is_end
                    and bool(br_dicts)
                    and all(br.get("rk") == "framework_shortlist" for br in br_dicts)
                )
                has_explicit_contract_award = (
                    stage == "award"
                    and any(br.get("rk") == "contract_award" for br in br_dicts)
                    and any(br.get("rk") is None and br.get("rn") is not None for br in br_dicts)
                )
                if stage in ("award", "contract") and not is_end:
                    # Fold unfolded works consortium rows before member extraction when sharing a single lot/notice total.
                    cand_br_list: list[dict[str, Any]] = [
                        b for b in (lot.get("br") or ())
                        if isinstance(b, dict)
                        and b.get("rk") != "framework_shortlist"
                        and not (has_explicit_contract_award and b.get("rk") != "contract_award")
                        and (
                            (stage == "award" and ((b.get("st") == "award" and b.get("iw") is not False) or b.get("iw") is True))
                            or (stage == "contract" and b.get("iw") is not False)
                        )
                    ]
                    if stage == "award" and 2 <= len(cand_br_list) <= 10 and not any(b.get("cm") for b in cand_br_list) and not any(b.get("hi") for b in cand_br_list):
                        bm_input = [
                            {
                                "stage": b.get("st") or "award",
                                "is_winner": b.get("iw"),
                                "result_kind": b.get("rk"),
                                "bidder": {"name_raw": (b.get("b") or {}).get("n"), "uscc": (b.get("b") or {}).get("u")},
                                "price": {"value": b.get("p") or b.get("a"), "currency": "CNY"} if (b.get("p") or b.get("a")) else None,
                            }
                            for b in cand_br_list
                            if isinstance(b.get("b"), dict) and (b.get("b") or {}).get("n")
                        ]
                        if len(bm_input) == len(cand_br_list):
                            ref_aw_val = law if law is not None else n_award
                            folded_bm = BidderMergePolicy.fold_single_lot_award_consortiums(
                                bm_input,
                                title=title,
                                procurement_category=str(rec.get("pcat") or "") or None,
                                total_lots=1,
                                notice_award_amount={"value": str(ref_aw_val), "currency": "CNY"} if ref_aw_val is not None else None,
                                has_contract_pricing=bool(lot.get("hcp")),
                            )
                            if len(folded_bm) < len(bm_input):
                                cand_br_list = [
                                    {
                                        "b": {"n": (fb.get("bidder") or {}).get("name_raw"), "u": (fb.get("bidder") or {}).get("uscc")},
                                        "cm": [{"n": m.get("name_raw"), "u": m.get("uscc")} for m in (fb.get("consortium_members") or ())],
                                        "p": (fb.get("price") or {}).get("value") if isinstance(fb.get("price"), dict) else None,
                                        "a": None,
                                        "st": fb.get("stage"),
                                        "iw": fb.get("is_winner"),
                                        "rk": fb.get("result_kind"),
                                    }
                                    for fb in folded_bm
                                ]
                    for src_list in (cand_br_list, lot.get("ws") or ()):
                        for br in src_list:
                            if not isinstance(br, dict) or br.get("rk") == "framework_shortlist":
                                continue
                            if has_explicit_contract_award and br.get("rk") != "contract_award":
                                continue
                            bst, iw = br.get("st"), br.get("iw")
                            if stage == "award" and not ((bst == "award" and iw is not False) or iw is True):
                                continue
                            if stage == "contract" and iw is False:
                                continue
                            members: list[tuple[str, str | None, str]] = []
                            seen_mk: set[str] = set()
                            b_obj = br.get("b")
                            cm_list = [m for m in (br.get("cm") or []) if isinstance(m, dict) and m.get("n")]
                            src_m_objs = ([b_obj] if b_obj else []) + cm_list
                            for m_obj in src_m_objs:
                                if not isinstance(m_obj, dict) or not m_obj.get("n"):
                                    continue
                                parts = self._split_members(m_obj["n"])
                                mu = (str(m_obj.get("u") or "").strip().upper()) or None
                                for nm in parts:
                                    wk = _ck(nm, mu if len(parts) == 1 else None)
                                    if wk and wk not in seen_mk:
                                        seen_mk.add(wk)
                                        members.append((nm, mu if len(parts) == 1 else None, wk))
                            if not members:
                                continue
                            bp = parse_money_decimal(br.get("p")) or parse_money_decimal(br.get("a"))
                            raw_win_entries.append((members, bp))
                    if not raw_win_entries and stage == "contract" and ctr_members:
                        raw_win_entries.append((ctr_members, ctr_amt or law))

                cell_aw_fb = law
                if stage == "contract" and ctr_amt is not None and (cell_aw_fb is None or ctr_amt > ZERO):
                    cell_aw_fb = ctr_amt
                is_notice_level_award = (
                    stage == "award"
                    and total_lots == 1
                    and n_award is not None
                    and n_award > ZERO
                    and (law_explicit is None or within_rel(law_explicit, n_award, Decimal("0.005")))
                )
                wlines, wkeys, lead_k = _dedup_cell_winners(
                    raw_win_entries,
                    cell_aw_fb,
                    is_notice_level_award=is_notice_level_award,
                )
                if stage == "award" and not is_end and not raw_win_entries and (law is None or law <= ZERO):
                    void_blob = f"{title} {lot.get('n') or ''} {end_type or ''}"
                    if any(w in void_blob for w in _VOID_WORDS):
                        is_end = True
                        end_type = end_type or "voided"

                eff_aw = cell_aw_fb
                if wlines and wlines[0].full_lot_award_cny is not None:
                    eff_aw = wlines[0].full_lot_award_cny
                elif stage == "candidate":
                    for br in lot.get("br") or ():
                        if isinstance(br, dict) and br.get("rn") in (1, "1", None):
                            eff_aw = eff_aw or parse_money_decimal(br.get("p")) or parse_money_decimal(br.get("a"))
                            break
                if is_end:
                    eff_aw = None

                raw_cells.append(CellObs(
                    fact_id=fid, source_id=sid, source_tier=stier, notice_type=nt,
                    stage=stage, stage_rank=srank, pub_dt=pub_dt, obs_dt=obs_dt,
                    lot_ref=lref, coverage=frozenset(),
                    budget_cny=lb, max_price_cny=lmp, award_cny=eff_aw,
                    is_explicit_lot_budget=is_exp_b, is_explicit_lot_max_price=is_exp_mp,
                    is_ending=is_end, ending_type=end_type, title=title,
                    winners=wlines, winner_keys=wkeys, lead_key=lead_k,
                    is_rebid=is_rebid, is_first_round=is_r1, is_shortlist=is_shortlist,
                ))

        # Phase B: Canonical Atomic Lot Basis L + (LCP, LCS) discriminator (incl. P7_06)
        ord_to_fids: dict[int, set[str]] = defaultdict(set)
        for c in raw_cells:
            if not c.is_rebid and not c.is_ending and len(c.lot_ref.ordinals) == 1:
                ord_to_fids[next(iter(c.lot_ref.ordinals))].add(c.fact_id)
        shared_ord_fids: set[str] = set()
        for fset in ord_to_fids.values():
            if len(fset) >= 2:
                shared_ord_fids.update(fset)
        unindexed_fids = {
            c.fact_id for c in raw_cells
            if (not c.lot_ref.ordinals and not c.lot_ref.code_key and not c.lot_ref.modality)
            or (c.fact_id in shared_ord_fids and not c.is_rebid and not c.is_ending)
        }
        disc_tags_by_fid: dict[str, str] = {}
        if len(unindexed_fids) >= 2:
            subj_by_fid: dict[str, str] = {}
            for rec in notice_list:
                fid_r = str(rec["fid"])
                if fid_r not in unindexed_fids:
                    continue
                p_r = extract_notice_code_profile(rec)  # type: ignore[arg-type]
                all_c = tuple(p_r.statutory_stems | p_r.approval_codes | p_r.batch_codes | p_r.inline_batch_codes | p_r.contract_codes)
                raw_t = _strip_inline_code_label(str(rec.get("t") or ""))
                cs = REBID_TITLE_RE.sub("", strip_subject_strict(raw_t, buyer=str(rec.get("bn") or ""), codes=all_c)).strip()
                if cs:
                    subj_by_fid[fid_r] = cs
            res_map = compute_lcp_lcs_residuals(subj_by_fid)
            if len({r for r in res_map.values() if r}) >= 2:
                cell_by_fid: dict[str, list[CellObs]] = defaultdict(list)
                for c in raw_cells:
                    cell_by_fid[c.fact_id].append(c)
                stat_by_fid = {str(rec["fid"]): extract_notice_code_profile(rec).statutory_stems for rec in notice_list}  # type: ignore[arg-type]

                def _valid_scope_pair(ra: str, rb: str) -> bool:
                    if len(ra) < 2 or len(rb) < 2 or ra in rb or rb in ra:
                        return False
                    na, nb = _norm_whole_scope_token(ra), _norm_whole_scope_token(rb)
                    if na in _WHOLE_SCOPE_KEYS and nb in _WHOLE_SCOPE_KEYS:
                        return False
                    if dice_3gram(ra, rb) < 0.50:
                        return True
                    ta, tb = _alnum_code_tokens(ra), _alnum_code_tokens(rb)
                    return bool(ta and tb and ta.isdisjoint(tb))

                activate_res = False
                res_fids = [f for f, r in res_map.items() if r]
                for ia in range(len(res_fids)):
                    if activate_res:
                        break
                    fa, ra = res_fids[ia], res_map[res_fids[ia]]
                    ca_list = cell_by_fid.get(fa, [])
                    sa_set = {c.stage for c in ca_list}
                    wa_set = set().union(*(c.winner_keys for c in ca_list if c.winner_keys)) if ca_list else set()
                    aa_vals = [c.award_cny or c.max_price_cny or c.budget_cny for c in ca_list if (c.award_cny or c.max_price_cny or c.budget_cny)]
                    for ib in range(ia + 1, len(res_fids)):
                        fb, rb = res_fids[ib], res_map[res_fids[ib]]
                        if rb == ra or not _valid_scope_pair(ra, rb):
                            continue
                        cb_list = cell_by_fid.get(fb, [])
                        sb_set = {c.stage for c in cb_list}
                        wb_set = set().union(*(c.winner_keys for c in cb_list if c.winner_keys)) if cb_list else set()
                        ab_vals = [c.award_cny or c.max_price_cny or c.budget_cny for c in cb_list if (c.award_cny or c.max_price_cny or c.budget_cny)]
                        same_stem = bool(stat_by_fid.get(fa) and stat_by_fid.get(fa) == stat_by_fid.get(fb))
                        cross_stage_pair = bool(sa_set & sb_set) or (
                            bool((sa_set | sb_set) <= {"tender", "award", "contract"})
                        )
                        if (
                            same_stem
                            and cross_stage_pair
                            and aa_vals and ab_vals
                            and within_rel(max(aa_vals), max(ab_vals), Decimal("0.005"))
                        ):
                            continue
                        if (
                            same_stem
                            and wa_set and wb_set and bool(wa_set & wb_set)
                            and aa_vals and ab_vals
                            and within_rel(max(aa_vals), max(ab_vals), Decimal("0.005"))
                        ):
                            continue
                        activate_res = True
                        break
                if activate_res:
                    disc_tags_by_fid = {f: r for f, r in res_map.items() if r}
        has_distinct_disc_tags = len(set(disc_tags_by_fid.values())) >= 2

        ord_lot_names: list[tuple[frozenset[int], str]] = []
        for c in raw_cells:
            if len(c.lot_ref.ordinals) == 1 and c.lot_ref.raw_name:
                nm_c = _PUNCT_SPACE_RE.sub("", to_halfwidth(c.lot_ref.raw_name)).lower()
                if len(nm_c) >= 4:
                    ord_lot_names.append((c.lot_ref.ordinals, nm_c))
        if ord_lot_names:
            for c in raw_cells:
                lr = c.lot_ref
                if not lr.ordinals and not lr.code_key and lr.modality:
                    m_c = _PUNCT_SPACE_RE.sub("", to_halfwidth(lr.modality)).lower()
                    if len(m_c) >= 4:
                        for ords, nm_c in ord_lot_names:
                            if dice_3gram(m_c, nm_c) >= 0.80 or (min(len(m_c), len(nm_c)) >= 8 and (m_c.startswith(nm_c[:8]) or nm_c.startswith(m_c[:8]))):
                                c.lot_ref = LotRef(lr.raw_key, lr.raw_name, ords, None, None, False, False)
                                break

        if any(o >= 2 for o in distinct_ordinals):
            ge2_win_amts = [
                (rc.winner_keys, rc.award_cny)
                for rc in raw_cells
                if any(o >= 2 for o in rc.lot_ref.ordinals) and rc.winner_keys and rc.award_cny is not None
            ]
            for c in raw_cells:
                lr = c.lot_ref
                if (
                    lr.is_unindexed and not lr.code_key and not lr.modality
                    and not c.is_rebid and not c.is_ending
                    and str(lr.raw_key or "").strip() in ("1", "01")
                    and c.stage in ("award", "contract")
                ):
                    matches_ge2 = (
                        c.award_cny is not None and bool(c.winner_keys)
                        and any((c.winner_keys & wk2) and within_rel(c.award_cny, am2, Decimal("0.05")) for wk2, am2 in ge2_win_amts)
                    )
                    if not matches_ge2:
                        c.lot_ref = LotRef(lr.raw_key, lr.raw_name, frozenset({1}), None, None, False, False)
                        distinct_ordinals.add(1)

        collapse_modalities = (len(distinct_modalities) == 1 and not distinct_ordinals and not distinct_codes)
        basis_set: set[str] = set()
        for c in raw_cells:
            lr = c.lot_ref
            if lr.ordinals:
                for o in lr.ordinals:
                    lk_tok = f"L{o}:D:{disc_tags_by_fid[c.fact_id]}" if (has_distinct_disc_tags and c.fact_id in disc_tags_by_fid) else f"L{o}"
                    basis_set.add(lk_tok)
            elif lr.code_key:
                basis_set.add(f"C:{lr.code_key}")
            elif lr.modality and not collapse_modalities:
                basis_set.add(f"M:{lr.modality}")
            elif has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                basis_set.add(f"D:{disc_tags_by_fid[c.fact_id]}")
        basis = sorted(basis_set or {"L1"}, key=_basis_sort_key)

        for c in raw_cells:
            lr = c.lot_ref
            if lr.ordinals:
                if has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                    c.coverage = frozenset(f"L{o}:D:{disc_tags_by_fid[c.fact_id]}" for o in lr.ordinals)
                else:
                    c.coverage = frozenset(f"L{o}" for o in lr.ordinals)
            elif lr.code_key:
                c.coverage = frozenset({f"C:{lr.code_key}"})
            elif lr.modality and not collapse_modalities:
                c.coverage = frozenset({f"M:{lr.modality}"})
            elif has_distinct_disc_tags and c.fact_id in disc_tags_by_fid:
                c.coverage = frozenset({f"D:{disc_tags_by_fid[c.fact_id]}"})
            elif len(basis) == 1:
                c.coverage = frozenset(basis)
            else:
                c.coverage = frozenset()

        # Phase C: Bidirectional bipartite alignment of unindexed follow-up notices
        if len(basis) >= 2:
            indexed_by_winner: dict[str, list[tuple[frozenset[str], Decimal, str]]] = defaultdict(list)
            for c in raw_cells:
                if c.coverage and c.stage in ("award", "contract", "candidate") and not c.is_ending and c.award_cny is not None:
                    for wk in c.winner_keys:
                        indexed_by_winner[wk].append((c.coverage, c.award_cny, c.stage))

            lot_winner_amts: dict[str, dict[str, Decimal]] = defaultdict(dict)
            for stg_pref in ("award", "contract", "candidate"):
                for c in raw_cells:
                    if len(c.coverage) == 1 and c.stage == stg_pref and not c.is_ending and c.award_cny is not None:
                        lk = next(iter(c.coverage))
                        for wk in c.winner_keys:
                            lot_winner_amts[wk].setdefault(lk, c.award_cny)

            for c in raw_cells:
                if c.coverage:
                    continue
                if c.stage in ("award", "contract") and not c.is_ending:
                    rel_tol = Decimal("0.15") if c.stage == "contract" else Decimal("0.005")
                    if c.award_cny is not None:
                        comp_hits = {
                            cov_o
                            for wk in c.winner_keys
                            for cov_o, amt_o, stg_o in indexed_by_winner.get(wk, ())
                            if stg_o in ("award", "contract") and within_rel(c.award_cny, amt_o, Decimal("0.005"))
                        }
                        if len(comp_hits) == 1:
                            c.coverage = next(iter(comp_hits))
                            continue
                    cand_lots: dict[str, Decimal] = {}
                    for wk in c.winner_keys:
                        cand_lots.update(lot_winner_amts.get(wk, {}))
                    if len(cand_lots) == 1:
                        only_lk, only_amt = next(iter(cand_lots.items()))
                        if c.award_cny is None or within_rel(c.award_cny, only_amt, rel_tol):
                            c.coverage = frozenset({only_lk})
                            continue
                    elif len(cand_lots) >= 2 and c.award_cny is not None:
                        matched = _subset_sum_match(c.award_cny, sorted(cand_lots.items()), Decimal("0.005"))
                        if not matched and c.stage == "contract":
                            matched = _subset_sum_match(c.award_cny, sorted(cand_lots.items()), rel_tol)
                        if matched:
                            c.coverage = frozenset(matched)
                            continue
                    if c.award_cny is not None:
                        all_lot_amts: dict[str, Decimal] = {}
                        for rc in raw_cells:
                            if len(rc.coverage) == 1 and rc.stage in ("award", "contract") and not rc.is_ending and rc.award_cny is not None:
                                all_lot_amts.setdefault(next(iter(rc.coverage)), rc.award_cny)
                        matched = _subset_sum_match(c.award_cny, sorted(all_lot_amts.items()), Decimal("0.005"))
                        if matched:
                            c.coverage = frozenset(matched)
                            continue
                    if c.stage == "contract" and has_multi_distinct_contracts:
                        c_tag = ctr_code_by_fid.get(c.fact_id) or f"fid_{c.fact_id}"
                        u_key = f"K:{c_tag}"
                        c.coverage = frozenset({u_key})
                        if u_key not in basis:
                            basis.append(u_key)
                    elif c.lead_key:
                        slot_idx = sum(1 for x in basis if x.startswith("K:U:")) + 1
                        u_key = f"K:U:{slot_idx}"
                        c.coverage = frozenset({u_key})
                        if u_key not in basis:
                            basis.append(u_key)
                    else:
                        c.coverage = frozenset(basis)
                else:
                    c.coverage = frozenset(basis)

        # Phase C2: Multi-distinct-contract sub-split on ANY basis slot
        if has_multi_distinct_contracts:
            ctr_by_cov: dict[frozenset[str], list[CellObs]] = defaultdict(list)
            for c in raw_cells:
                if c.stage == "contract" and not c.is_ending and c.coverage:
                    ctr_by_cov[c.coverage].append(c)
            for cov, ctr_cells in ctr_by_cov.items():
                if len(ctr_cells) < 2:
                    continue

                def _ctr_sig(cell: CellObs) -> str:
                    ccode = ctr_code_by_fid.get(cell.fact_id)
                    return ccode if ccode else (f"{cell.lead_key}:{cell.award_cny}" if cell.lead_key else f"{cell.fact_id}:{cell.award_cny}")

                if len({_ctr_sig(c) for c in ctr_cells}) < 2:
                    continue
                has_distinct_codes = len({ctr_code_by_fid.get(c.fact_id) for c in ctr_cells if ctr_code_by_fid.get(c.fact_id)}) >= 2
                distinct_lead_amt = {(c.lead_key, str(c.award_cny)) for c in ctr_cells if c.award_cny is not None}
                if not has_distinct_codes and len(distinct_lead_amt) < 2:
                    continue
                priced_ctrs = [c for c in ctr_cells if c.award_cny is not None and c.award_cny > ZERO]
                umbrella_ctrs: set[str] = set()
                if len(priced_ctrs) >= 3:
                    for uc in priced_ctrs:
                        uc_code = ctr_code_by_fid.get(uc.fact_id)
                        other_ctrs = [x for x in priced_ctrs if x.fact_id != uc.fact_id]
                        other_codes = {ctr_code_by_fid.get(x.fact_id) for x in other_ctrs if ctr_code_by_fid.get(x.fact_id)}
                        if uc_code and uc_code not in other_codes:
                            continue
                        other_winners = set().union(*(x.winner_keys for x in other_ctrs))
                        if other_winners and not other_winners.issubset(uc.winner_keys):
                            continue
                        others = [x.award_cny for x in other_ctrs if x.award_cny is not None]
                        if others and within_rel(uc.award_cny, sum(others, ZERO), Decimal("0.005")):
                            umbrella_ctrs.add(uc.fact_id)
                cov_prefix = "+".join(sorted(cov))
                split_ctrs = [c for c in ctr_cells if c.fact_id not in umbrella_ctrs]
                aw_same_cov = [c for c in raw_cells if c.stage == "award" and not c.is_ending and c.coverage == cov and c.award_cny is not None]
                aw_amts = {c.award_cny for c in aw_same_cov}
                if len(aw_amts) == 1 and not has_distinct_codes and any(c.award_cny == next(iter(aw_amts)) for c in split_ctrs) and len({c.award_cny for c in split_ctrs}) == 1:
                    continue
                new_sub_keys: list[str] = []
                for c in split_ctrs:
                    uk = f"K:{cov_prefix}:{_ctr_sig(c)}"
                    c.coverage = frozenset({uk})
                    if uk not in new_sub_keys:
                        new_sub_keys.append(uk)
                if new_sub_keys:
                    new_sub_fs = frozenset(new_sub_keys)
                    for c in raw_cells:
                        if c.fact_id in umbrella_ctrs and c.coverage == cov:
                            c.coverage = new_sub_fs
                        elif c not in split_ctrs and c.coverage == cov:
                            c.coverage = new_sub_fs
                    if len(cov) == 1:
                        old_atom = next(iter(cov))
                        basis = [x for x in basis if x != old_atom] + new_sub_keys
                        for c in raw_cells:
                            if old_atom in c.coverage and c.stage != "contract":
                                c.coverage = (c.coverage - cov) | new_sub_fs
                    else:
                        for uk in new_sub_keys:
                            if uk not in basis:
                                basis.append(uk)
                    basis = sorted(set(basis), key=_basis_sort_key)

        # Phase C2b: Cross-notice disjoint-package awards on unindexed/multi-package L1
        l1_fs = frozenset({"L1"})
        cand_l1_aws = [
            c for c in raw_cells
            if c.stage == "award" and not c.is_ending and c.coverage == l1_fs
            and (c.lot_ref.is_unindexed or len(c.lot_ref.ordinals) >= 2)
            and c.winner_keys and c.lead_key and not c.is_rebid
            and not any(w in (c.title or "") for w in _AMEND_WORDS)
        ]
        if len(cand_l1_aws) >= 2:
            by_wkset: dict[frozenset[str], CellObs] = {}
            for c in sorted(cand_l1_aws, key=lambda x: ((x.pub_dt.timestamp() if x.pub_dt else 0.0), -x.source_tier, x.fact_id)):
                by_wkset[c.winner_keys] = c
            uniq_aws = list(by_wkset.values())
            if len(uniq_aws) >= 2:
                seen_wks: set[str] = set()
                all_disjoint = True
                for c in uniq_aws:
                    if seen_wks & c.winner_keys:
                        all_disjoint = False
                        break
                    seen_wks.update(c.winner_keys)
                if all_disjoint:
                    for ia in range(len(uniq_aws)):
                        if not all_disjoint:
                            break
                        ca = uniq_aws[ia]
                        an = (ca.lead_key or "").removeprefix("name:")
                        for ib in range(ia + 1, len(uniq_aws)):
                            cb = uniq_aws[ib]
                            bn = (cb.lead_key or "").removeprefix("name:")
                            if (
                                ca.award_cny is not None
                                and cb.award_cny is not None
                                and within_rel(ca.award_cny, cb.award_cny, Decimal("0.005"))
                                and an
                                and bn
                                and (an.startswith(bn) or bn.startswith(an))
                            ):
                                all_disjoint = False
                                break
                min_ts = min((x.pub_dt.timestamp() if x.pub_dt else 0.0) for x in uniq_aws)
                max_ts = max((x.pub_dt.timestamp() if x.pub_dt else 0.0) for x in uniq_aws)
                has_intervening = any(
                    (c.is_ending or c.notice_type == "amendment") and c.pub_dt is not None and min_ts < c.pub_dt.timestamp() < max_ts
                    for c in raw_cells
                )
                aw_sum = sum((x.award_cny for x in uniq_aws if x.award_cny is not None), ZERO)
                ref_vals = [nb[0] for nb in notice_level_budgets] + [nmp[0] for nmp in notice_level_max_prices]
                ref_ok = (not ref_vals) or (aw_sum <= max(ref_vals) * Decimal("1.05"))
                other_l1_rebid = any(
                    c.stage == "award" and not c.is_ending and c.coverage == l1_fs
                    and (c.is_rebid or any(w in (c.title or "") for w in _AMEND_WORDS))
                    for c in raw_cells
                )
                if all_disjoint and not has_intervening and ref_ok and not other_l1_rebid:
                    ordered_uniq = sorted(
                        uniq_aws,
                        key=lambda x: ((x.pub_dt.timestamp() if x.pub_dt else 0.0), x.fact_id),
                    )
                    new_akeys: list[str] = []
                    for pkg_idx, c in enumerate(ordered_uniq, start=1):
                        ak = f"P:L1:{pkg_idx}"
                        c.coverage = frozenset({ak})
                        new_akeys.append(ak)
                    new_akeys_fs = frozenset(new_akeys)
                    for c in raw_cells:
                        if c.coverage == l1_fs and c not in uniq_aws:
                            c.coverage = new_akeys_fs
                    basis = sorted(set([x for x in basis if x != "L1"] + new_akeys), key=_basis_sort_key)

        # Round-2 partial-lot renumbering remap
        def _ts(c: CellObs) -> float:
            if c.pub_dt is not None:
                return c.pub_dt.timestamp()
            if c.obs_dt is not None:
                return c.obs_dt.timestamp()
            return 0.0

        r1_l1_aw = [
            c for c in raw_cells
            if not c.is_rebid and not c.is_ending and c.coverage == l1_fs and c.stage in ("award", "contract")
            and ((c.award_cny is not None and c.award_cny > ZERO) or bool(c.winners))
        ]
        if r1_l1_aw and not any(c.is_ending and not c.is_rebid and c.coverage == l1_fs for c in raw_cells):
            r1_max_ts = max(_ts(c) for c in r1_l1_aw)
            r1_wins = set().union(*(c.winner_keys for c in r1_l1_aw))
            r1_names = {_PUNCT_SPACE_RE.sub("", to_halfwidth(c.lot_ref.raw_name or "")).lower() for c in r1_l1_aw if c.lot_ref.raw_name}
            for r2 in raw_cells:
                if r2.is_rebid and not r2.is_ending and r2.coverage == l1_fs and r2.stage in ("award", "contract", "tender") and _ts(r2) >= r1_max_ts:
                    disjoint_w = bool(r1_wins and r2.winner_keys and r1_wins.isdisjoint(r2.winner_keys))
                    r2_nm = _PUNCT_SPACE_RE.sub("", to_halfwidth(r2.lot_ref.raw_name or "")).lower()
                    distinct_nm = bool(r1_names and r2_nm and all(dice_3gram(r2_nm, rn) < 0.70 for rn in r1_names))
                    if not (disjoint_w or distinct_nm):
                        continue
                    failed_sibs: list[str] = []
                    for lk in basis:
                        if lk == "L1":
                            continue
                        has_end = any(c.is_ending and c.coverage == frozenset({lk}) for c in raw_cells)
                        has_aw = any(not c.is_ending and c.coverage == frozenset({lk}) and c.stage in ("award", "contract") and ((c.award_cny is not None and c.award_cny > ZERO) or bool(c.winners)) for c in raw_cells)
                        if has_end and not has_aw:
                            failed_sibs.insert(0, lk)
                        elif not has_aw:
                            failed_sibs.append(lk)
                    if failed_sibs:
                        r2.coverage = frozenset({failed_sibs[0]})
                    elif distinct_nm:
                        r2.coverage = frozenset({"R2:L1"})
                        if "R2:L1" not in basis:
                            basis.append("R2:L1")

        # Phase D: Per-Atomic-Lot Round State Machine
        full_basis_fs = frozenset(basis)

        def _is_whole_end(c: CellObs) -> bool:
            return c.is_ending and c.coverage == full_basis_fs and c.lot_ref.is_unindexed

        whole_ends = [c for c in raw_cells if _is_whole_end(c)]
        latest_whole_end_ts = max((_ts(c) for c in whole_ends), default=None)
        latest_whole_end_r1 = any(c.is_first_round for c in whole_ends if _ts(c) == latest_whole_end_ts)

        def _is_superseded_by_ending(c: CellObs) -> bool:
            if c.is_ending:
                return False
            c_ts = _ts(c)
            for e in raw_cells:
                if not e.is_ending or _is_whole_end(e) or not c.coverage.issubset(e.coverage):
                    continue
                e_ts = _ts(e)
                if e_ts > c_ts and not (c.is_rebid and e.is_first_round):
                    return True
                if e_ts == c_ts and c.stage not in ("award", "contract") and not (c.is_rebid and e.is_first_round):
                    return True
            if latest_whole_end_ts is not None:
                if latest_whole_end_ts > c_ts:
                    return True
                if latest_whole_end_ts == c_ts and c.stage not in ("award", "contract") and not (c.is_rebid and latest_whole_end_r1):
                    return True
            return False

        lot_statuses: dict[str, str] = {}
        for lk in basis:
            lk_cells = [c for c in raw_cells if lk in c.coverage]
            live_cells = [c for c in lk_cells if not c.is_ending and not _is_superseded_by_ending(c)]
            end_cells = [c for c in lk_cells if c.is_ending and (lk in c.coverage or _is_whole_end(c))]
            max_live_ts = max((_ts(c) for c in live_cells), default=-1.0)
            max_end_ts = max((_ts(c) for c in end_cells), default=-1.0)
            if any(c.stage == "contract" for c in live_cells):
                lot_statuses[lk] = "contracted"
            elif any(c.stage == "award" and ((c.award_cny is not None and c.award_cny > ZERO) or bool(c.winners)) and not c.is_shortlist for c in live_cells):
                lot_statuses[lk] = "awarded"
            elif any(c.stage == "award" and not c.is_ending and not c.is_shortlist for c in live_cells):
                lot_statuses[lk] = "awarded"
            elif any(c.stage == "award" and not c.is_ending and c.is_shortlist for c in live_cells):
                lot_statuses[lk] = "shortlisted"
            elif end_cells and max_end_ts >= max_live_ts:
                lot_statuses[lk] = "failed" if any(c.notice_type == "failure" for c in end_cells) else "terminated"
            elif any(c.stage == "candidate" for c in live_cells):
                lot_statuses[lk] = "candidate_published"
            elif any(c.notice_type in ("amendment", "clarification") for c in live_cells):
                lot_statuses[lk] = "amended"
            else:
                lot_statuses[lk] = "announced"

        active_cells_for_award = [c for c in raw_cells if not c.is_ending and not _is_superseded_by_ending(c)]

        # Phase E: Disjoint Maximum-Refinement Set Cover
        fid_cells_map: dict[str, list[CellObs]] = defaultdict(list)
        for c in raw_cells:
            if not c.is_ending:
                fid_cells_map[c.fact_id].append(c)

        for nb_val, nb_fid, _nb_sp, _nb_ts in notice_level_budgets:
            fc = fid_cells_map.get(nb_fid, [])
            if len(fc) < 2:
                continue
            priced_b = [c for c in fc if c.budget_cny is not None and c.budget_cny > ZERO]
            unpriced_b = [c for c in fc if c.budget_cny is None]
            if len(unpriced_b) == 1 and priced_b:
                sp = sum((c.budget_cny or ZERO for c in priced_b), ZERO)
                if nb_val <= sp * Decimal("1.05") and not any(within_rel(nb_val, c.budget_cny or ZERO, Decimal("0.02")) for c in priced_b):
                    unpriced_b[0].budget_cny = nb_val
                    unpriced_b[0].is_explicit_lot_budget = True

        for nmp_val, nmp_fid, _nmp_sp, _nmp_ts in notice_level_max_prices:
            fc = fid_cells_map.get(nmp_fid, [])
            if len(fc) < 2:
                continue
            priced_mp = [c for c in fc if c.max_price_cny is not None and c.max_price_cny > ZERO]
            unpriced_mp = [c for c in fc if c.max_price_cny is None]
            if len(unpriced_mp) == 1 and priced_mp:
                sp = sum((c.max_price_cny or ZERO for c in priced_mp), ZERO)
                if nmp_val <= sp * Decimal("1.05") and not any(within_rel(nmp_val, c.max_price_cny or ZERO, Decimal("0.02")) for c in priced_mp):
                    unpriced_mp[0].max_price_cny = nmp_val
                    unpriced_mp[0].is_explicit_lot_max_price = True

        fid_cov_union: dict[str, set[str]] = defaultdict(set)
        fid_exp_b_sum: dict[str, Decimal] = defaultdict(lambda: ZERO)
        fid_exp_mp_sum: dict[str, Decimal] = defaultdict(lambda: ZERO)
        atomic_exp_b: dict[str, Decimal] = {}
        atomic_exp_mp: dict[str, Decimal] = {}
        for c in raw_cells:
            if c.is_ending:
                continue
            fid_cov_union[c.fact_id].update(c.coverage)
            if c.is_explicit_lot_budget and c.budget_cny is not None:
                fid_exp_b_sum[c.fact_id] += c.budget_cny
                if len(c.coverage) == 1:
                    lk_a = next(iter(c.coverage))
                    atomic_exp_b[lk_a] = max(atomic_exp_b.get(lk_a, ZERO), c.budget_cny)
            if c.is_explicit_lot_max_price and c.max_price_cny is not None:
                fid_exp_mp_sum[c.fact_id] += c.max_price_cny
                if len(c.coverage) == 1:
                    lk_a = next(iter(c.coverage))
                    atomic_exp_mp[lk_a] = max(atomic_exp_mp.get(lk_a, ZERO), c.max_price_cny)
        atomic_b_total = sum(atomic_exp_b.values(), ZERO)
        atomic_mp_total = sum(atomic_exp_mp.values(), ZERO)
        single_lot_vals = list(atomic_exp_b.values()) + list(atomic_exp_mp.values())

        b_items: list[tuple[frozenset[str], Decimal, tuple, str]] = []
        for c in raw_cells:
            if c.budget_cny is None or not c.coverage or c.is_ending:
                continue
            st_prio = 3 if c.notice_type == "amendment" else (2 if c.stage == "tender" else 1)
            b_items.append((c.coverage, c.budget_cny, (st_prio, 1 if c.is_explicit_lot_budget else 0, -c.source_tier, _ts(c)), c.fact_id))
        for nb_val, nb_fid, nb_sp, nb_ts in notice_level_budgets:
            fc = fid_cells_map.get(nb_fid, [])
            m_lots = len(fc)
            p_lots = sum(1 for c in fc if c.is_explicit_lot_budget and c.budget_cny is not None and c.budget_cny > ZERO)
            s_p = fid_exp_b_sum.get(nb_fid, ZERO)
            u_cov = frozenset(fid_cov_union.get(nb_fid, set()))
            if m_lots >= 2 and 0 < p_lots < m_lots and nb_val > s_p * Decimal("1.05") and u_cov:
                b_items.append((u_cov, nb_val, (nb_sp // 10, 2, nb_sp % 10, nb_ts), nb_fid))
                continue
            if u_cov != full_basis_fs:
                continue
            if m_lots >= 2 and p_lots == m_lots and s_p > ZERO and nb_val < s_p * Decimal("0.98"):
                continue
            if len(basis) >= 2 and atomic_b_total > ZERO and nb_val < atomic_b_total * Decimal("0.95"):
                continue
            b_items.append((full_basis_fs, nb_val, (nb_sp // 10, 0, nb_sp % 10, nb_ts), nb_fid))
        budget_total, b_cover = disjoint_max_refinement_cover(b_items)
        if len(basis) == 1 and budget_total is not None and notice_level_budgets:
            ref_mp = max((x[0] for x in notice_level_max_prices), default=None)
            if ref_mp is not None and budget_total < ref_mp * Decimal("0.7"):
                full_b_match = [x[0] for x in notice_level_budgets if within_rel(x[0], ref_mp, Decimal("0.05"))]
                if full_b_match:
                    budget_total = max(full_b_match)
                    b_cover = [(full_basis_fs, budget_total, notice_level_budgets[0][1])]

        mp_items: list[tuple[frozenset[str], Decimal, tuple, str]] = []
        for c in raw_cells:
            if c.max_price_cny is None or not c.coverage or c.is_ending:
                continue
            if (
                len(basis) >= 2 and c.coverage == full_basis_fs and budget_total is not None
                and c.max_price_cny < budget_total * Decimal("0.65")
                and any(within_rel(c.max_price_cny, sv, Decimal("0.05")) for sv in single_lot_vals)
            ):
                continue
            st_prio = 3 if c.notice_type == "amendment" else (2 if c.stage == "tender" else 1)
            mp_items.append((c.coverage, c.max_price_cny, (st_prio, 1 if c.is_explicit_lot_max_price else 0, -c.source_tier, _ts(c)), c.fact_id))
        for nmp_val, nmp_fid, nmp_sp, nmp_ts in notice_level_max_prices:
            fc = fid_cells_map.get(nmp_fid, [])
            m_lots = len(fc)
            p_lots = sum(1 for c in fc if c.is_explicit_lot_max_price and c.max_price_cny is not None and c.max_price_cny > ZERO)
            s_p = fid_exp_mp_sum.get(nmp_fid, ZERO)
            u_cov = frozenset(fid_cov_union.get(nmp_fid, set()))
            if m_lots >= 2 and 0 < p_lots < m_lots and nmp_val > s_p * Decimal("1.05") and u_cov:
                mp_items.append((u_cov, nmp_val, (nmp_sp // 10, 2, nmp_sp % 10, nmp_ts), nmp_fid))
                continue
            if u_cov != full_basis_fs:
                continue
            if m_lots >= 2 and p_lots == m_lots and s_p > ZERO and nmp_val < s_p * Decimal("0.98"):
                continue
            if len(basis) >= 2 and atomic_mp_total > ZERO and nmp_val < atomic_mp_total * Decimal("0.95"):
                continue
            if budget_total is not None and nmp_val < budget_total * Decimal("0.65") and any(within_rel(nmp_val, sv, Decimal("0.05")) for sv in single_lot_vals):
                continue
            mp_items.append((full_basis_fs, nmp_val, (nmp_sp // 10, 0, nmp_sp % 10, nmp_ts), nmp_fid))
        max_price_total, mp_cover = disjoint_max_refinement_cover(mp_items)

        # Award / Contract cover with partial-contract conservation + post-Case-2a cross-lot dedup
        aw_by_cov: dict[frozenset[str], list[CellObs]] = defaultdict(list)
        ct_by_cov: dict[frozenset[str], list[CellObs]] = defaultdict(list)
        for c in active_cells_for_award:
            if not c.coverage:
                continue
            if c.stage == "award":
                aw_by_cov[c.coverage].append(c)
            elif c.stage == "contract":
                ct_by_cov[c.coverage].append(c)
        suppressed_partial_ctr_fids: set[tuple[frozenset[str], str]] = set()
        partial_multi_win_covs: dict[frozenset[str], tuple[Decimal, list[WinnerLine], str]] = {}
        all_ctr_winner_keys: set[str] = set()
        ctr_amt_by_winner: dict[str, Decimal] = {}
        for _c_cov, c_cells in ct_by_cov.items():
            for cc in c_cells:
                all_ctr_winner_keys.update(cc.winner_keys)
                if cc.award_cny is not None and cc.award_cny > ZERO and len(cc.winner_keys) == 1:
                    wk_only = next(iter(cc.winner_keys))
                    ctr_amt_by_winner[wk_only] = max(ctr_amt_by_winner.get(wk_only, ZERO), cc.award_cny)
        for cov, c_list in ct_by_cov.items():
            a_list = aw_by_cov.get(cov)
            if not a_list:
                continue
            best_aw = max(a_list, key=lambda x: (1 if x.award_cny is not None else 0, 1 if x.winners else 0, -x.source_tier, _ts(x)))
            a_aw = best_aw.award_cny
            if a_aw is None or a_aw <= ZERO:
                continue
            w_aw = best_aw.winner_keys
            w_ctr = set().union(*(x.winner_keys for x in c_list))
            priced_c = [x for x in c_list if x.award_cny is not None and x.award_cny > ZERO]
            if len(priced_c) == 1:
                s_ctr = priced_c[0].award_cny or ZERO
            else:
                uniq_c_by_sig: dict[str, Decimal] = {}
                for cc in priced_c:
                    sig = ctr_code_by_fid.get(cc.fact_id) or cc.lead_key or cc.fact_id
                    uniq_c_by_sig[sig] = max(uniq_c_by_sig.get(sig, ZERO), cc.award_cny or ZERO)
                s_ctr = sum(uniq_c_by_sig.values(), ZERO)
            if s_ctr <= ZERO:
                continue
            if s_ctr >= a_aw * Decimal("0.80"):
                continue
            if w_aw and w_aw.issubset(all_ctr_winner_keys):
                # F-08: Do not let a single annual/installment contract override a full multi-year award
                # for a solo winner on a single contract covering the same lot.
                is_installment_ctr = False
                if len(w_aw) == 1 and len(c_list) == 1 and len(priced_c) == 1 and w_ctr == w_aw:
                    c0 = priced_c[0]
                    td_days, is_ann_ctr = ctr_meta_by_fid.get(c0.fact_id, (None, False))
                    ratio = float(a_aw / s_ctr) if s_ctr > ZERO else 0.0
                    near_int_mult = any(abs(ratio - n) <= n * 0.05 for n in range(2, 11))
                    if is_ann_ctr or (td_days is not None and td_days <= 400) or near_int_mult or s_ctr <= a_aw * Decimal("0.55"):
                        is_installment_ctr = True
                if not is_installment_ctr:
                    continue
                for cc in c_list:
                    suppressed_partial_ctr_fids.add((cov, cc.fact_id))
                continue
            if w_aw and w_ctr and w_ctr.issubset(w_aw) and len(w_ctr) < len(w_aw):
                missing_wls = [wl for wl in best_aw.winners if wl.winner_key not in all_ctr_winner_keys]
                if not missing_wls:
                    continue
                sibling_ctr_sum = sum(
                    (ctr_amt_by_winner.get(wk, ZERO) for wk in (w_aw - w_ctr) if wk in all_ctr_winner_keys),
                    ZERO,
                )
                rem_amt = (a_aw - s_ctr - sibling_ctr_sum).quantize(ONE_CENT)
                rem_floor = max(Decimal("100"), a_aw * Decimal("0.005"))
                if rem_amt <= ZERO or rem_amt < rem_floor:
                    continue
                if all(wl.is_lead and wl.consortium_size == 1 for wl in missing_wls):
                    partial_multi_win_covs[cov] = (rem_amt, missing_wls, best_aw.fact_id)
                    continue
            for cc in c_list:
                suppressed_partial_ctr_fids.add((cov, cc.fact_id))

        # Evaluate annualized award vs multi-year contract preference
        for cov, c_list in ct_by_cov.items():
            a_list = aw_by_cov.get(cov)
            if not a_list:
                continue
            for ac in a_list:
                if ac.fact_id not in aw_annual_fids or ac.award_cny is None or ac.award_cny <= ZERO:
                    continue
                for cc in c_list:
                    td_days, _ = ctr_meta_by_fid.get(cc.fact_id, (None, False))
                    if cc.award_cny is not None and cc.award_cny >= ac.award_cny * Decimal("1.80") and (td_days is None or td_days >= 500):
                        suppressed_partial_ctr_fids.discard((cov, cc.fact_id))

        aw_items: list[tuple[frozenset[str], Decimal, tuple, str]] = []
        for c in active_cells_for_award:
            if c.stage not in ("award", "contract") or c.award_cny is None or not c.coverage:
                continue
            if (c.coverage, c.fact_id) in suppressed_partial_ctr_fids:
                continue
            st_prio = 3 if (c.stage == "contract" and c.winners) else (2 if c.stage == "award" else 1)
            aw_items.append((c.coverage, c.award_cny, (st_prio, 1 if c.winners else 0, -c.source_tier, _ts(c)), c.fact_id))
        award_total, aw_cover = disjoint_max_refinement_cover(aw_items)

        covered_award_atoms: set[str] = set()
        for cov, _, _ in aw_cover:
            covered_award_atoms.update(cov)

        active_winner_lines: list[dict[str, Any]] = []
        aw_cover_map = {(cov, fid) for cov, _, fid in aw_cover}
        seen_active_cov_winners: set[tuple[frozenset[str], str]] = set()
        seen_cluster_win_amt_contract: set[tuple[str, str]] = set()
        seen_cluster_win_amt_award: set[tuple[str, str]] = set()
        cell_order = sorted(
            [c for c in active_cells_for_award if c.stage in ("award", "contract") and c.winners and c.award_cny is not None and (c.coverage, c.fact_id) in aw_cover_map],
            key=lambda x: (-x.stage_rank, x.source_tier, x.fact_id),
        )
        suppressed_aw_covs: set[tuple[frozenset[str], str]] = set()
        seen_cluster_win_amt_contract_num: list[tuple[str, Decimal]] = []
        for c in cell_order:
            # Cell/consortium-level pre-check: if ANY member of an award cell matches an already-emitted
            # contract winner+amount (within 0.5%), suppress the ENTIRE award cell (lead + members).
            if c.stage == "award" and seen_cluster_win_amt_contract_num:
                cell_suppressed = False
                for wl in c.winners:
                    for wa_cand in (wl.full_lot_award_cny, wl.pro_rata_amount_cny):
                        if wa_cand is None or wa_cand <= ZERO:
                            continue
                        if any(
                            cwk == wl.winner_key and within_rel(wa_cand, camt, Decimal("0.005"))
                            for cwk, camt in seen_cluster_win_amt_contract_num
                        ):
                            cell_suppressed = True
                            break
                    if cell_suppressed:
                        break
                if cell_suppressed:
                    suppressed_aw_covs.add((c.coverage, c.fact_id))
                    continue
            for wl in c.winners:
                k = (c.coverage, wl.winner_key)
                if k in seen_active_cov_winners:
                    continue
                wa_amt = wl.full_lot_award_cny if (wl.consortium_size >= 2 and wl.full_lot_award_cny is not None) else wl.pro_rata_amount_cny
                wa_key = (wl.winner_key, str(wa_amt)) if wa_amt is not None else None
                if wa_key is not None:
                    if c.stage == "award":
                        if wa_key in seen_cluster_win_amt_contract or wa_key in seen_cluster_win_amt_award:
                            suppressed_aw_covs.add((c.coverage, c.fact_id))
                            continue
                        seen_cluster_win_amt_award.add(wa_key)
                    elif c.stage == "contract":
                        if wa_key in seen_cluster_win_amt_contract:
                            suppressed_aw_covs.add((c.coverage, c.fact_id))
                            continue
                        seen_cluster_win_amt_contract.add(wa_key)
                        if wa_amt is not None and wa_amt > ZERO:
                            seen_cluster_win_amt_contract_num.append((wl.winner_key, wa_amt))
                seen_active_cov_winners.add(k)
                active_winner_lines.append({
                    "fid": c.fact_id,
                    "lk": "+".join(sorted(c.coverage)),
                    "stage": c.stage,
                    "wk": wl.winner_key,
                    "wn": wl.winner_name,
                    "uscc": wl.uscc,
                    "lead": wl.is_lead,
                    "csz": wl.consortium_size,
                    "fl": str(wl.full_lot_award_cny) if wl.full_lot_award_cny is not None else None,
                    "pr": str(wl.pro_rata_amount_cny) if wl.pro_rata_amount_cny is not None else None,
                    "am": wl.allocation_method,
                })
        if suppressed_aw_covs:
            surviving = {(frozenset(wl["lk"].split("+")), wl["fid"]) for wl in active_winner_lines}
            aw_cover = [(cov, amt, fid) for cov, amt, fid in aw_cover if (cov, fid) in surviving or (cov, fid) not in suppressed_aw_covs]
            award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None

        # Case 2a partial-contract residual co-winner lines WITH cross-lot dedup (ac == 0)
        if partial_multi_win_covs:
            extra_rem = ZERO
            aw_cov_set = {cov for cov, _, _ in aw_cover}
            for cov, (rem, missing_wls, aw_fid) in partial_multi_win_covs.items():
                if cov not in aw_cov_set or rem <= ZERO:
                    continue
                cov_extra = ZERO
                shares = split_dec(rem, len(missing_wls))
                for idx_m, wl in enumerate(missing_wls):
                    k = (cov, wl.winner_key)
                    if k in seen_active_cov_winners:
                        continue
                    pr_s = str(shares[idx_m])
                    wa_k = (wl.winner_key, pr_s)
                    if wa_k in seen_cluster_win_amt_contract or wa_k in seen_cluster_win_amt_award:
                        continue
                    seen_cluster_win_amt_award.add(wa_k)
                    seen_active_cov_winners.add(k)
                    active_winner_lines.append({
                        "fid": aw_fid,
                        "lk": "+".join(sorted(cov)),
                        "stage": "award",
                        "wk": wl.winner_key,
                        "wn": wl.winner_name,
                        "uscc": wl.uscc,
                        "lead": wl.is_lead,
                        "csz": wl.consortium_size,
                        "fl": str(wl.full_lot_award_cny) if wl.full_lot_award_cny is not None and wl.full_lot_award_cny >= rem else str(rem),
                        "pr": pr_s,
                        "am": "equal_split" if len(missing_wls) > 1 else "lot_total",
                    })
                    cov_extra += shares[idx_m]
                    extra_rem += shares[idx_m]
                if cov_extra > ZERO:
                    aw_cover.append((cov, cov_extra.quantize(ONE_CENT), aw_fid))
            if extra_rem > ZERO:
                award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None

        # Unpriced winner-only award/contract fallback on uncovered lots
        for c in sorted(active_cells_for_award, key=lambda x: (-x.stage_rank, x.source_tier, x.fact_id)):
            if c.stage not in ("award", "contract") or not c.winners or c.award_cny is not None:
                continue
            if c.coverage.isdisjoint(covered_award_atoms):
                for wl in c.winners:
                    k = (c.coverage, wl.winner_key)
                    if k in seen_active_cov_winners:
                        continue
                    seen_active_cov_winners.add(k)
                    active_winner_lines.append({
                        "fid": c.fact_id,
                        "lk": "+".join(sorted(c.coverage)),
                        "stage": c.stage,
                        "wk": wl.winner_key,
                        "wn": wl.winner_name,
                        "uscc": wl.uscc,
                        "lead": wl.is_lead,
                        "csz": wl.consortium_size,
                        "fl": None,
                        "pr": None,
                        "am": wl.allocation_method,
                    })
                covered_award_atoms.update(c.coverage)

        # Enforce single allocation_method, full_lot >= sum(pro_rata), and intra-(fid, lk, winner_name) uniqueness
        by_flk: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for wl in active_winner_lines:
            by_flk[(wl["fid"], wl["lk"])].append(wl)
        rebuilt: list[dict[str, Any]] = []
        adjusted_fl: dict[tuple[str, str], Decimal] = {}
        for (_fid_k, _lk_k), wlist in by_flk.items():
            dedup_w: dict[str, dict[str, Any]] = {}
            for w in wlist:
                nm_k = (w["wn"] or w["wk"] or "").strip().lower()
                if nm_k and nm_k not in dedup_w:
                    dedup_w[nm_k] = w
            clean_wlist = list(dedup_w.values())
            if len({w["am"] for w in clean_wlist}) >= 2:
                dom_am = "consortium_pro_rata" if any(w["csz"] > 1 for w in clean_wlist) else "lot_total"
                for w in clean_wlist:
                    w["am"] = dom_am
            sum_pr = sum((parse_money_decimal(w["pr"]) or ZERO for w in clean_wlist), ZERO)
            max_fl = max((parse_money_decimal(w["fl"]) or ZERO for w in clean_wlist), default=ZERO)
            if max_fl > ZERO and sum_pr > max_fl * Decimal("1.05"):
                new_fl = sum_pr.quantize(ONE_CENT)
                for w in clean_wlist:
                    w["fl"] = str(new_fl)
                adjusted_fl[(_fid_k, _lk_k)] = new_fl
            rebuilt.extend(clean_wlist)
        active_winner_lines = rebuilt
        if adjusted_fl:
            aw_cover = [
                (cov, adjusted_fl.get((fid, "+".join(sorted(cov))), amt), fid)
                for cov, amt, fid in aw_cover
            ]
            award_total = sum((amt for _, amt, _ in aw_cover), ZERO).quantize(ONE_CENT) if aw_cover else None

        # Phase F: Project-level stage resolution
        statuses = set(lot_statuses.values())
        non_ending_nts = {c.notice_type for c in active_cells_for_award}
        if "contracted" in statuses:
            proj_stage = "contracted"
        elif "awarded" in statuses:
            proj_stage = "awarded"
        elif "shortlisted" in statuses:
            proj_stage = "shortlisted"
        elif "candidate_published" in statuses:
            proj_stage = "candidate_published"
        elif statuses and statuses.issubset({"failed", "terminated"}):
            proj_stage = "failed" if "failed" in statuses else "terminated"
        elif "amended" in statuses or (non_ending_nts and non_ending_nts.issubset({"amendment", "clarification"})):
            proj_stage = "amended"
        elif non_ending_nts and non_ending_nts.issubset({"intent", "plan"}):
            proj_stage = "intent"
        else:
            proj_stage = "announced"

        cell_lot_keys: dict[str, str] = {}
        for c in raw_cells:
            if c.coverage and c.fact_id not in cell_lot_keys:
                cell_lot_keys[c.fact_id] = canonical_db_lot_key("+".join(sorted(c.coverage)))

        return ReducedProject(
            cluster_id=cluster_id,
            member_fids=[str(n["fid"]) for n in notice_list],
            atomic_basis=basis,
            stage=proj_stage,
            budget_cny=budget_total,
            max_price_cny=max_price_total,
            award_amount_cny=award_total,
            lot_statuses=lot_statuses,
            active_winner_lines=active_winner_lines,
            budget_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in b_cover],
            max_price_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in mp_cover],
            award_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in aw_cover],
            cell_lot_keys=cell_lot_keys,
        )


def notice_fact_to_ledger_record(
    fact_id: str,
    source_id: str,
    fact: Mapping[str, Any],
    *,
    source_tier: int = 3,
    observed_at: object = None,
) -> dict[str, Any]:
    """Adapt a validated INF-PROC tendering.notice fact dict into the compact reducer input schema."""
    def _val(obj: object) -> Any:
        return obj.get("value") if isinstance(obj, Mapping) and "value" in obj else obj

    title_val = str(_val(fact.get("title")) or "")
    n_mp_raw = _val(fact.get("max_price"))
    works_floor = _works_bid_floor(dict(fact), title_val)

    def _clean_money(
        raw_obj: object,
        *,
        is_budget: bool = False,
        max_price_raw: object = None,
        allow_emall: bool = True,
        min_floor: Decimal | None = None,
    ) -> str | None:
        d: Decimal | None = None
        if isinstance(raw_obj, Mapping) and ("value" in raw_obj or "currency" in raw_obj):
            d = _cny_decimal(raw_obj, allow_multi_lot=is_budget)
        else:
            d = parse_money_decimal(_val(raw_obj))
        if d is None or d <= ZERO:
            return None
        if min_floor is not None and d < min_floor:
            return None
        if _is_implausible_small_facility_amount(d, title_val):
            return None
        if _is_implausible_tiny_unit_rate(d, title_val, allow_emall=allow_emall):
            return None
        if _is_budget_mismatch_tiny_amount(d, dict(fact)):
            return None
        if is_budget:
            if d < Decimal("1000"):
                return None
            mp_d = parse_money_decimal(_val(max_price_raw)) if max_price_raw is not None else None
            if _is_implausible_service_budget(d, title_val, mp_d):
                return None
        return str(d)

    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), Mapping) else {}
    ctr_raw = fact.get("contract") if isinstance(fact.get("contract"), Mapping) else None
    ctr_out = None
    if ctr_raw:
        sup = ctr_raw.get("supplier") if isinstance(ctr_raw.get("supplier"), Mapping) else {}
        ts_dt = parse_dt_utc(_val(ctr_raw.get("term_start")))
        te_dt = parse_dt_utc(_val(ctr_raw.get("term_end")))
        term_days = (te_dt - ts_dt).days if (ts_dt is not None and te_dt is not None and te_dt >= ts_dt) else None
        amt_raw_txt = str(ctr_raw.get("amount", {}).get("raw") or "") if isinstance(ctr_raw.get("amount"), Mapping) else ""
        ctr_name_txt = str(_val(ctr_raw.get("name")) or "")
        ann_blob = f"{title_val} {ctr_name_txt} {amt_raw_txt}"
        ctr_is_ann = any(cue in ann_blob for cue in ("/年", "每年", "年度合同", "年度服务费", "第一年", "第1年"))
        ctr_out = {
            "code": _val(ctr_raw.get("code")) or _val(ctr_raw.get("contract_code")),
            "kind": _val(ctr_raw.get("amount_kind")),
            "amt": _clean_money(ctr_raw.get("amount"), min_floor=works_floor),
            "td": term_days,
            "ann": ctr_is_ann,
            "sup": {"n": _val(sup.get("name_raw")) or _val(sup.get("name")), "u": _val(sup.get("uscc"))} if sup else None,
        }
    amd_raw = fact.get("amendment") if isinstance(fact.get("amendment"), Mapping) else None
    lots_out: list[dict[str, Any]] = []
    any_aw_annual = False
    for lot in fact.get("lots") or ():
        if not isinstance(lot, Mapping):
            continue
        br_out = []
        for br in lot.get("bid_results") or ():
            if not isinstance(br, Mapping):
                continue
            bidder = br.get("bidder") if isinstance(br.get("bidder"), Mapping) else {}
            cm_out = []
            for cm in br.get("consortium_members") or ():
                if isinstance(cm, Mapping):
                    cm_out.append({"n": _val(cm.get("name_raw")) or _val(cm.get("name")), "u": _val(cm.get("uscc"))})
            pk = str(_val(br.get("price_kind")) or "").strip().lower()
            if pk == "annual_unit_sum":
                any_aw_annual = True
            price_allowed = pk in ("", "total")
            br_had_raw_price = br.get("price") is not None or br.get("amount") is not None
            br_p = _clean_money(br.get("price"), min_floor=works_floor) if price_allowed else None
            br_a = _clean_money(br.get("amount"), min_floor=works_floor) if price_allowed else None
            if br_p is None and br_a is None and not br_had_raw_price:
                aw_items = br.get("awarded_items")
                if isinstance(aw_items, Sequence) and not isinstance(aw_items, (str, bytes)) and aw_items:
                    item_sum = ZERO
                    item_ok = False
                    for it in aw_items:
                        if not isinstance(it, Mapping):
                            continue
                        tp = _clean_money(it.get("total_price"))
                        if tp is not None:
                            item_sum += Decimal(tp)
                            item_ok = True
                            continue
                        up_raw = it.get("unit_price")
                        qty_raw = _val(it.get("quantity"))
                        if up_raw is not None and qty_raw is not None:
                            try:
                                q_d = Decimal(str(qty_raw).strip())
                            except Exception:
                                q_d = None
                            if q_d is not None and q_d == Decimal("1"):
                                up_c = _clean_money(up_raw)
                                if up_c is not None:
                                    item_sum += Decimal(up_c)
                                    item_ok = True
                    if item_ok and item_sum > ZERO:
                        br_p = _clean_money(str(item_sum), min_floor=works_floor)
            br_out.append({
                "b": {"n": _val(bidder.get("name_raw")) or _val(bidder.get("name")), "u": _val(bidder.get("uscc"))} if bidder else None,
                "cm": cm_out,
                "p": br_p,
                "a": br_a,
                "hi": bool(br.get("awarded_items")),
                "rn": _val(br.get("rank")),
                "st": _val(br.get("stage")),
                "iw": _val(br.get("is_winner")),
                "rk": _val(br.get("result_kind")),
            })
        ws_out = []
        for w in lot.get("winners") or ():
            if not isinstance(w, Mapping):
                continue
            wpk = str(_val(w.get("price_kind")) or "").strip().lower()
            w_allowed = wpk in ("", "total")
            ws_out.append({
                "b": {"n": _val(w.get("name_raw")) or _val(w.get("name")), "u": _val(w.get("uscc"))},
                "p": (_clean_money(w.get("price"), min_floor=works_floor) or _clean_money(w.get("amount"), min_floor=works_floor)) if w_allowed else None,
                "iw": True,
                "st": "award",
            })
        ending_obj = lot.get("ending")
        end_val = (
            _val(ending_obj.get("ending_type"))
            if isinstance(ending_obj, Mapping)
            else (_val(lot.get("ending_type")) or _val(lot.get("status")))
        )
        lot_mp_raw = lot.get("max_price") if lot.get("max_price") is not None else n_mp_raw
        lot_cond = lot.get("conditions") if isinstance(lot.get("conditions"), Mapping) else {}
        lots_out.append({
            "k": _val(lot.get("lot_key")) or _val(lot.get("lot_no")),
            "n": _val(lot.get("name")) or _val(lot.get("lot_name")),
            "b": _clean_money(lot.get("budget"), is_budget=True, max_price_raw=lot_mp_raw),
            "mp": _clean_money(lot.get("max_price")),
            "aw": _clean_money(lot.get("award_amount"), min_floor=works_floor),
            "hcp": isinstance(lot_cond.get("contract_pricing"), Mapping),
            "end": end_val,
            "br": br_out,
            "ws": ws_out,
        })
    return {
        "fid": fact_id,
        "sid": source_id,
        "nt": _val(fact.get("notice_type")),
        "t": _val(fact.get("title")),
        "pc": _val(fact.get("project_code")),
        "nc": _val(fact.get("notice_code")),
        "ac": _val(fact.get("approval_code")),
        "pcat": _val(fact.get("procurement_category")),
        "ann_aw": any_aw_annual,
        "bn": _val(buyer.get("name_raw")) or _val(buyer.get("name")),
        "bu": _val(buyer.get("uscc")),
        "pub": _val(fact.get("published_at")),
        "obs": observed_at,
        "b": _clean_money(fact.get("budget"), is_budget=True, max_price_raw=n_mp_raw),
        "mp": _clean_money(fact.get("max_price")),
        "aw": _clean_money(fact.get("award_amount"), min_floor=works_floor),
        "reg": _val(fact.get("region_code")),
        "ctr": ctr_out,
        "amd": (
            {
                "orig": _val(amd_raw.get("original_notice_code")) or _val(amd_raw.get("original_project_code")),
                "amended_stage": _val(amd_raw.get("amended_stage")),
            }
            if amd_raw
            else None
        ),
        "lots": lots_out,
        "ck": {"tier": source_tier, "bsha": fact.get("body_sha256")},
    }


PROJECTION_RULE_VER = "e1.ledger.v1"


def canonical_db_lot_key(lk: str | None) -> str:
    """Map reducer coverage keys onto persisted dom_award_lines.lot_key_norm (ZERO '::w:' synthetic keys)."""
    raw = str(lk or "").strip()
    if not raw:
        return "1"
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return "1"

    def _map_atom(tok: str) -> str:
        if tok.startswith("L") and ":D:" in tok:
            ord_part, tag = tok[1:].split(":D:", 1)
            ord_part = ord_part.strip() or "1"
            tag = tag.strip()
            return f"{ord_part}::{tag}" if tag else ord_part
        if tok.startswith("D:"):
            tag = tok[2:].strip()
            return f"1::{tag}" if tag else "1"
        if tok.startswith("L") and tok[1:].isdigit():
            return tok[1:]
        if tok.startswith("C:"):
            return tok[2:].strip() or "1"
        if tok.startswith("M:"):
            return tok[2:].strip() or "1"
        if tok.startswith("P:"):
            return f"p:{tok[2:].strip()}"
        if tok.startswith("K:"):
            return f"k:{tok[2:].strip()}"
        if tok.startswith("U:"):
            return f"k:u:{tok[2:].strip()}"
        return tok

    mapped = "+".join(_map_atom(p) for p in parts)
    mapped = mapped.replace("::w:", "::d:")[:256]
    return mapped or "1"


def _row_winner_key(row: Mapping[str, Any], uscc_map: Mapping[str, str] | None = None) -> str:
    uscc = str(row.get("winner_uscc") or "").strip().upper()
    if len(uscc) == 18:
        return f"uscc:{uscc}"
    if uscc_map:
        nm = str(row.get("winner_name") or "").strip()
        if nm:
            cleaned = _canon.clean_org_name(nm) or nm
            nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned)).lower()
            mapped_u = uscc_map.get(nk)
            if mapped_u:
                return f"uscc:{mapped_u}"
    org_id = str(row.get("winner_org_id") or "").strip()
    if org_id:
        return org_id
    return _default_org_key(row.get("winner_name"), row.get("winner_uscc")) or ""


def _row_winner_norm_name(row: Mapping[str, Any]) -> str:
    nm = str(row.get("winner_name") or "").strip()
    return _PUNCT_SPACE_RE.sub("", to_halfwidth(nm)).lower()


def _row_has_valid_amount(row: Mapping[str, Any], *keys: str) -> Decimal | None:
    for k in keys:
        v = parse_money_decimal(row.get(k))
        if v is not None and v > ZERO:
            return v
    return None


def apply_reduced_project_to_award_lines(
    reduced: ReducedProject,
    raw_lines: Sequence[Mapping[str, Any]],
    *,
    excluded_sources: frozenset[str] | set[str] = frozenset(),
    reopened_stage: str | None = None,
) -> list[dict[str, Any]]:
    """Apply ReducedProject onto persisted/extracted dom_award_lines dicts (single write-side SSOT).

    Enforces:
    - ZERO '%::w:%' lot_key_norm values (LAW-03)
    - Exact active winner shares, single allocation_method, sum(pro_rata) <= 1.05 * full_lot (LAW-04)
    - Zero active award/contract/candidate lines on failed/terminated clusters or lots (LAW-07)
    - Disjoint single-winner is_budget_active coverage (LAW-08)
    - projection_rule_ver = 'e1.ledger.v1' & attribution_scope on every row
    """
    if not raw_lines:
        return []

    excl = frozenset(str(s) for s in excluded_sources if s)
    out: list[dict[str, Any]] = [dict(r) for r in raw_lines]
    cluster_uscc_map = build_cluster_org_uscc_map(out)

    for r in out:
        old_lk = str(r.get("lot_key_norm") or "1").strip()
        if "::w:" in old_lk:
            r["lot_key_norm"] = "1"
        for mcol in (
            "full_lot_award_cny",
            "pro_rata_amount_cny",
            "effective_amount_cny",
            "lot_amount_cny",
            "budget_cny",
            "max_price_cny",
        ):
            raw_m = r.get(mcol)
            if raw_m is not None:
                try:
                    dm = Decimal(str(raw_m))
                except Exception:
                    dm = None
                if dm is not None and dm > MAX_CNY_AMOUNT:
                    r[mcol] = None
        r["is_stage_active"] = False
        r["is_project_active"] = False
        r["is_budget_active"] = False
        r["superseded_by_line_id"] = None
        r["superseded_reason"] = None
        r["projection_rule_ver"] = PROJECTION_RULE_VER
        if not r.get("attribution_scope"):
            r["attribution_scope"] = "lot_exact"

    eligible_idxs: list[int] = []
    for idx, r in enumerate(out):
        if excl and str(r.get("source_id") or "") in excl:
            r["superseded_reason"] = "source_excluded"
        else:
            eligible_idxs.append(idx)

    if not eligible_idxs:
        return out

    def _row_pub_ts(idx: int) -> float:
        dt = parse_dt_utc(out[idx].get("published_at"))
        return dt.timestamp() if dt is not None else 0.0

    # Latest failure/termination timestamp among eligible rows enables Round-2 tender failover promotion.
    max_fail_ts: float | None = None
    for i in eligible_idxs:
        if str(out[i].get("notice_type") or "") in ("failure", "termination"):
            t = _row_pub_ts(i)
            if max_fail_ts is None or t > max_fail_ts:
                max_fail_ts = t

    # Track whether a non-excluded non-dup donor exists per stage; if not, allow dup failover.
    non_dup_stages = {
        str(out[i].get("stage") or "other")
        for i in eligible_idxs
        if not bool(out[i].get("is_content_dup"))
    }
    usable_idxs: list[int] = []
    for i in eligible_idxs:
        r = out[i]
        stg = str(r.get("stage") or "other")
        is_post_fail_rebid = (
            max_fail_ts is not None
            and stg == "tender"
            and _row_pub_ts(i) > max_fail_ts
        )
        if bool(r.get("is_content_dup")) and stg in non_dup_stages and not is_post_fail_rebid:
            r["superseded_reason"] = "content_dup"
        else:
            if bool(r.get("is_content_dup")):
                r["is_content_dup"] = False
            usable_idxs.append(i)

    # Index usable rows by fact_id for fast winner & cover matching.
    by_fid: dict[str, list[int]] = defaultdict(list)
    for i in usable_idxs:
        by_fid[str(out[i]["fact_id"])].append(i)

    # 1. Active award/contract winner lines from ProjectLedgerReducer (LAW-01, LAW-02, LAW-03, LAW-04, LAW-07).
    is_terminal_cluster = reduced.stage in ("failed", "terminated")
    is_reopened_cluster = (not is_terminal_cluster) and (reopened_stage in ("announced", "amended"))
    activated_idxs: set[int] = set()
    used_winner_per_flk: set[tuple[str, str, str]] = set()
    active_cov_by_fid: dict[str, list[tuple[frozenset[str], str]]] = defaultdict(list)

    if not is_terminal_cluster and not is_reopened_cluster:
        def _activate_wl_row(matched_idx: int, wl: Mapping[str, Any], wl_fid: str, wl_lk_raw: str, wl_lk_db: str, wl_scope: str, wl_wk: str, wl_wn_norm: str, wl_pr: Decimal | None, wl_fl: Decimal | None, wl_am: str) -> bool:
            r = out[matched_idx]
            row_wk = _row_winner_key(r, cluster_uscc_map) or wl_wk or wl_wn_norm or str(matched_idx)
            flk_key = (wl_fid, wl_lk_db, row_wk)
            if flk_key in used_winner_per_flk:
                return False
            used_winner_per_flk.add(flk_key)
            activated_idxs.add(matched_idx)
            r["lot_key_norm"] = wl_lk_db
            r["attribution_scope"] = wl_scope
            r["is_stage_active"] = True
            r["is_project_active"] = True
            r["allocation_method"] = wl_am
            r["full_lot_award_cny"] = wl_fl
            r["pro_rata_amount_cny"] = wl_pr
            r["effective_amount_cny"] = wl_pr if wl_pr is not None else wl_fl
            if wl.get("csz") is not None:
                csz_val = max(1, int(wl["csz"]))
                r["consortium_size"] = csz_val
                if "lead" in wl:
                    is_lead_val = bool(wl["lead"])
                    r["is_lead"] = is_lead_val
                    if csz_val >= 2:
                        r["winner_role"] = "winner" if is_lead_val else "consortium_member"
                    elif str(r.get("winner_role") or "") not in ("supplier", "winner"):
                        r["winner_role"] = "winner" if is_lead_val else "consortium_member"
            active_cov_by_fid[wl_fid].append((frozenset(wl_lk_raw.split("+")), wl_lk_db))
            return True

        unmatched_wls: list[tuple[Mapping[str, Any], str, str, str, str, str, str, str, Decimal | None, Decimal | None, str]] = []
        expected_fl_by_flk: dict[tuple[str, str], Decimal] = {}
        activated_by_flk: dict[tuple[str, str], list[int]] = defaultdict(list)

        for wl in reduced.active_winner_lines:
            wl_fid = str(wl["fid"])
            wl_stage = str(wl["stage"])
            wl_lk_raw = str(wl["lk"])
            wl_lk_db = canonical_db_lot_key(wl_lk_raw)
            wl_scope = "project_envelope" if "+" in wl_lk_raw else "lot_exact"
            wl_wk = str(wl["wk"] or "")
            wl_wn_norm = _PUNCT_SPACE_RE.sub("", to_halfwidth(str(wl["wn"] or ""))).lower()
            wl_pr = parse_money_decimal(wl.get("pr"))
            wl_fl = parse_money_decimal(wl.get("fl"))
            wl_am = str(wl.get("am") or "lot_total")
            if wl_fl is not None and wl_fl > ZERO:
                prev_exp = expected_fl_by_flk.get((wl_fid, wl_lk_db))
                if prev_exp is None or wl_fl > prev_exp:
                    expected_fl_by_flk[(wl_fid, wl_lk_db)] = wl_fl

            cand_idxs = [
                i for i in by_fid.get(wl_fid, ())
                if i not in activated_idxs
                and str(out[i].get("stage") or "") == wl_stage
            ]
            if not cand_idxs:
                # Fallback if stage label differed subtly (e.g. amendment acting as award)
                cand_idxs = [
                    i for i in by_fid.get(wl_fid, ())
                    if i not in activated_idxs
                    and str(out[i].get("stage") or "") in ("award", "contract")
                ]
            if not cand_idxs:
                continue

            # Pass 1: Match winner by normalized name / uscc / key, preferring consortium_size/lead/amount parity.
            matched_idx: int | None = None
            best_score: tuple[int, int, int, int] = (-1, -1, -1, -1)
            for i in cand_idxs:
                row = out[i]
                rwk = _row_winner_key(row)
                rwn = _row_winner_norm_name(row)
                name_match = 0
                if wl_wk and rwk and wl_wk == rwk:
                    name_match = 3
                elif wl_wn_norm and rwn and wl_wn_norm == rwn:
                    name_match = 3
                elif wl_wn_norm and rwn and (wl_wn_norm in rwn or rwn in wl_wn_norm):
                    name_match = 2
                elif not rwn and not wl_wn_norm:
                    name_match = 1
                if name_match == 0:
                    continue
                r_amt = _row_has_valid_amount(row, "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny")
                amt_match = 0
                if wl_pr is not None and r_amt is not None:
                    if within_rel(r_amt, wl_pr, Decimal("0.01")):
                        amt_match = 2
                    elif within_rel(r_amt, wl_pr, Decimal("0.15")):
                        amt_match = 1
                elif wl_pr is None and r_amt is None:
                    amt_match = 1
                lead_match = 1 if bool(row.get("is_lead")) == bool(wl.get("lead")) else 0
                csz_match = 1 if int(row.get("consortium_size") or 1) == int(wl.get("csz") or 1) else 0
                score = (name_match, lead_match, csz_match, amt_match)
                if score > best_score:
                    best_score = score
                    matched_idx = i

            if matched_idx is None:
                unmatched_wls.append((wl, wl_fid, wl_stage, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am))
                continue
            if _activate_wl_row(matched_idx, wl, wl_fid, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am):
                activated_by_flk[(wl_fid, wl_lk_db)].append(matched_idx)

        # Pass 2: Entity-alias rescue (e.g. 中建一局 vs 中国建筑第一工程局有限公司) for unmatched winner lines.
        for wl, wl_fid, wl_stage, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am in unmatched_wls:
            cand_idxs = [
                i for i in by_fid.get(wl_fid, ())
                if i not in activated_idxs
                and str(out[i].get("stage") or "") == wl_stage
            ]
            if not cand_idxs:
                cand_idxs = [
                    i for i in by_fid.get(wl_fid, ())
                    if i not in activated_idxs
                    and str(out[i].get("stage") or "") in ("award", "contract")
                ]
            if not cand_idxs:
                continue
            wl_is_lead = bool(wl.get("lead"))
            has_unact_lead = any(bool(out[i].get("is_lead")) for i in cand_idxs)
            best_i: int | None = None
            best_sc: tuple[int, int, int, int] = (-1, -1, -1, -1)
            for i in cand_idxs:
                row = out[i]
                lead_match = 1 if bool(row.get("is_lead")) == wl_is_lead else 0
                csz_match = 1 if int(row.get("consortium_size") or 1) == int(wl.get("csz") or 1) else 0
                r_amt = _row_has_valid_amount(row, "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny")
                amt_match = 0
                if wl_pr is not None and r_amt is not None:
                    if within_rel(r_amt, wl_pr, Decimal("0.01")):
                        amt_match = 2
                    elif within_rel(r_amt, wl_pr, Decimal("0.15")):
                        amt_match = 1
                lot_match = 1 if str(row.get("lot_key_norm") or "1") == wl_lk_db else 0
                if not ((wl_is_lead and has_unact_lead and lead_match == 1) or lot_match == 1 or amt_match >= 1):
                    continue
                sc = (lead_match, csz_match, amt_match, lot_match)
                if sc > best_sc:
                    best_sc = sc
                    best_i = i
            if best_i is not None and _activate_wl_row(best_i, wl, wl_fid, wl_lk_raw, wl_lk_db, wl_scope, wl_wk, wl_wn_norm, wl_pr, wl_fl, wl_am):
                activated_by_flk[(wl_fid, wl_lk_db)].append(best_i)

        # Strict pro-rata conservation across persisted rows: if persisted dom_award_lines has fewer rows
        # than dv.content's consortium members, re-split expected_fl across surviving rows (sum == 100%).
        for flk_pair, idxs in activated_by_flk.items():
            expected_fl = expected_fl_by_flk.get(flk_pair)
            if not idxs or expected_fl is None or expected_fl <= ZERO:
                continue
            cur_sum = sum((parse_money_decimal(out[idx].get("pro_rata_amount_cny")) or ZERO for idx in idxs), ZERO)
            if cur_sum > ZERO and cur_sum < expected_fl * Decimal("0.99"):
                ordered_idxs = sorted(idxs, key=lambda idx: (0 if bool(out[idx].get("is_lead")) else 1, idx))
                shares = split_dec(expected_fl, len(ordered_idxs))
                for idx, sh in zip(ordered_idxs, shares):
                    out[idx]["pro_rata_amount_cny"] = sh
                    out[idx]["effective_amount_cny"] = sh
                    out[idx]["full_lot_award_cny"] = expected_fl
                    if len(ordered_idxs) == 1:
                        out[idx]["allocation_method"] = "lot_total"

        # Activate winnerless (anonymous) award_cover entries not matched by active_winner_lines.
        for cov_list, amt_s, fid_aw in reduced.award_cover or ():
            cov_fs = frozenset(str(x) for x in cov_list if x)
            fid_s = str(fid_aw)
            if any(existing_cov == cov_fs for existing_cov, _ in active_cov_by_fid.get(fid_s, ())):
                continue
            cand_aw = [
                i for i in by_fid.get(fid_s, ())
                if i not in activated_idxs
                and str(out[i].get("stage") or "") in ("award", "contract")
            ]
            if not cand_aw:
                continue
            amt_d = parse_money_decimal(amt_s)
            pick_i: int | None = None
            if amt_d is not None:
                for i in cand_aw:
                    r_a = _row_has_valid_amount(out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny")
                    if r_a is not None and within_rel(r_a, amt_d, Decimal("0.01")):
                        pick_i = i
                        break
            if pick_i is None:
                pick_i = cand_aw[0]
            lk_db = canonical_db_lot_key("+".join(sorted(cov_fs)))
            out[pick_i]["lot_key_norm"] = lk_db
            out[pick_i]["attribution_scope"] = "project_envelope" if len(cov_fs) >= 2 else "lot_exact"
            out[pick_i]["is_stage_active"] = True
            out[pick_i]["is_project_active"] = True
            out[pick_i]["full_lot_award_cny"] = amt_d
            out[pick_i]["pro_rata_amount_cny"] = amt_d
            out[pick_i]["effective_amount_cny"] = amt_d
            if amt_d is not None and amt_d > ZERO:
                out[pick_i]["allocation_method"] = "lot_total"
            activated_idxs.add(pick_i)
            active_cov_by_fid[fid_s].append((cov_fs, lk_db))

        # Resolved LAW-01 guard: contract suppresses same winner (via cluster USCC equivalence or norm name)
        # on same lot or matching pro_rata/full_lot_award_cny within 0.5%, with full consortium closure.
        active_contracts: list[tuple[int, str, str, str, Decimal | None, Decimal | None]] = []
        for ci in sorted(activated_idxs):
            if str(out[ci].get("stage") or "") == "contract":
                cwk = _row_winner_key(out[ci], cluster_uscc_map)
                cnm = _row_winner_norm_name(out[ci])
                if cwk or cnm:
                    active_contracts.append((
                        ci,
                        cwk,
                        cnm,
                        str(out[ci].get("lot_key_norm") or "1"),
                        _row_has_valid_amount(out[ci], "pro_rata_amount_cny", "effective_amount_cny"),
                        _row_has_valid_amount(out[ci], "full_lot_award_cny"),
                    ))
        if active_contracts:
            drop_aw: dict[int, str] = {}
            for ai in sorted(activated_idxs):
                if str(out[ai].get("stage") or "") != "award":
                    continue
                awk = _row_winner_key(out[ai], cluster_uscc_map)
                anm = _row_winner_norm_name(out[ai])
                if not awk and not anm:
                    continue
                alk = str(out[ai].get("lot_key_norm") or "1")
                aamt = _row_has_valid_amount(out[ai], "pro_rata_amount_cny", "effective_amount_cny")
                afull = _row_has_valid_amount(out[ai], "full_lot_award_cny")
                for ci, cwk, cnm, clk, camt, cfull in active_contracts:
                    same_w = (awk and cwk and awk == cwk) or (anm and cnm and anm == cnm)
                    same_lot = alk == clk
                    same_amt = False
                    for xa in (aamt, afull):
                        if xa is None or xa <= ZERO:
                            continue
                        for xc in (camt, cfull):
                            if xc is not None and xc > ZERO and within_rel(xa, xc, Decimal("0.005")):
                                same_amt = True
                                break
                        if same_amt:
                            break
                    same_lot_full = (
                        same_lot
                        and afull is not None and cfull is not None and afull > ZERO and cfull > ZERO
                        and within_rel(afull, cfull, Decimal("0.005"))
                    )
                    if (same_w and (same_lot or same_amt)) or same_lot_full:
                        drop_aw[ai] = str(out[ci]["line_id"])
                        break
            # Consortium closure: if contract suppresses ANY member (lead OR non-lead) of a consortium,
            # also suppress sibling award rows on the same (fact_id, lot_key_norm).
            extra_drop: dict[int, str] = {}
            for ai, sup_lid in drop_aw.items():
                if int(out[ai].get("consortium_size") or 1) >= 2:
                    afid = str(out[ai]["fact_id"])
                    alk = str(out[ai].get("lot_key_norm") or "1")
                    for sib_i in activated_idxs:
                        if sib_i not in drop_aw and str(out[sib_i].get("stage") or "") == "award":
                            if str(out[sib_i]["fact_id"]) == afid and str(out[sib_i].get("lot_key_norm") or "1") == alk:
                                extra_drop[sib_i] = sup_lid
            drop_aw.update(extra_drop)
            for ai, sup_lid in drop_aw.items():
                out[ai]["is_project_active"] = False
                # Keep is_stage_active=True orthogonally for winning award rows superseded by contract
                # so single-stage queries (notice_type="award", dedup_roles="stage_rep") remain exact.
                out[ai]["is_stage_active"] = True
                out[ai]["superseded_reason"] = "higher_stage"
                out[ai]["superseded_by_line_id"] = sup_lid
                activated_idxs.discard(ai)

        # Resolved LAW-02 backup guard: across distinct award facts, same winner_org_id on same lot
        # or within 1.00 CNY keeps only the latest deterministic winner row.
        award_active = sorted(
            (i for i in activated_idxs if str(out[i].get("stage") or "") == "award"),
            key=lambda i: (_row_pub_ts(i), str(out[i]["line_id"])),
            reverse=True,
        )
        kept_awards: list[tuple[int, str, str, str, Decimal | None]] = []
        for ai in award_active:
            awk = _row_winner_key(out[ai], cluster_uscc_map)
            anm = _row_winner_norm_name(out[ai])
            if not awk and not anm:
                continue
            afid = str(out[ai]["fact_id"])
            alk = str(out[ai].get("lot_key_norm") or "1")
            aamt = _row_has_valid_amount(out[ai], "pro_rata_amount_cny", "effective_amount_cny")
            dup_of_lid: str | None = None
            for ki, kfid, kwk, klk, kamt in kept_awards:
                if kfid == afid:
                    continue
                knm = _row_winner_norm_name(out[ki])
                same_w = (awk and kwk and awk == kwk) or (anm and knm and anm == knm)
                if not same_w:
                    continue
                same_lot = alk == klk
                same_amt = (
                    aamt is not None
                    and kamt is not None
                    and aamt > ZERO
                    and kamt > ZERO
                    and within_rel(aamt, kamt, Decimal("0.005"))
                )
                if same_lot or same_amt:
                    dup_of_lid = str(out[ki]["line_id"])
                    break
            if dup_of_lid is not None:
                out[ai]["is_project_active"] = False
                out[ai]["is_stage_active"] = False
                out[ai]["superseded_reason"] = "same_stage_duplicate"
                out[ai]["superseded_by_line_id"] = dup_of_lid
                activated_idxs.discard(ai)
            else:
                kept_awards.append((ai, afid, awk, alk, aamt))

    # 2. Enforce LAW-04 intra-(fact_id, lot_key_norm) invariants across activated award/contract rows.
    active_by_flk: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i in sorted(activated_idxs):
        active_by_flk[(str(out[i]["fact_id"]), str(out[i]["lot_key_norm"]))].append(i)
    for (fid_k, lk_k), idxs in list(active_by_flk.items()):
        # LAW-04d consortium-lead integrity guard.
        if any(int(out[i].get("consortium_size") or 1) >= 2 for i in idxs) and not any(
            bool(out[i].get("is_lead")) and int(out[i].get("consortium_size") or 1) >= 2 for i in idxs
        ):
            grp_stages = {str(out[i].get("stage") or "") for i in idxs}
            act_lead_i = next(
                (i for i in idxs if bool(out[i].get("is_lead")) and int(out[i].get("consortium_size") or 1) < 2),
                None,
            )
            swapped = False
            if act_lead_i is not None:
                act_lead_norm = _row_winner_norm_name(out[act_lead_i])
                act_lead_stage = str(out[act_lead_i].get("stage") or "")
                cand_swap = next(
                    (
                        j for j in by_fid.get(fid_k, ())
                        if j not in activated_idxs
                        and bool(out[j].get("is_lead"))
                        and int(out[j].get("consortium_size") or 1) >= 2
                        and str(out[j].get("stage") or "") == act_lead_stage
                        and _row_winner_norm_name(out[j]) == act_lead_norm
                    ),
                    None,
                )
                if cand_swap is not None:
                    for fld in (
                        "lot_key_norm",
                        "attribution_scope",
                        "is_stage_active",
                        "is_project_active",
                        "allocation_method",
                        "full_lot_award_cny",
                        "pro_rata_amount_cny",
                        "effective_amount_cny",
                    ):
                        out[cand_swap][fld] = out[act_lead_i].get(fld)
                    out[cand_swap]["superseded_reason"] = None
                    out[cand_swap]["superseded_by_line_id"] = None
                    out[act_lead_i]["is_stage_active"] = False
                    out[act_lead_i]["is_project_active"] = False
                    out[act_lead_i]["superseded_reason"] = "same_stage_duplicate"
                    activated_idxs.discard(act_lead_i)
                    activated_idxs.add(cand_swap)
                    idxs = [cand_swap if x == act_lead_i else x for x in idxs]
                    swapped = True
            if not swapped:
                cand_lead = next(
                    (
                        j for j in by_fid.get(fid_k, ())
                        if j not in activated_idxs
                        and bool(out[j].get("is_lead"))
                        and int(out[j].get("consortium_size") or 1) >= 2
                        and str(out[j].get("lot_key_norm") or "1") == lk_k
                        and str(out[j].get("stage") or "") in grp_stages
                        and out[j].get("superseded_reason") != "higher_stage"
                    ),
                    None,
                )
                if cand_lead is not None:
                    out[cand_lead]["is_stage_active"] = True
                    out[cand_lead]["is_project_active"] = True
                    out[cand_lead]["superseded_reason"] = None
                    out[cand_lead]["superseded_by_line_id"] = None
                    activated_idxs.add(cand_lead)
                    idxs = sorted(
                        [*idxs, cand_lead],
                        key=lambda x: (0 if bool(out[x].get("is_lead")) else 1, x),
                    )
                    max_fl_c = max(
                        (parse_money_decimal(out[x].get("full_lot_award_cny")) or ZERO for x in idxs),
                        default=ZERO,
                    )
                    if max_fl_c > ZERO:
                        shares_c = split_dec(max_fl_c, len(idxs))
                        for x, sh in zip(idxs, shares_c):
                            out[x]["full_lot_award_cny"] = max_fl_c.quantize(ONE_CENT)
                            out[x]["pro_rata_amount_cny"] = sh
                            out[x]["effective_amount_cny"] = sh
                            out[x]["allocation_method"] = "consortium_pro_rata"
                else:
                    for x in idxs:
                        if not bool(out[x].get("is_lead")):
                            out[x]["is_stage_active"] = False
                            out[x]["is_project_active"] = False
                            out[x]["superseded_reason"] = "higher_stage"
                            activated_idxs.discard(x)
                    idxs = [x for x in idxs if x in activated_idxs]
        if not idxs:
            continue
        am_vals = {str(out[i].get("allocation_method") or "lot_total") for i in idxs if out[i].get("pro_rata_amount_cny") is not None}
        if len(am_vals) >= 2:
            dom_am = "consortium_pro_rata" if any(int(out[i].get("consortium_size") or 1) > 1 for i in idxs) else "equal_split"
            for i in idxs:
                if out[i].get("pro_rata_amount_cny") is not None:
                    out[i]["allocation_method"] = dom_am
        sum_pr = sum((parse_money_decimal(out[i].get("pro_rata_amount_cny")) or ZERO for i in idxs), ZERO)
        max_fl = max((parse_money_decimal(out[i].get("full_lot_award_cny")) or ZERO for i in idxs), default=ZERO)
        if max_fl > ZERO and sum_pr > max_fl * Decimal("1.05"):
            fixed_fl = sum_pr.quantize(ONE_CENT)
            for i in idxs:
                out[i]["full_lot_award_cny"] = fixed_fl

    def _resolved_row_lot_key(idx: int) -> str:
        cur_lk = str(out[idx].get("lot_key_norm") or "1").strip()
        if (cur_lk == "1" or cur_lk.startswith("1::")) and reduced.cell_lot_keys:
            mapped_lk = reduced.cell_lot_keys.get(str(out[idx]["fact_id"]))
            if mapped_lk:
                return canonical_db_lot_key(mapped_lk)
        return canonical_db_lot_key(cur_lk)

    # 3. Non-award stages (candidate_published, announced/amended/intent, failed/terminated)
    #    plus winnerless/unpriced awarded/contracted/shortlisted orphan-cluster fallback (INV-07).
    if is_terminal_cluster:
        term_idxs = [
            i for i in usable_idxs
            if str(out[i].get("notice_type") or "") in ("failure", "termination")
        ]
        if term_idxs:
            best_term = max(term_idxs, key=lambda i: (_row_pub_ts(i), str(out[i]["line_id"])))
            out[best_term]["is_stage_active"] = True
            out[best_term]["is_project_active"] = True
        else:
            non_aw_idxs = [
                i for i in usable_idxs
                if str(out[i].get("stage") or "") not in ("award", "contract", "candidate")
            ]
            if non_aw_idxs:
                best_non_aw = max(non_aw_idxs, key=lambda i: (_row_pub_ts(i), str(out[i]["line_id"])))
                out[best_non_aw]["is_stage_active"] = True
                out[best_non_aw]["is_project_active"] = True
        for i in usable_idxs:
            if i not in activated_idxs and str(out[i].get("stage") or "") in ("award", "contract", "candidate"):
                out[i]["superseded_reason"] = reduced.stage
    elif not activated_idxs:
        if is_reopened_cluster:
            for i in usable_idxs:
                if str(out[i].get("stage") or "") in ("award", "contract", "candidate"):
                    out[i]["superseded_reason"] = "reopened_retender"
            open_rows = [
                i for i in usable_idxs
                if str(out[i].get("stage") or "") not in ("award", "contract", "candidate")
            ]
            tender_open = [i for i in open_rows if str(out[i].get("stage") or "") == "tender"]
            other_open = [
                i for i in open_rows
                if str(out[i].get("stage") or "") == "other"
                and str(out[i].get("notice_type") or "") not in ("termination", "failure")
            ]
            if tender_open:
                by_lot = defaultdict(list)
                for i in tender_open:
                    by_lot[_resolved_row_lot_key(i)].append(i)
                for lk_db, idxs in by_lot.items():
                    best_i = max(idxs, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                    out[best_i]["lot_key_norm"] = lk_db
                    out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                    out[best_i]["is_stage_active"] = True
                    out[best_i]["is_project_active"] = True
                    activated_idxs.add(best_i)
            elif other_open:
                best_i = max(other_open, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                lk_db = _resolved_row_lot_key(best_i)
                out[best_i]["lot_key_norm"] = lk_db
                out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                out[best_i]["is_stage_active"] = True
                out[best_i]["is_project_active"] = True
                activated_idxs.add(best_i)
        elif reduced.stage == "candidate_published":
            cand_rows = [i for i in usable_idxs if str(out[i].get("stage") or "") == "candidate"]
            by_lot: dict[str, list[int]] = defaultdict(list)
            for i in cand_rows:
                by_lot[_resolved_row_lot_key(i)].append(i)
            for lk_db, idxs in by_lot.items():
                best_fid = str(out[max(idxs, key=lambda i: (_row_pub_ts(i), str(out[i]["fact_id"])))]["fact_id"])
                seen_w: set[str] = set()
                for i in idxs:
                    if str(out[i]["fact_id"]) == best_fid:
                        wk = _row_winner_key(out[i]) or _row_winner_norm_name(out[i]) or str(i)
                        if wk in seen_w:
                            continue
                        seen_w.add(wk)
                        out[i]["lot_key_norm"] = lk_db
                        out[i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                        out[i]["is_stage_active"] = True
                        out[i]["is_project_active"] = True
                        activated_idxs.add(i)
        elif reduced.stage in ("contracted", "awarded", "shortlisted"):
            # Unpriced/winnerless awarded, contracted, or shortlisted cluster: keep best representative row per lot
            # so active non-excluded clusters never collapse to zero is_project_active rows (INV-07).
            ctr_rows = [i for i in usable_idxs if str(out[i].get("stage") or "") == "contract"]
            aw_rows = [i for i in usable_idxs if str(out[i].get("stage") or "") == "award"]
            stage_cands = ctr_rows or aw_rows or usable_idxs
            by_lot = defaultdict(list)
            for i in stage_cands:
                by_lot[_resolved_row_lot_key(i)].append(i)
            for lk_db, idxs in by_lot.items():
                best_i = max(
                    idxs,
                    key=lambda i: (
                        1 if _row_has_valid_amount(out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny") is not None else 0,
                        1 if bool(out[i].get("winner_name")) else 0,
                        _row_pub_ts(i),
                        str(out[i]["line_id"]),
                    ),
                )
                out[best_i]["lot_key_norm"] = lk_db
                out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                out[best_i]["is_stage_active"] = True
                out[best_i]["is_project_active"] = True
                # Never expose a non-award budget/estimate sitting in effective_amount_cny on a
                # winnerless/unpriced fallback row when ProjectLedgerReducer emitted no award_cover.
                if out[best_i].get("pro_rata_amount_cny") is None:
                    out[best_i]["effective_amount_cny"] = None
                activated_idxs.add(best_i)
        else:
            # Tender / amended / intent: keep best tender/amendment notice per lot active (never stale award/contract).
            open_rows = [
                i for i in usable_idxs
                if str(out[i].get("stage") or "") not in ("award", "contract", "candidate")
            ]
            if not open_rows and reduced.stage == "amended":
                open_rows = list(usable_idxs)
            tender_open = [i for i in open_rows if str(out[i].get("stage") or "") == "tender"]
            other_open = [
                i for i in open_rows
                if str(out[i].get("stage") or "") == "other"
                and str(out[i].get("notice_type") or "") not in ("termination", "failure")
            ]
            if tender_open:
                by_lot = defaultdict(list)
                for i in tender_open:
                    by_lot[_resolved_row_lot_key(i)].append(i)
                for lk_db, idxs in by_lot.items():
                    best_i = max(idxs, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                    out[best_i]["lot_key_norm"] = lk_db
                    out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                    out[best_i]["is_stage_active"] = True
                    out[best_i]["is_project_active"] = True
                    activated_idxs.add(best_i)
            elif other_open:
                best_i = max(other_open, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                lk_db = _resolved_row_lot_key(best_i)
                out[best_i]["lot_key_norm"] = lk_db
                out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                out[best_i]["is_stage_active"] = True
                out[best_i]["is_project_active"] = True
                activated_idxs.add(best_i)
            elif open_rows:
                best_i = max(open_rows, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                lk_db = _resolved_row_lot_key(best_i)
                out[best_i]["lot_key_norm"] = lk_db
                out[best_i]["attribution_scope"] = "project_envelope" if "+" in lk_db else "lot_exact"
                out[best_i]["is_stage_active"] = True
                out[best_i]["is_project_active"] = True
                activated_idxs.add(best_i)
    else:
        # Also mark one stage-active row for un-activated award/contract lots? No — keep strictly active winner lines
        # as is_project_active, and mark superseded lines with explicit reason.
        for i in usable_idxs:
            if i in activated_idxs:
                continue
            stg = str(out[i].get("stage") or "")
            if stg in ("award", "contract"):
                has_ctr_win = any(str(out[j].get("stage") or "") == "contract" for j in activated_idxs)
                out[i]["superseded_reason"] = "higher_stage" if (stg == "award" and has_ctr_win) else "same_stage_duplicate"
            elif stg in ("tender", "candidate"):
                out[i]["superseded_reason"] = "higher_stage"

    # 4. Disjoint is_budget_active mapping from reduced.budget_cover (fallback max_price_cover) — LAW-08 == 0.
    budget_cover_used: list[tuple[list[str], str, str]] = list(reduced.budget_cover or ())
    if not budget_cover_used and reduced.max_price_cover:
        budget_cover_used = list(reduced.max_price_cover)

    seen_budget_lks: set[str] = set()
    covered_budget_atoms: set[str] = set()
    for cov_list, amt_s, fid in budget_cover_used:
        cov_fs = frozenset(str(x) for x in cov_list if x)
        if not cov_fs or not cov_fs.isdisjoint(covered_budget_atoms):
            continue
        lk_db = canonical_db_lot_key("+".join(sorted(cov_fs)))
        if lk_db in seen_budget_lks:
            continue
        amt_d = parse_money_decimal(amt_s)
        cand_b = by_fid.get(str(fid), ())
        if not cand_b:
            continue
        # Prefer an eligible row matching budget/max_price amount, else first active/eligible row for fid.
        best_b: int | None = None
        if amt_d is not None:
            for i in cand_b:
                r_b = _row_has_valid_amount(out[i], "budget_cny", "max_price_cny")
                if r_b is not None and within_rel(r_b, amt_d, Decimal("0.02")):
                    best_b = i
                    break
        if best_b is None:
            best_b = next((i for i in cand_b if i in activated_idxs), cand_b[0])
        r_b_row = out[best_b]
        cur_b_lk = str(r_b_row.get("lot_key_norm") or "1").strip()
        if best_b in activated_idxs and cur_b_lk == "1" and lk_db != "1" and lk_db not in seen_budget_lks:
            eff_lk = lk_db
            r_b_row["lot_key_norm"] = lk_db
            r_b_row["attribution_scope"] = "project_envelope" if len(cov_fs) >= 2 else "lot_exact"
        else:
            eff_lk = cur_b_lk if best_b in activated_idxs else lk_db
        eff_atoms = set(eff_lk.split("+")) if eff_lk else set()
        if eff_lk in seen_budget_lks or (eff_atoms and not eff_atoms.isdisjoint(covered_budget_atoms)):
            continue
        r_b_row["is_budget_active"] = True
        if best_b not in activated_idxs:
            r_b_row["lot_key_norm"] = lk_db
            r_b_row["attribution_scope"] = "project_envelope" if len(cov_fs) >= 2 else "lot_exact"
        seen_budget_lks.add(eff_lk)
        seen_budget_lks.add(lk_db)
        covered_budget_atoms.update(cov_fs)
        covered_budget_atoms.update(eff_atoms)

    # Propagate canonical reduced lot_key_norm onto superseded rows (e.g. f_sub1 superseded by f_sub1_ctr)
    # when that fact has a single resolved coverage key in ReducedProject.
    if reduced.cell_lot_keys:
        for i in usable_idxs:
            if i in activated_idxs or out[i]["is_budget_active"]:
                continue
            cur_lk = str(out[i].get("lot_key_norm") or "1").strip()
            if cur_lk == "1" or cur_lk.startswith("1::"):
                mapped_lk = reduced.cell_lot_keys.get(str(out[i]["fact_id"]))
                if mapped_lk and mapped_lk != "1":
                    out[i]["lot_key_norm"] = mapped_lk

    # Ensure per-stage winners (including budget-active tender/candidate rows) keep is_stage_active=True
    # even when superseded at project level by a higher stage.
    if not is_terminal_cluster:
        by_stage_lot: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i in usable_idxs:
            stg = str(out[i].get("stage") or "")
            if stg in ("tender", "candidate"):
                lk_k = canonical_db_lot_key(out[i].get("lot_key_norm"))
                by_stage_lot[(stg, lk_k)].append(i)
        for (_stg, _lk_k), idxs in by_stage_lot.items():
            if any(out[i]["is_stage_active"] for i in idxs):
                continue
            b_hit = next((i for i in idxs if out[i]["is_budget_active"]), None)
            if b_hit is not None:
                out[b_hit]["is_stage_active"] = True
            else:
                best_s = max(idxs, key=lambda i: (1 if _row_has_valid_amount(out[i], "budget_cny", "max_price_cny", "candidate_rank1_amount_cny") else 0, _row_pub_ts(i), str(out[i]["line_id"])))
                out[best_s]["is_stage_active"] = True

        # Orthogonal intra-stage award restoration: non-terminal, non-reopened clusters with award rows
        # preserve is_stage_active=True on the best winning award fact per lot even when superseded by contract.
        if not is_reopened_cluster:
            dead_lks = {
                canonical_db_lot_key(k)
                for k, st in (reduced.lot_statuses or {}).items()
                if st in ("failed", "terminated")
            }
            aw_by_lot: dict[str, list[int]] = defaultdict(list)
            for i in usable_idxs:
                if str(out[i].get("stage") or "") != "award":
                    continue
                if str(out[i].get("superseded_reason") or "") in ("reopened_retender", "source_excluded", "content_dup"):
                    continue
                lk_k = canonical_db_lot_key(out[i].get("lot_key_norm"))
                if lk_k in dead_lks:
                    continue
                aw_by_lot[lk_k].append(i)
            for lk_k, idxs in aw_by_lot.items():
                if not any(out[i]["is_stage_active"] for i in idxs):
                    best_row = max(
                        idxs,
                        key=lambda i: (
                            1 if _row_has_valid_amount(out[i], "pro_rata_amount_cny", "effective_amount_cny", "lot_amount_cny") is not None else 0,
                            1 if bool(out[i].get("winner_name")) else 0,
                            _row_pub_ts(i),
                            str(out[i]["fact_id"]),
                        ),
                    )
                    best_fid = str(out[best_row]["fact_id"])
                    seen_w: set[str] = set()
                    for i in idxs:
                        if str(out[i]["fact_id"]) != best_fid:
                            continue
                        wk = _row_winner_key(out[i]) or _row_winner_norm_name(out[i]) or str(i)
                        if wk in seen_w:
                            continue
                        seen_w.add(wk)
                        out[i]["is_stage_active"] = True
                # Deduplicate active award stage_rep rows across distinct fact_ids sharing (lot, winner_key).
                aw_active_sorted = sorted(
                    (i for i in idxs if out[i]["is_stage_active"]),
                    key=lambda i: (_row_pub_ts(i), str(out[i]["line_id"])),
                    reverse=True,
                )
                seen_stage_win: set[str] = set()
                for i in aw_active_sorted:
                    wk = _row_winner_key(out[i])
                    if not wk:
                        continue
                    if wk in seen_stage_win:
                        out[i]["is_stage_active"] = False
                        if not out[i]["is_project_active"]:
                            out[i]["superseded_reason"] = "same_stage_duplicate"
                    else:
                        seen_stage_win.add(wk)

    # Mark superseded_by_line_id for inactive usable rows pointing to deterministic min active line_id (if any).
    first_active_lid = min((str(out[i]["line_id"]) for i in activated_idxs), default=None)
    if first_active_lid is not None:
        for i in usable_idxs:
            sup_def = (
                "reopened_next_round"
                if str(out[i].get("notice_type") or "") in ("termination", "failure")
                else "higher_stage"
            )
            if i not in activated_idxs and not out[i]["is_budget_active"]:
                if out[i]["superseded_reason"] is None:
                    out[i]["superseded_reason"] = sup_def
                if out[i]["superseded_by_line_id"] is None:
                    out[i]["superseded_by_line_id"] = first_active_lid
            elif i not in activated_idxs and out[i]["is_budget_active"] and out[i]["superseded_reason"] is None:
                out[i]["superseded_reason"] = sup_def
                if out[i]["superseded_by_line_id"] is None:
                    out[i]["superseded_by_line_id"] = first_active_lid

    # Final F-06 invariant pass: no active priced row keeps allocation_method='unallocated',
    # and cluster-scoped unambiguous USCC/org_id is propagated onto every matching winner row.
    for r in out:
        if not r.get("winner_uscc") and r.get("winner_name"):
            cleaned_wn = _canon.clean_org_name(str(r["winner_name"])) or str(r["winner_name"]).strip()
            nk = _PUNCT_SPACE_RE.sub("", to_halfwidth(cleaned_wn)).lower()
            if (mapped_u := cluster_uscc_map.get(nk)):
                r["winner_uscc"] = mapped_u
                oid = _canon.public_org_id_for(f"uscc:{mapped_u}")
                if oid:
                    r["winner_org_id"] = oid
        if bool(r.get("is_project_active")) and not bool(r.get("is_content_dup")):
            eff_d = parse_money_decimal(r.get("effective_amount_cny"))
            if eff_d is not None and eff_d > ZERO:
                if str(r.get("allocation_method") or "unallocated") == "unallocated":
                    stg = str(r.get("stage") or "")
                    if stg in ("award", "contract"):
                        pr_d = parse_money_decimal(r.get("pro_rata_amount_cny"))
                        fl_d = parse_money_decimal(r.get("full_lot_award_cny"))
                        if int(r.get("consortium_size") or 1) > 1:
                            r["allocation_method"] = "consortium_pro_rata"
                        elif pr_d is not None and fl_d is not None and fl_d > ZERO and pr_d < fl_d * Decimal("0.99"):
                            r["allocation_method"] = "equal_split"
                        else:
                            r["allocation_method"] = "lot_total"
                    else:
                        r["allocation_method"] = "budget_estimate"
            else:
                if str(r.get("allocation_method") or "") != "unallocated" and r.get("pro_rata_amount_cny") is None:
                    r["allocation_method"] = "unallocated"
        # Keep lot_amount_cny coherent when reducer overrides stale equal_split/notice-level lot_amount_cny
        # with the authoritative single-winner lot_total full_lot_award_cny (F-03).
        if (
            bool(r.get("is_project_active"))
            and not bool(r.get("is_content_dup"))
            and str(r.get("stage") or "") in ("award", "contract")
            and str(r.get("allocation_method") or "") == "lot_total"
        ):
            la_d = parse_money_decimal(r.get("lot_amount_cny"))
            fl_d = parse_money_decimal(r.get("full_lot_award_cny"))
            if la_d is not None and fl_d is not None and la_d > ZERO and fl_d > ZERO and fl_d < la_d * Decimal("0.95"):
                r["lot_amount_cny"] = fl_d

    return out
