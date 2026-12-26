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
    is_footnote_or_junk_lot_key,
)

from .lifecycle import (
    REBID_TITLE_RE,
    RESULT_AMEND_TITLE_RE,
    _AWARD_AMEND_SUBSTRINGS,
    _FIRST_ROUND_TITLE_RE,
    is_award_amendment as _lc_is_award_amendment,
)
from .bidder_merge import BidderMergePolicy
from .ledger_reduction_phases import (
    ClusterEntityResolver,
    DEFAULT_LEDGER_PHASES,
    LedgerReductionContext,
    LedgerReductionPhase,
)
from .line_activity_policies import (
    ClusterActivityStrategyFactory,
    DEFAULT_LINE_INVARIANT_POLICIES,
    LineActivityContext,
    LineInvariantPolicy,
)
from .notice_projection import (
    _cny_decimal,
    _derive_budget_cny,
    _is_budget_mismatch_tiny_amount,
    _is_implausible_service_budget,
    _is_implausible_small_facility_amount,
    _is_implausible_tiny_unit_rate,
    _is_implausible_unscaled_works_amount,
    _works_bid_floor,
    has_rejected_raw_award_amount,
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
    has_open_lots: bool = False
    reopened_lot_keys: frozenset[str] = frozenset()
    suppressed_umbrella_fids: frozenset[str] = frozenset()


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
    rk_norm_whole = _norm_whole_scope_token(rk_low)
    is_whole_rk = rk_low in _WHOLE_SCOPE_KEYS or (
        bool(rk_norm_whole)
        and rk_norm_whole in _WHOLE_SCOPE_KEYS
        and not extract_ordinals_from_text(rk_stripped)
        and not _scan_alnum_lot_code(rk_stripped)
        and not _is_bare_alnum_lot_key(rk_stripped)
    )

    if is_whole_rk and total_lots == 1:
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

    if is_whole_rk or _is_modality_single_label(rk_low):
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
    if norm_desc and norm_desc not in _WHOLE_SCOPE_KEYS and _norm_whole_scope_token(norm_desc) not in _WHOLE_SCOPE_KEYS:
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
    """Composable pipeline project/lot/winner/stage/money ledger reducer."""

    def __init__(
        self,
        *,
        canonical_org_key: Callable[[str | None, str | None], str | None] | None = None,
        split_org_members: Callable[[str | None], list[str]] | None = None,
        phases: Sequence[LedgerReductionPhase] | None = None,
    ) -> None:
        self._canon_org_key = canonical_org_key or _default_org_key
        self._split_members = split_org_members or _default_split_members
        self._phases: tuple[LedgerReductionPhase, ...] = tuple(phases or DEFAULT_LEDGER_PHASES)

    def _pipeline_helpers(self) -> dict[str, Any]:
        return {
            "is_award_amendment_pred": lambda title, amd_stage, _has_win: is_award_amendment(title, amd_stage),
            "extract_ordinals_from_text": extract_ordinals_from_text,
            "scan_alnum_lot_code": _scan_alnum_lot_code,
            "parse_lot_ref": parse_lot_ref,
            "LotRef": LotRef,
            "CellObs": CellObs,
            "dedup_cell_winners": _dedup_cell_winners,
            "VOID_ENDINGS": _VOID_ENDINGS,
            "VOID_WORDS": _VOID_WORDS,
            "AMEND_WORDS": _AMEND_WORDS,
            "WHOLE_SCOPE_KEYS": _WHOLE_SCOPE_KEYS,
            "basis_sort_key": _basis_sort_key,
            "strip_inline_code_label": _strip_inline_code_label,
            "norm_whole_scope_token": _norm_whole_scope_token,
            "alnum_code_tokens": _alnum_code_tokens,
            "subset_sum_match": _subset_sum_match,
            "disjoint_max_refinement_cover": disjoint_max_refinement_cover,
            "split_dec": split_dec,
            "canonical_db_lot_key": canonical_db_lot_key,
        }

    def reduce(self, cluster_id: str, notices: Sequence[Mapping[str, Any]]) -> ReducedProject:
        notice_list = list(notices)
        entity_resolver = ClusterEntityResolver(
            build_cluster_org_uscc_map(notice_list),
            self._canon_org_key,
            self._split_members,
        )
        ctx = LedgerReductionContext(
            cluster_id=cluster_id,
            notices=notice_list,
            entity_resolver=entity_resolver,
            helpers=self._pipeline_helpers(),
        )
        for phase in self._phases:
            phase.execute(ctx)
        return ReducedProject(
            cluster_id=cluster_id,
            member_fids=[str(n["fid"]) for n in notice_list],
            atomic_basis=ctx.basis,
            stage=ctx.project_stage,
            budget_cny=ctx.budget_total,
            max_price_cny=ctx.max_price_total,
            award_amount_cny=ctx.award_total,
            lot_statuses=ctx.lot_statuses,
            active_winner_lines=ctx.active_winner_lines,
            budget_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in ctx.budget_cover],
            max_price_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in ctx.max_price_cover],
            award_cover=[(sorted(cov), str(amt), fid) for cov, amt, fid in ctx.award_cover],
            cell_lot_keys=ctx.cell_lot_keys,
            has_open_lots=ctx.has_open_lots,
            reopened_lot_keys=frozenset(ctx.reopened_lot_keys),
            suppressed_umbrella_fids=frozenset(ctx.suppressed_umbrella_fids),
        )


def _resolve_top_level_lot_ending(
    fact: Mapping[str, Any],
    lot: Mapping[str, Any],
    total_lots: int,
    val_fn: Callable[[object], Any],
) -> Any:
    ending_obj = lot.get("ending")
    end_val = (
        val_fn(ending_obj.get("ending_type"))
        if isinstance(ending_obj, Mapping)
        else (val_fn(lot.get("ending_type")) or val_fn(lot.get("status")))
    )
    if end_val is not None or not isinstance(fact.get("ending"), Mapping):
        return end_val
    top_end = fact["ending"]
    top_lks = top_end.get("lot_keys")
    lot_k = str(val_fn(lot.get("lot_key")) or val_fn(lot.get("lot_no")) or "").strip()
    if not top_lks or total_lots <= 1 or (lot_k and lot_k in {str(x).strip() for x in top_lks}):
        return val_fn(top_end.get("ending_type"))
    return None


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

    fact_dict = dict(fact)
    title_val = str(_val(fact.get("title")) or "")
    n_mp_raw = _val(fact.get("max_price"))
    works_floor = _works_bid_floor(fact_dict, title_val)
    derived_budget = _derive_budget_cny(fact_dict)
    raw_has_budget = fact.get("budget") is not None or any(
        isinstance(l, Mapping) and l.get("budget") is not None for l in (fact.get("lots") or ())
    )
    budget_rejected = raw_has_budget and derived_budget is None
    award_rejected = has_rejected_raw_award_amount(fact_dict)

    def _clean_money(
        raw_obj: object,
        *,
        is_budget: bool = False,
        max_price_raw: object = None,
        allow_emall: bool = True,
        min_floor: Decimal | None = None,
    ) -> str | None:
        if is_budget and budget_rejected:
            return None
        d = (
            _cny_decimal(raw_obj, allow_multi_lot=is_budget)
            if isinstance(raw_obj, Mapping) and ("value" in raw_obj or "currency" in raw_obj)
            else parse_money_decimal(_val(raw_obj))
        )
        if d is None or d <= ZERO or (min_floor is not None and d < min_floor):
            return None
        if (
            _is_implausible_small_facility_amount(d, title_val)
            or _is_implausible_tiny_unit_rate(d, title_val, allow_emall=allow_emall)
            or _is_budget_mismatch_tiny_amount(d, fact_dict)
        ):
            return None
        if not is_budget and _is_implausible_unscaled_works_amount(d, raw_obj, title_val, fact_dict):
            return None
        if is_budget:
            if d < Decimal("1000"):
                return None
            mp_d = parse_money_decimal(_val(max_price_raw)) if max_price_raw is not None else None
            if _is_implausible_service_budget(d, title_val, mp_d):
                return None
        return str(d)

    buyer = fact.get("buyer") if isinstance(fact.get("buyer"), Mapping) else {}
    bn_raw = _val(buyer.get("name_raw")) or _val(buyer.get("name"))
    bn_clean = None if (isinstance(bn_raw, str) and _canon.is_junk_org(bn_raw)) else bn_raw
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
            "amt": None if award_rejected else _clean_money(ctr_raw.get("amount"), min_floor=works_floor),
            "td": term_days,
            "ann": ctr_is_ann,
            "sup": {"n": _val(sup.get("name_raw")) or _val(sup.get("name")), "u": _val(sup.get("uscc"))} if sup else None,
        }
    amd_raw = fact.get("amendment") if isinstance(fact.get("amendment"), Mapping) else None
    raw_lots_all = [lot for lot in (fact.get("lots") or ()) if isinstance(lot, Mapping)]
    if len(raw_lots_all) >= 2:
        filtered_lots = [
            lot for lot in raw_lots_all
            if not is_footnote_or_junk_lot_key(str(_val(lot.get("lot_key")) or _val(lot.get("lot_no")) or "1"))
        ]
        if filtered_lots:
            raw_lots_all = filtered_lots
    lots_out: list[dict[str, Any]] = []
    any_aw_annual = False
    for lot in raw_lots_all:
        br_out = []
        for br in lot.get("bid_results") or ():
            if not isinstance(br, Mapping):
                continue
            bidder = br.get("bidder") if isinstance(br.get("bidder"), Mapping) else {}
            cm_out = [
                {"n": _val(cm.get("name_raw")) or _val(cm.get("name")), "u": _val(cm.get("uscc"))}
                for cm in (br.get("consortium_members") or ()) if isinstance(cm, Mapping)
            ]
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
                        up_raw, qty_raw = it.get("unit_price"), _val(it.get("quantity"))
                        if up_raw is not None and qty_raw is not None and str(qty_raw).strip() in ("1", "1.0", "1.00"):
                            up_c = _clean_money(up_raw)
                            if up_c is not None:
                                item_sum += Decimal(up_c)
                                item_ok = True
                    if item_ok and item_sum > ZERO:
                        br_p = _clean_money(str(item_sum), min_floor=works_floor)
            br_out.append({
                "b": {"n": _val(bidder.get("name_raw")) or _val(bidder.get("name")), "u": _val(bidder.get("uscc"))} if bidder else None,
                "cm": cm_out, "p": br_p, "a": br_a, "hi": bool(br.get("awarded_items")),
                "rn": _val(br.get("rank")), "st": _val(br.get("stage")),
                "iw": _val(br.get("is_winner")), "rk": _val(br.get("result_kind")),
            })
        ws_out = []
        for w in lot.get("winners") or ():
            if isinstance(w, Mapping):
                wpk = str(_val(w.get("price_kind")) or "").strip().lower()
                w_allowed = wpk in ("", "total")
                ws_out.append({
                    "b": {"n": _val(w.get("name_raw")) or _val(w.get("name")), "u": _val(w.get("uscc"))},
                    "p": (_clean_money(w.get("price"), min_floor=works_floor) or _clean_money(w.get("amount"), min_floor=works_floor)) if w_allowed else None,
                    "iw": True, "st": "award",
                })
        end_val = _resolve_top_level_lot_ending(fact, lot, len(raw_lots_all), _val)
        lot_mp_raw = lot.get("max_price") if lot.get("max_price") is not None else n_mp_raw
        lot_cond = lot.get("conditions") if isinstance(lot.get("conditions"), Mapping) else {}
        lots_out.append({
            "k": _val(lot.get("lot_key")) or _val(lot.get("lot_no")),
            "n": _val(lot.get("name")) or _val(lot.get("lot_name")),
            "b": _clean_money(lot.get("budget"), is_budget=True, max_price_raw=lot_mp_raw),
            "mp": _clean_money(lot.get("max_price")),
            "aw": None if award_rejected else _clean_money(lot.get("award_amount"), min_floor=works_floor),
            "hcp": isinstance(lot_cond.get("contract_pricing"), Mapping),
            "end": end_val, "br": br_out, "ws": ws_out,
        })
    return {
        "fid": fact_id, "sid": source_id, "nt": _val(fact.get("notice_type")), "t": _val(fact.get("title")),
        "pc": _val(fact.get("project_code")), "nc": _val(fact.get("notice_code")), "ac": _val(fact.get("approval_code")),
        "pcat": _val(fact.get("procurement_category")), "ann_aw": any_aw_annual,
        "bn": bn_clean, "bu": _val(buyer.get("uscc")),
        "pub": _val(fact.get("published_at")) or _val(fact.get("_portal_published_at")), "obs": observed_at,
        "b": _clean_money(fact.get("budget"), is_budget=True, max_price_raw=n_mp_raw),
        "mp": _clean_money(fact.get("max_price")),
        "aw": None if award_rejected else _clean_money(fact.get("award_amount"), min_floor=works_floor),
        "reg": _val(fact.get("region_code")), "ctr": ctr_out,
        "amd": (
            {"orig": _val(amd_raw.get("original_notice_code")) or _val(amd_raw.get("original_project_code")), "amended_stage": _val(amd_raw.get("amended_stage"))}
            if amd_raw else None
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

    mapped = "+".join(_map_atom(p) for p in parts)[:256]
    mapped_low = mapped.lower()
    if (
        "::w:" in mapped_low
        or "::d:" in mapped_low
        or mapped_low.startswith(("name:", "uscc:", "a:l", "u:"))
        or ":name:" in mapped_low
        or ":uscc:" in mapped_low
    ):
        return "1"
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
    invariant_policies: Sequence[LineInvariantPolicy] | None = None,
) -> list[dict[str, Any]]:
    """Apply ReducedProject onto dom_award_lines dicts via Strategy + Invariant Policy pipeline."""
    if not raw_lines:
        return []
    out: list[dict[str, Any]] = [dict(r) for r in raw_lines]
    ctx = LineActivityContext(
        reduced=reduced,
        out=out,
        excluded_sources=frozenset(str(s) for s in excluded_sources if s),
        reopened_stage=reopened_stage,
        cluster_uscc_map=build_cluster_org_uscc_map(out),
        canonical_db_lot_key=canonical_db_lot_key,
        row_winner_key_fn=_row_winner_key,
        row_winner_norm_name_fn=_row_winner_norm_name,
        row_has_valid_amount_fn=_row_has_valid_amount,
        split_dec_fn=split_dec,
        projection_rule_ver=PROJECTION_RULE_VER,
    )
    if not ctx.prepare_rows():
        return ctx.out
    ClusterActivityStrategyFactory.for_context(ctx).activate(ctx)
    for policy in (invariant_policies or DEFAULT_LINE_INVARIANT_POLICIES):
        policy.apply(ctx)
    return ctx.out
