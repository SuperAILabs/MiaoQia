"""Pure domain policy for mega-program stem extraction and parent_projects relation classification.

Zero database or subsystem imports (R5 pure).
"""
from __future__ import annotations

import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import dice_3gram, normalize_core_title

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_SCOPE_STAGE_TAIL_RE = re.compile(
    r"(?:"
    r"第?[一二三四五六七八九十0-9]+(?:标段|标包|包件?|分包)"
    r"|标段[一二三四五六七八九十0-9]+"
    r"|[0-9]+号(?:市场|楼|栋|馆|区|地块|厂房|仓库)"
    r"|(?:配套|市政|数字|信息|公共|综合|交通)?基础设施"
    r"|配套设施|市政配套|附属工程|室外工程"
    r"|场地平整|土石方|基坑支护|桩基|地基处理"
    r"|机电安装|装饰装修|幕墙|智能化|弱电|消防|暖通|给排水|变配电|绿化景观|照明|绿化|道路|桥梁|管廊|管网"
    r"|隧道(?:第?[一二三四五六七八九十0-9]+期)?"
    r"|第三方检测监测服务"
    r"|第三方检测"
    r"|检测监测"
    r"|质量检测"
    r"|检验检测"
    r"|勘察设计施工总承包"
    r"|设计施工总承包"
    r"|设计采购施工总承包"
    r"|施工总承包"
    r"|工程总承包"
    r"|epco?"
    r"|全过程工程咨询"
    r"|造价咨询"
    r"|招标代理"
    r"|施工图审查"
    r"|施工监理"
    r"|工程监理"
    r"|监理"
    r"|工程咨询"
    r"|可研|可行性研究"
    r"|检测|监测|测绘|勘察|设计|审计|评估|施工|采购|服务|工程|项目"
    r")+$",
    re.IGNORECASE,
)

# Mega-program anchor: captures explicit "XXX项目(一期工程)" prefix when followed by sub-packages.
_PROGRAM_ANCHOR_RE = re.compile(
    r"^(.{4,36}?(?:项目(?:第?[一二三四五六七八九十0-9]+期)?(?:工程)?|工程(?:第?[一二三四五六七八九十0-9]+期)?))"
)
_ROOT_PHASE_TAIL_RE = re.compile(
    r"(?:项目(?:第?[一二三四五六七八九十0-9]+期)?(?:工程)?|第?[一二三四五六七八九十0-9]+期工程?)$"
)

_GENERIC_CITY_CATEGORY_RE = re.compile(
    r"^(?:20\d{2}年?)?(?:[\u4e00-\u9fff]{2,5}(?:省|市|区|县|镇|乡|街道|医院|大学|学院|学校|政府|中心|局|委|办))?"
    r"(?:年度|农村|城市|城区|园区|老旧小区|高标准农田|绿化|市政|园林|道路|管网|污水|水利|房建|装修|修缮|改造|维修|采购|建设|医疗设备|信息化|物业|项目|工程|设备|耗材|软件|服务)+$"
)
_GENERIC_ONLY_STEMS = frozenset({
    "招标项目",
    "采购项目",
    "建设工程",
    "市政工程",
    "改造工程",
    "维修工程",
    "提升改造工程",
    "道路改造工程",
    "管网改造工程",
    "污水处理厂",
    "第一人民医院",
    "第二人民医院",
    "人民医院",
    "中心医院",
    "中医医院",
    "妇幼保健院",
})


class ProgramStemPolicy:
    """Identifies shared multi-package investment program stems while guarding generic titles."""

    @staticmethod
    def _clean_text(title: str | None) -> str:
        if not isinstance(title, str) or not title.strip():
            return ""
        t = _canon.to_halfwidth_ascii(title).strip()
        return normalize_core_title(t) or t.lower()

    @classmethod
    def is_non_generic_stem(cls, stem: str | None) -> bool:
        if not isinstance(stem, str) or not stem:
            return False
        cjk_count = len(_CJK_RE.findall(stem))
        if cjk_count < 6 or len(stem) < 6:
            return False
        if stem in _GENERIC_ONLY_STEMS:
            return False
        if _GENERIC_CITY_CATEGORY_RE.fullmatch(stem):
            return False
        return True

    @classmethod
    def extract_program_stems(cls, title_or_core: str | None) -> tuple[str, ...]:
        """Return candidate non-generic stems from most specific program-phase stem to root stem."""
        base = cls._clean_text(title_or_core)
        if len(base) < 6:
            return ()

        cands: list[str] = []

        # 1. Strip trailing scope/package suffixes iteratively.
        stripped = base
        for _ in range(4):
            nxt = _SCOPE_STAGE_TAIL_RE.sub("", stripped).strip()
            if not nxt or nxt == stripped:
                break
            stripped = nxt
        if cls.is_non_generic_stem(stripped):
            cands.append(stripped)

        # 2. Extract explicit "XXX项目(X期工程)" anchor prefix if followed by extra sub-package qualifiers.
        if m := _PROGRAM_ANCHOR_RE.match(base):
            anchor = m.group(1)
            if len(anchor) < len(base) and cls.is_non_generic_stem(anchor):
                if anchor not in cands:
                    cands.append(anchor)

        # 3. Extract root program stem before "项目...期工程" / "工程...期".
        root_basis = cands[-1] if cands else stripped
        root = _ROOT_PHASE_TAIL_RE.sub("", root_basis).strip()
        # Require >= 7 CJK chars for a root prefix (strict enough for 广州国际商业港=7, blocks short generic stems).
        if root and len(_CJK_RE.findall(root)) >= 7 and cls.is_non_generic_stem(root) and root not in cands:
            cands.append(root)

        return tuple(cands)

    @classmethod
    def matches_same_program(
        cls,
        src_title: str | None,
        cand_title: str | None,
        *,
        src_scope: str = "main",
        cand_scope: str = "main",
    ) -> bool:
        """Return True when two notices/projects share a specific multi-package investment program stem."""
        s1_clean = cls._clean_text(src_title)
        s2_clean = cls._clean_text(cand_title)
        if len(s1_clean) < 8 or len(s2_clean) < 8:
            return False

        # Fast exact or 3-gram stem check for cross-scope pairs
        stems1 = cls.extract_program_stems(s1_clean)
        stems2 = cls.extract_program_stems(s2_clean)
        if not stems1 or not stems2:
            return False

        # Exact match on any non-generic extracted stem (handles 广州国际商业港 + 隧道/场地平整/2号市场/监理/检测)
        if set(stems1) & set(stems2):
            return True

        # High similarity (dice >= 0.85) on primary stripped stem for length >= 10
        p1, p2 = stems1[0], stems2[0]
        if len(p1) >= 10 and len(p2) >= 10 and dice_3gram(p1, p2) >= 0.85:
            return True

        # Allow one specific stem to have the other's non-generic root (>= 7 CJK chars) as strict prefix
        for a in stems1:
            for b in stems2:
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(_CJK_RE.findall(shorter)) >= 7 and longer.startswith(shorter):
                    return True

        return False

    @staticmethod
    def classify_relation(src_scope: str | None, cand_scope: str | None) -> str:
        s_scope = src_scope or "main"
        c_scope = cand_scope or "main"
        if s_scope != "main" and c_scope == "main":
            return "parent_main"
        if s_scope == "main" and c_scope != "main":
            return "child_ancillary"
        return "sibling_scope"
