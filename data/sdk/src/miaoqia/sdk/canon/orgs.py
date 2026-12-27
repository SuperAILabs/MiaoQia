"""Canonical organization cleaning, match-key normalization, consortium splitting, and aliases."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import re

from .bundle import load_bundle

MAX_ORG_NAME_BYTES = 1024
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]{0,200})?/?>")
_USCC_KEY_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_GB32100_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
_GB32100_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
# GB 32100-2015 Table 1 valid registration authority + entity type 2-char prefixes (rejects '99'/'62'/'00' bank accounts).
_GB32100_AUTHORITY_PREFIXES = frozenset({
    "11", "12", "13", "19",
    "21", "29",
    "31", "32", "33", "34", "35", "39",
    "41", "49",
    "51", "52", "53", "54", "55", "59",
    "61", "62", "69",
    "71", "72", "79",
    "81", "89",
    "91", "92", "93",
    "A1", "A9",
    "G1",
    "J1",
    "N1", "N2", "N3", "N9",
    "Y1",
})
_GB2260_PROVINCES = frozenset({
    "00", "10",
    "11", "12", "13", "14", "15",
    "21", "22", "23",
    "31", "32", "33", "34", "35", "36", "37",
    "41", "42", "43", "44", "45", "46",
    "50", "51", "52", "53", "54",
    "61", "62", "63", "64", "65",
    "71", "81", "82",
})


def is_valid_gb32100_checksum(code: str | None) -> bool:
    """Verify the 18th character check digit per GB 32100-2015 MOD-31 weighted sum."""
    if not isinstance(code, str):
        return False
    u = code.strip().upper()
    if len(u) != 18 or not _USCC_KEY_RE.fullmatch(u):
        return False
    total = sum(_GB32100_ALPHABET.index(u[i]) * _GB32100_WEIGHTS[i] for i in range(17))
    expected = _GB32100_ALPHABET[(31 - (total % 31)) % 31]
    return u[17] == expected


def is_plausible_uscc(code: str | None, *, require_checksum: bool = False) -> bool:
    """Validate 18-char USCC structure, GB 32100 registration authority prefix, and GB/T 2260 province digits.

    Rejects 18-digit bank account numbers (e.g. '990204012101002010' or '622202...' with invalid province '22'/'02').
    When `require_checksum=True` (unlabeled table cells), also enforces strict GB 32100-2015 MOD-31 check digit
    and rejects all-digit bank card numbers starting with '62'.
    """
    if not isinstance(code, str):
        return False
    u = code.strip().upper()
    if len(u) != 18 or not _USCC_KEY_RE.fullmatch(u):
        return False
    if u[:2] not in _GB32100_AUTHORITY_PREFIXES:
        return False
    if u[2:4] not in _GB2260_PROVINCES:
        return False
    if u[:2] == "62" and u.isdigit():
        return False
    if require_checksum and not is_valid_gb32100_checksum(u):
        return False
    return True


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def to_halfwidth_ascii(text: str) -> str:
    """Convert fullwidth ASCII variants (FF01..FF5E) and ideographic spaces (3000) to ASCII."""
    if not isinstance(text, str) or not text:
        return ""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def strip_cjk_inner_spaces(text: str) -> str:
    """Collapse ASCII/ideographic spaces, remove spaces between CJK runes and around parentheses."""
    if not text:
        return ""
    s = " ".join(to_halfwidth_ascii(text).split())
    runes = list(s)
    out: list[str] = []
    n = len(runes)
    for i, ch in enumerate(runes):
        if ch == " ":
            prev_ch = out[-1] if out else ""
            next_ch = runes[i + 1] if i + 1 < n else ""
            if (
                (_is_cjk(prev_ch) and _is_cjk(next_ch))
                or (_is_cjk(prev_ch) and next_ch in ("(", ")"))
                or (prev_ch in ("(", ")") and _is_cjk(next_ch))
                or prev_ch == "("
                or next_ch == ")"
            ):
                continue
        out.append(ch)
    return "".join(out).strip()


@dataclass(frozen=True)
class _CompiledOrgs:
    junk_headers: frozenset[str]
    non_org_legal_suffixes: frozenset[str]
    eseal_re: re.Pattern[str]
    glued_meta_tail_re: re.Pattern[str]
    glued_unspaced_meta_tail_re: re.Pattern[str]
    glued_unspaced_phone_tail_re: re.Pattern[str]
    glued_clause_re: re.Pattern[str]
    glued_phone_re: re.Pattern[str]
    facility_station_junk_re: re.Pattern[str]
    facility_station_allow_re: re.Pattern[str]
    entity_anchor_re: re.Pattern[str]
    invalid_re: re.Pattern[str]
    real_org_suffix_re: re.Pattern[str]
    field_label_suffix_re: re.Pattern[str]
    person_contact_re: re.Pattern[str]
    clause_re: re.Pattern[str]
    prose_re: re.Pattern[str]
    entity_end_re: re.Pattern[str]
    winner_split_re: re.Pattern[str]
    winner_prefix_re: re.Pattern[str]
    role_prefix_strip_re: re.Pattern[str]
    outer_contract_role_re: re.Pattern[str]
    suffix_anchored_kv_re: re.Pattern[str]
    colon_rate_tail_re: re.Pattern[str]
    score_tail_re: re.Pattern[str]
    joint_prose_guard_re: re.Pattern[str]
    dirty_circled_or_kv_re: re.Pattern[str]
    hospital_dual_plaque_re: re.Pattern[str]
    hospital_campus_end_re: re.Pattern[str]
    consortium_tail_glue_re: re.Pattern[str]
    credit_suffix_re: re.Pattern[str]
    glued_bracket_note_tail_re: re.Pattern[str]
    glued_price_score_tail_re: re.Pattern[str]
    seal_suffix_re: re.Pattern[str]
    bare_uscc_suffix_re: re.Pattern[str]
    inline_cjk_bracket_re: re.Pattern[str]
    role_suffix_re: re.Pattern[str]
    empty_paren_suffix_re: re.Pattern[str]
    no_consortium_suffix_re: re.Pattern[str]
    bid_for_project_suffix_re: re.Pattern[str]
    org_punct_split_re: re.Pattern[str]
    org_suffix_split_re: re.Pattern[str]
    org_dash_split_re: re.Pattern[str]
    dash_split_entity_end_re: re.Pattern[str]
    public_institution_end_re: re.Pattern[str]
    corp_entity_end_re: re.Pattern[str]
    bare_generic_suffixes: frozenset[str]
    alias_groups_by_key: dict[str, tuple[str, ...]]
    umbrella_query_by_key: dict[str, tuple[tuple[str, ...], tuple[str, ...]]]
    write_alias_map: dict[str, str]
    write_prefix_rules: tuple[tuple[str, tuple[str, ...]], ...]
    region_exact_names: frozenset[str]
    region_prefixes: tuple[str, ...]
    region_branch_tokens: tuple[str, ...]
    he_region_prefixes: tuple[str, ...]
    country_brand_origins: frozenset[str]
    bad_org_prefixes: tuple[str, ...]
    ascii_org_suffix_tokens: frozenset[str]


_CACHE: _CompiledOrgs | None = None
_BARE_GEO_ZONE_END_RE = re.compile(
    r"(?:湖|山|河|江|海|湾|岛|港|镇|区|县|市|洲|城|园|谷|岭|坡|坝|桥|路|街|道|片区|新区|开发区|高新区|经开区|示范区|合作区|自贸区|度假区|风景名胜区|风景区|旅游区)$"
)
_ADMIN_STEM_STRIP_RE = re.compile(
    r"(?:蒙古自治县|自治县|自治州|自治旗|自治区|地区|特别行政区|林区|矿区|特区|新区|省|市|县|区|盟|旗)$"
)
_BARE_BRANCH_END_RE = re.compile(
    r"(?:中心支公司|支公司|分公司|营业部|办事处|中心支行|分行|支行|营销部|经营部|分中心|营业厅)$"
)
_BARE_BRANCH_ORDINAL_RE = re.compile(r"^(?:\d+团|第?[一二三四五六七八九十0-9]+)$")
_BARE_BRANCH_ADMIN_TAIL_RE = re.compile(
    r"^(?:[一-龥]?(?:自治州|自治区|自治县|特别行政区|地区|省|市|区|县)|直属|本部|本级|路桥|政采)$"
)
_CONJ_BRANCH_TAIL_RE = re.compile(
    r"(?:中心支公司|支公司|分公司|营业部|办事处|中心支行|分行|支行|营销部|经营部|分中心|分院|分校|管理处|营业厅)(?:[（(][^（()）]{1,24}[）)])?$"
)
_CORP_ANCHOR_RE = re.compile(
    r"(?:公司|集团|银行|医院|大学|学院|研究院|设计院|研究所|事务所|中心|局|厂|院|所|校|政府|合作社)"
)
_VALID_SHORT_PUBLIC_ORG_END_RE = re.compile(
    r"(?:[一二三四五六七八九十\d]+中|附中|附小|实小|职高|技校|幼|党校|体校|卫校|农校|商校|军区|战区|武警|海关|边检|海事|消防|公安|法院|检察院|纪委|监委|人大|政协|党委|市委|区委|县委|省委|团委|妇联|残联|科协|文联|侨联|工商联|总工会|红十字|社保|医保|公积金)$"
)
_UNCLOSED_META_PAREN_RE = re.compile(r"[（(]\s*$")
_RANK_GLUED_CJK_RE = re.compile(r"^\d{1,2}[\u4e00-\u9fff]")
_DIGIT_PREFIX_ORG_ALLOW_RE = re.compile(r"^(?:3M|360|21世纪|58同城|301医院|701研究所|3501工厂)")
_LEGAL_ENTITY_SUFFIX_RE = re.compile(
    r"(?:公司|集团|企业|合伙|分公司|支行|分行|营业部|管理处|运营中心|研究院|设计院|研究所|医院|大学|学院|学校|银行|事务所|局|委员会|人民政府|政府|合作社)(?:[（(][^（()）]{1,24}[）)])?$"
)


def _compiled() -> _CompiledOrgs:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    bundle = load_bundle()
    cfg = bundle["orgs"]
    pats = cfg["patterns"]
    reg_cfg = bundle.get("regions") or {}
    amb_counties = reg_cfg.get("ambiguous_counties") or {}
    macro_regs = reg_cfg.get("macro_regions") or {}
    reg_exact = {
        *(str(k) for k in (reg_cfg.get("provinces") or {})),
        *(str(k) for k in (reg_cfg.get("cities") or {})),
        *(str(k) for k in (reg_cfg.get("counties") or {})),
        *(str(k) for k in amb_counties),
    }
    reg_branch_set = set(reg_exact) | {str(k) for k in macro_regs if len(str(k)) >= 2}
    for name in list(reg_exact):
        stem = _ADMIN_STEM_STRIP_RE.sub("", name)
        if len(stem) >= 2:
            reg_branch_set.add(stem)
    reg_branch_tokens = tuple(sorted((t for t in reg_branch_set if len(t) >= 2), key=len, reverse=True))
    he_prefixes = tuple(sorted((t for t in reg_branch_set if t.startswith("和") and len(t) >= 2), key=len, reverse=True))
    reg_prefs = tuple(
        sorted(
            {
                *(str(k) for k in (reg_cfg.get("provinces") or {}) if len(str(k)) >= 2),
                *(str(k) for k in (reg_cfg.get("cities") or {}) if len(str(k)) >= 2),
            },
            key=len,
            reverse=True,
        )
    )

    def _c(key: str) -> re.Pattern[str]:
        return re.compile(pats[key])

    alias_groups: dict[str, tuple[str, ...]] = {}
    for entry in cfg.get("canonical_org_aliases") or ():
        canonical = entry["canonical"]
        aliases = [canonical]
        for a in entry["aliases"]:
            if a not in aliases:
                aliases.append(a)
        group = tuple(aliases)
        for a in group:
            k = strip_cjk_inner_spaces(a).lower()
            if k:
                alias_groups[k] = group

    write_aliases: dict[str, str] = {}
    for entry in cfg.get("canonical_write_aliases") or ():
        canonical = strip_cjk_inner_spaces(entry["canonical"])
        if not canonical:
            continue
        for a in entry.get("aliases") or ():
            k = strip_cjk_inner_spaces(a).lower()
            if k:
                write_aliases[k] = canonical

    prefix_rules: list[tuple[str, tuple[str, ...]]] = []
    for entry in cfg.get("canonical_write_prefix_aliases") or ():
        cpref = strip_cjk_inner_spaces(entry["canonical_prefix"])
        aps = tuple(
            ap for ap in (strip_cjk_inner_spaces(a) for a in (entry.get("alias_prefixes") or ()))
            if ap and ap != cpref
        )
        if cpref and aps:
            prefix_rules.append((cpref, aps))

    umbrella_query: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for entry in cfg.get("umbrella_org_query_aliases") or ():
        exp_list: list[str] = []
        for e in entry.get("expands_to") or ():
            s = strip_cjk_inner_spaces(str(e))
            if s and s not in exp_list:
                exp_list.append(s)
        exc_list: list[str] = []
        for ex in entry.get("excludes") or ():
            s = strip_cjk_inner_spaces(str(ex))
            if s and s not in exc_list:
                exc_list.append(s)
        exp_t, exc_t = tuple(exp_list), tuple(exc_list)
        for trig in entry.get("triggers") or ():
            tk = strip_cjk_inner_spaces(str(trig)).lower()
            if tk and exp_t:
                umbrella_query[tk] = (exp_t, exc_t)

    _CACHE = _CompiledOrgs(
        junk_headers=frozenset(cfg["junk_headers"]),
        non_org_legal_suffixes=frozenset(cfg["non_org_legal_form_suffixes"]),
        eseal_re=_c("eseal_placeholder_pattern"),
        glued_meta_tail_re=_c("glued_meta_tail_pattern"),
        glued_unspaced_meta_tail_re=_c("glued_unspaced_meta_tail_pattern"),
        glued_unspaced_phone_tail_re=_c("glued_unspaced_phone_tail_pattern"),
        glued_clause_re=_c("glued_clause_pattern"),
        glued_phone_re=_c("glued_phone_pattern"),
        facility_station_junk_re=_c("facility_station_junk_pattern"),
        facility_station_allow_re=_c("facility_station_allow_pattern"),
        entity_anchor_re=_c("entity_anchor_pattern"),
        invalid_re=_c("invalid_pattern"),
        real_org_suffix_re=_c("real_org_suffix_pattern"),
        field_label_suffix_re=_c("field_label_suffix_pattern"),
        person_contact_re=_c("person_contact_pattern"),
        clause_re=_c("clause_pattern"),
        prose_re=_c("prose_pattern"),
        entity_end_re=_c("entity_end_pattern"),
        winner_split_re=_c("winner_split_pattern"),
        winner_prefix_re=_c("winner_prefix_pattern"),
        role_prefix_strip_re=_c("role_prefix_strip_pattern"),
        outer_contract_role_re=_c("outer_contract_role_pattern"),
        suffix_anchored_kv_re=_c("suffix_anchored_kv_pattern"),
        colon_rate_tail_re=_c("colon_rate_tail_pattern"),
        score_tail_re=_c("score_tail_pattern"),
        joint_prose_guard_re=_c("joint_prose_guard_pattern"),
        dirty_circled_or_kv_re=_c("dirty_circled_or_kv_pattern"),
        hospital_dual_plaque_re=_c("hospital_dual_plaque_pattern"),
        hospital_campus_end_re=_c("hospital_campus_end_pattern"),
        consortium_tail_glue_re=_c("consortium_tail_glue_pattern"),
        credit_suffix_re=_c("credit_suffix_pattern"),
        glued_bracket_note_tail_re=_c("glued_bracket_note_tail_pattern"),
        glued_price_score_tail_re=_c("glued_price_score_tail_pattern"),
        seal_suffix_re=_c("seal_suffix_pattern"),
        bare_uscc_suffix_re=_c("bare_uscc_suffix_pattern"),
        inline_cjk_bracket_re=_c("inline_cjk_bracket_pattern"),
        role_suffix_re=_c("role_suffix_pattern"),
        empty_paren_suffix_re=_c("empty_paren_suffix_pattern"),
        no_consortium_suffix_re=_c("no_consortium_suffix_pattern"),
        bid_for_project_suffix_re=_c("bid_for_project_suffix_pattern"),
        org_punct_split_re=_c("org_punct_split_pattern"),
        org_suffix_split_re=_c("org_suffix_split_pattern"),
        org_dash_split_re=_c("org_dash_split_pattern"),
        dash_split_entity_end_re=_c("dash_split_entity_end_pattern"),
        public_institution_end_re=_c("public_institution_end_pattern"),
        corp_entity_end_re=_c("corp_entity_end_pattern"),
        bare_generic_suffixes=frozenset(cfg.get("bare_generic_suffixes") or ()),
        alias_groups_by_key=alias_groups,
        umbrella_query_by_key=umbrella_query,
        write_alias_map=write_aliases,
        write_prefix_rules=tuple(prefix_rules),
        region_exact_names=frozenset(reg_exact),
        region_prefixes=reg_prefs,
        region_branch_tokens=reg_branch_tokens,
        he_region_prefixes=he_prefixes,
        country_brand_origins=frozenset(str(x) for x in ((cfg.get("validation_rules") or {}).get("country_brand_origins") or ())),
        bad_org_prefixes=tuple(str(x) for x in ((cfg.get("validation_rules") or {}).get("bad_org_prefixes") or ())),
        ascii_org_suffix_tokens=frozenset(str(x) for x in ((cfg.get("validation_rules") or {}).get("ascii_org_suffix_tokens") or ())),
    )
    return _CACHE


def _matching_close_idx(text: str, open_ch: str, close_ch: str) -> int:
    depth = 0
    for i, ch in enumerate(text):
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _trim_unbalanced_brackets(text: str) -> str:
    s = text.strip()
    for open_ch, close_ch in (("<", ">"), ("＜", "＞"), ("【", "】"), ("[", "]")):
        while s.startswith(open_ch) and s.endswith(close_ch) and _matching_close_idx(s, open_ch, close_ch) == len(s) - 1:
            inner = s[len(open_ch) : -len(close_ch)].strip()
            if len(inner) < 2:
                break
            s = inner
    for open_ch, close_ch in (("【", "】"),):
        while s.endswith(close_ch) and s.count(close_ch) > s.count(open_ch):
            s = s[: -len(close_ch)].strip()
        while s.startswith(open_ch) and s.count(open_ch) > s.count(close_ch):
            s = s[len(open_ch):].strip()
    while s.endswith((")", "）")) and (s.count(")") + s.count("）")) > (s.count("(") + s.count("（")):
        s = s[:-1].strip()
    while s.startswith(("(", "（")) and (s.count("(") + s.count("（")) > (s.count(")") + s.count("）")):
        s = s[1:].strip()
    stack: list[int] = []
    for idx, ch in enumerate(s):
        if ch in ("(", "（"):
            stack.append(idx)
        elif ch in (")", "）") and stack:
            stack.pop()
    for idx in stack:
        prefix = s[:idx].strip()
        if len(prefix) >= 2:
            s = prefix
            break
    return s.strip()


@lru_cache(maxsize=8192)
def clean_org_surface(raw: str, *, normalize_inner_spaces: bool = True) -> str:
    c = _compiled()
    cleaned = raw
    for _ in range(3):
        prev = cleaned
        if "<" in cleaned:
            cleaned = _HTML_TAG_RE.sub("", cleaned)
        cleaned = cleaned.strip().lstrip("#>＞·•:：、，,;；/／ ").rstrip("#、，,;；/／:： ")
        cleaned = c.eseal_re.sub("", cleaned)
        if m := c.outer_contract_role_re.match(cleaned):
            cleaned = m.group(1).strip()
        cleaned = c.glued_meta_tail_re.sub("", cleaned).strip()
        cleaned = _trim_unbalanced_brackets(cleaned)
        cleaned = c.role_prefix_strip_re.sub("", cleaned).strip()
        cleaned = c.winner_prefix_re.sub("", cleaned).strip()
        cleaned = c.glued_clause_re.sub("", cleaned).strip()
        cleaned = c.glued_unspaced_meta_tail_re.sub(r"\1", cleaned).strip()
        cleaned = c.glued_unspaced_phone_tail_re.sub(r"\1", cleaned).strip()
        if not c.joint_prose_guard_re.search(cleaned):
            cleaned = c.suffix_anchored_kv_re.sub(r"\1", cleaned).strip()
        cleaned = c.score_tail_re.sub(r"\1", cleaned).strip()
        if c.glued_phone_re.search(cleaned):
            if m := c.entity_anchor_re.search(cleaned):
                cleaned = cleaned[: m.end() - 1].rstrip()
        cleaned = c.glued_bracket_note_tail_re.sub("", cleaned).strip()
        p_stripped = c.glued_price_score_tail_re.sub("", cleaned).strip()
        if len(p_stripped) >= 4:
            cleaned = p_stripped
        c_tail = c.colon_rate_tail_re.sub("", cleaned).strip()
        if len(c_tail) >= 2:
            cleaned = c_tail
        cleaned = c.seal_suffix_re.sub("", cleaned).strip()
        u_stripped = c.bare_uscc_suffix_re.sub("", cleaned).strip()
        if u_stripped:
            cleaned = u_stripped
        cleaned = c.inline_cjk_bracket_re.sub(r"\1\2\3", cleaned).strip()
        cleaned = c.no_consortium_suffix_re.sub("", cleaned).strip()
        cleaned = c.credit_suffix_re.sub("", cleaned).strip()
        cleaned = c.role_suffix_re.sub("", cleaned).strip()
        cleaned = c.empty_paren_suffix_re.sub("", cleaned).strip()
        cleaned = c.bid_for_project_suffix_re.sub("", cleaned).strip()
        if not cleaned.endswith(_SENTENCE_FRAG_SUFFIXES):
            cleaned = c.consortium_tail_glue_re.sub("", cleaned).strip()
        cleaned = _trim_unbalanced_brackets(cleaned).lstrip(">＞·•:：、，,;；/／ ").rstrip("、，,;；/／:： ")
        if len(cleaned) >= 6 and cleaned[0] in ("与", "及"):
            tail_org = cleaned[1:].lstrip()
            if len(tail_org) >= 5 and (c.corp_entity_end_re.search(tail_org) or c.public_institution_end_re.search(tail_org)):
                cleaned = tail_org
        if normalize_inner_spaces:
            cleaned = strip_cjk_inner_spaces(cleaned)
        if cleaned == prev:
            break
    return cleaned


_clean_org_surface = clean_org_surface


_UNWRAP_PUNCT_RE = re.compile(r"[。；;！？：:]")
_UNWRAP_CUE_RE = re.compile(r"(?:联合体|牵头|成员|联系人|电话|地址|信用代码|报价|金额|标段)")


def _unwrap_single_org_newlines(raw: str) -> str | None:
    if "\n" not in raw and "\r" not in raw:
        return raw
    lines = [ln.strip() for ln in re.split(r"\r?\n", raw) if ln.strip()]
    if not (2 <= len(lines) <= 3):
        return None
    c = _compiled()
    for ln in lines:
        if len(ln) > 40 or _UNWRAP_PUNCT_RE.search(ln) or _UNWRAP_CUE_RE.search(ln):
            return None
    if c.entity_end_re.search(lines[0]):
        return None
    joined = "".join(lines)
    if len(joined) > 64 or not c.entity_end_re.search(joined):
        return None
    return joined


def is_bare_region_branch_stub(raw: str | None) -> bool:
    """Return True if raw is a bare region/truncated-admin branch stub without a parent org name."""
    if not isinstance(raw, str):
        return False
    cleaned = strip_cjk_inner_spaces(raw).strip()
    m = _BARE_BRANCH_END_RE.search(cleaned)
    if not m:
        return False
    stem = cleaned[: m.start()].strip()
    if not stem:
        return True
    if _BARE_BRANCH_ORDINAL_RE.fullmatch(stem) or _BARE_BRANCH_ADMIN_TAIL_RE.fullmatch(stem):
        return True
    c = _compiled()
    rem = stem
    stripped_any = False
    for _ in range(3):
        matched = next((tok for tok in c.region_branch_tokens if rem.startswith(tok)), None)
        if matched is None:
            break
        stripped_any = True
        rem = rem[len(matched) :].strip()
        for suf in ("省", "市", "自治区", "自治州", "地区", "盟", "县", "区", "旗"):
            if rem.startswith(suf):
                rem = rem[len(suf) :].strip()
                break
        if not rem:
            return True
    if stripped_any and (not rem or _BARE_BRANCH_ADMIN_TAIL_RE.fullmatch(rem)):
        return True
    return False


def _strip_trailing_paren(s: str) -> str:
    if len(s) >= 4 and s[-1] in (")", "）"):
        idx = max(s.rfind("("), s.rfind("（"))
        if idx > 0:
            inner_len = len(s) - idx - 2
            if 1 <= inner_len <= 16:
                return s[:idx]
    return s


@lru_cache(maxsize=8192)
def is_junk_org(raw: str | None) -> bool:
    if not isinstance(raw, str):
        return True
    unwrapped = _unwrap_single_org_newlines(raw)
    if unwrapped is None:
        return True
    cleaned = _clean_org_surface(unwrapped)
    c = _compiled()
    if len(cleaned) < 2 or len(cleaned.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        return True
    if c.dirty_circled_or_kv_re.search(cleaned):
        return True
    if c.invalid_re.search(cleaned) or c.clause_re.search(cleaned) or c.prose_re.search(cleaned):
        return True
    if is_bare_region_branch_stub(cleaned):
        return True
    if c.person_contact_re.fullmatch(cleaned):
        return True
    compact = re.sub(r"[\s：:]+", "", cleaned)
    compact_base = _strip_trailing_paren(compact)
    if (
        compact in c.junk_headers
        or compact in c.non_org_legal_suffixes
        or compact_base in c.junk_headers
        or compact_base in c.non_org_legal_suffixes
    ):
        return True
    if len(cleaned) <= 16 and not c.real_org_suffix_re.search(cleaned) and c.field_label_suffix_re.search(cleaned):
        return True
    if c.facility_station_junk_re.search(cleaned) and not c.facility_station_allow_re.search(cleaned):
        return True
    if (
        _RANK_GLUED_CJK_RE.match(cleaned)
        and not _DIGIT_PREFIX_ORG_ALLOW_RE.match(cleaned)
        and not _LEGAL_ENTITY_SUFFIX_RE.search(cleaned)
    ):
        return True
    if (
        len(cleaned) <= 6
        and not c.real_org_suffix_re.search(cleaned)
        and not _VALID_SHORT_PUBLIC_ORG_END_RE.search(cleaned)
        and (
            cleaned in c.region_exact_names
            or (
                _BARE_GEO_ZONE_END_RE.search(cleaned)
                and any(cleaned.startswith(pref) and len(cleaned) > len(pref) for pref in c.region_prefixes)
            )
        )
    ):
        return True
    has_entity_end = bool(c.entity_end_re.search(cleaned))
    if cleaned.startswith(c.bad_org_prefixes) and not (has_entity_end or c.real_org_suffix_re.search(cleaned)):
        return True
    if _is_sentence_fragment_org(cleaned, has_entity_end):
        return True
    if len(cleaned) > 80 and not has_entity_end:
        return True
    return False


_SENTENCE_FRAG_SUFFIXES = (
    "联合体投标", "联合体参与投标", "联合体响应", "参加投标", "参与投标",
    "参与本项目", "参加本项目", "的招标", "的采购", "的施工", "的监理",
    "的投标", "的中标", "的成交", "的公告", "的公示", "的候选人",
    "的投标人", "的供应商", "招标项目", "采购项目", "投标文件", "响应文件",
)
_SENTENCE_ENTITY_MARKERS = (
    "有限公司", "有限责任公司", "股份有限公司", "研究院", "设计院", "研究所", "医院", "大学", "事务所",
)
_SENTENCE_TAIL_TOKENS = (
    "联合体投标", "参加", "参与", "负责", "承建", "组织", "进行", "组成",
    "的招标", "的采购", "的施工", "招标", "投标", "中标", "成交", "报价", "对项目",
)
_SENTENCE_LONG_TOKENS = (
    "的招标", "的采购", "的施工", "联合体投标", "参加投标", "参与投标", "组成的", "关于", "以及",
)


def _is_sentence_fragment_org(cleaned: str, has_entity_end: bool) -> bool:
    if cleaned.endswith(_SENTENCE_FRAG_SUFFIXES):
        return True
    if not has_entity_end:
        for mk in _SENTENCE_ENTITY_MARKERS:
            pos = cleaned.find(mk)
            if pos >= 0:
                tail = cleaned[pos + len(mk):].lstrip(" ）)]】")
                if len(tail) >= 4 and any(tok in tail for tok in _SENTENCE_TAIL_TOKENS):
                    return True
    if len(cleaned) > 28 and any(tok in cleaned for tok in _SENTENCE_LONG_TOKENS):
        return True
    return False


def strip_glued_meta_tail(text: str) -> str:
    """Strip trailing glued contact/credit-code tails (including unclosed '（电话') while keeping prefix."""
    if not isinstance(text, str) or not text:
        return ""
    c = _compiled()
    out = c.glued_meta_tail_re.sub("", text).rstrip()
    if m := _UNCLOSED_META_PAREN_RE.search(out):
        head = out[: m.start()].rstrip()
        if head and c.real_org_suffix_re.search(head):
            out = head
    return out


def has_real_org_suffix(text: str | None) -> bool:
    """Return True iff text ends with a canonical real organization suffix."""
    if not isinstance(text, str) or not text.strip():
        return False
    c = _compiled()
    return bool(c.real_org_suffix_re.search(text.strip()) or c.entity_end_re.search(text.strip()))


def _is_country_brand_slash(s: str) -> bool:
    sep = "/" if "/" in s else ("／" if "／" in s else "")
    if not sep:
        return False
    parts = s.split(sep)
    if len(parts) != 2:
        return False
    left, right = parts[0].strip(), parts[1].strip()
    if left not in _compiled().country_brand_origins:
        return False
    if not (2 <= len(right) <= 12):
        return False
    return all(_is_cjk(ch) or (ch.isascii() and ch.isalnum()) for ch in right)


def _has_embedded_code(s: str) -> bool:
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isascii() and (ch.isalnum() or ch in ("-", "_")):
            j = i
            has_digit = False
            while j < n and s[j].isascii() and (s[j].isalnum() or s[j] in ("-", "_")):
                if s[j].isdigit():
                    has_digit = True
                j += 1
            if s[i].isalpha() and (j - i) >= 8 and has_digit:
                return True
            i = j
        else:
            i += 1
    return False


def _has_ascii_org_suffix_token(s: str) -> bool:
    if not s.isascii():
        return False
    suffix_tokens = _compiled().ascii_org_suffix_tokens
    for raw_tok in s.lower().split():
        tok = raw_tok.strip(".,;:()[]{}\"'")
        if tok in suffix_tokens:
            return True
    return False


def is_valid_org(name: str | None, *, uscc: str | None = None) -> bool:
    """Positive structural organization validator (zero new regexes)."""
    if not isinstance(name, str) or not name.strip():
        return False
    raw = name.strip()
    if _is_country_brand_slash(raw):
        return False
    cleaned = _clean_org_surface(raw)
    if not cleaned:
        return False
    if _is_country_brand_slash(cleaned):
        return False
    c = _compiled()
    has_suffix = has_real_org_suffix(cleaned)
    if cleaned.startswith(c.bad_org_prefixes) and not has_suffix:
        return False
    if _has_embedded_code(cleaned) and not has_suffix:
        return False
    if ("/" in cleaned or "／" in cleaned) and not has_suffix:
        return False
    if is_junk_org(cleaned):
        return False
    if isinstance(uscc, str) and is_plausible_uscc(uscc, require_checksum=True):
        return True
    if has_suffix:
        return True
    if _VALID_SHORT_PUBLIC_ORG_END_RE.search(cleaned):
        return True
    low = cleaned.lower()
    if low in c.alias_groups_by_key or low in c.write_alias_map:
        return True
    if _has_ascii_org_suffix_token(cleaned):
        return True
    return False


@lru_cache(maxsize=8192)
def clean_org_name(raw: str | None) -> str:
    """Clean and normalize an organization name with unified halfwidth parentheses; returns '' if junk."""
    if not isinstance(raw, str):
        return ""
    unwrapped = _unwrap_single_org_newlines(raw)
    if unwrapped is None:
        return ""
    cleaned = _clean_org_surface(unwrapped)
    if not cleaned or is_junk_org(cleaned):
        return ""
    c = _compiled()
    if m := c.hospital_dual_plaque_re.match(cleaned):
        head, inner = m.group(1).strip(), m.group(2).strip()
        if not c.hospital_campus_end_re.search(inner):
            g_head = c.alias_groups_by_key.get(head.lower())
            g_inner = c.alias_groups_by_key.get(inner.lower())
            if g_head and g_inner and g_head[0] == g_inner[0]:
                cleaned = g_head[0]
    mapped = c.write_alias_map.get(cleaned.lower())
    if mapped:
        return mapped
    for canon_pref, alias_prefs in c.write_prefix_rules:
        if cleaned.startswith(canon_pref):
            return cleaned
        for ap in alias_prefs:
            if cleaned.startswith(ap) and len(cleaned) > len(ap):
                return canon_pref + cleaned[len(ap):]
    return cleaned


def is_bare_generic_org_suffix(raw: str | None) -> bool:
    """Return True iff raw is a standalone generic org suffix (e.g. 人民医院, 公安局(本级)) with no distinguishing prefix."""
    if not isinstance(raw, str):
        return False
    cleaned = strip_cjk_inner_spaces(raw).lstrip("【").rstrip("】").strip()
    compact = re.sub(r"[\s：:]+", "", cleaned)
    compact_base = re.sub(r"[(（](?:本级|本部)[)）]$", "", compact)
    bgs = _compiled().bare_generic_suffixes
    return compact in bgs or compact_base in bgs


def org_match_key(raw: str | None) -> str:
    """Return canonical lowercase match key for organization equality across services."""
    cleaned = clean_org_name(raw)
    return cleaned.lower() if cleaned else ""


_ENUM_ORG_MARKERS = ("有限", "公司", "集团", "股份", "医院", "大学", "学院", "研究院", "设计院", "研究所", "事务所")


def _is_multi_entity_dunhao_list(s: str) -> bool:
    if "、" not in s:
        return False
    parts = [p.strip() for p in s.split("、") if p.strip()]
    return len(parts) >= 2 and sum(1 for p in parts if any(m in p for m in _ENUM_ORG_MARKERS)) >= 2


def org_profile_key(name_raw: str | None, uscc: str | None = None) -> str | None:
    """Derive deterministic entity-graph profile_key ('uscc:...' or 'name:...'), or None if invalid/junk."""
    if isinstance(uscc, str):
        clean_u = uscc.strip().upper()
        if clean_u and _USCC_KEY_RE.fullmatch(clean_u):
            return f"uscc:{clean_u}"
    cleaned = clean_org_name(name_raw)
    if not cleaned or is_junk_org(cleaned) or is_bare_generic_org_suffix(cleaned) or _is_multi_entity_dunhao_list(cleaned):
        return None
    norm = strip_cjk_inner_spaces(to_halfwidth_ascii(cleaned))
    if not norm or len(norm.encode("utf-8")) > MAX_ORG_NAME_BYTES:
        return None
    return f"name:{norm}"


def public_org_id_for(profile_key: str) -> str:
    """Deterministically derive an org_ ULID-shaped ID from a profile_key (bit-for-bit parity with ent 0004)."""
    if not isinstance(profile_key, str) or not profile_key:
        raise ValueError("profile_key must be non-empty")
    digest = hashlib.sha256(f"miaoqia:org_profile:v1:{profile_key}".encode("utf-8")).digest()
    return "org_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


def _split_clean_part(raw: str) -> str:
    c = _compiled()
    s = c.winner_prefix_re.sub("", raw.strip())
    s = _trim_unbalanced_brackets(_clean_org_surface(s))
    s = c.winner_prefix_re.sub("", s)
    s = c.bid_for_project_suffix_re.sub("", s)
    s = c.credit_suffix_re.sub("", s)
    s = c.role_suffix_re.sub("", s)
    s = c.empty_paren_suffix_re.sub("", s)
    s = c.no_consortium_suffix_re.sub("", s)
    s = _trim_unbalanced_brackets(_clean_org_surface(s))
    for tail in ("联合体单位", "联合体成员", "联合体方", "联合体"):
        if s.endswith(tail):
            s = s[: -len(tail)].strip()
            break
    s = c.role_suffix_re.sub("", s)
    s = c.empty_paren_suffix_re.sub("", s)
    return _clean_org_surface(s)


def _paren_depths_at(text: str) -> list[int]:
    """Return paren depth BEFORE each character index in text."""
    depths: list[int] = []
    depth = 0
    for ch in text:
        depths.append(depth)
        if ch in ("(", "（"):
            depth += 1
        elif ch in (")", "）") and depth > 0:
            depth -= 1
    return depths


def _split_top_level(text: str, pattern: re.Pattern[str], *, require_entity_before_conj: bool = False) -> list[str]:
    """Split text on pattern matches at paren depth 0, guarding conjunctive words like 和/与/及."""
    c = _compiled()
    depths = _paren_depths_at(text)
    parts: list[str] = []
    last = 0
    for m in pattern.finditer(text):
        start, end = m.span()
        if start == end:
            continue
        if depths[start] != 0:
            continue
        sep = m.group(0)
        if require_entity_before_conj and any(conj in sep for conj in ("和", "与", "及")):
            seg_before = text[last:start].strip()
            if not seg_before or not c.entity_end_re.search(seg_before):
                continue
            if sep.strip() == "和":
                tail_from_conj = text[start:].strip()
                if any(tail_from_conj.startswith(pref) for pref in c.he_region_prefixes):
                    continue
                rhs = text[end:].strip()
                if m_br := _CONJ_BRANCH_TAIL_RE.search(rhs):
                    pre_branch = rhs[: m_br.start()].strip()
                    if len(pre_branch) <= 6 and not _CORP_ANCHOR_RE.search(pre_branch):
                        continue
        parts.append(text[last:start])
        last = end
    parts.append(text[last:])
    return parts


def _split_parenthetical_consortium(cleaned: str) -> list[str] | None:
    if len(cleaned) < 10 or cleaned[-1] not in (")", "）"):
        return None
    close_ch = cleaned[-1]
    open_ch = "(" if close_ch == ")" else "（"
    depth = 0
    open_idx = -1
    for i in range(len(cleaned) - 1, -1, -1):
        if cleaned[i] == close_ch:
            depth += 1
        elif cleaned[i] == open_ch:
            depth -= 1
            if depth == 0:
                open_idx = i
                break
    if open_idx <= 3:
        return None
    outer = _split_clean_part(cleaned[:open_idx])
    inner_raw = cleaned[open_idx + 1:-1].strip()
    c = _compiled()
    if not outer or not inner_raw or inner_raw in c.non_org_legal_suffixes:
        return None
    if len(outer) < 4 or not c.entity_end_re.search(outer) or is_junk_org(outer):
        return None
    raw_inners = _split_top_level(inner_raw, c.org_suffix_split_re, require_entity_before_conj=True)
    clean_inners = [_split_clean_part(p) for p in raw_inners if p.strip()]
    if not clean_inners:
        return None
    if any(
        len(p) < 4
        or p in c.non_org_legal_suffixes
        or not c.entity_end_re.search(p)
        or is_junk_org(p)
        for p in clean_inners
    ):
        return None
    if len(clean_inners) == 1:
        only = clean_inners[0]
        if only.endswith(("分公司", "办事处", "项目部", "营业部", "支行", "分行", "分院", "分中心", "管理处", "指挥部")):
            return None
    if (
        not has_explicit_consortium_cue(cleaned)
        and c.public_institution_end_re.search(outer)
        and not c.corp_entity_end_re.search(outer)
        and (
            len(clean_inners) >= 2
            or not (outer.endswith("医院") and clean_inners[0].endswith("总院"))
        )
        and all(
            c.public_institution_end_re.search(p) and not c.corp_entity_end_re.search(p)
            for p in clean_inners
        )
    ):
        return None
    out: list[str] = []
    for cand in (outer, *clean_inners):
        if cand and cand not in out:
            out.append(cand)
    return out if len(out) >= 2 else None


def split_consortium_orgs(raw: str | None) -> list[str]:
    """Split joint consortium strings into cleaned unique canonical organization names."""
    if not isinstance(raw, str):
        return []
    unwrapped = _unwrap_single_org_newlines(raw)
    if unwrapped is None:
        return []
    raw = unwrapped
    c = _compiled()
    out: list[str] = []
    seen_keys: set[str] = set()

    def _add(cand: str) -> None:
        cleaned = clean_org_name(cand)
        if not cleaned:
            return
        k = cleaned.lower()
        if k not in seen_keys:
            seen_keys.add(k)
            out.append(cleaned)

    def _emit(seg: str, depth: int = 0) -> None:
        cleaned = _split_clean_part(seg)
        if not cleaned:
            return
        cleaned = c.consortium_tail_glue_re.sub("", cleaned).strip()
        if not cleaned:
            return
        if depth < 4:
            if nested := _split_parenthetical_consortium(cleaned):
                for p in nested:
                    _emit(p, depth + 1)
                return
            for split_re in (c.org_punct_split_re, c.org_suffix_split_re, c.org_dash_split_re):
                if split_re.search(cleaned):
                    end_re = c.dash_split_entity_end_re if split_re is c.org_dash_split_re else c.entity_end_re
                    sub_parts = _split_top_level(
                        cleaned,
                        split_re,
                        require_entity_before_conj=(split_re is c.org_suffix_split_re),
                    )
                    clean_subs: list[str] = []
                    for sp in sub_parts:
                        if not sp.strip():
                            continue
                        sc = _split_clean_part(sp)
                        if split_re is c.org_punct_split_re and len(sc) >= 4 and sc.endswith("有限公"):
                            sc = sc + "司"
                        clean_subs.append(sc)
                    valid_subs = [sc for sc in clean_subs if len(sc) >= 4 and end_re.search(sc) and not is_junk_org(sc)]
                    if len(clean_subs) > 1 and (
                        len(valid_subs) == len(clean_subs)
                        or (split_re is c.org_punct_split_re and valid_subs and _is_multi_entity_dunhao_list(cleaned))
                    ):
                        for sc in valid_subs:
                            _emit(sc, depth + 1)
                        return
        _add(cleaned)

    for seg in c.winner_split_re.split(raw.strip()):
        _emit(seg)
    return out


_EXPLICIT_CONSORTIUM_CUE_RE = re.compile(
    r"联合体|牵头|成员|组成的|主办方|主标人|共同投标|[（(]\s*(?:主|成)\s*[）)]|联合(?:投标|中标|承包)"
)


def has_explicit_consortium_cue(raw: str | None) -> bool:
    """Return True only when raw explicitly declares a joint venture / consortium rather than multi-winner separators."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    return bool(_EXPLICIT_CONSORTIUM_CUE_RE.search(raw))


def expand_org_aliases(raw: str | None) -> list[str]:
    """Expand an organization query string into curated known aliases for bidirectional search."""
    if not isinstance(raw, str):
        return []
    key = strip_cjk_inner_spaces(raw).lower()
    if not key:
        return []
    c = _compiled()
    if key in c.alias_groups_by_key:
        group = c.alias_groups_by_key[key]
        # Suppress ambiguous <=2-rune non-ASCII aliases when expanding a longer org name
        # (e.g. "海康" would hit "上海康厦"), except "国网" (oc_034).
        return [a for a in group if a.isascii() or len(a) > 2 or a.lower() == key or a == "国网"]
    cleaned = clean_org_name(raw)
    if cleaned:
        out = [cleaned]
        for canon_pref, alias_prefs in c.write_prefix_rules:
            if cleaned.startswith(canon_pref) and len(cleaned) > len(canon_pref):
                suffix = cleaned[len(canon_pref):]
                for ap in alias_prefs:
                    cand = ap + suffix
                    if cand not in out:
                        out.append(cand)
        return out
    return [strip_cjk_inner_spaces(raw)]


_FULL_LEGAL_ENTITY_SUFFIXES: tuple[str, ...] = (
    "股份有限公司", "有限责任公司", "集团有限公司", "有限公司", "总公司", "研究院", "设计院", "医院",
)


def _is_full_legal_entity_name(s: str) -> bool:
    return bool(s) and s.endswith(_FULL_LEGAL_ENTITY_SUFFIXES)


def expand_org_query(raw: str | None) -> tuple[list[str], list[str]]:
    """Expand an org query term unidirectionally (umbrella group or bidirectional aliases) plus excludes."""
    if not isinstance(raw, str):
        return [], []
    surface = strip_cjk_inner_spaces(raw)
    key = surface.lower()
    if not key:
        return [], []
    c = _compiled()
    if key in c.umbrella_query_by_key:
        exp, exc = c.umbrella_query_by_key[key]
        return list(exp), list(exc)
    expanded = expand_org_aliases(raw)
    if _is_full_legal_entity_name(surface) and len(expanded) > 1:
        is_hospital_query = surface.endswith("医院")
        filtered = [
            a for a in expanded
            if strip_cjk_inner_spaces(a).lower() == key
            or _is_full_legal_entity_name(a)
            or (is_hospital_query and len(strip_cjk_inner_spaces(a)) >= 3 and strip_cjk_inner_spaces(a).endswith("院"))
        ]
        if filtered:
            return filtered, []
    return expanded, []
