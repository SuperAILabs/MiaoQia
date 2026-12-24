"""4-class typed project code classifier, strict cluster partitioner, and approval-code bridge.

R5-pure domain module: zero sqlalchemy/psycopg/kernel imports.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    _BATCH_SERIAL_CODE_RE,
    _CODE_TRAILING_REMARK_RE,
    _CORE_TITLE_BRACKET_RE,
    _CORE_TITLE_STAGE_SUFFIX_RE,
    _DASH_UNIFY_RE,
    _INLINE_BATCH_CODE_RE,
    _LEADING_METHOD_STUB_RE,
    _LOT_PHASE_RE,
    _LOT_SUFFIX_RE,
    _PUNCT_SPACE_RE,
    _SUBPROJECT_CODE_RE,
    _WRAP_CHARS_RE,
    _ends_with_year_or_date_token,
    classify_project_scope,
    dice_3gram,
    is_ndrc_approval_code,
)

from .lifecycle import REBID_TITLE_RE

ZERO = Decimal("0")
ONE_CENT = Decimal("0.01")

# Only 2 genuinely new compiled regexes (all other patterns reused from sdk.fingerprint / lifecycle).
_APPROVAL_DOC_RE = re.compile(
    r"(?:发改|工信|建[设规]|规划|投资|批复).*?[〔\[\(（]\s*(?:19|20)\d{2}\s*[〕\]\)）]\s*\d+\s*号"
)
_CONTRACT_CODE_RE = re.compile(
    r"(?:^|[-_/])(?:HT|CON|CONTRACT)(?:[-_/\d]|$)|合同(?:编号|号)|^ZG\d{4}HT|^CGHT",
    re.IGNORECASE,
)

_JUNK_CODES = frozenset({
    "", "无", "暂无", "略", "/", "-", "--", "none", "null", "n/a", "na", "详见附件", "见附件", "详见正文", "本项目",
})
_GENERIC_SUBJECT_ONLY = frozenset({
    "", "采购", "招标", "项目", "采购项目", "招标项目", "工程项目", "政府采购",
    "服务采购", "货物采购", "工程施工", "公开招标", "竞争性磋商", "询比采购",
    "谈判采购", "直接采购", "单一来源", "中标", "成交", "中选", "结果", "合同",
})
_RESIDUAL_FILLER_WORDS = (
    "采购", "招标", "项目", "工程", "服务", "货物", "施工", "结果", "候选人",
    "中标", "成交", "中选", "部分",
    "评定分离", "重新", "电子标", "公开", "竞争性", "磋商", "谈判", "询比",
    "以及", "及", "与", "和", "的", "重", "网", "第", "次",
)
_SUBPROJECT_RESIDUAL_CUES = ("分项", "项目", "部分", "标", "期", "批", "卷")
_SIDE_TOKENS = (
    "东侧", "西侧", "南侧", "北侧",
    "东区", "西区", "南区", "北区",
    "东段", "西段", "南段", "北段",
)
_CN_NUM = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "Ⅰ": 1, "Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4, "Ⅴ": 5,
    "Ⅵ": 6, "Ⅶ": 7, "Ⅷ": 8, "Ⅸ": 9, "Ⅹ": 10,
}
_VOID_REBID_WORDS = ("流标", "废标", "失败", "公开招标", "竞争性磋商", "竞争性谈判", "询比", "公开")
_STAGE_BUCKET_RANK = {
    "tender": 0, "inquiry": 0, "consultation": 0, "negotiation": 0, "single_source": 0,
    "prequalification": 0, "framework": 0, "price_limit": 0, "intent": 0, "plan": 0,
    "supplier_enrollment": 0,
    "amendment": 1, "clarification": 1,
    "candidate": 2, "award": 3, "contract": 4, "acceptance": 4,
    "failure": 5, "termination": 5,
}
_PRIMARY_TENDER_NTS = frozenset({"tender", "inquiry", "consultation", "single_source", "prequalification"})
_OUTCOME_NTS = frozenset({"award", "candidate"})


class CodeClass(str, Enum):
    INVESTMENT_APPROVAL_CODE = "INVESTMENT_APPROVAL_CODE"
    STATUTORY_TENDER_CODE = "STATUTORY_TENDER_CODE"
    BATCH_OR_SERIAL_CODE = "BATCH_OR_SERIAL_CODE"
    CONTRACT_FILING_CODE = "CONTRACT_FILING_CODE"
    NONE = "NONE"


@dataclass(frozen=True)
class ClassifiedCode:
    raw: str
    code_class: CodeClass
    stem: str
    lot_suffix: str | None = None
    subproject_code: str | None = None


@dataclass(frozen=True)
class NoticeCodeProfile:
    approval_codes: frozenset[str]
    statutory_stems: frozenset[str]
    batch_codes: frozenset[str]
    contract_codes: frozenset[str]
    inline_batch_codes: frozenset[str]


def to_halfwidth(s: str | None) -> str:
    return _canon.to_halfwidth_ascii(s or "")


MAX_CNY_AMOUNT = Decimal("50000000000")


def parse_money_decimal(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = raw.get("value") if isinstance(raw, dict) else raw
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= ZERO or d > MAX_CNY_AMOUNT:
        return None
    return d.quantize(ONE_CENT)


def parse_dt_utc(raw: object) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, dict):
        raw = raw.get("value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def within_rel(a: Decimal, b: Decimal, rel_tol: Decimal, abs_tol: Decimal = Decimal("1.00")) -> bool:
    return abs(a - b) <= max(abs_tol, max(a, b) * rel_tol)


def parse_cn_or_int(tok: str) -> int | None:
    t = (tok or "").strip()
    if not t:
        return None
    if t.isascii() and t.isdigit():
        v = int(t)
        return v if 1 <= v <= 100 else None
    if t in _CN_NUM:
        v = _CN_NUM[t]
        return v if 1 <= v <= 100 else None
    if t.startswith("十") and len(t) == 2 and t[1] in _CN_NUM:
        return 10 + _CN_NUM[t[1]]
    if len(t) == 2 and t[0] in _CN_NUM and t[1] == "十":
        return _CN_NUM[t[0]] * 10
    if len(t) == 3 and t[0] in _CN_NUM and t[1] == "十" and t[2] in _CN_NUM:
        return _CN_NUM[t[0]] * 10 + _CN_NUM[t[2]]
    return None


def _strip_html_simple(text: str) -> str:
    if "<" not in text:
        return text
    out: list[str] = []
    in_tag = False
    for ch in text:
        if ch == "<":
            in_tag = True
        elif ch == ">":
            in_tag = False
        elif not in_tag:
            out.append(ch)
    return "".join(out)


def _alnum_cjk_only(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _strip_residual_filler(res: str) -> str:
    # Protect subproject ordinal markers like 项目一 / 项目二 (P7_06) before filler stripping.
    if len(res) >= 3:
        for cue in ("项目", "分项", "部分"):
            if res.startswith(cue) and len(res) == len(cue) + 1:
                tail = res[-1]
                if tail in _CN_NUM or (tail.isascii() and tail.isalnum()):
                    return res
    s = res
    for w in _RESIDUAL_FILLER_WORDS:
        s = s.replace(w, "")
    return s.strip()


def compute_lcp_lcs_residuals(subjects_by_fid: dict[str, str]) -> dict[str, str]:
    """Domain-agnostic (LCP, LCS) residual-scope stem discriminator (zero regexes, zero noun lists).

    Includes P7_06 subproject cue backup (项目一 vs 项目二 on shared 3标段) and ASCII token expansion
    (AB2810023 vs AB2810021).
    """
    non_empty = {fid: s for fid, s in subjects_by_fid.items() if len(s) >= 4}
    uniq = sorted(set(non_empty.values()))
    if len(uniq) < 2:
        return {}
    min_len = min(len(u) for u in uniq)
    lcp = 0
    while lcp < min_len and all(u[lcp] == uniq[0][lcp] for u in uniq):
        lcp += 1
    lcs = 0
    while lcp + lcs < min_len and all(u[len(u) - 1 - lcs] == uniq[0][len(uniq[0]) - 1 - lcs] for u in uniq):
        lcs += 1
    if not (lcp >= 4 or (lcp + lcs) >= 6):
        return {}
    out: dict[str, str] = {}
    for fid, s in non_empty.items():
        st = lcp
        en = len(s) - lcs
        # P7_06: if core diff is a 1-char ordinal preceded in LCP by a subproject cue (项目/分项/标/期/批/部分/卷),
        # back up across that cue BEFORE ASCII tail extension so 项目一3标段 vs 项目二3标段 yields 项目一 vs 项目二.
        core_diff = s[st:en] if en > st else ""
        if len(core_diff) == 1 and (core_diff in _CN_NUM or (core_diff.isascii() and core_diff.isalnum())):
            prefix = s[:st]
            for cue in _SUBPROJECT_RESIDUAL_CUES:
                if prefix.endswith(cue):
                    st -= len(cue)
                    raw_res = s[st:en]
                    break
            else:
                raw_res = core_diff
        else:
            while st > 0 and s[st - 1].isascii() and (s[st - 1].isalnum() or s[st - 1] == "-"):
                st -= 1
            while en < len(s) and s[en].isascii() and (s[en].isalnum() or s[en] == "-"):
                en += 1
            raw_res = s[st:en] if en > st else ""
        # Directional/spatial 1-char diff (e.g. 南 vs 北 before 侧/区/段/厂 in LCS) extends 1 char right -> 南侧/北侧.
        if len(raw_res) == 1 and raw_res in "东西南北中上下" and en < len(s) and s[en] in "侧区段厂期片":
            en += 1
            raw_res = s[st:en]
        cleaned = _strip_residual_filler(raw_res)
        out[fid] = cleaned if len(cleaned) >= 2 else ""
    return out


def is_prov_wrapper_code(code: str) -> bool:
    """Zero-regex check for provincial/municipal platform wrapper codes (HB2026..., S110000A..., E140100...)."""
    s = (code or "").strip().upper()
    n = len(s)
    if n == 18 and s[:2].isascii() and s[:2].isalpha() and s[2:4] == "20" and s[4:].isdigit():
        return True
    if 17 <= n <= 25 and s[0].isascii() and s[0].isalpha() and s[1:7].isdigit() and s[7:].isalnum():
        return True
    return False


def is_platform_wrapper_code(code: str) -> bool:
    """Zero-regex check for provincial/municipal platform wrapper codes, including >=15-digit numeric portal IDs (e.g. 440300202600099881, 310120000261201100001-XM001)."""
    s = (code or "").strip().upper()
    if is_prov_wrapper_code(s):
        return True
    if len(s) >= 15 and s[:15].isascii() and s[:15].isdigit():
        return True
    return False


def _is_ggzy_section_pair(sa: str, sb: str) -> bool:
    """P5_37: Match 18-22 char GGZY project stem with its +3 digit section stem (e.g. ...2001 vs ...2001001)."""
    lo, hi = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(lo) < 18 or len(hi) != len(lo) + 3:
        return False
    if not hi.startswith(lo):
        return False
    tail = hi[-3:]
    return tail.isascii() and tail.isdigit() and 1 <= int(tail) <= 99


def _same_or_adjacent_stage(nt_a: str | None, nt_b: str | None) -> bool:
    a = _STAGE_BUCKET_RANK.get(nt_a or "", -1)
    b = _STAGE_BUCKET_RANK.get(nt_b or "", -1)
    return a >= 0 and b >= 0 and abs(a - b) <= 1


def _norm_buyer_match_key(n: dict) -> str:
    bu = str(n.get("bu") or ((n.get("b_raw") or {}).get("u")) or "").strip().upper()
    if len(bu) == 18:
        return f"u:{bu}"
    bn_raw = n.get("bn") or ((n.get("b_raw") or {}).get("n")) or ""
    bn = _PUNCT_SPACE_RE.sub("", to_halfwidth(str(bn_raw))).lower()
    return f"n:{bn}" if bn else ""


def clean_code_raw(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    s_in = _strip_html_simple(to_halfwidth(raw)).strip()
    for lbl in ("项目编号:", "招标编号:", "标段编号:", "采购编号:", "工程编号:", "合同编号:", "编号:"):
        if s_in.startswith(lbl):
            s_in = s_in[len(lbl):].strip()
    if s_in.startswith("[") and s_in.endswith("]") and s_in.count("[") == 1 and s_in.count("]") == 1:
        s_in = s_in[1:-1].strip()
    elif "[" in s_in and "]" in s_in:
        s_in = s_in.strip("()\"'《〈「『 ")
    else:
        s_in = _WRAP_CHARS_RE.sub("", s_in)
    s = _DASH_UNIFY_RE.sub("-", s_in)
    if "*" in s:
        return ""
    if m := _CODE_TRAILING_REMARK_RE.match(s):
        s = m.group(1).strip()
    s = "".join(s.split()).rstrip("、,;；。")
    if not s or s.lower() in _JUNK_CODES:
        return ""
    core = _alnum_cjk_only(s)
    if len(core) < 4 or len(set(core)) == 1:
        return ""
    return s.upper()


def _is_bare_8digit_date(s: str) -> bool:
    return len(s) == 8 and s.isascii() and s.isdigit() and s[:2] in ("19", "20")


def classify_code(raw: str | None, *, notice_type: str = "", is_contract_field: bool = False) -> ClassifiedCode:
    s = clean_code_raw(raw)
    if not s:
        return ClassifiedCode("", CodeClass.NONE, "")

    # 1. INVESTMENT_APPROVAL_CODE (NDRC 24-digit or 发改...号, including prefixed NDRC codes)
    if is_ndrc_approval_code(s) or (len(s) >= 24 and is_ndrc_approval_code(s[:24])) or _APPROVAL_DOC_RE.search(s):
        return ClassifiedCode(s, CodeClass.INVESTMENT_APPROVAL_CODE, s)

    # 2. BATCH_OR_SERIAL_CODE (MUST run BEFORE -01 suffix stripping!)
    if m := _BATCH_SERIAL_CODE_RE.fullmatch(s):
        stem = m.group(1) if m.lastindex and m.group(1) else s
        lot_suf = m.group(2) if m.lastindex and m.lastindex >= 2 else None
        return ClassifiedCode(s, CodeClass.BATCH_OR_SERIAL_CODE, stem, lot_suffix=lot_suf)

    # 3. CONTRACT_FILING_CODE
    if is_contract_field or _CONTRACT_CODE_RE.search(s):
        return ClassifiedCode(s, CodeClass.CONTRACT_FILING_CODE, s)
    if notice_type == "contract" and s.isascii() and s.isdigit() and len(s) >= 12:
        return ClassifiedCode(s, CodeClass.CONTRACT_FILING_CODE, s)

    # 4. STATUTORY_TENDER_CODE
    if _is_bare_8digit_date(s):
        return ClassifiedCode(s, CodeClass.NONE, "")
    if sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff") >= 5:
        return ClassifiedCode(s, CodeClass.NONE, "")
    if sm := _SUBPROJECT_CODE_RE.search(s):
        return ClassifiedCode(s, CodeClass.STATUTORY_TENDER_CODE, s, subproject_code=sm.group(1))
    stem = s
    lot_suf = None
    if len(stem) >= 12 and stem.endswith("C") and stem[-2].isdigit():
        stem = stem[:-1]
    if lm := _LOT_SUFFIX_RE.search(stem):
        cand_stem = stem[: lm.start()]
        suf_tok = lm.group(0).lstrip("-/")
        if not (suf_tok.isdigit() and _ends_with_year_or_date_token(cand_stem)):
            if len(_alnum_cjk_only(cand_stem)) >= 8:
                stem = cand_stem
                lot_suf = suf_tok or None
    alnum = "".join(ch for ch in stem if ch.isascii() and ch.isalnum())
    if len(alnum) < 6 and not any(ch >= "\u4e00" for ch in stem):
        return ClassifiedCode(s, CodeClass.NONE, "")
    return ClassifiedCode(s, CodeClass.STATUTORY_TENDER_CODE, stem, lot_suffix=lot_suf)


def _strip_notice_tails(s: str) -> str:
    cur = s
    for _ in range(3):
        nxt = _CORE_TITLE_STAGE_SUFFIX_RE.sub("", cur).strip()
        if nxt == cur or len(nxt) < 2:
            break
        cur = nxt
    return cur


def _strip_lot_markers_simple(s: str) -> str:
    """Strip parenthesized/standalone lot markers without adding an extra regex."""
    # Reuse sdk.fingerprint _LOT_SEG_PATTERNS via import inside function to avoid circular growth
    from miaoqia.sdk.fingerprint import _LOT_SEG_PATTERNS

    out = s
    for pat in _LOT_SEG_PATTERNS:
        out = pat.sub("", out)
    return out


def strip_subject_strict(title: str | None, *, buyer: str = "", codes: tuple[str, ...] = ()) -> str:
    """Strip buyer, codes, inline batch serials, lot markers, method/notice boilerplate. NO wildcard."""
    s = to_halfwidth(title).strip()
    s_no_br = _CORE_TITLE_BRACKET_RE.sub("", s).strip()
    probe = _PUNCT_SPACE_RE.sub("", _strip_notice_tails(_LEADING_METHOD_STUB_RE.sub("", s_no_br)))
    if len(probe) >= 4:
        s = s_no_br
    else:
        s = s.replace("[", "").replace("]", "").replace("【", "").replace("】", "").strip()
    s = _strip_notice_tails(s)
    s = _LEADING_METHOD_STUB_RE.sub("", s).strip()
    s = _strip_lot_markers_simple(s)
    s_low = _PUNCT_SPACE_RE.sub("", s).lower()
    if buyer:
        b_comp = _PUNCT_SPACE_RE.sub("", to_halfwidth(buyer)).lower()
        if len(b_comp) >= 4:
            s_low = s_low.replace(b_comp, "")
    for c in codes:
        if c:
            c_comp = _PUNCT_SPACE_RE.sub("", to_halfwidth(c)).lower()
            if len(c_comp) >= 4:
                s_low = s_low.replace(c_comp, "")
    s_low = _INLINE_BATCH_CODE_RE.sub("", s_low)
    s_low = _strip_notice_tails(s_low)
    for tail in ("采购项目", "招标项目", "采购预公告", "项目", "采购"):
        if s_low.endswith(tail) and len(s_low) > len(tail) + 1:
            s_low = s_low[: -len(tail)]
    if s_low in _GENERIC_SUBJECT_ONLY:
        return ""
    return s_low


def extract_notice_code_profile(rec: dict) -> NoticeCodeProfile:
    approvals: set[str] = set()
    statutory: set[str] = set()
    batches: set[str] = set()
    contracts: set[str] = set()
    nt = str(rec.get("nt") or "")
    ac_raw = rec.get("ac")
    if ac_raw:
        cc_ac = classify_code(str(ac_raw), notice_type=nt, is_contract_field=False)
        if cc_ac.code_class == CodeClass.INVESTMENT_APPROVAL_CODE:
            approvals.add(cc_ac.stem)
    ctr_obj = rec.get("ctr") if isinstance(rec.get("ctr"), dict) else {}
    for raw, is_ctr in (
        (rec.get("pc"), False),
        (rec.get("nc"), False),
        (ctr_obj.get("code"), True),
    ):
        if not raw:
            continue
        cc = classify_code(str(raw), notice_type=nt, is_contract_field=is_ctr)
        if cc.code_class == CodeClass.INVESTMENT_APPROVAL_CODE:
            approvals.add(cc.stem)
        elif cc.code_class == CodeClass.BATCH_OR_SERIAL_CODE:
            batches.add(cc.stem)
        elif cc.code_class == CodeClass.CONTRACT_FILING_CODE:
            contracts.add(cc.stem)
        elif cc.code_class == CodeClass.STATUTORY_TENDER_CODE:
            statutory.add(cc.stem)
    inline_b = {m.group(0).upper() for m in _INLINE_BATCH_CODE_RE.finditer(to_halfwidth(rec.get("t") or ""))}
    return NoticeCodeProfile(
        approval_codes=frozenset(approvals),
        statutory_stems=frozenset(statutory),
        batch_codes=frozenset(batches),
        contract_codes=frozenset(contracts),
        inline_batch_codes=frozenset(inline_b),
    )


def specialty_scope(title: str | None) -> str:
    """Reuse sdk.fingerprint.classify_project_scope with EPC supervision safety."""
    t = title or ""
    if "总承包" in t and "监理" not in t:
        return "main"
    sc = classify_project_scope(t)
    return sc if sc else "main"


def _is_generic_monthly_intent_title(title: str) -> bool:
    if "政府采购意向" not in title or "年" not in title or "月" not in title:
        return False
    idx = title.find("20")
    if idx < 0:
        return False
    seg = title[idx : idx + 22]
    return "年" in seg and "月" in seg and "政府采购意向" in seg


def is_wrapper_code_mirror(n1: dict, n2: dict, prof1: NoticeCodeProfile, prof2: NoticeCodeProfile) -> bool:
    """Exempt provincial/municipal platform wrapper codes paired with agency codes on identical notices."""
    s1, s2 = prof1.statutory_stems, prof2.statutory_stems
    if not s1 or not s2:
        return False
    has_wrap_1 = any(is_platform_wrapper_code(c) for c in s1)
    has_wrap_2 = any(is_platform_wrapper_code(c) for c in s2)
    has_agency_1 = any(not is_platform_wrapper_code(c) for c in s1)
    has_agency_2 = any(not is_platform_wrapper_code(c) for c in s2)
    if not ((has_wrap_1 and has_agency_2) or (has_wrap_2 and has_agency_1)):
        return False
    b1, b2 = _norm_buyer_match_key(n1), _norm_buyer_match_key(n2)
    if b1 and b2 and b1 != b2:
        return False
    if not _same_or_adjacent_stage(n1.get("nt"), n2.get("nt")):
        return False
    d1, d2 = parse_dt_utc(n1.get("pub")), parse_dt_utc(n2.get("pub"))
    if d1 is not None and d2 is not None and abs((d1 - d2).total_seconds()) > 30 * 86400:
        return False
    b_any = n1.get("bn") or n2.get("bn") or ""
    t1 = strip_subject_strict(n1.get("t"), buyer=b_any, codes=tuple(s1))
    t2 = strip_subject_strict(n2.get("t"), buyer=b_any, codes=tuple(s2))
    if not t1 or not t2:
        return False
    return dice_3gram(t1, t2) >= 0.92


def _norm_rebid_subject(txt_in: str | None, bn_in: str, cds: tuple[str, ...]) -> str:
    ss = strip_subject_strict(txt_in, buyer=bn_in, codes=cds)
    ss = REBID_TITLE_RE.sub("", ss)
    for w in _VOID_REBID_WORDS:
        ss = ss.replace(w, "")
    return ss.strip()


def partition_cluster_by_typed_codes(notices: list[dict]) -> list[list[dict]]:
    """Split an over-merged cluster enforcing typed-code hard vetoes and Pass-8 refinements.

    - Distinct STATUTORY_TENDER_CODE stems NEVER merge (hard veto — 诸暨市人民医院), except
      platform wrapper mirrors (HB2026.../S110000A...), GGZY 20/23-char section pairs (P5_37),
      and rebid suffix pairs (#36).
    - BATCH_OR_SERIAL_CODE short-subject wildcard DELETED (青海发投碱业 19-notice pileup),
      preserving amendments/clarifications sharing the exact full raw code (#32).
    - Unkeyed attachment keeps strict dice >= 0.92 (never relaxed to 0.80 — protects pp_01M91CT051).
    """
    if len(notices) <= 1:
        return [notices]

    profiles = {n["fid"]: extract_notice_code_profile(n) for n in notices}
    all_stat: set[str] = set()
    has_batch = False
    has_intent_batch = False
    for n in notices:
        p = profiles[n["fid"]]
        all_stat.update(p.statutory_stems)
        if p.batch_codes or p.inline_batch_codes:
            has_batch = True
        if n.get("nt") == "intent" and not p.statutory_stems and _is_generic_monthly_intent_title(n.get("t") or ""):
            has_intent_batch = True
    if len(all_stat) <= 1 and not has_batch and not has_intent_batch:
        return [notices]

    if len(all_stat) >= 2:
        p_uf = list(range(len(notices)))

        def pfind(x: int) -> int:
            while p_uf[x] != x:
                p_uf[x] = p_uf[p_uf[x]]
                x = p_uf[x]
            return x

        def punion(x: int, y: int) -> None:
            rx, ry = pfind(x), pfind(y)
            if rx != ry:
                p_uf[rx] = ry

        stem_owner: dict[str, int] = {}
        bsha_owner: dict[str, int] = {}
        for idx, n in enumerate(notices):
            for s in profiles[n["fid"]].statutory_stems:
                if s in stem_owner:
                    punion(idx, stem_owner[s])
                else:
                    stem_owner[s] = idx
            bsha = (n.get("ck") or {}).get("bsha")
            if bsha and len(str(bsha)) >= 16:
                if bsha in bsha_owner:
                    punion(idx, bsha_owner[bsha])
                else:
                    bsha_owner[bsha] = idx

        for i in range(len(notices)):
            pi = profiles[notices[i]["fid"]]
            if not pi.statutory_stems:
                continue
            for j in range(i + 1, len(notices)):
                if pfind(i) == pfind(j):
                    continue
                pj = profiles[notices[j]["fid"]]
                if not pj.statutory_stems:
                    continue
                if is_wrapper_code_mirror(notices[i], notices[j], pi, pj):
                    punion(i, j)
                    continue
                # P5_37: GGZY 20-char project stem <-> 23-char section stem (e.g. ...2001 vs ...2001001)
                if any(_is_ggzy_section_pair(si, sj) for si in pi.statutory_stems for sj in pj.statutory_stems):
                    bi, bj = _norm_buyer_match_key(notices[i]), _norm_buyer_match_key(notices[j])
                    di, dj = parse_dt_utc(notices[i].get("pub")), parse_dt_utc(notices[j].get("pub"))
                    date_ok = (di is None or dj is None or abs((di - dj).total_seconds()) <= 30 * 86400)
                    if date_ok and ((bi and bj and bi == bj) or (not bi and not bj)):
                        ti = strip_subject_strict(notices[i].get("t"), buyer=notices[i].get("bn") or "", codes=tuple(pi.statutory_stems))
                        tj = strip_subject_strict(notices[j].get("t"), buyer=notices[j].get("bn") or "", codes=tuple(pj.statutory_stems))
                        if ti and tj and dice_3gram(ti, tj) >= 0.92:
                            punion(i, j)
                            continue
                is_reb_pair = bool(REBID_TITLE_RE.search(notices[i].get("t") or "") or REBID_TITLE_RE.search(notices[j].get("t") or ""))
                nt_i, nt_j = notices[i].get("nt") or "", notices[j].get("nt") or ""
                is_fail_retender = (
                    (nt_i in ("failure", "termination") and nt_j in ("tender", "inquiry", "consultation"))
                    or (nt_j in ("failure", "termination") and nt_i in ("tender", "inquiry", "consultation"))
                )
                if is_reb_pair or is_fail_retender:
                    pair_match = False
                    for si in pi.statutory_stems:
                        for sj in pj.statutory_stems:
                            lo, hi = (si, sj) if len(si) <= len(sj) else (sj, si)
                            if len(lo) >= 15 and hi in (lo + "1", lo + "2", lo + "-1", lo + "-2"):
                                pair_match = True
                                break
                            if (
                                len(si) >= 16
                                and len(si) == len(sj)
                                and si[:-2] == sj[:-2]
                                and si[-2:].isdigit()
                                and sj[-2:].isdigit()
                                and si[-2:] != sj[-2:]
                            ):
                                pair_match = True
                                break
                        if pair_match:
                            break
                    if pair_match:
                        ti = _norm_rebid_subject(notices[i].get("t"), notices[i].get("bn") or "", tuple(pi.statutory_stems))
                        tj = _norm_rebid_subject(notices[j].get("t"), notices[j].get("bn") or "", tuple(pj.statutory_stems))
                        if ti and tj and (ti == tj or dice_3gram(ti, tj) >= 0.85):
                            punion(i, j)

        groups_uf: dict[int, list[dict]] = defaultdict(list)
        unkeyed: list[dict] = []
        for idx, n in enumerate(notices):
            if profiles[n["fid"]].statutory_stems:
                groups_uf[pfind(idx)].append(n)
            else:
                unkeyed.append(n)
        groups = {f"g{k}": v for k, v in groups_uf.items()}

        # Unkeyed attachment: keeps strict dice >= 0.92 (Pass-8 decision: protects pp_01M91CT051).
        if unkeyed and groups:
            for u in unkeyed:
                u_amt = (
                    parse_money_decimal((u.get("ctr") or {}).get("amt"))
                    or parse_money_decimal(u.get("aw"))
                    or parse_money_decimal(u.get("mp"))
                    or parse_money_decimal(u.get("b"))
                )
                u_orig = str((u.get("amd") or {}).get("orig") or "")
                u_buyer = _norm_buyer_match_key(u)
                u_dt = parse_dt_utc(u.get("pub"))
                u_subj = strip_subject_strict(u.get("t"), buyer=u.get("bn") or "", codes=tuple(profiles[u["fid"]].contract_codes))
                best_st = None
                for gk, g_list in groups.items():
                    gst = set().union(*(profiles[gn["fid"]].statutory_stems for gn in g_list))
                    if any(s in u_orig.upper() for s in gst):
                        best_st = gk
                        break
                if best_st is None and u_amt is not None:
                    hits = []
                    for gk, g_list in groups.items():
                        for gn in g_list:
                            for g_raw in (gn.get("aw"), gn.get("mp"), gn.get("b")):
                                ga = parse_money_decimal(g_raw)
                                if ga is not None and within_rel(u_amt, ga, Decimal("0.05")):
                                    hits.append(gk)
                                    break
                            if gk in hits:
                                break
                    if len(hits) == 1:
                        best_st = hits[0]
                if best_st is None and u_subj:
                    t_hits = []
                    for gk, g_list in groups.items():
                        for gn in g_list:
                            g_buyer = _norm_buyer_match_key(gn)
                            if u_buyer and g_buyer and u_buyer != g_buyer:
                                continue
                            g_dt = parse_dt_utc(gn.get("pub"))
                            if u_dt is not None and g_dt is not None and abs((u_dt - g_dt).total_seconds()) > 30 * 86400:
                                continue
                            g_stems = profiles[gn["fid"]].statutory_stems
                            g_subj = strip_subject_strict(gn.get("t"), buyer=gn.get("bn") or "", codes=tuple(g_stems))
                            if g_subj and dice_3gram(u_subj, g_subj) >= 0.92:
                                t_hits.append(gk)
                                break
                    if len(t_hits) == 1:
                        best_st = t_hits[0]
                if best_st is not None:
                    groups[best_st].append(u)
                else:
                    groups.setdefault(f"__unkeyed_{u['fid']}", []).append(u)
        sub_clusters = list(groups.values())
    else:
        sub_clusters = [notices]

    final_clusters: list[list[dict]] = []
    for sc in sub_clusters:
        if len(sc) <= 1:
            final_clusters.append(sc)
            continue
        if not any(profiles[n["fid"]].batch_codes or profiles[n["fid"]].inline_batch_codes for n in sc):
            final_clusters.append(sc)
            continue
        subjects = {}
        for n in sc:
            p = profiles[n["fid"]]
            all_c = tuple(p.statutory_stems | p.batch_codes | p.inline_batch_codes | p.contract_codes)
            subjects[n["fid"]] = strip_subject_strict(n.get("t"), buyer=n.get("bn") or "", codes=all_c)
        parent = list(range(len(sc)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(x: int, y: int) -> None:
            rx, ry = find(x), find(y)
            if rx != ry:
                parent[rx] = ry

        for i in range(len(sc)):
            si = subjects[sc[i]["fid"]]
            bi = sc[i].get("bn") or ""
            p_i = profiles[sc[i]["fid"]]
            has_b_i = bool(p_i.batch_codes or p_i.inline_batch_codes)
            for j in range(i + 1, len(sc)):
                sj = subjects[sc[j]["fid"]]
                bj = sc[j].get("bn") or ""
                p_j = profiles[sc[j]["fid"]]
                has_b_j = bool(p_j.batch_codes or p_j.inline_batch_codes)
                nt_i, nt_j = sc[i].get("nt") or "", sc[j].get("nt") or ""
                if nt_i in ("amendment", "clarification") or nt_j in ("amendment", "clarification"):
                    rc_i = {x for x in (clean_code_raw(sc[i].get("pc")), clean_code_raw(sc[i].get("nc"))) if x}
                    rc_j = {x for x in (clean_code_raw(sc[j].get("pc")), clean_code_raw(sc[j].get("nc"))) if x}
                    bk_i, bk_j = _norm_buyer_match_key(sc[i]), _norm_buyer_match_key(sc[j])
                    if (rc_i & rc_j) and (not bk_i or not bk_j or bk_i == bk_j):
                        union(i, j)
                        continue
                if not (has_b_i or has_b_j) and p_i.statutory_stems and p_j.statutory_stems and (p_i.statutory_stems & p_j.statutory_stems):
                    union(i, j)
                    continue
                if not si or not sj:
                    continue
                if si == sj:
                    union(i, j)
                elif min(len(si), len(sj)) >= 3 and dice_3gram(si, sj) >= 0.72:
                    union(i, j)
                elif min(len(si), len(sj)) >= 2 and bi and bj and bi == bj and si == sj:
                    union(i, j)
        by_root: dict[int, list[dict]] = defaultdict(list)
        for i, n in enumerate(sc):
            by_root[find(i)].append(n)
        final_clusters.extend(by_root.values())

    if has_intent_batch:
        split_intents: list[list[dict]] = []
        for fc in final_clusters:
            if len(fc) <= 1:
                split_intents.append(fc)
                continue
            int_only = [
                n for n in fc
                if n.get("nt") == "intent"
                and not profiles[n["fid"]].statutory_stems
                and _is_generic_monthly_intent_title(n.get("t") or "")
            ]
            if len(int_only) == len(fc):
                sigs = [(((n.get("lots") or [{}])[0].get("n") or "").strip(), parse_money_decimal(n.get("b"))) for n in fc]
                has_diff = False
                for i in range(len(sigs)):
                    for j in range(i + 1, len(sigs)):
                        if sigs[i][1] is not None and sigs[j][1] is not None and not within_rel(sigs[i][1], sigs[j][1], Decimal("0.05")):
                            has_diff = True
                        elif sigs[i][0] and sigs[j][0] and sigs[i][0] != sigs[j][0]:
                            has_diff = True
                if has_diff:
                    for n in fc:
                        split_intents.append([n])
                    continue
            split_intents.append(fc)
        final_clusters = split_intents

    return final_clusters


def _cluster_scale(notices: list[dict]) -> Decimal | None:
    vals = []
    for n in notices:
        for k in ("aw", "mp", "b"):
            d = parse_money_decimal(n.get(k))
            if d is not None:
                vals.append(d)
                break
    return max(vals) if vals else None


def _phase_batch_side_tokens(title: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    ph = frozenset(str(parse_cn_or_int(m) or m) for m in _LOT_PHASE_RE.findall(title or ""))
    # Lightweight zero-regex batch token scan
    bt_set: set[str] = set()
    t = title or ""
    for i, ch in enumerate(t):
        if ch == "批" and i > 0:
            j = i - 1
            while j >= 0 and (t[j].isdigit() or t[j] in _CN_NUM):
                j -= 1
            tok = t[j + 1 : i]
            if tok:
                bt_set.add(str(parse_cn_or_int(tok) or tok))
    sd = frozenset(s for s in _SIDE_TOKENS if s in t)
    return ph, frozenset(bt_set), sd


def _cluster_winner_names(ns: list[dict]) -> frozenset[str]:
    ws: set[str] = set()
    for x in ns:
        for lot in x.get("lots") or ():
            for br in lot.get("br") or ():
                nm = ((br.get("b") or {}).get("n") or "").strip().lower()
                if nm and br.get("iw") is not False:
                    ws.add(nm)
    return frozenset(ws)


def _cluster_amounts(ns: list[dict], nts: frozenset[str]) -> list[Decimal]:
    out_a = []
    for x in ns:
        if x.get("nt") not in nts:
            continue
        for k in ("aw", "mp", "b"):
            d = parse_money_decimal(x.get(k))
            if d is not None:
                out_a.append(d)
                break
    return out_a


def _residual_tokens(a: str, b: str) -> tuple[str, str]:
    if a == b:
        return ("", "")
    ml = min(len(a), len(b))
    lcp = 0
    while lcp < ml and a[lcp] == b[lcp]:
        lcp += 1
    lcs = 0
    while lcp + lcs < ml and a[len(a) - 1 - lcs] == b[len(b) - 1 - lcs]:
        lcs += 1
    return (_strip_residual_filler(a[lcp : len(a) - lcs]), _strip_residual_filler(b[lcp : len(b) - lcs]))


def bridge_by_investment_approval_code(
    clusters: dict[str, list[dict]],
    *,
    extract_ordinals_fn=None,
    parse_lot_ref_fn=None,
) -> tuple[dict[str, list[dict]], list[dict]]:
    """Bridge split clusters sharing INVESTMENT_APPROVAL_CODE (Mode 1 cross-stage + Mode 2 sibling lots)."""
    by_ac: dict[str, list[str]] = defaultdict(list)
    ac_meta: dict[str, tuple[str, str, frozenset[str], Decimal | None, str, tuple, frozenset[int]]] = {}
    for cid, notices in clusters.items():
        acs: set[str] = set()
        stats: set[str] = set()
        for n in notices:
            p = extract_notice_code_profile(n)
            acs.update(p.approval_codes)
            stats.update(p.statutory_stems)
        if len(acs) != 1:
            continue
        ac = next(iter(acs))
        rep_t = max((n.get("t") or "" for n in notices), key=len)
        sc = specialty_scope(rep_t)
        reg = next((str(n.get("reg") or "")[:4] for n in notices if n.get("reg") and str(n.get("reg")) != "000000"), "")
        subj = strip_subject_strict(rep_t, buyer=next((n.get("bn") or "" for n in notices if n.get("bn")), ""), codes=tuple(acs | stats))
        scale = _cluster_scale(notices)
        pbs = _phase_batch_side_tokens(rep_t)
        c_ords: set[int] = set()
        if extract_ordinals_fn is not None:
            for n in notices:
                os_t = extract_ordinals_fn(n.get("t") or "")
                if os_t:
                    c_ords.update(os_t)
                if parse_lot_ref_fn is not None:
                    n_lots = n.get("lots") or [1]
                    for lot in n.get("lots") or ():
                        lr = parse_lot_ref_fn(lot.get("k"), lot.get("n"), notice_title=n.get("t") or "", total_lots=len(n_lots), code_stems=frozenset(acs | stats))
                        if lr.ordinals:
                            c_ords.update(lr.ordinals)
        ac_meta[cid] = (sc, subj, frozenset(stats), scale, reg, pbs, frozenset(c_ords))
        by_ac[ac].append(cid)

    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        rx, ry = sorted((find(x), find(y)))
        if rx != ry:
            parent[ry] = rx

    merges: list[dict] = []
    for ac, cids in by_ac.items():
        if len(cids) < 2:
            continue
        cids_sorted = sorted(cids)
        for i in range(len(cids_sorted)):
            c1 = cids_sorted[i]
            sc1, sj1, st1, scl1, reg1, (ph1, bt1, sd1), ords1 = ac_meta[c1]
            if len(sj1) < 6:
                continue
            ns1 = clusters[c1]
            has_pt1 = any(x.get("nt") in _PRIMARY_TENDER_NTS for x in ns1)
            has_out1 = any(x.get("nt") in _OUTCOME_NTS for x in ns1)
            w1 = _cluster_winner_names(ns1)
            oa1 = _cluster_amounts(ns1, _OUTCOME_NTS)
            for j in range(i + 1, len(cids_sorted)):
                c2 = cids_sorted[j]
                sc2, sj2, st2, scl2, reg2, (ph2, bt2, sd2), ords2 = ac_meta[c2]
                if len(sj2) < 6 or sc1 != sc2 or (reg1 and reg2 and reg1 != reg2):
                    continue
                is_sibling_lots = sj1 == sj2 and bool(ords1) and bool(ords2) and ords1.isdisjoint(ords2)
                if st1 and st2 and st1.isdisjoint(st2) and not is_sibling_lots:
                    continue
                if (ph1 and ph2 and ph1 != ph2) or (bt1 and bt2 and bt1 != bt2) or (sd1 and sd2 and sd1 != sd2):
                    continue
                share_stat = bool(st1 and st2 and (st1 & st2))
                ns2 = clusters[c2]
                has_pt2 = any(x.get("nt") in _PRIMARY_TENDER_NTS for x in ns2)
                has_out2 = any(x.get("nt") in _OUTCOME_NTS for x in ns2)
                w2 = _cluster_winner_names(ns2)
                oa2 = _cluster_amounts(ns2, _OUTCOME_NTS)
                d = dice_3gram(sj1, sj2)
                if not share_stat:
                    if is_sibling_lots:
                        if scl1 is not None and scl2 is not None and scl1 > ZERO and scl2 > ZERO:
                            if max(scl1, scl2) / min(scl1, scl2) > Decimal("5.0"):
                                continue
                    else:
                        if has_pt1 and has_pt2 and sj1 != sj2:
                            continue
                        if has_out1 and has_out2:
                            if w1 and w2 and w1.isdisjoint(w2):
                                continue
                            if oa1 and oa2 and not within_rel(max(oa1), max(oa2), Decimal("0.05")):
                                continue
                        r1, r2 = _residual_tokens(sj1, sj2)
                        if not (sj1 == sj2 or (d >= 0.93 and r1 == r2)):
                            continue
                        if scl1 is not None and scl2 is not None and scl1 > ZERO and scl2 > ZERO:
                            if max(scl1, scl2) / min(scl1, scl2) > Decimal("1.35"):
                                continue
                else:
                    if d < 0.82:
                        continue
                    if scl1 is not None and scl2 is not None and scl1 > ZERO and scl2 > ZERO:
                        if max(scl1, scl2) / min(scl1, scl2) > Decimal("10"):
                            continue
                if find(c1) != find(c2):
                    union(c1, c2)
                    merges.append({
                        "approval_code": ac, "c1": c1, "c2": c2, "scope": sc1,
                        "dice": round(d, 4), "subj1": sj1[:60], "subj2": sj2[:60],
                    })

    if not merges:
        return clusters, []
    out: dict[str, list[dict]] = defaultdict(list)
    for cid, notices in clusters.items():
        out[find(cid)].extend(notices)
    return dict(out), merges
