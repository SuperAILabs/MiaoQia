"""Single deterministic policy separating macro parent total-investment capex from procurement budget and max_price.

Zero database or subsystem imports: safe under R3/R5 across sdk, packs, evidence, and domain-intelligence.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from .taxonomy import is_pure_ancillary_title, is_service_budget_title

MACRO_TOTAL_INVESTMENT_LABELS: tuple[str, ...] = (
    "项目总投资",
    "工程总投资",
    "计划总投资",
    "批复总投资",
    "概算总投资",
    "总投资估算",
    "估算总投资",
    "投资总额",
    "总投资",
    "工程概算",
    "项目概算",
    "概算投资",
    "投资估算",
)
MACRO_TOTAL_INVESTMENT_RE = re.compile(
    r"(?:项目总投资|工程总投资|计划总投资|批复总投资|概算总投资|总投资估算|估算总投资|投资总额|总投资|工程概算|项目概算|概算投资|投资估算)"
)
PARENT_OVERVIEW_CONTRACT_RE = re.compile(
    r"(?:(?:起讫里程|全长|合同工期|总工期|计划完工日期|预计开工时间)[^。]{0,60}(?:合同金额|投标报价|中标金额|签约合同价))"
)
SELF_BUDGET_SCOPE_RE = re.compile(
    r"(?:本次招标|本次采购|本标段|本包|本批物资|本工程招标|本项目采购|合同估算价|招标控制价|最高投标限价|最高限价|预算金额|采购预算|招标预算)"
)
LOT1_OR_UNIT_RAW_RE = re.compile(
    r"(?:单价|控制单价|最高单价|每台|每套|每件|每项|每人|每月|每年|标段[一二三四五六七八九十\d]|包[一二三四五六七八九十\d]|/\s*(?:台|套|件|个|项|次|年|月|天|人|人天|平方米|㎡|米|公里|千米|吨|千克|kg|升|L)|元\s*/)"
)

SERVICE_BUDGET_OUTLIER_CNY = Decimal("500000000")
SMALL_FACILITY_OUTLIER_CNY = Decimal("2000000000")
_SMALL_FACILITY_TITLE_CUES: tuple[str, ...] = (
    "学校", "中学", "小学", "幼儿园", "运动场", "操场", "村", "社区", "厕所", "公厕", "路灯", "食堂", "宿舍",
)
_MAJOR_INFRA_EXEMPT_CUES: tuple[str, ...] = (
    "城中村", "高速", "铁路", "地铁", "轨道", "轨道交通", "机场", "航道", "港口", "码头", "跨海",
    "水库", "枢纽", "大桥", "特大桥", "隧道", "引水", "调水", "输水", "核电", "水电", "电站", "抽水蓄能",
    "变电站", "换流站", "开发区", "产业园", "新区", "片区", "城市更新", "EPC总承包", "工程总承包",
)
_WORKS_PROJECT_CUES: tuple[str, ...] = (
    "建设项目", "建设工程", "改造工程", "新建工程", "扩建工程", "改扩建", "施工总承包", "工程总承包", "市政工程", "道路工程", "公路工程", "水利工程",
)
_SMALL_ORDER_EXEMPT_CUES: tuple[str, ...] = (
    "网上超市", "电子卖场", "协议供货", "商城直购", "政采云超市", "徽采商城", "徽采云", "竞价超市", "定点直购", "电子商城", "网上商城",
    "零星", "维修", "维保", "保养", "检测", "测绘", "评估", "咨询", "审计", "监理", "代理", "印刷", "耗材", "配件",
)
_TITLE_MULTI_LOT_ENUM_RE = re.compile(
    r"(?:[（(【\[]\s*(?:第\s*[0-9一二三四五六七八九十A-Za-z]+\s*(?:采购包|合同包|标段|标包|包件|分包|标项|包)|(?:采购包|合同包|标段|标包|包件|分包|标项|包)\s*[0-9一二三四五六七八九十A-Za-z]+)"
    r"(?:\s*[、,，及和与~～\-至]\s*(?:第\s*[0-9一二三四五六七八九十A-Za-z]+\s*(?:采购包|合同包|标段|标包|包件|分包|标项|包)|(?:采购包|合同包|标段|标包|包件|分包|标项|包)?\s*[0-9一二三四五六七八九十A-Za-z]+))+\s*[）)】\]]"
    r"|第\s*[0-9一二三四五六七八九十]+\s*(?:采购包|合同包|标段|标包|包件|分包|标项|包)(?:\s*[、,，]\s*第\s*[0-9一二三四五六七八九十]+\s*(?:采购包|合同包|标段|标包|包件|分包|标项|包))+)"
)


def _to_pos_cny_decimal(raw: object) -> Decimal | None:
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() and raw > Decimal(0) else None
    if isinstance(raw, dict):
        cur = raw.get("currency")
        if cur is not None and str(cur).strip().upper() not in ("", "CNY", "RMB", "人民币"):
            return None
        val = raw.get("value")
    else:
        val = raw
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() and d > Decimal(0) else None


def is_macro_total_investment_context(
    label_text: str = "",
    prefix_text: str = "",
    suffix_text: str = "",
) -> bool:
    """Return True when surrounding KV label/prefix/suffix marks parent macro capex rather than tender budget."""
    combined_pre = f"{label_text or ''} {prefix_text or ''}".strip()
    if PARENT_OVERVIEW_CONTRACT_RE.search(combined_pre):
        return True
    macro_matches = list(MACRO_TOTAL_INVESTMENT_RE.finditer(combined_pre))
    if not macro_matches:
        return False
    last_macro = macro_matches[-1].end()
    self_matches = list(SELF_BUDGET_SCOPE_RE.finditer(combined_pre))
    last_self = self_matches[-1].end() if self_matches else -1
    if last_macro > last_self:
        return True
    if suffix_text and "其中" in suffix_text:
        return True
    return False


_SPECIALTY_SUBPACKAGE_RE = re.compile(
    r"(?:电梯|幕墙|智能化|消防|景观|绿化|装饰|装修|精装|暖通|机电|亮化|弱电|门窗|钢结构|防水|桩基|土石方|监理|造价|检测|勘察|设计)"
    r"(?:分包|专业分包|专业工程|工程|施工|采购|标段|标包|包)"
)
_WHOLE_PROJECT_EPC_EXEMPT_TOKENS = (
    "EPC", "EPCO", "工程总承包", "施工总承包",
    "设计-施工总承包", "设计—施工总承包", "设计/施工总承包", "设计、施工总承包", "设计施工总承包",
    "设计-采购-施工", "设计—采购—施工", "设计/采购/施工", "设计、采购、施工", "设计采购施工",
)


def is_specialty_subpackage_title(title: str | None) -> bool:
    """Return True when title describes a specialty subpackage whose notice should not inherit parent total capex."""
    if not isinstance(title, str) or not title.strip():
        return False
    if is_pure_ancillary_title(title):
        return True
    has_explicit_subpkg = ("分包" in title) or ("专业分包" in title)
    if not has_explicit_subpkg and any(tok in title or tok in title.upper() for tok in _WHOLE_PROJECT_EPC_EXEMPT_TOKENS):
        return False
    return bool(_SPECIALTY_SUBPACKAGE_RE.search(title))


def is_implausible_service_budget(
    budget: object,
    title: str,
    max_price: object = None,
) -> bool:
    """Reject >= 500M CNY parent project total investments attached to pure supervision/consulting/design budgets."""
    bval = _to_pos_cny_decimal(budget)
    if bval is None or bval < SERVICE_BUDGET_OUTLIER_CNY:
        return False
    if not (is_pure_ancillary_title(title or "") or is_service_budget_title(title or "")):
        return False
    mp = _to_pos_cny_decimal(max_price)
    if mp is not None and bval <= mp * Decimal("5"):
        return False
    return True


def is_inflated_macro_budget_vs_max_price(
    budget: object,
    max_price: object,
    title: str,
    *,
    raw_budget_text: str = "",
) -> bool:
    """Unified notice+lot guard catching parent macro total investment / overview budget inflated over max_price."""
    bval = _to_pos_cny_decimal(budget)
    mp = _to_pos_cny_decimal(max_price)
    if bval is None or mp is None:
        return False
    raw_b = raw_budget_text or (str(budget.get("raw") or "") if isinstance(budget, dict) else "")
    if raw_b and MACRO_TOTAL_INVESTMENT_RE.search(raw_b) and not re.search(r"本次招标|本标段|本包", raw_b):
        if bval > mp * Decimal("2"):
            return True
    if is_service_budget_title(title or "") and bval > mp * Decimal("20"):
        return True
    if is_pure_ancillary_title(title or "") and bval >= Decimal("500000000") and bval > mp * Decimal("5"):
        return True
    return False


def should_prefer_max_price(
    budget_val: object,
    max_price_val: object,
    *,
    budget_raw: str = "",
    mp_raw: str = "",
    norm_proc_cat: str | None = None,
    total_lots: int = 1,
    max_price_is_full_project: bool = False,
) -> bool:
    """Single SSOT decision choosing max_price over an inflated/macro budget for display and search parity."""
    if total_lots > 1 and not max_price_is_full_project:
        return False
    b_dec = _to_pos_cny_decimal(budget_val)
    mp_dec = _to_pos_cny_decimal(max_price_val)
    if b_dec is None or mp_dec is None or mp_dec < Decimal("10000"):
        return False
    if mp_raw and LOT1_OR_UNIT_RAW_RE.search(mp_raw):
        return False
    budget_is_macro = bool(budget_raw and MACRO_TOTAL_INVESTMENT_RE.search(budget_raw))
    if b_dec > mp_dec * Decimal("10") and not budget_is_macro:
        return False
    if budget_is_macro and b_dec > mp_dec * Decimal("1.05"):
        return True
    if b_dec > mp_dec * Decimal("1.5"):
        return True
    if norm_proc_cat == "works" and b_dec > mp_dec * Decimal("1.15"):
        return True
    return False


class MoneySanityPolicy:
    """Single-authority money plausibility policy shared across extraction, notice projection, and award lines."""

    @staticmethod
    def is_implausible_small_facility_amount(val: object, title: str | None) -> bool:
        d = _to_pos_cny_decimal(val)
        if d is None or d < SMALL_FACILITY_OUTLIER_CNY:
            return False
        t = title or ""
        return any(c in t for c in _SMALL_FACILITY_TITLE_CUES) and not any(e in t for e in _MAJOR_INFRA_EXEMPT_CUES)

    @staticmethod
    def is_implausible_unscaled_works_amount(
        val: object,
        raw_text: str | None,
        title: str | None,
        *,
        proc_cat: str | None = None,
    ) -> bool:
        """Reject < 10,000 CNY amounts on civil construction projects (omitted '万元' unit on works contracts)."""
        d = _to_pos_cny_decimal(val)
        if d is None or not (Decimal("0") < d < Decimal("10000")):
            return False
        raw_s = (raw_text or "").strip()
        if any(u in raw_s for u in ("万", "亿")):
            return False
        t = title or ""
        is_works = proc_cat == "works" or any(w in t for w in _WORKS_PROJECT_CUES)
        if not is_works:
            return False
        return not any(ex in t for ex in _SMALL_ORDER_EXEMPT_CUES)

    @staticmethod
    def has_unsplit_multilot_title_mismatch(title: str | None, actual_lot_count: int) -> bool:
        """Return True when title explicitly lists >=2 packages (e.g. '采购包1、2、3') but lots collapsed to 1."""
        if actual_lot_count != 1 or not title:
            return False
        return bool(_TITLE_MULTI_LOT_ENUM_RE.search(title))


class NoticeAmountSlotPolicy:
    """Facade exposing canonical procurement amount slot separation rules."""

    MACRO_TOTAL_INVESTMENT_LABELS = MACRO_TOTAL_INVESTMENT_LABELS
    MACRO_TOTAL_INVESTMENT_RE = MACRO_TOTAL_INVESTMENT_RE
    SELF_BUDGET_SCOPE_RE = SELF_BUDGET_SCOPE_RE
    LOT1_OR_UNIT_RAW_RE = LOT1_OR_UNIT_RAW_RE
    is_macro_total_investment_context = staticmethod(is_macro_total_investment_context)
    is_specialty_subpackage_title = staticmethod(is_specialty_subpackage_title)
    is_implausible_service_budget = staticmethod(is_implausible_service_budget)
    is_inflated_macro_budget_vs_max_price = staticmethod(is_inflated_macro_budget_vs_max_price)
    should_prefer_max_price = staticmethod(should_prefer_max_price)
    is_implausible_small_facility_amount = MoneySanityPolicy.is_implausible_small_facility_amount
    is_implausible_unscaled_works_amount = MoneySanityPolicy.is_implausible_unscaled_works_amount
    has_unsplit_multilot_title_mismatch = MoneySanityPolicy.has_unsplit_multilot_title_mismatch
