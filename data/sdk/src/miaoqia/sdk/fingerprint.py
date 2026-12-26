"""Pure deterministic content fingerprinting, project-code/title normalization, and equivalence guards.

Zero database or subsystem imports: safe for R3/R5 across sdk, evidence, domain-intelligence, and packs.
"""
from __future__ import annotations

from collections import Counter
from hashlib import blake2b, sha256
import re

from . import canon as _canon
from .normalize import STRICT_HTML_TAG_RE

_VOLATILE_UI_LINE_RE = re.compile(
    r"^(?:打印|关闭|返回|收藏|分享|下载|上一篇|下一篇|阅读次数\s*[：:].*|浏览次数\s*[：:].*|来源\s*[：:].*)$"
)
_JUNK_PROJECT_CODES = frozenset({
    "/", "-", "—", "--", "无", "暂无", "空", "不详",
    "见附件", "详见附件", "无编号", "暂无编号", "未编号",
    "null", "none", "n/a", "na",
})
_PROJECT_CODE_CORE_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff]")

_SUBPROJECT_CODE_RE = re.compile(r"(?:^|[-_/])(XM\d{1,6})(?:$|[-_/])")
ALPHANUM_LOT_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Z]{2,8}(?:-[A-Z0-9]{1,8}){1,3}-?(?:SG|TJ|JL|BD|JD|LM|QL|SD|FZ|JA|ZB|GC|ZCB|EPC)[0-9]{1,3}[A-Z]?"
    r"|(?:SG|TJ|JL|BD|JD|LM|QL|SD|ZCB|EPC)-?[0-9]{1,3}[A-Z]?)(?![A-Za-z0-9])"
)
_LOT_SUFFIX_RE = re.compile(
    r"(?:-(?:0?[1-9]|[1-9]\d|(?:SG|TJ|JL|BD|JD|LM|QL|SD|FZ|JA|ZB|GC|ZCB|EPC)0?\d{1,3}[A-Z]?|B0?\d{1,2}|标段\d{1,3})|/(?:0?[1-9]|[1-9]\d)|第?[一二三四五六七八九十\d]{1,3}标[段包]?)$"
)
_BATCH_SERIAL_CODE_RE = re.compile(
    r"^[A-Z]{2,8}(?:20\d{2}|\d{2})(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{2,4}$"
)
_INLINE_BATCH_CODE_PREFIX_RE = re.compile(
    r"^(?:关于)?[\u4e00-\u9fff]{0,10}[a-z]{2,8}(?:20\d{2}|\d{2})(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{2,4}"
)
_INLINE_BATCH_CODE_RE = re.compile(
    r"[a-z]{2,8}(?:20\d{2}|\d{2})(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{2,4}"
)
_GENERIC_SUBJECT_TAIL_RE = re.compile(r"(?:采购项目|招标项目|采购预公告|项目|采购)$")
_SUBJECT_STRIP_RE = re.compile(r"[\s\-—–_·:：()（）【】\[\]/／、,，。]+")


def is_batch_serial_project_code(code_norm: str | None) -> bool:
    """Return True for portal/agency contiguous daily batch serial codes (e.g. QJCSZ20261209012).

    Hyphenated year-sequence-lot codes like JSGGZY-2026-1001-01 are intentionally NOT treated as batch serials.
    """
    if not isinstance(code_norm, str):
        return False
    compact = _WRAP_CHARS_RE.sub("", _canon.to_halfwidth_ascii(code_norm).strip()).upper()
    compact = "".join(compact.split())
    if not compact or "-" in compact or "_" in compact or "/" in compact:
        return False
    return bool(_BATCH_SERIAL_CODE_RE.fullmatch(compact))


_PROCUREMENT_METHOD_STUB_SET = frozenset({
    "询比采购", "询比", "谈判采购", "谈判", "直接采购", "单一来源", "单一来源采购",
    "公开招标", "邀请招标", "竞争性谈判", "竞争性磋商", "询价采购", "询价",
    "比选采购", "公开比选", "网上竞价", "框架协议采购",
})
_GENERIC_REGION_BOILERPLATE_SUBJECT_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{2,8}(?:省|市|自治区))?(?:工程建设项目|政府采购项目|建设工程项目|公共资源交易项目|工程建设|政府采购|建设工程|公共资源交易)$"
)
_LEADING_METHOD_STUB_RE = re.compile(
    r"^(?:询比采购|谈判采购|直接采购|单一来源采购|单一来源|公开招标|邀请招标|竞争性谈判|竞争性磋商|询价采购|比选采购|公开比选|网上竞价|框架协议采购)"
)
_TRAILING_NOTICE_STUB_RE = re.compile(
    r"(?:直接采购事前公告|事前公告|采购变更公告|变更公告|更正公告|终止公告|废标公告|流标公告|结果公告|中标公告|成交公告)(?:第?[0-9一二三四五六七八九十]+(?:号|次|批))?$"
)


def _strip_subject_with_inline_flag(
    title: str | None,
    *,
    buyer: str | None = "",
    code: str | None = "",
) -> tuple[str, bool]:
    """Strip normalized buyer, project code, and inline batch serial prefix; return (subject, inline_stripped)."""
    raw_t = (title or "").strip()
    s = _canon.to_halfwidth_ascii(normalize_core_title(raw_t).strip()).lower()
    s_stripped_stub = _TRAILING_NOTICE_STUB_RE.sub("", _LEADING_METHOD_STUB_RE.sub("", s)).strip()
    if (not s or s in _PROCUREMENT_METHOD_STUB_SET or not s_stripped_stub) and ("【" in raw_t or "[" in raw_t):
        unwrapped = raw_t.replace("【", "").replace("】", "").replace("[", "").replace("]", "")
        s_unw = _canon.to_halfwidth_ascii(normalize_core_title(unwrapped).strip()).lower()
        s_unw = _LEADING_METHOD_STUB_RE.sub("", s_unw)
        if s_unw:
            s = s_unw
    if not s or s in _PROCUREMENT_METHOD_STUB_SET:
        return ("", False)
    s = _TRAILING_NOTICE_STUB_RE.sub("", s)
    if isinstance(buyer, str) and buyer.strip():
        b_comp = _SUBJECT_STRIP_RE.sub("", _canon.to_halfwidth_ascii(buyer)).lower()
        if len(b_comp) >= 4:
            s = s.replace(b_comp, "")
    if isinstance(code, str) and code.strip():
        c_comp = _SUBJECT_STRIP_RE.sub("", _canon.to_halfwidth_ascii(code)).lower()
        if len(c_comp) >= 4:
            s = s.replace(c_comp, "")
    s = _TRAILING_NOTICE_STUB_RE.sub("", s)
    inline_stripped = False
    m = _INLINE_BATCH_CODE_PREFIX_RE.match(s)
    if m and len(s) - m.end() >= 2:
        s = s[m.end():]
        inline_stripped = True
    elif _INLINE_BATCH_CODE_RE.search(s):
        s2 = _INLINE_BATCH_CODE_RE.sub("", s)
        if len(s2) >= 2:
            s = s2
            inline_stripped = True
    trimmed = _GENERIC_SUBJECT_TAIL_RE.sub("", s)
    if len(trimmed) >= 2:
        s = trimmed
    if not s or s in _PROCUREMENT_METHOD_STUB_SET or _GENERIC_REGION_BOILERPLATE_SUBJECT_RE.fullmatch(s):
        return ("", False)
    return (s, inline_stripped)


def strip_subject_title(
    title: str | None,
    *,
    buyer: str | None = "",
    code: str | None = "",
) -> str:
    """Strip normalized buyer and project code from a core title to isolate the procurement subject."""
    return _strip_subject_with_inline_flag(title, buyer=buyer, code=code)[0]


def _incompatible_procurement_categories(cat_a: str | None, cat_b: str | None) -> bool:
    a = (cat_a or "").strip().lower()
    b = (cat_b or "").strip().lower()
    if not a or not b or a == b or "other" in (a, b) or "mixed" in (a, b):
        return False
    return {a, b} in ({"goods", "works"}, {"goods", "service"}, {"it_software", "works"})


def _embedded_title_codes(title: str | None) -> set[str]:
    """Extract ASCII alphanumeric structured tender/lot codes embedded in a title (zero regex)."""
    s = _canon.to_halfwidth_ascii((title or "").strip()).upper()
    if not s:
        return set()
    codes: set[str] = set()
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch.isascii() and (ch.isalnum() or ch in "-_"):
            j = i + 1
            while j < n and s[j].isascii() and (s[j].isalnum() or s[j] in "-_"):
                j += 1
            tok = s[i:j].strip("-_")
            if (
                len(tok) >= 8
                and tok[0].isalpha()
                and tok[-1].isdigit()
                and sum(c.isalpha() for c in tok) >= 2
                and sum(c.isdigit() for c in tok) >= 3
            ):
                codes.add(tok)
            i = j
        else:
            i += 1
    return codes


class ProjectCodeEntropyAndCoherencePolicy:
    """SSOT policy preventing colliding batch serial codes from over-merging unrelated tenders."""

    is_batch_serial_code = staticmethod(is_batch_serial_project_code)
    strip_subject_title = staticmethod(strip_subject_title)

    @staticmethod
    def subject_hash(title: str | None, *, buyer: str | None = "", code: str | None = "") -> str:
        subj = strip_subject_title(title, buyer=buyer, code=code)
        if not subj:
            return ""
        return sha256(subj.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def subjects_coherent(
        title_a: str | None,
        title_b: str | None,
        *,
        buyer_a: str | None = "",
        buyer_b: str | None = "",
        code_a: str | None = "",
        code_b: str | None = "",
        cat_a: str | None = None,
        cat_b: str | None = None,
        min_subject_len: int = 4,
    ) -> bool:
        tc_a = _embedded_title_codes(title_a)
        tc_b = _embedded_title_codes(title_b)
        if tc_a and tc_b and tc_a.isdisjoint(tc_b) and not any(a in b or b in a for a in tc_a for b in tc_b):
            return False
        sa, inline_a = _strip_subject_with_inline_flag(title_a, buyer=buyer_a, code=code_a)
        sb, inline_b = _strip_subject_with_inline_flag(title_b, buyer=buyer_b, code=code_b)
        eff_min_len = 2 if (inline_a or inline_b) else min_subject_len
        if len(sa) < eff_min_len or len(sb) < eff_min_len:
            return True
        if sa in sb or sb in sa:
            return True
        if len(sa) < 3 or len(sb) < 3:
            return len(set(sa) & set(sb)) >= 2
        d = dice_3gram(sa, sb)
        if _incompatible_procurement_categories(cat_a, cat_b) and d < 0.35:
            return False
        return d >= 0.25
_FOOTNOTE_LOT_PREFIX_RE = re.compile(
    r"^(?:(?:注|备注|附注|说明|特别说明|温馨提示|提示|友情提示|注\s*[一二三四五六七八九十\d])\s*[：:、.．,，]|[*※★●▲]\s*(?:注|说明|备注|上述|以上|本表))"
)
_FOOTNOTE_LOT_BODY_RE = re.compile(r"上述.{0,24}预估量|仅供参考|以实际.{0,12}为准")
_JUNK_SECTION_LOT_KEYS = frozenset({
    "主要信息",
    "供货明细",
    "中标信息",
    "成交信息",
    "标的信息",
    "采购标的",
    "基本信息",
    "项目概况",
    "合同信息",
    "附件",
    "其他补充事宜",
    "中标（成交）信息",
    "中标(成交)信息",
})


def is_footnote_or_junk_lot_key(raw: object) -> bool:
    """Return True when a parsed lot_key/heading is a table footnote, section heading, or sentence rather than a real lot."""
    if not isinstance(raw, str):
        return True
    s = re.sub(r"\s+", " ", raw).strip()
    if not s:
        return True
    trimmed_hdr = s.strip("：:()（）[]【】")
    if trimmed_hdr in _JUNK_SECTION_LOT_KEYS:
        return True
    if _FOOTNOTE_LOT_PREFIX_RE.match(s) or _FOOTNOTE_LOT_BODY_RE.search(s):
        return True
    if not any(u in s for u in ("标段", "标包", "采购包", "合同包", "品目包", "子包", "分包", "包件", "标项")):
        if len(s) >= 4 and s[1:2] == "、" and s[0] in "一二三四五六七八九十":
            return True
        if s.endswith(("目录", "清单", "一览表", "汇总表", "明细表")) and len(s) >= 5:
            return True
    if len(s) > 40 and re.search(r"[，,。；;]", s):
        return True
    return False
_COMPOUND_TAIL_SPLIT_RE = re.compile(r"[-—–_]+")
_WRAP_CHARS_RE = re.compile(r"^[《〈「『\[【(\"'\s]+|[》〉」』\]】)\"'\s]+$")
_DASH_UNIFY_RE = re.compile(r"[—–－―‐]+")
_YEAR_DATE_8_RE = re.compile(r"^(?:19|20)\d{6}$")
_CODE_TRAILING_REMARK_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._/-]{5,})\s*[（(][^）)]*(?:编号|任务书|标段|分包|计划|备案|序号|批复)[^）)]*[）)]?$"
)

_CORE_TITLE_BRACKET_RE = re.compile(
    r"【[^】]*】|\[[^\]]*\]"
    r"|[（(]\s*(?:第?\s*[一二三四五六七八九十0-9]+\s*次(?:招标|采购|公告|挂牌|竞争性磋商|竞争性谈判)?|重招|重发|重新招标|重新采购|二次招标|三次招标|公开|公开招标|邀请招标|竞争性磋商|竞争性谈判|单一来源|询价|网上竞价|更正|变更|澄清|补遗|答疑|延期|废标|流标|终止|中标结果|成交结果|结果公示|合同公示|项目编号[：:][^）)]*)\s*[）)]"
)
_CORE_TITLE_STAGE_SUFFIX_RE = re.compile(
    r"(?:的)?"
    r"(?:非政府采购|政府采购)?"
    r"(?:公开|邀请|重新|二次|三次)?"
    r"(?:竞争性磋商|竞争性谈判|单一来源|资格预审|最高投标限价|招标控制价|控制价|限价|拟中标|中标[（(]?成交[）)]?候选人|中标候选人|成交候选人|候选人"
    r"|中标[（(]?成交[）)]?(?:结果)?|中标结果|成交结果|评标结果|定标结果|合同(?:备案|订立|履行|签署|公告)?|采购结果|招标结果|结果|招标|采购|询价|磋商|谈判|更正|变更|澄清|补遗|答疑|延期|废标|流标|终止|中标|成交|验收|采购意向|意向公开)"
    r"(?:结果|备案)?"
    r"(?:公告|公示|通知书|通知|函|信息)?$"
    r"|的$"
)
_PUNCT_SPACE_RE = re.compile(r"[\s\-—–_（）()【】\[\]、，,。.：:;；/／·•\"'“”‘’《》]+")

_LOT_TOKEN_MAP = {
    "一": "1", "Ⅰ": "1", "二": "2", "Ⅱ": "2", "三": "3", "Ⅲ": "3",
    "四": "4", "Ⅳ": "4", "五": "5", "Ⅴ": "5", "六": "6", "Ⅵ": "6",
    "七": "7", "Ⅶ": "7", "八": "8", "Ⅷ": "8", "九": "9", "Ⅸ": "9",
    "十": "10", "Ⅹ": "10",
}
_LOT_SEG_PATTERNS = (
    re.compile(r"第\s*([一二三四五六七八九十0-9]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)"),
    re.compile(r"(?<![总承打包A-Za-z0-9])(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|(?<![总承打])包)\s*([0-9A-Za-z一二三四五六七八九十]+)"),
    re.compile(r"(?:[（(]|(?<=[\u4e00-\u9fff])[-—_])\s*([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:采购包|合同包|品目包|子包|标段?|包(?![装括含退换修服务期]))(?:\s*[）)]|(?=[（(\s]|中标|成交|招标|采购|更正|变更|澄清|废标|终止|流标|结果|候选|公告|公示|$))"),
    re.compile(r"(?<![一二三四五六七八九十0-9A-Za-z总承打_-])([一二三四五六七八九十0-9ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|包(?![装括含退换修服务期]))"),
)
_LOT_PHASE_RE = re.compile(r"(?:第\s*)?([一二三四五六七八九十0-9]+)期(?![限满货刊])")
_LOT_ZONE_RE = re.compile(r"(?:第\s*)?([一二三四五六七八九十0-9]+)\s*片区|片区\s*([一二三四五六七八九十0-9]+)")

_BUYER_SUFFIX_RE = re.compile(r"(?:\s*[（(]?\s*本级\s*[)）]?|\s*(?:采购人|招标人)(?:名称)?)+$")
_BUYER_AMP_NOISE_RE = re.compile(r"&{2,}.*$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}|[\u4e00-\u9fff]+")


def is_junk_project_code(code: str | None) -> bool:
    """Reject meaningless placeholders or <4-char project codes that cause false collapses."""
    if not isinstance(code, str):
        return True
    cleaned = code.strip()
    if not cleaned or cleaned.lower() in _JUNK_PROJECT_CODES:
        return True
    if STRICT_HTML_TAG_RE.search(cleaned):
        return True
    if (cleaned.startswith("<") and cleaned.endswith(">")) or (cleaned.startswith("＜") and cleaned.endswith("＞")):
        return True
    core = _PROJECT_CODE_CORE_RE.sub("", cleaned)
    if len(core) < 4 or len(set(core)) == 1:
        return True
    return False


def _u64_to_i64(val: int) -> int:
    val &= 0xFFFFFFFFFFFFFFFF
    return val - (1 << 64) if val >= (1 << 63) else val


def simhash_bands(simhash_i64: int) -> tuple[int, int, int, int]:
    """Split a 64-bit signed SimHash into four 16-bit unsigned LSH bucket integers."""
    u = simhash_i64 & 0xFFFFFFFFFFFFFFFF
    return (
        u & 0xFFFF,
        (u >> 16) & 0xFFFF,
        (u >> 32) & 0xFFFF,
        (u >> 48) & 0xFFFF,
    )


def simhash_hamming(a: int, b: int) -> int:
    """Compute Hamming distance between two 64-bit SimHash values."""
    return ((a ^ b) & 0xFFFFFFFFFFFFFFFF).bit_count()


def _simhash64_from_tokens(tokens: list[str]) -> int:
    if not tokens:
        return 0
    weights = [0] * 64
    counts = Counter(tokens)
    for tok, freq in counts.items():
        h = int.from_bytes(blake2b(tok.encode("utf-8"), digest_size=8).digest(), "little")
        for bit in range(64):
            if (h >> bit) & 1:
                weights[bit] += freq
            else:
                weights[bit] -= freq
    u = 0
    for bit, w in enumerate(weights):
        if w > 0:
            u |= 1 << bit
    return _u64_to_i64(u)


def _shingle_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for seg in _TOKEN_RE.findall(text):
        if seg.isascii():
            tokens.append(seg.lower())
        else:
            n = len(seg)
            if n <= 3:
                tokens.append(seg)
            else:
                for i in range(n - 2):
                    tokens.append(seg[i : i + 3])
    return tokens


def text_fingerprint(raw_text: str) -> tuple[str, int, tuple[int, int, int, int]]:
    """Compute URL-free (body_sha256, signed int64 body_simhash, (b0,b1,b2,b3)) from normalized text."""
    lines: list[str] = []
    for raw_line in (raw_text or "").splitlines():
        line = " ".join(_canon.to_halfwidth_ascii(raw_line).split())
        if not line or _VOLATILE_UI_LINE_RE.match(line):
            continue
        lines.append(line)
    canonical = "\n".join(lines)
    digest = "sha256:" + sha256(canonical.encode("utf-8")).hexdigest()
    compact = _PUNCT_SPACE_RE.sub("", canonical)
    simhash_i64 = _simhash64_from_tokens(_shingle_tokens(canonical))
    if not compact:
        simhash_i64 = 0
    return digest, simhash_i64, simhash_bands(simhash_i64)


def body_fingerprint_from_document(doc: dict) -> tuple[str, int, tuple[int, int, int, int]]:
    """Compute URL-free content fingerprint solely from NormalizedDocument blocks."""
    chunks: list[str] = []
    for block in doc.get("blocks") or ():
        if not isinstance(block, dict):
            continue
        kind = block.get("kind")
        if kind == "table":
            for row in block.get("rows") or ():
                if not isinstance(row, list):
                    continue
                row_cells = [
                    " ".join(str(cell.get("text") or "").split())
                    for cell in row
                    if isinstance(cell, dict) and str(cell.get("text") or "").strip()
                ]
                if row_cells:
                    chunks.append(" | ".join(row_cells))
        else:
            txt = block.get("text")
            if isinstance(txt, str) and txt.strip():
                chunks.append(txt)
    return text_fingerprint("\n".join(chunks))


def body_fingerprint_from_notice(fact: dict) -> tuple[str, int, tuple[int, int, int, int]]:
    """Compute deterministic URL-free content fingerprint directly from a Notice fact dict."""
    parts: list[str] = []

    def add(v: object) -> None:
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())

    def add_money(m: object) -> None:
        if isinstance(m, dict) and m.get("value") is not None:
            parts.append(f"{m.get('currency') or 'CNY'}:{m.get('value')}")

    add(fact.get("notice_type"))
    add((fact.get("title") or {}).get("value") if isinstance(fact.get("title"), dict) else None)
    add((fact.get("project_code") or {}).get("value") if isinstance(fact.get("project_code"), dict) else None)
    add((fact.get("notice_code") or {}).get("value") if isinstance(fact.get("notice_code"), dict) else None)
    buyer = fact.get("buyer")
    if isinstance(buyer, dict):
        add(normalize_buyer_equiv_name(buyer.get("name_raw")) or buyer.get("name_raw"))
        add(buyer.get("uscc"))
    add_money(fact.get("budget"))
    add_money(fact.get("max_price"))
    add_money(fact.get("award_amount"))

    amd = fact.get("amendment")
    if isinstance(amd, dict):
        if isinstance(amd.get("summary"), dict):
            add(amd["summary"].get("value"))
        if isinstance(amd.get("original_reference"), dict):
            add(amd["original_reference"].get("value"))

    ctr = fact.get("contract")
    if isinstance(ctr, dict):
        add_money(ctr.get("amount"))
        sup = ctr.get("supplier")
        if isinstance(sup, dict):
            add(normalize_buyer_equiv_name(sup.get("name_raw")) or sup.get("name_raw"))

    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        add((lot.get("name") or {}).get("value") if isinstance(lot.get("name"), dict) else None)
        add_money(lot.get("budget"))
        add_money(lot.get("max_price"))
        cond = lot.get("conditions")
        if isinstance(cond, dict) and isinstance(cond.get("scope"), dict):
            add(cond["scope"].get("value"))
        for item in lot.get("items") or ():
            if isinstance(item, dict):
                add((item.get("name") or {}).get("value") if isinstance(item.get("name"), dict) else None)
                add((item.get("spec") or {}).get("value") if isinstance(item.get("spec"), dict) else None)
                add((item.get("brand_required") or {}).get("value") if isinstance(item.get("brand_required"), dict) else None)
        for br in lot.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            add(br.get("stage"))
            bidder = br.get("bidder")
            if isinstance(bidder, dict):
                add(normalize_buyer_equiv_name(bidder.get("name_raw")) or bidder.get("name_raw"))
            add_money(br.get("price"))

    return text_fingerprint("\n".join(parts))


def dice_3gram(a: str, b: str) -> float:
    """Sørensen-Dice coefficient over character 3-gram multisets (2-gram fallback for short strings)."""
    sa = _PUNCT_SPACE_RE.sub("", _canon.to_halfwidth_ascii(a or "").lower())
    sb = _PUNCT_SPACE_RE.sub("", _canon.to_halfwidth_ascii(b or "").lower())
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    k = 3 if min(len(sa), len(sb)) >= 3 else 2
    if min(len(sa), len(sb)) < k:
        return 0.0
    ca = Counter(sa[i : i + k] for i in range(len(sa) - k + 1))
    cb = Counter(sb[i : i + k] for i in range(len(sb) - k + 1))
    overlap = sum((ca & cb).values())
    total = sum(ca.values()) + sum(cb.values())
    return (2.0 * overlap / total) if total else 0.0


def classify_project_scope(title: str | None) -> str:
    """Partition ancillary procurement (supervision, design, audit, agency, testing) from main works/goods."""
    return _canon.classify_project_scope_from_title(title)


def _ends_with_year_or_date_token(stem: str) -> bool:
    """Return True when stem ends with YYYY, YYYYMM, YYMMDD, or YYYYMMDD (avoiding project serial stripping)."""
    idx = len(stem)
    while idx > 0 and stem[idx - 1].isascii() and stem[idx - 1].isdigit():
        idx -= 1
    tail = stem[idx:]
    n = len(tail)
    if n == 4:
        return 1990 <= int(tail) <= 2099
    if n == 6:
        yyyy, mm = int(tail[:4]), int(tail[4:6])
        if 1990 <= yyyy <= 2099 and 1 <= mm <= 12:
            return True
        yy, mm2, dd2 = int(tail[:2]), int(tail[2:4]), int(tail[4:6])
        return 15 <= yy <= 39 and 1 <= mm2 <= 12 and 1 <= dd2 <= 31
    if n == 8:
        yyyy, mm, dd = int(tail[:4]), int(tail[4:6]), int(tail[6:8])
        return 1990 <= yyyy <= 2099 and 1 <= mm <= 12 and 1 <= dd <= 31
    return False


def is_ndrc_approval_code(raw: str | None) -> bool:
    """Return True if raw matches the 24-digit NDRC investment approval code format XXXX-XXXXXX-XX-XX-XXXXXX."""
    if not isinstance(raw, str):
        return False
    s = _canon.to_halfwidth_ascii(raw).strip()
    s = _DASH_UNIFY_RE.sub("-", s)
    parts = s.split("-")
    if len(parts) != 5:
        return False
    if [len(p) for p in parts] != [4, 6, 2, 2, 6]:
        return False
    if not all(p.isascii() and p.isdigit() for p in parts):
        return False
    head, adm = parts[0], parts[1]
    prov = int(adm[:2])
    if not (11 <= prov <= 65):
        return False
    yyyy = int(head)
    if 2010 <= yyyy <= 2039:
        return True
    yy, mm = int(head[:2]), int(head[2:])
    return 10 <= yy <= 39 and 1 <= mm <= 12


def normalize_project_code(raw: str | None) -> tuple[str | None, str | None, str | None, bool]:
    """Return (code_norm, code_base_norm, subproject_token, is_high_entropy)."""
    if not isinstance(raw, str):
        return None, None, None, False
    work = _WRAP_CHARS_RE.sub("", _canon.to_halfwidth_ascii(raw).strip())
    work = _DASH_UNIFY_RE.sub("-", work)
    if m_remark := _CODE_TRAILING_REMARK_RE.match(work):
        work = m_remark.group(1).strip()
    work = "".join(work.split()).upper()
    if is_junk_project_code(work):
        return None, None, None, False
    code_norm = work
    subproject_token: str | None = None
    if sub_m := _SUBPROJECT_CODE_RE.search(code_norm):
        subproject_token = sub_m.group(1)
        code_base_norm = code_norm  # Preserve XM007 vs XM008 strictly!
    else:
        stripped = code_norm
        if lot_m := _LOT_SUFFIX_RE.search(code_norm):
            suffix = lot_m.group(0)
            candidate_stem = code_norm[: lot_m.start()]
            if not (suffix[0] in ("-", "/") and suffix[1:].isdigit() and _ends_with_year_or_date_token(candidate_stem)):
                stripped = candidate_stem
        stripped_alnum = _PROJECT_CODE_CORE_RE.sub("", stripped)
        if stripped and stripped != code_norm and len(stripped_alnum) >= 8:
            code_base_norm = stripped
        else:
            code_base_norm = code_norm
    alnum = re.sub(r"[^A-Za-z0-9]", "", code_norm)
    has_alpha = any(ch.isalpha() for ch in alnum)
    has_digit = any(ch.isdigit() for ch in alnum)
    is_high_entropy = (
        len(alnum) >= 8
        and ((has_alpha and has_digit) or len(alnum) >= 12)
        and not _YEAR_DATE_8_RE.fullmatch(alnum)
        and len(set(alnum)) >= 3
        and not is_batch_serial_project_code(code_norm)
    )
    return code_norm, code_base_norm, subproject_token, is_high_entropy


def _normalize_lot_num(raw: str) -> str:
    s = raw.strip().upper()
    if s in _LOT_TOKEN_MAP:
        return _LOT_TOKEN_MAP[s]
    if s.isdigit():
        return str(int(s))
    if len(s) >= 2 and s[0] == "十":
        return "1" + (_LOT_TOKEN_MAP.get(s[1:], s[1:]) if len(s) == 2 else s[1:])
    if len(s) == 2 and s[1] == "十" and s[0] in _LOT_TOKEN_MAP:
        return _LOT_TOKEN_MAP[s[0]] + "0"
    return s


_EXPLICIT_LOT_SUFFIX_AFTER_CODE_RE = re.compile(r"^\s*(?:标段|标包|包件|分包|标项)")


def extract_explicit_lot_key(title: str | None, code_norm: str | None = None, lot_name: str | None = None) -> str | None:
    """Extract an unambiguous single-lot segment/code key without falling back to XM project codes."""
    texts = [s for s in (title, lot_name) if isinstance(s, str) and s.strip()]
    seg_hits: set[str] = set()
    for text in texts:
        for pat in _LOT_SEG_PATTERNS:
            for match in pat.finditer(text):
                seg_hits.add(f"seg:{_normalize_lot_num(match.group(1))}")
    if len(seg_hits) == 1:
        return next(iter(seg_hits))

    code_upper = _canon.to_halfwidth_ascii(code_norm).upper() if code_norm else ""
    alnum_hits: set[str] = set()
    for text in texts:
        t = _canon.to_halfwidth_ascii(text).upper()
        for m in ALPHANUM_LOT_CODE_RE.finditer(t):
            has_lot_suffix = bool(_EXPLICIT_LOT_SUFFIX_AFTER_CODE_RE.match(t[m.end():]))
            if code_upper and m.group(1) == code_upper and not has_lot_suffix:
                continue
            alnum_hits.add(m.group(1))
    if len(alnum_hits) == 1:
        return f"code:{next(iter(alnum_hits))}"
    return None


def extract_subproject_or_lot_token(code_norm: str | None, title: str | None) -> str | None:
    """Extract subproject token (XM007) or unambiguous lot/phase discriminator to prevent cross-lot over-merging."""
    if code_norm and (sub_m := _SUBPROJECT_CODE_RE.search(code_norm)):
        return sub_m.group(1)
    t = _canon.to_halfwidth_ascii(title or "").upper()
    if t and (sub_m := _SUBPROJECT_CODE_RE.search(t)):
        return sub_m.group(1)
    if t:
        code_upper = _canon.to_halfwidth_ascii(code_norm).upper() if code_norm else ""
        alnum_hits = {
            m.group(1)
            for m in ALPHANUM_LOT_CODE_RE.finditer(t)
            if not (code_upper and m.group(1) == code_upper)
            or _EXPLICIT_LOT_SUFFIX_AFTER_CODE_RE.match(t[m.end():])
        }
        if len(alnum_hits) == 1:
            return f"code:{next(iter(alnum_hits))}"
    seg_hits: set[str] = set()
    for pat in _LOT_SEG_PATTERNS:
        for match in pat.finditer(title or ""):
            seg_hits.add(f"seg:{_normalize_lot_num(match.group(1))}")
    if len(seg_hits) == 1:
        return next(iter(seg_hits))
    phase_hits = {f"phase:{_normalize_lot_num(match.group(1))}" for match in _LOT_PHASE_RE.finditer(title or "")}
    if len(phase_hits) == 1:
        return next(iter(phase_hits))
    zone_hits = {
        f"zone:{_normalize_lot_num(match.group(1) or match.group(2))}"
        for match in _LOT_ZONE_RE.finditer(title or "")
    }
    if len(zone_hits) == 1:
        return next(iter(zone_hits))
    return None


_JUNK_CORE_TITLE_SET = frozenset({
    "项目概况",
    "项目概况与询价范围",
    "项目概况与招标范围",
    "项目概况与采购范围",
    "项目基本情况",
    "基本情况",
    "采购需求",
    "采购项目需求",
    "招标条件",
    "招标范围",
    "采购范围",
    "询价范围",
    "项目简介",
    "公告内容",
    "公告正文",
    "正文",
    "招标公告",
    "采购公告",
    "中标公告",
    "成交公告",
    "结果公告",
    "中标结果公告",
    "成交结果公告",
    "中标候选人公示",
    "变更公告",
    "更正公告",
    "澄清公告",
    "流标公告",
    "废标公告",
    "终止公告",
    "合同公告",
    "验收公告",
    "资格要求",
    "供应商资格",
    "投标人资格",
    "申请人的资格要求",
    "采购人信息",
    "招标人信息",
    "联系方式",
    "项目联系方式",
    "其他补充事宜",
    "评标结果",
    "中标信息",
    "成交信息",
})
_JUNK_CORE_SECTION_PREFIX_RE = re.compile(
    r"^(?:第?[一二三四五六七八九十0-9]{1,3}|[(（][一二三四五六七八九十0-9]{1,3}[)）])[、.．\s]*"
    r"(?:项目概况|项目基本情况|基本情况|采购需求|采购项目需求|询价范围|招标范围|采购范围|招标条件|项目简介|公告内容|供应商资格|投标人资格|申请人的资格要求|采购人信息|招标人信息|联系方式|项目联系方式|附件|其他补充事宜|凡对本次采购提出询问|评标结果|中标信息|成交信息)"
)
_JUNK_CORE_NORM_PREFIX_RE = re.compile(
    r"^[一二三四五六七八九十0-9]{1,3}"
    r"(?:项目概况|项目基本情况|基本情况|采购需求|采购项目需求|询价范围|招标范围|采购范围|招标条件|项目简介|公告内容|资格要求|联系方式|其他补充事宜)"
)
_JUNK_CORE_TEMPLATE_TITLE_RE = re.compile(
    r"^(?:公开招标|邀请招标|询比采购?|询价采购?|竞争性磋商|竞争性谈判|单一来源采购?|网上竞价|框架协议采购?)?"
    r"(?:政府|非政府)?(?:采购|招标)?(?:变更|更正|澄清|补遗|答疑|延期|结果|中标|成交|候选人|废标|流标|终止)+"
    r"(?:公告|公示|通知书?)(?:第?[一二三四五六七八九十0-9]+(?:号|次|批))?$"
)


def is_junk_core_title(title: str | None) -> bool:
    """Return True when title is a boilerplate section heading or bare stage label unsuitable for matching."""
    if not isinstance(title, str):
        return True
    raw = _canon.to_halfwidth_ascii(title).strip()
    if not raw:
        return True
    if _JUNK_CORE_SECTION_PREFIX_RE.match(raw):
        return True
    compact_raw = _PUNCT_SPACE_RE.sub("", raw).lower()
    if (
        not compact_raw
        or compact_raw in _JUNK_CORE_TITLE_SET
        or _JUNK_CORE_NORM_PREFIX_RE.match(compact_raw)
        or _JUNK_CORE_TEMPLATE_TITLE_RE.match(compact_raw)
    ):
        return True
    return False


def normalize_core_title(title: str | None) -> str:
    """Normalize title stem by stripping portal tags, repeat markers, and procurement stage suffixes."""
    if is_junk_core_title(title):
        return ""
    s = _canon.to_halfwidth_ascii((title or "").strip())
    s = _CORE_TITLE_BRACKET_RE.sub("", s).strip()
    s = s.removeprefix("关于").strip()
    for sep_m in reversed(list(_COMPOUND_TAIL_SPLIT_RE.finditer(s))):
        head = s[: sep_m.start()].strip()
        tail = s[sep_m.end() :].strip()
        tail_compact = _PUNCT_SPACE_RE.sub("", tail).lower()
        if len(tail_compact) < 4 or not head:
            continue
        head_no_stage = _CORE_TITLE_STAGE_SUFFIX_RE.sub("", head).strip()
        if head_no_stage == head:
            continue
        tok_tail = extract_subproject_or_lot_token(None, tail)
        tok_head = extract_subproject_or_lot_token(None, head_no_stage)
        if tok_tail is not None and tok_tail != tok_head:
            continue
        head_compact = _PUNCT_SPACE_RE.sub("", head_no_stage).lower()
        if len(head_compact) >= len(tail_compact) and head_compact.startswith(tail_compact):
            s = head_no_stage
            break
    for _ in range(3):
        nxt = _CORE_TITLE_STAGE_SUFFIX_RE.sub("", s).strip()
        if not nxt or nxt == s:
            break
        s = nxt
    if is_junk_core_title(s):
        return ""
    core = _PUNCT_SPACE_RE.sub("", s).lower()
    if core in _JUNK_CORE_TITLE_SET or _JUNK_CORE_NORM_PREFIX_RE.match(core):
        return ""
    return core


def normalize_buyer_equiv_name(raw: str | None) -> str | None:
    """Canonicalize buyer name for USCC bridging and equivalence keys."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    work = _canon.to_halfwidth_ascii(raw.strip())
    work = _BUYER_AMP_NOISE_RE.sub("", work).strip()
    cleaned = _canon.clean_org_name(work)
    if not cleaned:
        if _canon.is_junk_org(work):
            return None
        cleaned = " ".join(work.split())
    cleaned = _BUYER_SUFFIX_RE.sub("", cleaned).strip()
    cleaned = _canon.strip_cjk_inner_spaces(" ".join(_canon.to_halfwidth_ascii(cleaned).split()))
    if not cleaned or _canon.is_junk_org(cleaned):
        return None
    return cleaned


def region_compatible(r1: str | None, r2: str | None, *, allow_central_cross_province: bool = False) -> bool:
    """Return True if two region codes lie on the same administrative branch or involve national wildcard 000000."""
    c1 = (r1 or "").strip()
    c2 = (r2 or "").strip()
    if not c1 or not c2 or c1 == "000000" or c2 == "000000":
        return True
    if c1 == c2:
        return True
    if c1 == "100000" or c2 == "100000":
        return allow_central_cross_province
    return _canon.region_matches(c1, c2) or _canon.region_matches(c2, c1)


__all__ = [
    "body_fingerprint_from_document",
    "body_fingerprint_from_notice",
    "classify_project_scope",
    "dice_3gram",
    "extract_explicit_lot_key",
    "extract_subproject_or_lot_token",
    "is_junk_core_title",
    "is_junk_project_code",
    "normalize_buyer_equiv_name",
    "normalize_core_title",
    "normalize_project_code",
    "region_compatible",
    "simhash_bands",
    "simhash_hamming",
    "text_fingerprint",
]
