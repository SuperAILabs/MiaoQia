"""Unified canonical policy helpers (SME polarity, OEM auth, junk lot names, OEM brand isolation).

All marker tables and rules are loaded from canon_bundle.json compiled from contracts/canon/taxonomy.yaml.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .brands import owner_brands_for_org
from .bundle import load_bundle
from .orgs import clean_org_name

_BRANCH_ORG_SUFFIX_RE = re.compile(
    r"(公司|集团|院|所)(?:[（(]?[\u4e00-\u9fffA-Za-z0-9]{1,10}[）)]?)?(?:分公司|办事处|营业部|代表处)$"
)
_CJK_OR_WORD = re.compile(r"\s+")


@dataclass(frozen=True)
class _CompiledPolicy:
    negated_markers: tuple[str, ...]
    non_reserved_markers: tuple[str, ...]
    positive_cues: tuple[str, ...]
    only_limit_prefixes: tuple[str, ...]
    only_limit_targets: tuple[str, ...]
    only_limit_max_gap: int
    checked_chars: frozenset[str]
    unchecked_chars: frozenset[str]
    strip_trans: dict[int, str]
    standalone_r_targets: tuple[str, ...]
    title_suffix_re: re.Pattern[str]
    policy_cue_re: re.Pattern[str]
    unchecked_clause_re: re.Pattern[str]
    semantic_neg_prefixes: tuple[str, ...]
    oem_actor_re: re.Pattern[str]
    oem_pos_window_re: re.Pattern[str]
    oem_neg_re: re.Pattern[str]
    junk_prefix_chars: frozenset[str]
    junk_clause_prefixes: tuple[str, ...]
    junk_clause_substrings: tuple[str, ...]


_CACHE: _CompiledPolicy | None = None


def _compiled() -> _CompiledPolicy:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    tax = load_bundle()["taxonomy"]
    sme = tax.get("sme_policy_rules") or {}
    oem = tax.get("oem_auth_rules") or {}
    junk = tax.get("junk_lot_name_rules") or {}

    checked_chars = str(sme.get("checked_box_chars") or "■☑✓√þ")
    unchecked_chars = str(sme.get("unchecked_box_chars") or "□¨£￡")
    strip_chars = str(sme.get("strip_glyph_chars") or "￡£■□☑√✓●◆▪·þ¨▇")
    title_suffixes = tuple(str(x) for x in (sme.get("title_suffixes") or ("项目", "公告", "公示")))
    policy_cues = tuple(str(x) for x in (sme.get("policy_cues") or ()))

    actor_pat = "|".join(re.escape(str(x)) for x in (oem.get("actor_cues") or ()))
    mod_pat = "".join(f"(?:{re.escape(str(m))})?" for m in (oem.get("scope_modifiers") or ()))
    noun_list = [str(n) for n in (oem.get("auth_nouns") or ())]
    standalone_list = [str(s) for s in (oem.get("standalone_auth_cues") or ())]
    noun_pat = "|".join(re.escape(n) for n in noun_list)
    standalone_pat = "|".join(re.escape(s) for s in standalone_list)
    actor_bound_sfx = [s for s in standalone_list if s in ("授权书", "授权函", "授权文件", "售后服务承诺函")]
    direct_standalone = [s for s in standalone_list if s not in actor_bound_sfx]
    win_noun_pat = "|".join(re.escape(x) for x in [*noun_list, *actor_bound_sfx])
    direct_pat = "|".join(re.escape(s) for s in direct_standalone)
    oem_pos_pat = f"(?:{actor_pat})[^。；;\\n]{{0,18}}{mod_pat}(?:{win_noun_pat})" + (f"|{direct_pat}" if direct_pat else "")
    oem_pos_win_pat = oem_pos_pat
    oem_neg_pat = "|".join(re.escape(str(x)) for x in (oem.get("neg_cues") or ()))

    uc_esc = re.escape(unchecked_chars)
    both_esc = re.escape(checked_chars + unchecked_chars)
    sfx_pat = "|".join(re.escape(s) for s in title_suffixes)
    cue_pat = "|".join(re.escape(c) for c in policy_cues)

    _CACHE = _CompiledPolicy(
        negated_markers=tuple(str(x) for x in (sme.get("negated_markers") or ())),
        non_reserved_markers=tuple(str(x) for x in (sme.get("non_reserved_markers") or ())),
        positive_cues=tuple(str(x) for x in (sme.get("positive_cues") or ("专门面向", "预留"))),
        only_limit_prefixes=tuple(str(x) for x in (sme.get("only_limit_prefixes") or ("仅限", "仅面向"))),
        only_limit_targets=tuple(str(x) for x in (sme.get("only_limit_targets") or ("中小", "小微", "小型", "微型"))),
        only_limit_max_gap=int(sme.get("only_limit_max_gap") or 6),
        checked_chars=frozenset(checked_chars),
        unchecked_chars=frozenset(unchecked_chars),
        strip_trans=str.maketrans({ch: " " for ch in strip_chars}),
        standalone_r_targets=tuple(sorted((str(x) for x in (sme.get("standalone_r_targets") or ())), key=len, reverse=True)),
        title_suffix_re=re.compile(f"(?:{sfx_pat})[。；，,！!]*$"),
        policy_cue_re=re.compile(cue_pat),
        unchecked_clause_re=re.compile(f"[{uc_esc}]\\s*[^{both_esc}。；;，,\\n]+"),
        semantic_neg_prefixes=tuple(str(x) for x in (sme.get("semantic_neg_prefixes") or ())),
        oem_actor_re=re.compile(oem_pos_pat),
        oem_pos_window_re=re.compile(oem_pos_win_pat),
        oem_neg_re=re.compile(oem_neg_pat),
        junk_prefix_chars=frozenset(str(junk.get("prefix_glyphs") or "□■☑✓√¨£￡")),
        junk_clause_prefixes=tuple(str(x) for x in (junk.get("clause_prefixes") or ())),
        junk_clause_substrings=tuple(str(x) for x in (junk.get("clause_substrings") or ())),
    )
    return _CACHE


def _has_checked_sme_marker(c: _CompiledPolicy, text: str) -> bool:
    if any(ch in c.checked_chars for ch in text):
        return True
    for i, ch in enumerate(text):
        if ch == "R" and (i == 0 or text[i - 1] in (" ", "\t", "\n", "\r", "：", ":", "，", ",")):
            tail = text[i + 1 :]
            if any(tail.startswith(t) for t in c.standalone_r_targets):
                return True
    return False


def _strip_standalone_r(c: _CompiledPolicy, text: str) -> str:
    if "R" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "R" and (i == 0 or text[i - 1] in (" ", "\t", "\n", "\r", "：", ":", "，", ",")):
            tail = text[i + 1 :]
            if any(tail.startswith(t) for t in c.standalone_r_targets):
                out.append(" ")
                i += 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


_TEMPLATE_VAR_RE = re.compile(r"\$\{([^{}]{1,200})\}")
_HAN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _unwrap_template_vars(text: str) -> str:
    if "${" not in text:
        return text
    return _TEMPLATE_VAR_RE.sub(lambda m: m.group(1) if _HAN_CHAR_RE.search(m.group(1)) else "", text)


def clean_checkbox_policy(value: str | None) -> str | None:
    """Strip checkbox glyphs, unchecked clauses, and inline CMS ${...} placeholders cleanly."""
    if not isinstance(value, str):
        return None
    cleaned = _unwrap_template_vars(value).strip()
    if not cleaned:
        return None
    c = _compiled()
    has_checked = any(ch in c.checked_chars for ch in cleaned)
    if ("□" in cleaned or "" in cleaned) and not has_checked and "￡" not in cleaned:
        return None
    if has_checked and any(ch in c.unchecked_chars for ch in cleaned):
        cleaned = c.unchecked_clause_re.sub(" ", cleaned)
    cleaned = cleaned.translate(c.strip_trans)
    cleaned = " ".join(cleaned.split()).replace(" ：", "：").replace("： ", "：").replace(" 。", "。")
    return cleaned.strip() or None


_REQ_JUNK_HEADER_RE = re.compile(
    r"^(?:(?:\d+[.．、]?|[（(][一二三四五六七八九十\d]+[）)])\s*)?"
    r"(?:投标人|申请人|供应商)?(?:基本|特定|一般|通用|专用)?(?:资格|资质|业绩|信誉|信用|财务|项目经理|项目负责人|人员|设备|其他|"
    r"落实政府采购政策需满足的资格|本项目的特定资格)(?:要求|条件|审查)?[：:。；;]*$"
)
_REQ_PURE_NUM_RE = re.compile(r"^\d+(?:\.\d+)*$")


def is_junk_requirement_text(value: object) -> bool:
    """Return True if a requirement clause is a bare header, pure section code, empty colon stub, or <=4-char fragment."""
    if not isinstance(value, str):
        return True
    s = value.strip()
    if not s:
        return True
    compact = re.sub(r"\s+", "", s)
    if len(compact) <= 4:
        return True
    if _REQ_PURE_NUM_RE.fullmatch(compact):
        return True
    if compact.endswith(("：", ":")):
        return True
    return bool(_REQ_JUNK_HEADER_RE.fullmatch(compact))


_NON_ELIGIBILITY_LABEL_PREFIX_RE = re.compile(
    r"^(?:(?:\d+[.．、]?|[（(][一二三四五六七八九十\d]+[）)])?)?(?:其他(?:资格)?要求|特定资格要求|资格要求|备注|说明)[：:]"
)
_NON_ELIGIBILITY_URL_RE = re.compile(r"^(?:https?://|www\.)\S+$", re.IGNORECASE)
_NON_ELIGIBILITY_ANY_URL_RE = re.compile(r"(?:https?://|www\.[A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.IGNORECASE)
_NON_ELIGIBILITY_PROC_URL_CUE_RE = re.compile(r"(?:下载|获取|递交|上传|交易平台网站|交易中心网站|文件地址|网络地址)")
_NON_ELIGIBILITY_CREDIT_URL_GUARD_RE = re.compile(
    r"(?:creditchina|ccgp\.gov|gsxt\.gov|zxgk\.court|失信|信用|资质|许可|经营范围|业绩|纳税|社保|违法|违规|注册登记)",
    re.IGNORECASE,
)
_NON_ELIGIBILITY_DATETIME_RANGE_RE = re.compile(
    r"^\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}日?"
    r"(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?"
    r"(?:\s*(?:至|到|~|～|-|—)\s*(?:\d{4}\s*[-/年]\s*)?\d{1,2}\s*[-/月]\s*\d{1,2}日?"
    r"(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?)?[。；;\s]*$"
)
_NON_ELIGIBILITY_TIME_RANGE_RE = re.compile(
    r"^(?:每天|每日|上午|下午)?\s*\d{1,2}:\d{2}\s*(?:至|到|~|～|-|—)\s*(?:每天|每日|上午|下午)?\s*\d{1,2}:\d{2}[。；;\s]*$"
)
_NON_ELIGIBILITY_EMPTY_XREF_RE = re.compile(
    r"^(?:具体(?:内容|要求)|资格要求|其他要求)?详?见(?:本(?:项目|次))?(?:招标|采购|磋商|谈判|询价|资格预审|竞价)?(?:公告|文件|附件|正文|相关规定|有关规定)"
    r"(?:[（(][^）)]{1,24}[）)])?[。；;\s]*$"
)
_NON_ELIGIBILITY_SUBMISSION_RE = re.compile(
    r"^(?:电子)?(?:投标|响应|磋商|谈判|询价|资格预审)?(?:文件)?(?:的)?(?:递交|上传|解密|提交|获取|下载|发售)"
    r"(?:方式|时间|期限|截止时间|地点|网址|网络地址|平台)[：:]"
    r"|^(?:下载|获取|查阅|购买)[^。；;\n]{0,24}(?:网络地址|网址|网站|地址|链接|平台)[：:]"
    r"|^(?:投标人|供应商|申请人)应在(?:投标|响应)?截止时间前通过[^。；;\n]{0,60}(?:递交|上传|提交)电子(?:投标|响应|申请)文件[。；;\s]*$"
    r"|^(?:在线递交|网上递交|电子递交|线上获取|网上下载|免费下载|在线获取|现场递交)[。；;\s]*$"
)
_NON_OEM_AUTH_MASK_RE = re.compile(
    r"(?:总公司|上级公司|上级单位|母公司|集团公司|总院|法定代表人|法人|负责人|分支机构|分公司|委托人|委托代理人)"
    r"[^。；;，,\n]{0,20}(?:合法有效的)?授权(?:委托)?(?:书|函|文件|证明)?"
    r"|(?:合法有效的)?授权(?:委托)?(?:书|函|文件|证明)?[^。；;，,\n]{0,16}"
    r"(?:总公司|上级公司|上级单位|母公司|法定代表人|委托人|委托代理人|分支机构|分公司)"
)


def is_non_eligibility_slot_text(value: object) -> bool:
    """RequirementSlotSpec: reject pure/procedural URLs, timestamp ranges, empty cross-references, and bid-submission boilerplate."""
    if not isinstance(value, str):
        return True
    s = value.strip()
    if not s or is_junk_requirement_text(s):
        return True
    compact = re.sub(r"\s+", "", s)
    body = _NON_ELIGIBILITY_LABEL_PREFIX_RE.sub("", compact)
    if not body:
        return True
    if (
        _NON_ELIGIBILITY_ANY_URL_RE.search(body)
        and _NON_ELIGIBILITY_PROC_URL_CUE_RE.search(body)
        and not _NON_ELIGIBILITY_CREDIT_URL_GUARD_RE.search(body)
    ):
        return True
    return bool(
        _NON_ELIGIBILITY_URL_RE.fullmatch(body)
        or _NON_ELIGIBILITY_DATETIME_RANGE_RE.fullmatch(body)
        or _NON_ELIGIBILITY_TIME_RANGE_RE.fullmatch(body)
        or _NON_ELIGIBILITY_EMPTY_XREF_RE.fullmatch(body)
        or _NON_ELIGIBILITY_SUBMISSION_RE.match(body)
        or _NON_ELIGIBILITY_SUBMISSION_RE.match(compact)
    )


def clean_sme_policy(value: str | None) -> str | None:
    """Strip checkbox glyphs and unchecked boilerplate from an SME policy snippet."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    c = _compiled()
    has_checked = _has_checked_sme_marker(c, cleaned)
    if ("□" in cleaned or "" in cleaned) and not has_checked and "￡" not in cleaned:
        return None
    if has_checked and any(ch in c.unchecked_chars for ch in cleaned):
        cleaned = c.unchecked_clause_re.sub(" ", cleaned)
    cleaned = cleaned.translate(c.strip_trans)
    cleaned = _strip_standalone_r(c, cleaned).lstrip("R ")
    cleaned = " ".join(cleaned.split()).replace(" ：", "：").replace("： ", "：").replace(" 。", "。")
    return cleaned.strip() or None


def is_negated_sme_policy(value: str | None) -> bool:
    """Return True when an SME policy snippet negates or excludes SME reservation."""
    if not value:
        return False
    compact = "".join(value.split())
    norm = compact.replace("中小微企业", "中小企业").replace("小微企业", "中小企业")
    c = _compiled()
    if c.title_suffix_re.search(compact) and not c.policy_cue_re.search(compact):
        return True
    if any(marker in compact or marker in norm for marker in c.negated_markers):
        return True
    if "专门面向" not in compact and any(marker in compact or marker in norm for marker in c.non_reserved_markers):
        return True
    return False


def classify_sme_reserved(raw: str | None) -> bool | None:
    """Deterministically classify whether an SME policy clause reserves procurement strictly for SMEs."""
    cleaned = clean_sme_policy(raw)
    if not cleaned:
        return None
    compact = "".join(cleaned.split())
    c = _compiled()
    if c.title_suffix_re.search(compact) and not c.policy_cue_re.search(compact):
        return None
    if is_negated_sme_policy(cleaned):
        return False
    if any(cue in compact for cue in c.positive_cues):
        return True
    for pref in c.only_limit_prefixes:
        pos = 0
        while (idx := compact.find(pref, pos)) >= 0:
            after = compact[idx + len(pref) : idx + len(pref) + c.only_limit_max_gap + 4]
            for tgt in c.only_limit_targets:
                t_idx = after.find(tgt)
                if 0 <= t_idx <= c.only_limit_max_gap:
                    return True
            pos = idx + len(pref)
    return None


def is_sme_semantic_negated(span_text: str | None, pre_ctx: str | None = None) -> bool:
    """Return True when an anchored SME semantic tag quote or its immediate prefix expresses negation."""
    c = _compiled()
    text = (span_text or "").strip()
    pre = (pre_ctx or "").strip()
    if text and any(m in text for m in c.negated_markers):
        return True
    if pre and any(pre.endswith(p) for p in c.semantic_neg_prefixes):
        return True
    if pre and any(m in (pre + text) for m in c.negated_markers):
        return True
    return False


def is_sme_unchecked_only(prefix: str) -> bool:
    """Return True when prefix carries only unchecked checkbox glyphs and no checked glyph."""
    c = _compiled()
    return any(ch in ("□", "") for ch in prefix) and not _has_checked_sme_marker(c, prefix) and "￡" not in prefix


def is_title_leak_sme_policy(value: str | None) -> bool:
    """Return True when an extracted SME policy string looks like a notice title rather than a policy clause."""
    if not value:
        return False
    compact = "".join(value.split())
    c = _compiled()
    return bool(c.title_suffix_re.search(compact) and not c.policy_cue_re.search(compact))


def extract_oem_auth_required(texts: list[str] | tuple[str, ...]) -> tuple[bool, bool]:
    """ActorBoundPolicySpec: mask parent/branch/legal-rep authorizations and require OEM actor+noun binding."""
    c = _compiled()
    for raw in texts:
        t = raw.strip() if isinstance(raw, str) else ""
        if not t or c.oem_neg_re.search(t):
            continue
        masked = _NON_OEM_AUTH_MASK_RE.sub(" ", t)
        if c.oem_actor_re.search(masked):
            return True, True
    return False, False


def has_oem_auth_positive_cue(text: str | None) -> bool:
    """Return True if document text contains any positive OEM/manufacturer authorization or warranty commitment cue."""
    if not isinstance(text, str) or not text:
        return False
    masked = _NON_OEM_AUTH_MASK_RE.sub(" ", text)
    return bool(_compiled().oem_pos_window_re.search(masked))


_JUNK_LOT_TRAIL_PUNCT = "。；;.,，:：/\\-—"
_JUNK_LOT_PLACEHOLDERS = frozenset({"无", "暂无", "空", "不涉及", "见附件", "无标段", "不适用", "N/A", "n/a"})


def is_junk_lot_name(raw: object) -> bool:
    """Return True when a parsed lot name is a checkbox glyph, placeholder, or clause fragment."""
    if not isinstance(raw, str):
        return True
    s = raw.strip()
    if not s:
        return True
    stripped = s.rstrip(_JUNK_LOT_TRAIL_PUNCT).strip()
    if not stripped or stripped in _JUNK_LOT_PLACEHOLDERS:
        return True
    c = _compiled()
    if s[0] in c.junk_prefix_chars:
        return True
    if any(s.startswith(p) for p in c.junk_clause_prefixes):
        return True
    return any(sub in s for sub in c.junk_clause_substrings)


_NON_AWARD_REJECTION_CUES: tuple[str, ...] = (
    "未入围",
    "未中标",
    "未成交",
    "否决投标",
    "被否决",
    "无效投标",
    "无效标",
    "不合格投标",
    "资格审查未通过",
    "评审未通过",
)
_COMBINED_AWARD_AND_REJECTION_CUES: tuple[str, ...] = (
    "中标结果及未中标",
    "中标及未中标",
    "入围及未入围",
    "中标候选人及未入围",
    "成交及未成交",
)


def is_non_award_rejection_title(title: str | None) -> bool:
    """Return True when a notice title reports only rejected/disqualified/unshortlisted bidders."""
    if not isinstance(title, str) or not title:
        return False
    t = title.strip()
    if not t:
        return False
    if any(cue in t for cue in _COMBINED_AWARD_AND_REJECTION_CUES):
        return False
    if any(cue in t for cue in _NON_AWARD_REJECTION_CUES):
        return True
    return "淘汰" in t and ("公示" in t or "公告" in t)


def owner_brands_exact_or_branch(org_name: str | None, *, allow_branch_strip: bool = False) -> tuple[str, ...]:
    """Return canonical owned brands for an org name (optionally stripping branch suffixes)."""
    raw = org_name.strip() if isinstance(org_name, str) else ""
    if not raw:
        return ()
    cands: list[str] = [raw]
    cleaned = clean_org_name(raw)
    if cleaned and cleaned not in cands:
        cands.append(cleaned)
    if allow_branch_strip:
        for base in list(cands):
            stripped = _BRANCH_ORG_SUFFIX_RE.sub(r"\1", base).strip()
            if stripped and stripped not in cands:
                cands.append(stripped)
    out: list[str] = []
    for cand in cands:
        for ob in owner_brands_for_org(cand):
            if ob and ob not in out:
                out.append(ob)
    return tuple(out)


def resolve_sole_oem_brands(winner_names: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Return the shared OEM brand set iff every winning bidder maps to the same non-empty OEM brand set."""
    clean_winners = [w.strip() for w in winner_names if isinstance(w, str) and w.strip()]
    if not clean_winners:
        return ()
    distinct_sets: list[frozenset[str]] = []
    ordered_first: tuple[str, ...] = ()
    for w in clean_winners:
        ob = owner_brands_exact_or_branch(w, allow_branch_strip=True)
        if not ob:
            return ()
        ob_set = frozenset(ob)
        if ob_set not in distinct_sets:
            distinct_sets.append(ob_set)
            ordered_first = ob
        if len(distinct_sets) > 1:
            return ()
    return ordered_first


def filter_oem_single_winner_brands(
    brands: list[str] | tuple[str, ...],
    *,
    winner_names: list[str] | tuple[str, ...] = (),
    awarded_item_brands: list[str] | tuple[str, ...] = (),
    is_maintenance: bool = False,
) -> list[str]:
    """Isolate single-OEM winner notices from unrelated competitor brands bundled in the notice title.

    Non-OEM dealers/integrators and mixed multi-brand awards are left untouched.
    """
    brand_list = [b for b in brands if isinstance(b, str) and b.strip()]
    sole_oem = resolve_sole_oem_brands(winner_names)
    if not sole_oem:
        return brand_list
    oem_set = set(sole_oem)
    item_set = {b for b in awarded_item_brands if isinstance(b, str) and b.strip()}
    if item_set:
        allowed = item_set | oem_set
        filtered = [b for b in brand_list if b in allowed]
        return filtered or sorted(item_set)
    if is_maintenance:
        return [b for b in brand_list if b in oem_set]
    filtered = [b for b in brand_list if b in oem_set]
    return filtered or list(sole_oem)
