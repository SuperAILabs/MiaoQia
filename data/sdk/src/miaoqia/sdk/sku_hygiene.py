"""Pure deterministic SKU product-name hygiene helpers (R3/R5 pure, zero regex).

Shared across procurement pack extractors (``sku_guard.py``) and domain-intelligence
quote projection (``award_item_quotes.py``) so org-name column shifts and multi-item
trailing-"等" bundles are handled identically everywhere.
"""
from __future__ import annotations

_STRICT_CORP_ORG_SUFFIXES: tuple[str, ...] = (
    "有限责任公司",
    "股份有限公司",
    "集团有限公司",
    "有限公司",
    "合伙企业",
    "有限合伙",
    "普通合伙",
    "出版社",
    "事务所",
    "研究院",
    "设计院",
)

_INST_ORG_SUFFIXES: tuple[str, ...] = (
    "医院",
    "学院",
    "大学",
    "服务中心",
    "交易中心",
    "疾控中心",
    "预防控制中心",
    "卫生服务中心",
    "检验检测中心",
    "监测中心",
    "采购中心",
    "结算中心",
    "评估中心",
    "评审中心",
    "事务中心",
    "保障中心",
    "发展中心",
    "融媒体中心",
    "电化教育中心",
    "委员会",
    "局",
)

_ORG_NAME_SUFFIXES: tuple[str, ...] = _STRICT_CORP_ORG_SUFFIXES + _INST_ORG_SUFFIXES

_PRODUCT_EVIDENCE_WORDS: tuple[str, ...] = (
    "加工中心",
    "设备",
    "系统",
    "仪",
    "机",
    "软件",
    "平台",
    "耗材",
    "试剂",
    "服务",
    "工程",
    "材料",
    "家具",
    "车",
    "床",
    "柜",
    "灯",
    "泵",
    "阀",
    "网",
    "线",
    "缆",
)

_LEADING_BULLETS = "▲★●*•▪◆◇□■·-—–"


def _strip_trailing_org_paren(s: str) -> str:
    """Strip one optional trailing parenthetical branch/partnership qualifier."""
    if s.endswith(")") and "(" in s:
        base = s[: s.rfind("(")].strip()
        if base:
            return base
    if s.endswith("）") and "（" in s:
        base = s[: s.rfind("（")].strip()
        if base:
            return base
    return s


def is_org_name_column_shift(name: str | None) -> bool:
    """Return True when a parsed SKU ``item_name`` is a column-shifted organization name."""
    if not isinstance(name, str):
        return False
    s = name.strip()
    if not s:
        return False
    base = _strip_trailing_org_paren(s)
    if any(s.endswith(suf) or base.endswith(suf) for suf in _STRICT_CORP_ORG_SUFFIXES):
        return True
    if any(w in s for w in _PRODUCT_EVIDENCE_WORDS):
        return False
    return any(s.endswith(suf) for suf in _INST_ORG_SUFFIXES)


def clean_sku_item_name_with_flags(name: str | None) -> tuple[str | None, bool, str | None]:
    """Normalize a raw SKU ``item_name`` and return ``(cleaned, had_trailing_etc, reject_reason)``.

    Strips whitespace, leading bullet markers, and trailing ``"等"`` (when length >= 3).
    Returns ``cleaned=None`` when empty or when ``is_org_name_column_shift`` matches.
    """
    if not isinstance(name, str):
        return None, False, "empty_item_name"
    s = " ".join(name.split()).lstrip(_LEADING_BULLETS).strip()
    if not s:
        return None, False, "empty_item_name"
    if is_org_name_column_shift(s):
        return None, False, "org_name_column_shift"
    had_trailing_etc = False
    while len(s) >= 3 and s.endswith("等"):
        s = s[:-1].strip()
        had_trailing_etc = True
    if not s:
        return None, had_trailing_etc, "empty_item_name"
    if is_org_name_column_shift(s):
        return None, had_trailing_etc, "org_name_column_shift"
    return s, had_trailing_etc, None


def clean_sku_item_name(name: str | None) -> str | None:
    """Strip bullet markers and trailing ``'等'``; return ``None`` if empty or org-name shifted."""
    cleaned, _, _ = clean_sku_item_name_with_flags(name)
    return cleaned


class ValidProductNameSpec:
    """Pure specification validating SKU product names and optional unit comparability."""

    @staticmethod
    def validate(
        item_name: str | None,
        *,
        unit_norm: str | None = None,
        require_discrete_unit: bool = False,
    ) -> tuple[bool, str | None, str | None]:
        """Return ``(is_valid, cleaned_name, reject_reason)``."""
        cleaned, _, reject_reason = clean_sku_item_name_with_flags(item_name)
        if reject_reason is not None or cleaned is None:
            return False, None, reject_reason or "empty_item_name"
        if require_discrete_unit:
            u = (unit_norm or "").strip().lower()
            if not u or u == "unknown":
                return False, cleaned, "non_discrete_or_unknown_unit"
        return True, cleaned, None
