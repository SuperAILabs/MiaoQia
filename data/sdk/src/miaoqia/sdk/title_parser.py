"""Pure deterministic three-part title structure parser for notices and projects.

Zero database or subsystem imports: safe across sdk, packs, domain-intelligence, and runtime_data.
Handles portal echo tails, top-level subproject delimiters (protecting EPC compound hyphens),
bare notice-type stem filtering, utility sub-lot detection, and core procurement subject isolation.
"""
from __future__ import annotations

import re

_PORTAL_TAIL_TAG_RE = re.compile(r"(?:\s*(?:【(?:电子标|网上招标|全流程电子标)】|\[(?:电子标|网上招标|全流程电子标)\]))+$")
_ECHO_TAIL_SPLIT_RE = re.compile(r"(?:\s*(?:--+|—+|–+|-)\s*)([^\-—–]{8,})$")
_SUBPROJECT_BRACKET_TAG_RE = re.compile(r"(?:\s*(?:【[^】]*】|\[[^\]]*\]))+$")
_REBID_STEM_TAG_RE = re.compile(
    r"(?:\s*[（(]\s*(?:第?[一二三四五六七八九十\d]+次|二次|三次|重招|重新招标|重新采购)\s*[）)])+$"
)
_SUBPROJECT_SUFFIX_RE = re.compile(
    r"(?:的)?"
    r"(?:公开|邀请|重新|二次|三次)?(?:竞争性磋商|竞争性谈判|单一来源|资格预审|拟中标|"
    r"中标[（(]?成交[）)]?候选人|中标候选人|成交候选人|中标[（(]?成交[）)]?(?:结果)?|"
    r"中标结果|成交结果|评标结果|定标结果|中标信息|成交信息|中选结果|中选|候选人信息|"
    r"最高投标限价|最高限价|招标控制价|控制价|未入围(?:公示|公告)?|"
    r"招标|采购|询比|磋商|谈判|询价|更正|变更|澄清|补遗|答疑|中标|成交|结果|合同|终止|废标|流标|验收)?"
    r"(?:邀请|结果|备案)?(?:公告|公示|通知书|通知|信息)?$"
    r"|的$"
)
_SUBPROJECT_NOISE_STEM_RE = re.compile(
    r"^(?:第?[一二三四五六七八九十0-9]+(?:次|标[包段])|二次|三次|重招|重新招标|更正|变更|澄清|补遗|答疑|延期|暂停|终止|废标|流标|补充|说明|附件"
    r"|最高(?:投标)?限价|招标控制价|控制价|未入围)$"
)
_GENERIC_PROC_STEM_RE = re.compile(
    r"^(?:(?:公开|邀请|竞争性)?(?:招标|采购|竞争性磋商|竞争性谈判|磋商|谈判|询价|询比|单一来源|资格预审)"
    r"|(?:中标|成交|中选)(?:结果|候选人|信息)?|评标结果|定标结果"
    r"|(?:工程|设计采购施工|施工)?总承包|结果)(?:公告|公示|通知书|通知|信息)?$"
)
_EPC_HYPHEN_LEFT_RE = re.compile(r"(?:勘察|设计|采购|施工|总承包|EPC|EPCO|安装|调试|试运行)$", re.IGNORECASE)
_EPC_HYPHEN_RIGHT_RE = re.compile(r"^(?:勘察|设计|采购|施工|总承包|EPC|EPCO|安装|调试|试运行)", re.IGNORECASE)
_UTILITY_SUBLOT_RE = re.compile(
    r"[（(]\s*(?:临时用电|临时用水|临水临电|临电|临水|施工用电|施工用水)\s*[）)]"
    r"|(?:临时用电|临时用水|临水临电)\s*(?:施工(?:总承包)?|工程|项目|招标|采购|中标|成交|候选人|结果|信息)?$"
)
_HOST_PROJECT_MATERIAL_RE = re.compile(
    r"^.{6,80}?(?:工程|项目)(?:[（(][^）)]{1,24}[）)])?(?:施工|总承包|EPC)"
    r"(?:第?[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十]+(?:标段?|包)"
    r"(?:[、，,及与和\s]*第?[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十]+(?:标段?|包))*|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ\d一二三四五六七八九十、，,\s]*(?:标段?|包))"
    r"(.{4,40}?(?:采购|招标|供应|供货)"
    r"(?:[（(][^）)]{1,24}[）)])?"
    r"(?:项目)?(?:(?:公开|邀请|竞争性)?(?:招标|采购|磋商|谈判|询价|询比|中标|成交|候选人|结果|更正|变更|澄清|终止|废标|流标|合同)(?:结果)?(?:公告|公示|通知书|信息)?)?)$"
)
_STRONG_DELIM_RE = re.compile(r"\s*(?:--+|[—–]+|：)\s*")
_SINGLE_HYPHEN_RE = re.compile(r"\s*-\s*")


def balanced_brackets(s: str) -> bool:
    """Return True when parentheses and square brackets are balanced."""
    pairs = {"(": ")", "（": "）", "[": "]", "【": "】"}
    closes = set(pairs.values())
    stack: list[str] = []
    for ch in s:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closes:
            if not stack or stack[-1] != ch:
                return False
            stack.pop()
    return not stack


def strip_portal_echo_tail(title: str) -> str:
    """Strip portal bracket tags and trailing project-title echo suffixes (e.g. '...-广州水环境...一期工程')."""
    t = _PORTAL_TAIL_TAG_RE.sub("", (title or "").strip()).strip()
    for _ in range(2):
        m = _ECHO_TAIL_SPLIT_RE.search(t)
        if not m:
            break
        tail = m.group(1).strip()
        prefix_part = t[: m.start()].strip()
        if len(tail) >= 8 and len(prefix_part) > len(tail) and prefix_part.startswith(tail):
            t = prefix_part
            continue
        break
    return t


def _valid_split_boundary(left: str, right: str) -> bool:
    return bool(
        left
        and right
        and re.match(r"[\u4e00-\u9fff）)\]】]$", left[-1])
        and re.match(r"[\u4e00-\u9fff（(\[【]", right[0])
        and balanced_brackets(left)
    )


def split_top_level_subproject(title: str) -> tuple[str, str] | None:
    """Split on a top-level subproject delimiter (depth == 0), prioritizing strong delimiters and guarding EPC hyphens."""
    cleaned = strip_portal_echo_tail(title)
    opens = {"(": ")", "（": "）", "[": "]", "【": "】"}
    closes = set(opens.values())

    def _scan(delim_re: re.Pattern[str], *, guard_epc: bool) -> tuple[str, str] | None:
        stack: list[str] = []
        n = len(cleaned)
        i = 0
        while i < n:
            ch = cleaned[i]
            if ch in opens:
                stack.append(opens[ch])
                i += 1
                continue
            if ch in closes:
                if stack and stack[-1] == ch:
                    stack.pop()
                i += 1
                continue
            if not stack:
                m = delim_re.match(cleaned[i:])
                if m:
                    left = cleaned[:i].rstrip()
                    right = cleaned[i + m.end() :].lstrip()
                    if _valid_split_boundary(left, right):
                        if guard_epc and _EPC_HYPHEN_LEFT_RE.search(left) and _EPC_HYPHEN_RIGHT_RE.match(right):
                            i += max(m.end(), 1)
                            continue
                        return left, right
            i += 1
        return None

    return _scan(_STRONG_DELIM_RE, guard_epc=False) or _scan(_SINGLE_HYPHEN_RE, guard_epc=True)


def normalize_subproject_stem(raw_tail: str, prefix: str = "") -> str | None:
    """Normalize a subproject tail into a clean lot stem, rejecting bare notice-type or control-price suffixes."""
    work = strip_portal_echo_tail(raw_tail.strip())
    if prefix:
        work = re.sub(r"(?:--+|—+|-)\s*" + re.escape(prefix) + r"$", "", work).strip()
    work = _SUBPROJECT_BRACKET_TAG_RE.sub("", work).strip()
    work = _REBID_STEM_TAG_RE.sub("", work).strip()
    work = re.sub(r"\s*[/／]\s*(?:标段|标包|包件|分包|包)$", "", work).strip()
    for _ in range(4):
        nxt = _SUBPROJECT_SUFFIX_RE.sub("", work).strip()
        if not nxt:
            return None
        if nxt == work:
            break
        work = _SUBPROJECT_BRACKET_TAG_RE.sub("", nxt).strip()
    work = re.sub(r"\s*[/／]\s*(?:标段|标包|包件|分包|包)$", "", work).strip()
    stem = _REBID_STEM_TAG_RE.sub("", _SUBPROJECT_BRACKET_TAG_RE.sub("", work).strip()).strip()
    if (
        len(stem) < 2
        or _SUBPROJECT_NOISE_STEM_RE.match(stem)
        or _GENERIC_PROC_STEM_RE.match(stem)
    ):
        return None
    return stem


def is_ancillary_utility_sublot_title(title: str | None) -> bool:
    """Return True if title refers to an ancillary temporary utility package (e.g. 临时用电) under a main project."""
    if not isinstance(title, str) or not title.strip():
        return False
    return bool(_UTILITY_SUBLOT_RE.search(strip_portal_echo_tail(title)))


def extract_core_subject_title_with_meta(title: str | None) -> tuple[str, bool]:
    """Isolate trailing material/goods subject preceded by a host construction lot prefix, returning (text, host_isolated)."""
    t = strip_portal_echo_tail(title or "")
    if not t:
        return "", False
    if (m := _HOST_PROJECT_MATERIAL_RE.match(t)) is not None:
        return m.group(1).strip(), True
    return t, False


def extract_core_subject_title(title: str | None) -> str:
    """Isolate the trailing material/goods purchase subject when preceded by a host construction標 prefix."""
    return extract_core_subject_title_with_meta(title)[0]


class TitleStructureParser:
    """Namespace facade for three-part procurement title parsing."""

    balanced_brackets = staticmethod(balanced_brackets)
    strip_portal_echo_tail = staticmethod(strip_portal_echo_tail)
    split_top_level_subproject = staticmethod(split_top_level_subproject)
    normalize_subproject_stem = staticmethod(normalize_subproject_stem)
    is_ancillary_utility_sublot_title = staticmethod(is_ancillary_utility_sublot_title)
    extract_core_subject_title_with_meta = staticmethod(extract_core_subject_title_with_meta)
    extract_core_subject_title = staticmethod(extract_core_subject_title)
