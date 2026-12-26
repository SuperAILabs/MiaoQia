"""Pure domain extraction, unit/model normalization, and zero-fabrication comparability for dom_award_item_quotes.

Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import re
import unicodedata
from typing import Any

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.sku_hygiene import clean_sku_item_name_with_flags
from miaoqia.sdk.zh import parse_strict_grouped_decimal

from .award_lines import (
    _CROCKFORD32,
    _clean_uscc,
    _safe_org_id,
    _valid_ev_ref,
    canonical_lot_key,
)
from .notice_projection import (
    MAX_CNY_AMOUNT,
    _cny_decimal,
    _positive_decimal,
    _safe_org_names,
    _split_brands_safe,
    _text_value,
    collect_canonical_brands_from_parts,
    extract_notice_current,
)

_DISCRETE_UNIT_ALIASES: dict[str, str] = {
    "台": "台",
    "台/套": "台",
    "台、套": "台",
    "台(套)": "台",
    "台（套）": "台",
    "套": "套",
    "件": "件",
    "个": "个",
    "pcs": "个",
    "盒": "盒",
    "支": "支",
    "瓶": "瓶",
    "包": "包",
    "箱": "箱",
    "条": "条",
    "张": "张",
    "块": "块",
    "把": "把",
    "辆": "辆",
    "架": "架",
    "艘": "艘",
    "只": "只",
    "副": "副",
    "双": "双",
    "对": "对",
    "份": "份",
    "组": "组",
    "根": "根",
    "节": "节",
    "孔": "孔",
    "片": "片",
    "米": "米",
    "m": "米",
    "千米": "千米",
    "km": "千米",
    "平方米": "平方米",
    "m2": "平方米",
    "㎡": "平方米",
    "立方米": "立方米",
    "m3": "立方米",
    "㎥": "立方米",
    "升": "升",
    "l": "升",
    "毫升": "毫升",
    "ml": "毫升",
    "克": "克",
    "g": "克",
    "千克": "千克",
    "公斤": "千克",
    "kg": "千克",
    "吨": "吨",
    "t": "吨",
    "袋": "袋",
    "桶": "桶",
    "罐": "罐",
    "卷": "卷",
    "本": "本",
    "册": "册",
    "枚": "枚",
    "粒": "粒",
    "人份": "人份",
    "测试": "测试",
    "管": "管",
    "板": "板",
}

_DISCRETE_UNIT_CANONICAL: frozenset[str] = frozenset(_DISCRETE_UNIT_ALIASES.values())
_CURRENCY_OR_RATE_TOKENS: frozenset[str] = frozenset({
    "元", "万元", "亿元", "人民币", "rmb", "cny", "%", "％", "折", "‰",
    "单价(元)", "单价（元）", "单价(万元)", "单价（万元）", "金额(元)", "金额（元）",
})
_NON_COMPARABLE_SERVICE_UNITS: frozenset[str] = frozenset({
    "批", "项", "宗", "包件", "标段", "分包", "次", "年", "月", "日", "天", "人天", "人月", "期", "户",
})
_BUNDLED_OR_SERVICE_RE = re.compile(
    r"一批|打包|整体|总承包|总价包干|配套设施|按实结算|暂估|预算|均摊|按比例|分摊"
    r"|集中采购|集中配送|配送及相关|设备租赁|租赁项目|托管服务|检测车|体检车|救护车|采血车|巡逻车|移动.{0,4}车"
)
_SMALL_PACK_UNITS: frozenset[str] = frozenset({"盒", "支", "瓶", "包", "片"})
_SMALL_PACK_UNVERIFIED_MAX_CNY = Decimal("100000")
_MASS_VOLUME_UNITS: frozenset[str] = frozenset({"克", "千克", "吨", "升", "毫升"})
_EQUIPMENT_CATEGORIES: frozenset[str] = frozenset({
    "medical_equipment", "it_software", "security_weak_current", "office_equipment", "industrial_equipment",
})
_MASS_VOLUME_CONSUMABLE_ITEM_RE = re.compile(
    r"试剂|气体|液体|药|油|粉|沙|石|钢|铁|铜|铝|管|线|缆|纸|胶|漆|煤|料|水|耗材|溶剂|溶液"
    r"|氧气|医用氧|氮气|氩气|氦气|二氧化碳"
)
_PROJECT_TITLE_ITEM_SUFFIX_RE = re.compile(r"(?:采购项目|建设项目|改造工程|施工项目|招标项目)$")
_MODEL_WS_RE = re.compile(r"[\s\-_/]+")
_MODEL_ATT_PAREN_RE = re.compile(r"[（(]\s*(?:具体|详细)?详见[^)）]*[)）]")
_MODEL_ATT_TAIL_RE = re.compile(r"[，,;；]\s*(?:其他|具体|详细)?详见.*$")
_MODEL_PARTIAL_WRAP_RE = re.compile(r"^部分投标产品规格型号[（(](.+)[)）]$")
_MODEL_PLACEHOLDERS: frozenset[str] = frozenset({
    "定制", "按需定制", "来样定制", "非标定制", "非标",
    "国标", "国家标准", "行标", "行业标准", "企标", "企业标准",
    "标准", "标准型", "标准版", "标准配置",
    "常规", "常规型", "通用", "通用型",
    "详见附件", "具体详见附件", "见附件", "详见投标文件", "详见响应文件", "详见招标文件",
    "无", "无型号", "暂无", "不适用", "进口", "国产",
    "N/A", "NA", "NONE", "NULL", "UNKNOWN", "CUSTOM",
})
_MODEL_PLACEHOLDER_RE = re.compile(
    r"^(?:按|根据|符合)?(?:招标|采购|合同|技术|谈判|磋商|询价)?文件(?:要求|规定|标准).*$"
    r"|^(?:具体|详细)?详见.*$"
    r"|^(?:按需|非标|来样)?定制(?:款|版|型|品)?$"
    r"|^[\W_]+$"
)
_ORDINAL_ITEM_RE = re.compile(
    r"^(?:[\s()（）【】\[\].,，、\-—_:：;；0-9①-⑳⑴-⒇]+|"
    r"[第(（]?(?:序号)?\s*[一二三四五六七八九十百千万0-9]+\s*(?:项|条|包|标段|分包|[、.)）])?|"
    r"(?:标段|标包|包件|分包|标项|采购包|合同包)\s*[一二三四五六七八九十百千万0-9A-Za-z]+)$"
)
_INVALID_ITEM_HEADERS: frozenset[str] = frozenset({
    "产品名称", "货物名称", "设备名称", "主要标的名称", "标的名称", "品目名称", "名称",
})
_MODEL_QUALIFIER_TAIL_RE = re.compile(
    r"[（(]\s*(?:含税|不含税|未税|人民币|含安装(?:包|费)?|不含安装|国产|进口|标配|标准版|基础版|黑色|白色|灰色|银色)\s*[)）]\s*$"
)
_MODEL_CHINESE_PRODUCT_TAIL_RE = re.compile(
    r"(?<=[A-Za-z0-9])\s*(?:机架式?服务器|塔式服务器|刀片服务器|交换机|路由器|防火墙|工作站|台式机|笔记本电脑?|打印机|复印机|扫描仪|显示器|投影仪|一体机|摄像机|空调|监护仪|超声|彩超|呼吸机|麻醉机|除颤仪|心电图机|内窥镜)\s*$"
)
_UNIT_QUALIFIER_TAIL_RE = re.compile(r"[（(]\s*(?:含税|不含税|未税|人民币|约|折合)\s*[)）]\s*$")
_MULTI_MODEL_SPLIT_RE = re.compile(r"[、，,;；]|(?:\s+(?:和|及|与)\s+)")
_MODEL_SINGLE_CODE_RE = re.compile(r"[A-Za-z0-9]{2,}")
_COMBINED_SPACE_BRAND_MODEL_RE = re.compile(r"^([\u4e00-\u9fff]{2,8})\s+([A-Za-z0-9].+)$")
_ASCII_MODEL_TOKEN_RE = re.compile(r"^[A-Za-z]{0,8}[0-9][A-Za-z0-9.\-_/()\s]*$|[A-Za-z]{2,}[\s\-_]?[0-9]|^(?:DJI|HUAWEI|MINDRAY|PHILIPS|SIEMENS|OLYMPUS)\b", re.IGNORECASE)
_HAS_ALNUM_RE = re.compile(r"[0-9A-Za-z]")
_PURE_ASCII_ALNUM_RE = re.compile(r"^[0-9A-Za-z.\-_/]+$")
_ORIGIN_PLACE_SUFFIXES: frozenset[str] = frozenset({
    "中国", "国产", "进口", "美国", "德国", "日本", "瑞士", "英国", "法国", "瑞典", "荷兰", "丹麦",
    "以色列", "韩国", "芬兰", "北京", "上海", "深圳", "广州", "杭州", "苏州", "成都", "南京",
})


def deterministic_quote_id(
    fact_id: str,
    fact_version: int,
    quote_source: str,
    row_ordinal: int,
    attachment_sha256: str | None = None,
) -> str:
    """Derive deterministic 'aiq_' ULID-shaped primary key."""
    key = f"miaoqia:award_item_quote:v1:{fact_id}:{fact_version}:{quote_source}:{attachment_sha256 or ''}:{row_ordinal}"
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return "aiq_" + "".join(_CROCKFORD32[b & 31] for b in digest[:26])


def normalize_unit(raw: str | None) -> str:
    """Normalize SKU measurement/pricing unit; return 'unknown' if empty, currency/rate, or unlisted noise."""
    if not isinstance(raw, str):
        return "unknown"
    txt = unicodedata.normalize("NFKC", raw).strip().lower()
    txt = _UNIT_QUALIFIER_TAIL_RE.sub("", txt).strip()
    txt = re.sub(r"^(?:元|万元|亿元)\s*[/／]\s*", "", txt)
    txt = txt.strip("()（）[]【】 \t/／")
    if not txt or txt in _CURRENCY_OR_RATE_TOKENS:
        return "unknown"
    if txt in _DISCRETE_UNIT_ALIASES:
        return _DISCRETE_UNIT_ALIASES[txt]
    if txt in _NON_COMPARABLE_SERVICE_UNITS:
        return f"svc:{txt}"
    return "unknown"


def is_discrete_unit(unit_norm: str) -> bool:
    return bool(unit_norm and unit_norm in _DISCRETE_UNIT_CANONICAL)


_PROJECT_TITLE_SUBSTRS: tuple[str, ...] = (
    "采购项目", "招标项目", "建设项目", "施工项目", "改造工程", "服务项目", "工程项目",
)
_NON_SKU_WELFARE_SUBSTRS: tuple[str, ...] = (
    "生日蛋糕", "蛋糕券", "提货券", "慰问品", "月饼券",
)
_APPAREL_OR_AGRI_SUBSTRS: tuple[str, ...] = (
    "有机肥", "化肥", "复合肥", "农药", "种子", "凉鞋", "皮鞋", "衬衣", "衬衫",
    "制服", "被装", "工作服", "校服", "工装", "鞋帽", "服装",
)
_BUILDING_MATERIAL_CUES: tuple[str, ...] = (
    "水泥", "钢筋", "混凝土", "砂石", "管材", "沥青", "瓷砖", "型材", "建材", "涂料", "防水", "保温", "玻璃", "钢材",
)
_TIER_C_BAD_BRAND_SUFFIXES: tuple[str, ...] = (
    "平台", "系统", "软件", "设备", "仪器", "施工", "工程", "服务", "项目", "方案",
)


def _infer_tax_regime_from_texts(texts: Sequence[str | None]) -> str:
    for raw in texts:
        if not isinstance(raw, str) or not raw.strip():
            continue
        t = raw.strip()
        if "代理" in t or "保证金" in t:
            continue
        if any(k in t for k in ("不含税", "未税", "除税", "税前")):
            return "tax_excluded"
        if ("%" in t or "％" in t) and ("增值税" in t or "税率" in t):
            return "vat_rate_stated"
        if any(k in t for k in ("含税", "价税合计", "包税", "含增值税", "含一切税", "含全部税")):
            return "tax_included"
    return "unknown"


def _is_invalid_item_name(raw: str | None) -> bool:
    if not isinstance(raw, str):
        return True
    txt = unicodedata.normalize("NFKC", raw).strip()
    if not txt or txt in _INVALID_ITEM_HEADERS:
        return True
    if _PROJECT_TITLE_ITEM_SUFFIX_RE.search(txt):
        return True
    stripped_tail = txt.rstrip(")）").strip()
    if any(tok in stripped_tail for tok in _PROJECT_TITLE_SUBSTRS):
        return True
    if any(tok in txt for tok in _NON_SKU_WELFARE_SUBSTRS):
        return True
    return bool(_ORDINAL_ITEM_RE.fullmatch(txt))


def _clean_model_surface(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    txt = unicodedata.normalize("NFKC", raw).strip()
    if not txt:
        return None
    if wrap := _MODEL_PARTIAL_WRAP_RE.fullmatch(txt):
        txt = wrap.group(1).strip()
    txt = _MODEL_ATT_PAREN_RE.sub("", txt)
    txt = _MODEL_ATT_TAIL_RE.sub("", txt).strip()
    txt = _MODEL_QUALIFIER_TAIL_RE.sub("", txt).strip()
    txt = re.sub(r"^(?:品牌[及与/]?)?型号[：:]\s*", "", txt).strip()
    txt = _MODEL_CHINESE_PRODUCT_TAIL_RE.sub("", txt).strip()
    txt = txt.strip("、，,;；:：/ ")
    return txt or None


def _is_multi_model(raw: str | None) -> bool:
    """Detect strings bundling 2+ distinct model codes (e.g. 'Voluson Expert 20 、Vivid E95')."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    txt = unicodedata.normalize("NFKC", raw).strip()
    parts = [p.strip() for p in _MULTI_MODEL_SPLIT_RE.split(txt) if p.strip()]
    if len(parts) < 2:
        # Reject multi-component colon-labeled bundles (e.g. '主机:YZYT74094显示器:YZYD24009').
        if txt.count(":") >= 2:
            cjk_colon_segments = sum(
                1 for seg in txt.split(":")[:-1]
                if seg and ("\u4e00" <= seg[-1] <= "\u9fff")
            )
            if cjk_colon_segments >= 2:
                codes = {
                    re.sub(r"[\s\-_]", "", m.group(0).upper())
                    for m in _MODEL_SINGLE_CODE_RE.finditer(txt)
                    if any(ch.isdigit() for ch in m.group(0))
                }
                if len(codes) >= 2:
                    return True
        # Also catch explicit slash-separated multi-models where both sides look like full model codes (e.g. 'N15/N17').
        slash_parts = [p.strip() for p in re.split(r"\s*[/／]\s*", txt) if p.strip()]
        if (
            len(slash_parts) == 2
            and all(re.search(r"[0-9]", p) and re.search(r"[A-Za-z]", p) and len(p) >= 3 for p in slash_parts)
            and len({re.sub(r"[\s\-_]", "", p.upper()) for p in slash_parts}) == 2
            and not re.fullmatch(r"[A-Za-z]{1,4}[0-9]{1,3}", slash_parts[1]) is None
            and slash_parts[0][:1].upper() == slash_parts[1][:1].upper()
        ):
            return True
        # Catch spaced slash with two distinct multi-word model names (e.g. 'Voluson Expert 20 / Vivid E95').
        spaced_slash = [p.strip() for p in re.split(r"\s+[/／]\s+", txt) if p.strip()]
        if len(spaced_slash) >= 2 and all(re.search(r"[0-9]", p) and len(p) >= 4 for p in spaced_slash):
            return len({p.upper() for p in spaced_slash}) >= 2
        return False
    model_like = [
        p for p in parts
        if _MODEL_SINGLE_CODE_RE.search(p)
        and (re.search(r"[0-9]", p) or len(re.findall(r"[A-Z]{2,}", p)) >= 1)
    ]
    return len({re.sub(r"[\s\-_]", "", p.upper()) for p in model_like}) >= 2


def normalize_model(raw: str | None) -> str | None:
    cleaned = _clean_model_surface(raw)
    if not cleaned:
        return None
    folded = re.sub(r"\s+", "", cleaned)
    if folded.upper() in _MODEL_PLACEHOLDERS or _MODEL_PLACEHOLDER_RE.fullmatch(folded):
        return None
    txt = _MODEL_WS_RE.sub("", cleaned.upper())
    if not txt or txt in _MODEL_PLACEHOLDERS or _MODEL_PLACEHOLDER_RE.fullmatch(txt):
        return None
    return txt[:64]


def normalize_item_name(raw: str) -> str:
    txt = unicodedata.normalize("NFKC", raw or "").strip().lower()
    txt = re.sub(r"\s+", "", txt)
    return txt or "unknown"


def _dec_quant4(val: Decimal | None) -> Decimal | None:
    if val is None or val <= 0 or val > MAX_CNY_AMOUNT:
        return None
    try:
        return val.quantize(Decimal("0.0001"))
    except InvalidOperation:
        return None


def _qty_decimal(raw: object) -> tuple[Decimal | None, str | None]:
    if not isinstance(raw, dict):
        return None, None
    v_str = raw.get("value")
    if v_str is None:
        return None, None
    d = parse_strict_grouped_decimal(v_str)
    if d is None or not d.is_finite() or d <= 0:
        return None, None
    unit_raw = str(raw.get("unit_raw") or raw.get("unit") or "").strip() or None
    return d.quantize(Decimal("0.0001")), unit_raw


def evaluate_comparability(
    *,
    item_name: str,
    brand_canonical: str | None,
    model_norm: str | None,
    spec_raw: str | None,
    quantity_value: Decimal | None,
    quantity_unit_norm: str,
    raw_unit_price_cny: Decimal | None,
    unit_price_unit_norm: str,
    total_price_cny: Decimal | None,
    unit_price_evidence_ref: str | None,
    total_price_evidence_ref: str | None,
    is_multi_brand: bool = False,
    is_multi_model: bool = False,
    is_placeholder_model: bool = False,
    force_bundled: bool = False,
    categories: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Enforce zero-fabrication comparability rules (AGENTS.md Section 6).

    Never divides total_price by quantity when quantity != 1 or unit is bundled/unknown.
    """
    scope_blob = " ".join(x for x in (item_name, spec_raw or "") if x)
    is_bundled_text = bool(force_bundled or _BUNDLED_OR_SERVICE_RE.search(scope_blob))
    is_equip_cat = bool(set(categories) & _EQUIPMENT_CATEGORIES)
    is_mass_vol_consumable = bool(_MASS_VOLUME_CONSUMABLE_ITEM_RE.search(item_name))

    arithmetic_checked = False
    arithmetic_consistent: bool | None = None
    if (
        raw_unit_price_cny is not None
        and quantity_value is not None
        and total_price_cny is not None
        and total_price_cny > 0
    ):
        arithmetic_checked = True
        expected_total = quantity_value * raw_unit_price_cny
        tol = max(Decimal("1.0"), total_price_cny * Decimal("0.015"))
        arithmetic_consistent = abs(expected_total - total_price_cny) <= tol

    if raw_unit_price_cny is not None:
        if arithmetic_checked and arithmetic_consistent is False:
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "arithmetic_mismatch",
                "arithmetic_checked": True,
                "arithmetic_consistent": False,
            }
        if is_multi_brand or is_multi_model or is_bundled_text:
            is_lump_sum = unit_price_unit_norm in _NON_COMPARABLE_SERVICE_UNITS
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "line_total_only" if is_lump_sum else "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "bundled_or_pro_rata_scope",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        if not is_discrete_unit(unit_price_unit_norm):
            is_lump_sum = unit_price_unit_norm in _NON_COMPARABLE_SERVICE_UNITS
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "line_total_only" if is_lump_sum else "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "non_discrete_or_unknown_unit",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        if (
            unit_price_unit_norm in _SMALL_PACK_UNITS
            and raw_unit_price_cny > _SMALL_PACK_UNVERIFIED_MAX_CNY
            and (arithmetic_consistent is not True or quantity_unit_norm != unit_price_unit_norm)
        ):
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "bundled_or_pro_rata_scope",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        if (
            unit_price_unit_norm in _MASS_VOLUME_UNITS
            and is_equip_cat
            and not is_mass_vol_consumable
        ):
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "equipment_mass_volume_unit_mismatch",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        if is_placeholder_model and model_norm is None:
            return {
                "unit_price_cny": raw_unit_price_cny,
                "unit_price_unit_norm": unit_price_unit_norm,
                "unit_price_evidence_ref": unit_price_evidence_ref,
                "price_basis": "explicit_unit_price",
                "is_comparable_unit_price": False,
                "comparability_reason": "placeholder_model_custom",
                "arithmetic_checked": arithmetic_checked,
                "arithmetic_consistent": arithmetic_consistent,
            }
        return {
            "unit_price_cny": raw_unit_price_cny,
            "unit_price_unit_norm": unit_price_unit_norm,
            "unit_price_evidence_ref": unit_price_evidence_ref,
            "price_basis": "explicit_unit_price",
            "is_comparable_unit_price": True,
            "comparability_reason": "explicit_discrete_unit_price",
            "arithmetic_checked": arithmetic_checked,
            "arithmetic_consistent": arithmetic_consistent,
        }

    if total_price_cny is not None:
        if (
            quantity_value is not None
            and quantity_value == Decimal("1")
            and is_discrete_unit(quantity_unit_norm)
            and (brand_canonical or model_norm)
            and not is_multi_brand
            and not is_multi_model
            and not is_bundled_text
        ):
            if (
                quantity_unit_norm in _MASS_VOLUME_UNITS
                and is_equip_cat
                and not is_mass_vol_consumable
            ):
                return {
                    "unit_price_cny": total_price_cny,
                    "unit_price_unit_norm": quantity_unit_norm,
                    "unit_price_evidence_ref": total_price_evidence_ref,
                    "price_basis": "explicit_qty1_item_total",
                    "is_comparable_unit_price": False,
                    "comparability_reason": "equipment_mass_volume_unit_mismatch",
                    "arithmetic_checked": True,
                    "arithmetic_consistent": True,
                }
            if is_placeholder_model and model_norm is None:
                return {
                    "unit_price_cny": total_price_cny,
                    "unit_price_unit_norm": quantity_unit_norm,
                    "unit_price_evidence_ref": total_price_evidence_ref,
                    "price_basis": "explicit_qty1_item_total",
                    "is_comparable_unit_price": False,
                    "comparability_reason": "placeholder_model_custom",
                    "arithmetic_checked": True,
                    "arithmetic_consistent": True,
                }
            return {
                "unit_price_cny": total_price_cny,
                "unit_price_unit_norm": quantity_unit_norm,
                "unit_price_evidence_ref": total_price_evidence_ref,
                "price_basis": "explicit_qty1_item_total",
                "is_comparable_unit_price": True,
                "comparability_reason": "verified_qty1_single_sku_total",
                "arithmetic_checked": True,
                "arithmetic_consistent": True,
            }
        return {
            "unit_price_cny": None,
            "unit_price_unit_norm": "unknown",
            "unit_price_evidence_ref": None,
            "price_basis": "line_total_only",
            "is_comparable_unit_price": False,
            "comparability_reason": "no_explicit_unit_price_never_divide",
            "arithmetic_checked": False,
            "arithmetic_consistent": None,
        }

    return {
        "unit_price_cny": None,
        "unit_price_unit_norm": "unknown",
        "unit_price_evidence_ref": None,
        "price_basis": "unpriced",
        "is_comparable_unit_price": False,
        "comparability_reason": "unpriced_item",
        "arithmetic_checked": False,
        "arithmetic_consistent": None,
    }


_GLUED_SERIES_PREFIXES: tuple[tuple[str, str], ...] = (
    ("cloudengine", "华为"),
    ("matrice", "大疆"),
    ("huawei", "华为"),
    ("mindray", "迈瑞"),
    ("dji", "大疆"),
)


def _match_glued_series_brand_model(raw: str | None) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw).strip())
    low = compact.lower()
    for pref, canon_brand in _GLUED_SERIES_PREFIXES:
        if low.startswith(pref) and len(compact) > len(pref):
            rem = compact[len(pref):].lstrip(" -_/")
            if rem and re.search(r"[0-9]", rem):
                return canon_brand, rem
    return None


def _resolve_single_brand_canonical(
    *,
    brand_raw: str | None,
    item_name: str,
    model_raw: str | None,
    is_medical: bool,
) -> str | None:
    brands, _ = collect_canonical_brands_from_parts(
        raw_brand_parts=[brand_raw] if brand_raw else [],
        item_names=[item_name] if item_name else [],
        raw_model_parts=[model_raw] if model_raw else [],
        is_medical=is_medical,
    )
    if brands:
        return brands[0]
    inferred = _canon.infer_brand_from_model(model_raw, is_medical=is_medical)
    if inferred:
        return inferred
    if item_name:
        inferred_item = _canon.infer_brand_from_model(item_name, is_medical=is_medical)
        if inferred_item:
            return inferred_item
    for cand in (brand_raw, model_raw):
        if (gm := _match_glued_series_brand_model(cand)) is not None:
            return gm[0]
    if brand_raw and not _canon.is_junk_brand(brand_raw, is_medical=is_medical):
        norm = _canon.normalize_brand(brand_raw, is_medical=is_medical)
        cand_b = norm or brand_raw.strip()
        if _canon.classify_brand(cand_b, is_medical=is_medical).tier == "A":
            return cand_b
        if item_name and cand_b.replace(" ", "").lower() == item_name.replace(" ", "").lower():
            return None
        if cand_b.endswith(_TIER_C_BAD_BRAND_SUFFIXES):
            return None
        return cand_b
    return None


_BRAND_SPLIT_RE = re.compile(r"[、，,;；/／+]+|(?:\s+(?:and|&|和|及|与)\s+)")
_HAS_MODEL_INDICATOR_RE = re.compile(r"[0-9]|(?:^|[\s\-_/])[A-Za-z0-9\-_]{2,}(?:[\s\-_/]|$)")


def _extract_leading_brand_model_pair(brand_raw: str | None) -> tuple[str, str] | None:
    if not isinstance(brand_raw, str):
        return None
    txt = unicodedata.normalize("NFKC", brand_raw).strip()
    if m := _COMBINED_SPACE_BRAND_MODEL_RE.fullmatch(txt):
        return m.group(1).strip(), m.group(2).strip()
    return None


def _strip_brand_prefix_from_model(
    model_raw: str | None,
    *,
    brand_raw: str | None,
    brand_canonical: str | None,
    is_medical: bool,
) -> str | None:
    cleaned = _clean_model_surface(model_raw)
    if not cleaned:
        return None
    prefixes: list[str] = []
    seen_p: set[str] = set()
    candidates = [brand_canonical, brand_raw]
    if brand_canonical:
        candidates.extend(_canon.expand_brand_aliases(brand_canonical, is_medical=is_medical))
    for cand in candidates:
        if isinstance(cand, str):
            c = unicodedata.normalize("NFKC", cand).strip()
            if c and c.lower() not in seen_p:
                seen_p.add(c.lower())
                prefixes.append(c)
    prefixes.sort(key=len, reverse=True)

    cur = cleaned
    for _ in range(2):
        cur_low = cur.lower()
        changed = False
        for pref in prefixes:
            pref_low = pref.lower()
            if not cur_low.startswith(pref_low) or len(cur) <= len(pref):
                continue
            rem = cur[len(pref):]
            if rem[0] in "、，,/\t\n\r·:：- ":
                cand_rem = rem.lstrip("、，,/\t\n\r·:：- ")
                if cand_rem:
                    cur = cand_rem
                    changed = True
                    break
            elif re.fullmatch(r"[\u4e00-\u9fff]{2,}", pref) and _HAS_ALNUM_RE.search(rem):
                cur = rem.strip()
                changed = True
                break
            elif (
                len(pref) >= 2
                and pref.isascii()
                and pref.isalnum()
                and len(rem) >= 2
                and re.search(r"[0-9]", rem)
                and not _canon.is_junk_brand(pref, is_medical=is_medical)
            ):
                cur = rem.strip()
                changed = True
                break
        if not changed:
            break
    return cur or None


def _clean_inline_ws(val: str | None) -> str | None:
    if not isinstance(val, str):
        return None
    s = " ".join(val.split())
    return s or None


def _resolve_brand_and_model(
    *,
    brand_raw: str | None,
    model_raw: str | None,
    item_name: str,
    is_medical: bool,
) -> tuple[str | None, str | None, bool]:
    eff_brand_raw = unicodedata.normalize("NFKC", " ".join(brand_raw.split())).strip() if isinstance(brand_raw, str) and brand_raw.strip() else None
    eff_model_raw = _clean_model_surface(_clean_inline_ws(model_raw))
    is_multi_brand = False
    stripped_leading_brand = False

    if eff_brand_raw:
        # Guard legitimate single brands like B&K / J&J before splitting.
        single_canon = _canon.classify_brand(eff_brand_raw, is_medical=is_medical)
        if single_canon.tier != "A":
            canon_all, _ = collect_canonical_brands_from_parts(
                raw_brand_parts=[eff_brand_raw],
                item_names=[],
                raw_model_parts=[],
                is_medical=is_medical,
            )
            if len(canon_all) >= 2:
                is_multi_brand = True
        sep_parts = [p.strip() for p in _BRAND_SPLIT_RE.split(eff_brand_raw) if p.strip()]
        if not is_multi_brand and len(sep_parts) >= 2 and single_canon.tier != "A":
            canon_brands, _ = collect_canonical_brands_from_parts(
                raw_brand_parts=[eff_brand_raw],
                item_names=[],
                raw_model_parts=[],
                is_medical=is_medical,
            )
            if len(canon_brands) >= 2:
                is_multi_brand = True
            elif (
                len(sep_parts) == 2
                and len(sep_parts[0]) <= 16
                and _HAS_MODEL_INDICATOR_RE.search(sep_parts[1])
                and _canon.classify_brand(sep_parts[1], is_medical=is_medical).tier != "A"
                and (
                    not eff_model_raw
                    or eff_model_raw == eff_brand_raw
                    or _clean_model_surface(brand_raw) == eff_model_raw
                    or eff_model_raw.startswith(sep_parts[0])
                )
            ):
                eff_brand_raw = sep_parts[0]
                eff_model_raw = _clean_model_surface(sep_parts[1])
                stripped_leading_brand = True
            else:
                non_junk_parts = [
                    p for p in sep_parts
                    if p not in _ORIGIN_PLACE_SUFFIXES
                    and not _canon.is_junk_brand(p, is_medical=is_medical)
                    and not (re.search(r"[0-9]", p) and _PURE_ASCII_ALNUM_RE.fullmatch(p))
                ]
                resolved_identities: list[str] = []
                seen_ids: set[str] = set()
                for p in non_junk_parts:
                    p_cls = _canon.classify_brand(p, is_medical=is_medical)
                    if p_cls.tier == "A" and p_cls.canonical:
                        ident = p_cls.canonical
                    else:
                        ident = (_canon.normalize_brand(p, is_medical=is_medical) or p).strip().lower()
                    if ident and ident not in seen_ids:
                        seen_ids.add(ident)
                        resolved_identities.append(ident)
                if len(resolved_identities) == 1 and len(non_junk_parts) >= 2:
                    p0_cls = _canon.classify_brand(non_junk_parts[0], is_medical=is_medical)
                    if p0_cls.tier == "A" and p0_cls.canonical:
                        eff_brand_raw = p0_cls.canonical
                    else:
                        eff_brand_raw = canon_brands[0] if len(canon_brands) == 1 else non_junk_parts[0]
                    is_multi_brand = False
                elif len(resolved_identities) >= 2:
                    is_multi_brand = True
        elif not is_multi_brand and (pair := _extract_leading_brand_model_pair(eff_brand_raw)):
            b_part, m_part = pair
            if not eff_model_raw or eff_model_raw == eff_brand_raw or eff_model_raw.startswith(eff_brand_raw):
                eff_brand_raw = b_part
                eff_model_raw = _clean_model_surface(m_part)
                stripped_leading_brand = True

    if is_multi_brand:
        return None, normalize_model(eff_model_raw), True

    # Also detect when model_raw itself is prefixed by an unregistered CJK brand + '、' + model code
    # when brand_raw is missing or matches that prefix.
    if eff_model_raw and "、" in eff_model_raw:
        m_parts = [p.strip() for p in eff_model_raw.split("、", 1)]
        if (
            len(m_parts) == 2
            and m_parts[0]
            and m_parts[1]
            and re.fullmatch(r"[\u4e00-\u9fff]{2,8}", m_parts[0])
            and _HAS_MODEL_INDICATOR_RE.search(m_parts[1])
            and (not eff_brand_raw or eff_brand_raw == m_parts[0] or _canon.normalize_brand(m_parts[0], is_medical=is_medical) == _canon.normalize_brand(eff_brand_raw, is_medical=is_medical))
        ):
            eff_brand_raw = eff_brand_raw or m_parts[0]
            eff_model_raw = m_parts[1]
            stripped_leading_brand = True

    brand_canonical = _resolve_single_brand_canonical(
        brand_raw=eff_brand_raw,
        item_name=item_name,
        model_raw=eff_model_raw,
        is_medical=is_medical,
    )
    if not stripped_leading_brand:
        if (gm := _match_glued_series_brand_model(eff_model_raw)) is not None and (
            brand_canonical is None or brand_canonical == gm[0]
        ):
            brand_canonical = brand_canonical or gm[0]
            eff_model_raw = gm[1]
        eff_model_raw = _strip_brand_prefix_from_model(
            eff_model_raw,
            brand_raw=eff_brand_raw,
            brand_canonical=brand_canonical,
            is_medical=is_medical,
        )
    model_norm = normalize_model(eff_model_raw)
    if model_norm is not None:
        b_fold = {
            x for x in (
                normalize_model(brand_canonical),
                normalize_model(eff_brand_raw),
                normalize_model(brand_raw),
                normalize_model(item_name),
            ) if x
        }
        if model_norm in b_fold:
            model_norm = None
    return brand_canonical, model_norm, is_multi_brand


def derive_province_code(region_code: str | None) -> str | None:
    """Derive 6-digit XX0000 province code from a 6-digit administrative region code."""
    if isinstance(region_code, str):
        rc = region_code.strip()
        if len(rc) == 6 and rc.isdigit():
            return f"{rc[:2]}0000"
    return None


_DELIVERY_SCOPE_NOISE_CUES: tuple[str, ...] = ("公告", "公示", "中标结果", "成交结果", "项目（第", "项目(第")
_DELIVERY_SCOPE_EQUIP_ONLY_CUES: tuple[str, ...] = (
    "裸机", "不含安装", "不包安装", "不含运输", "不含运费", "不包运输", "不包运费", "仅供货",
)
_DELIVERY_SCOPE_INSTALLED_CUES: tuple[str, ...] = (
    "安装调试", "安装、调试", "安装及调试", "上门安装", "含安装", "包安装", "免费安装", "负责安装",
    "交钥匙", "采购及安装", "供货及安装", "采购、安装", "供货、安装", "运输安装", "运输及安装", "配送安装",
)
_DELIVERY_SCOPE_WARRANTY_NEGATIONS: tuple[str, ...] = ("不含质保", "不包质保")
_DELIVERY_SCOPE_WARRANTY_CUES: tuple[str, ...] = (
    "免费质保", "质保期", "免费保修", "保修期", "原厂质保", "含质保", "含培训", "维保", "售后服务", "质保",
)
_DELIVERY_SCOPE_DELIVERED_CUES: tuple[str, ...] = (
    "送货上门", "含运输", "含运费", "到货验收", "交付验收", "送货至", "运至指定地点", "货物交付", "配送至",
)


def canonicalize_delivery_scope(
    raw_scope: str | None,
    *,
    spec_raw: str | None = None,
    item_name: str | None = None,
) -> str | None:
    """Normalize raw delivery/service text strictly into a closed 4-value canonical enum (or None)."""
    candidates: list[str] = []
    if isinstance(raw_scope, str) and raw_scope.strip():
        rs = raw_scope.strip()
        if not any(tok in rs for tok in _DELIVERY_SCOPE_NOISE_CUES) and not (rs.count("）") > rs.count("（") and "项目" in rs):
            if rs in ("delivered_and_installed", "delivered_with_warranty", "delivered_only", "equipment_only"):
                return rs
            candidates.append(rs)
    fallback = " ".join(x.strip() for x in (spec_raw, item_name) if isinstance(x, str) and x.strip())
    if fallback:
        candidates.append(fallback)
    for txt in candidates:
        if any(tok in txt for tok in _DELIVERY_SCOPE_EQUIP_ONLY_CUES):
            return "equipment_only"
        if any(tok in txt for tok in _DELIVERY_SCOPE_INSTALLED_CUES):
            return "delivered_and_installed"
        if not any(neg in txt for neg in _DELIVERY_SCOPE_WARRANTY_NEGATIONS) and any(tok in txt for tok in _DELIVERY_SCOPE_WARRANTY_CUES):
            return "delivered_with_warranty"
        if any(tok in txt for tok in _DELIVERY_SCOPE_DELIVERED_CUES):
            return "delivered_only"
    return None


def build_item_quote_row(
    *,
    fact_id: str,
    fact_version: int,
    snapshot_ref: str,
    revision_ref: str,
    source_id: str,
    notice_type: str,
    project_id: str | None,
    cluster_id: str | None,
    lot_key_norm: str,
    quote_source: str,
    row_ordinal: int,
    item_dict: dict[str, Any],
    winner_name: str | None,
    winner_org_id: str | None,
    winner_evidence_ref: str | None,
    buyer_name: str | None,
    buyer_org_id: str | None,
    region_code: str | None,
    province_code: str | None,
    categories: list[str],
    published_at: datetime | None,
    observed_at: datetime,
    is_medical: bool,
    is_stage_active: bool = True,
    is_project_active: bool = True,
    is_content_dup: bool = False,
    attachment_sha256: str | None = None,
    attachment_name: str | None = None,
    parser_version: str | None = None,
) -> dict[str, Any] | None:
    raw_item_name = _text_value(item_dict.get("name"))
    item_name, had_trailing_etc, reject_reason = clean_sku_item_name_with_flags(raw_item_name)
    if reject_reason is not None or not item_name or _is_invalid_item_name(item_name):
        return None
    norm_item_cmp = "".join(item_name.split()).lower()
    for org_cand in (winner_name, buyer_name):
        if isinstance(org_cand, str) and org_cand.strip():
            org_clean = _canon.clean_org_name(org_cand) or org_cand.strip()
            norm_org = "".join(org_clean.split()).lower()
            norm_org_raw = "".join(org_cand.strip().split()).lower()
            if norm_item_cmp and (norm_item_cmp == norm_org or norm_item_cmp == norm_org_raw):
                return None
            if len(norm_org) >= 4 and norm_org in norm_item_cmp and len(norm_item_cmp) <= len(norm_org) + 6:
                return None
    winner_name = _clean_inline_ws(winner_name)
    buyer_name = _clean_inline_ws(buyer_name)
    brand_raw = _clean_inline_ws(_text_value(item_dict.get("brand")))
    model_raw = _clean_inline_ws(_text_value(item_dict.get("model")))
    spec_raw = _clean_inline_ws(_text_value(item_dict.get("spec")))
    brand_canonical, model_norm, is_multi_brand = _resolve_brand_and_model(
        brand_raw=brand_raw,
        model_raw=model_raw,
        item_name=item_name,
        is_medical=is_medical,
    )
    is_multi_model = _is_multi_model(model_raw)

    mfr_obj = item_dict.get("manufacturer")
    mfr_name = None
    mfr_org_id = None
    if isinstance(mfr_obj, dict):
        mfr_name = _clean_inline_ws(mfr_obj.get("name_raw"))
        mfr_org_id = (mfr_obj.get("org_id") or "").strip() or _safe_org_id(
            _canon.clean_org_name(mfr_name) if mfr_name else None,
            _clean_uscc(mfr_obj.get("uscc")),
        )

    qty_val, qty_unit_raw = _qty_decimal(item_dict.get("quantity"))
    qty_unit_raw = _clean_inline_ws(qty_unit_raw)
    qty_unit_norm = normalize_unit(qty_unit_raw)

    up_cny = _dec_quant4(_positive_decimal(_cny_decimal(item_dict.get("unit_price"))))
    up_unit_raw = _clean_inline_ws(_text_value(item_dict.get("unit_price_unit")))
    up_unit_norm = normalize_unit(up_unit_raw) if up_cny is not None else "unknown"
    inherited_qty_unit = False
    if up_cny is not None and up_unit_norm == "unknown" and is_discrete_unit(qty_unit_norm):
        up_unit_norm = qty_unit_norm
        inherited_qty_unit = True
    tp_cny = _dec_quant4(_positive_decimal(_cny_decimal(item_dict.get("total_price"))))
    _hw_unit_cats = _EQUIPMENT_CATEGORIES - {"it_software"}
    _up_raw_currency_only = not up_unit_raw or (
        unicodedata.normalize("NFKC", up_unit_raw).strip("()（）[]【】 \t/／").lower() in _CURRENCY_OR_RATE_TOKENS
        or unicodedata.normalize("NFKC", up_unit_raw).strip().lower() in _CURRENCY_OR_RATE_TOKENS
    )
    _has_core_product_proxy = any(
        isinstance(t, str) and "核心产品" in t
        for t in (item_name, model_raw, spec_raw)
    )
    if (
        up_cny is not None
        and up_unit_norm == "unknown"
        and qty_unit_norm == "unknown"
        and not qty_unit_raw
        and _up_raw_currency_only
        and qty_val is not None
        and qty_val >= Decimal(1)
        and qty_val == qty_val.to_integral_value()
        and tp_cny is not None
        and tp_cny > Decimal(0)
        and abs(qty_val * up_cny - tp_cny) <= max(Decimal("1.00"), tp_cny * Decimal("0.015"))
        and brand_canonical is not None
        and model_norm is not None
        and not model_norm.endswith("系列")
        and not _has_core_product_proxy
        and not is_multi_brand
        and not is_multi_model
        and not had_trailing_etc
        and bool(set(categories) & _hw_unit_cats)
        and not any(
            sw in item_name
            for sw in (
                "软件许可", "授权许可", "软件订阅", "维保", "运维", "维修",
                "改造", "工程", "施工", "租赁", "服务", "一批", "配套", "耗材", "试剂",
            )
        )
    ):
        up_unit_norm = "台"
        qty_unit_norm = "台"
        inherited_qty_unit = True

    up_ev = _valid_ev_ref(item_dict.get("unit_price"))
    tp_ev = _valid_ev_ref(item_dict.get("total_price"))
    comp = evaluate_comparability(
        item_name=item_name,
        brand_canonical=brand_canonical,
        model_norm=model_norm,
        spec_raw=spec_raw,
        quantity_value=qty_val,
        quantity_unit_norm=qty_unit_norm,
        raw_unit_price_cny=up_cny,
        unit_price_unit_norm=up_unit_norm,
        total_price_cny=tp_cny,
        unit_price_evidence_ref=up_ev,
        total_price_evidence_ref=tp_ev,
        is_multi_brand=is_multi_brand,
        is_multi_model=is_multi_model,
        force_bundled=had_trailing_etc,
        is_placeholder_model=bool(
            any(
                isinstance(raw_v, str)
                and raw_v.strip()
                and (
                    unicodedata.normalize("NFKC", raw_v).strip().upper() in _MODEL_PLACEHOLDERS
                    or bool(_MODEL_PLACEHOLDER_RE.fullmatch(unicodedata.normalize("NFKC", raw_v).strip()))
                )
                for raw_v in (
                    (_clean_model_surface(model_raw) or model_raw) if isinstance(model_raw, str) else None,
                    spec_raw if not model_norm else None,
                    brand_raw if not brand_canonical else None,
                )
            )
            and model_norm is None
        ),
        categories=categories,
    )
    eff_up_unit_raw = (
        (up_unit_raw if not inherited_qty_unit else (qty_unit_raw or up_unit_raw))
        if comp["price_basis"] == "explicit_unit_price"
        else (qty_unit_raw if comp["price_basis"] == "explicit_qty1_item_total" else None)
    )

    tax_reg = str(item_dict.get("tax_regime") or "unknown").strip()
    if tax_reg not in ("tax_included", "tax_excluded", "vat_rate_stated", "unknown"):
        tax_reg = "unknown"
    if tax_reg == "unknown":
        up_raw_txt = item_dict.get("unit_price", {}).get("raw") if isinstance(item_dict.get("unit_price"), dict) else None
        tp_raw_txt = item_dict.get("total_price", {}).get("raw") if isinstance(item_dict.get("total_price"), dict) else None
        tax_reg = _infer_tax_regime_from_texts([
            up_raw_txt, tp_raw_txt, model_raw, spec_raw,
            _text_value(item_dict.get("unit_price_unit")),
            _text_value(item_dict.get("delivery_scope")),
        ])
    delivery_scope = canonicalize_delivery_scope(
        _text_value(item_dict.get("delivery_scope")),
        spec_raw=spec_raw,
        item_name=item_name,
    )
    eff_categories = list(categories)
    if (
        "building_materials" in eff_categories
        and any(tok in item_name for tok in _APPAREL_OR_AGRI_SUBSTRS)
        and not any(cue in item_name for cue in _BUILDING_MATERIAL_CUES)
    ):
        eff_categories = [c for c in eff_categories if c != "building_materials"]

    return {
        "quote_id": deterministic_quote_id(
            fact_id, fact_version, quote_source, row_ordinal, attachment_sha256,
        ),
        "fact_id": fact_id,
        "fact_version": int(fact_version),
        "snapshot_ref": snapshot_ref,
        "revision_ref": revision_ref,
        "source_id": source_id,
        "notice_type": notice_type,
        "project_id": project_id,
        "cluster_id": cluster_id,
        "lot_key_norm": lot_key_norm,
        "quote_source": quote_source,
        "attachment_sha256": attachment_sha256,
        "attachment_name": attachment_name,
        "parser_version": parser_version,
        "row_ordinal": int(row_ordinal),
        "item_name": item_name,
        "item_name_norm": normalize_item_name(item_name),
        "brand_raw": brand_raw,
        "brand_canonical": brand_canonical,
        "model_raw": model_raw,
        "model_norm": model_norm,
        "spec_raw": spec_raw,
        "manufacturer_name": mfr_name,
        "manufacturer_org_id": mfr_org_id,
        "winner_name": winner_name,
        "winner_org_id": winner_org_id,
        "buyer_name": buyer_name,
        "buyer_org_id": buyer_org_id,
        "region_code": region_code,
        "province_code": (province_code.strip() if isinstance(province_code, str) and province_code.strip() else None)
        or derive_province_code(region_code),
        "categories": eff_categories,
        "published_at": published_at,
        "observed_at": observed_at,
        "quantity_value": qty_val,
        "quantity_unit_raw": qty_unit_raw,
        "quantity_unit_norm": qty_unit_norm,
        "unit_price_cny": comp["unit_price_cny"],
        "unit_price_unit_raw": eff_up_unit_raw,
        "unit_price_unit_norm": comp["unit_price_unit_norm"],
        "total_price_cny": tp_cny,
        "tax_regime": tax_reg,
        "delivery_scope": delivery_scope,
        "price_basis": comp["price_basis"],
        "is_comparable_unit_price": bool(comp["is_comparable_unit_price"]),
        "comparability_reason": comp["comparability_reason"],
        "arithmetic_checked": bool(comp["arithmetic_checked"]),
        "arithmetic_consistent": comp["arithmetic_consistent"],
        "is_stage_active": bool(is_stage_active),
        "is_project_active": bool(is_project_active),
        "is_content_dup": bool(is_content_dup),
        "item_evidence_ref": _valid_ev_ref(item_dict.get("name")),
        "brand_evidence_ref": _valid_ev_ref(item_dict.get("brand")),
        "model_evidence_ref": _valid_ev_ref(item_dict.get("model")) or _valid_ev_ref(item_dict.get("spec")),
        "unit_price_evidence_ref": comp["unit_price_evidence_ref"],
        "total_price_evidence_ref": tp_ev,
        "winner_evidence_ref": winner_evidence_ref,
    }


def extract_body_item_quotes(
    fact: dict,
    *,
    source_id: str,
    fact_version: int,
    snapshot_ref: str,
    revision_ref: str,
    cluster_id: str | None = None,
    project_id: str | None = None,
    is_content_dup: bool = False,
    published_at_override: datetime | None = None,
    portal_published_on: object = None,
    first_observed_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Extract independent SKU quote rows from active `award` (`awarded_items`) and `contract` (`contract.items`) facts."""
    nt = str(fact.get("notice_type") or "").strip().lower()
    if nt not in ("award", "contract"):
        return []
    fact_id = str(fact["id"])
    proj_in = fact if fact.get("recorded_at") else {**fact, "recorded_at": fact.get("observed_at")}
    proj = extract_notice_current(
        proj_in,
        source_id=source_id,
        first_observed_at=first_observed_at,
        portal_published_on=portal_published_on,
    )
    pub_at = published_at_override if isinstance(published_at_override, datetime) else proj["published_at"]
    obs_at = proj["observed_at"] or datetime.now(timezone.utc)
    buyer_obj = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    buyer_name = (buyer_obj.get("name_raw") or "").strip() or proj.get("buyer_name")
    buyer_org_id = (buyer_obj.get("org_id") or "").strip() or _safe_org_id(
        _canon.clean_org_name(buyer_name) if buyer_name else None,
        _clean_uscc(buyer_obj.get("uscc")),
    )
    cats = list(proj.get("categories") or ())
    is_medical = "medical_equipment" in cats or "medical_consumables" in cats
    region_code = proj.get("region_code")
    province_code = proj.get("province_code") or derive_province_code(region_code)

    rows: list[dict[str, Any]] = []
    ordinal = 0

    fact_tax_raws: list[str | None] = [proj.get("title") or _text_value(fact.get("title"))]
    if isinstance(fact.get("award_amount"), dict):
        fact_tax_raws.append(fact["award_amount"].get("raw"))
    if isinstance(fact.get("contract"), dict) and isinstance(fact["contract"].get("amount"), dict):
        fact_tax_raws.append(fact["contract"]["amount"].get("raw"))
    fact_tax_fallback = _infer_tax_regime_from_texts(fact_tax_raws)

    def _cond_delivery_text(cond: object) -> str | None:
        if not isinstance(cond, dict):
            return None
        parts = [
            _text_value(cond.get(k))
            for k in ("scope", "delivery_period", "delivery_location")
        ]
        joined = " ".join(p for p in parts if p)
        return joined or None

    if nt == "award":
        seen_quote_sigs: set[tuple[str, str, str, str, str]] = set()
        for lot in fact.get("lots") or ():
            if not isinstance(lot, dict):
                continue
            lk_norm = canonical_lot_key(lot.get("lot_key"))
            lot_cond = lot.get("conditions") if isinstance(lot.get("conditions"), dict) else {}
            lot_tax_raws = [
                lot["award_amount"].get("raw") if isinstance(lot.get("award_amount"), dict) else None,
                _text_value(lot_cond.get("contract_pricing")),
                _text_value(lot_cond.get("payment_terms")),
                _text_value(lot_cond.get("scope")),
            ]
            lot_tax = _infer_tax_regime_from_texts(lot_tax_raws)
            lot_del = _cond_delivery_text(lot_cond)
            for key in ("bid_results", "winners"):
                for br in lot.get(key) or ():
                    if not isinstance(br, dict):
                        continue
                    if br.get("is_winner") is False or br.get("result_kind") == "framework_shortlist":
                        continue
                    if key == "bid_results" and br.get("stage") != "award":
                        continue
                    bidder_obj = br.get("bidder") if isinstance(br.get("bidder"), dict) else {}
                    w_names = _safe_org_names(bidder_obj)
                    w_name = w_names[0] if w_names else None
                    w_org_id = (bidder_obj.get("org_id") or "").strip() or _safe_org_id(
                        _canon.clean_org_name(w_name) if w_name else None,
                        _clean_uscc(bidder_obj.get("uscc")),
                    )
                    w_ev = _valid_ev_ref(bidder_obj)
                    br_items = [x for x in (br.get("awarded_items") or ()) if isinstance(x, dict)]
                    br_price = br.get("price") if isinstance(br.get("price"), dict) else None
                    for aitem in br_items:
                        eff_item = aitem
                        # Recover explicit inline "单价：X ... 总价：Y" from br.price.raw when arithmetic verifies qty*X==Y (ZERO division!).
                        if (
                            len(br_items) == 1
                            and "unit_price" not in aitem
                            and isinstance(br_price, dict)
                            and isinstance(br_price.get("raw"), str)
                            and "单价" in br_price["raw"]
                            and "总价" in br_price["raw"]
                        ):
                            raw_pr = br_price["raw"]
                            idx_up = raw_pr.find("单价")
                            idx_tp = raw_pr.find("总价")
                            if 0 <= idx_up < idx_tp:
                                from miaoqia.sdk.zh import parse_money as _pm
                                up_parsed = _pm(raw_pr[idx_up:idx_tp])
                                tp_parsed = _pm(raw_pr[idx_tp:])
                                qty_val, _qr = _qty_decimal(aitem.get("quantity"))
                                if up_parsed and tp_parsed and qty_val is not None and qty_val > 0:
                                    up_dec = parse_strict_grouped_decimal(up_parsed[0])
                                    tp_dec = parse_strict_grouped_decimal(tp_parsed[0])
                                    if (
                                        up_dec is not None and up_dec > 0
                                        and tp_dec is not None and tp_dec > 0
                                        and abs(qty_val * up_dec - tp_dec) / tp_dec <= Decimal("0.015")
                                    ):
                                        eff_item = dict(aitem)
                                        pr_prov = br_price.get("prov")
                                        eff_item["unit_price"] = {"value": str(up_dec), "currency": "CNY", "prov": pr_prov}
                                        if "total_price" not in eff_item:
                                            eff_item["total_price"] = {"value": str(tp_dec), "currency": "CNY", "prov": pr_prov}
                        if "tax_regime" not in eff_item or eff_item.get("tax_regime") in (None, "unknown"):
                            br_tax = _infer_tax_regime_from_texts([br_price.get("raw") if isinstance(br_price, dict) else None])
                            eff_tax = br_tax if br_tax != "unknown" else (lot_tax if lot_tax != "unknown" else fact_tax_fallback)
                            if eff_tax != "unknown":
                                eff_item = dict(eff_item) if eff_item is aitem else eff_item
                                eff_item["tax_regime"] = eff_tax
                        if not _text_value(eff_item.get("delivery_scope")) and lot_del:
                            eff_item = dict(eff_item) if eff_item is aitem else eff_item
                            eff_item["delivery_scope"] = lot_del
                        row = build_item_quote_row(
                            fact_id=fact_id,
                            fact_version=fact_version,
                            snapshot_ref=snapshot_ref,
                            revision_ref=revision_ref,
                            source_id=source_id,
                            notice_type="award",
                            project_id=project_id,
                            cluster_id=cluster_id,
                            lot_key_norm=lk_norm,
                            quote_source="body_item",
                            row_ordinal=ordinal,
                            item_dict=eff_item,
                            winner_name=w_name,
                            winner_org_id=w_org_id,
                            winner_evidence_ref=w_ev,
                            buyer_name=buyer_name,
                            buyer_org_id=buyer_org_id,
                            region_code=region_code,
                            province_code=province_code,
                            categories=cats,
                            published_at=pub_at,
                            observed_at=obs_at,
                            is_medical=is_medical,
                            is_content_dup=is_content_dup,
                        )
                        if row is not None:
                            q_sig = (
                                str(row.get("item_name_norm") or ""),
                                str(row.get("brand_canonical") or ""),
                                str(row.get("model_norm") or ""),
                                str(row.get("unit_price_cny") or row.get("total_price_cny") or ""),
                                str(w_name or ""),
                            )
                            if q_sig in seen_quote_sigs:
                                continue
                            seen_quote_sigs.add(q_sig)
                            rows.append(row)
                            ordinal += 1
    elif nt == "contract" and isinstance(fact.get("contract"), dict):
        ctr = fact["contract"]
        supp_obj = ctr.get("supplier") if isinstance(ctr.get("supplier"), dict) else {}
        s_names = _safe_org_names(supp_obj)
        s_name = s_names[0] if s_names else None
        s_org_id = (supp_obj.get("org_id") or "").strip() or _safe_org_id(
            _canon.clean_org_name(s_name) if s_name else None,
            _clean_uscc(supp_obj.get("uscc")),
        )
        s_ev = _valid_ev_ref(supp_obj)
        lots = [l for l in (fact.get("lots") or ()) if isinstance(l, dict)]
        lk_norm = canonical_lot_key(lots[0].get("lot_key")) if len(lots) == 1 else "1"
        ctr_cond = ctr.get("conditions") if isinstance(ctr.get("conditions"), dict) else {}
        ctr_tax = _infer_tax_regime_from_texts([
            ctr["amount"].get("raw") if isinstance(ctr.get("amount"), dict) else None,
            _text_value(ctr_cond.get("contract_pricing")),
            _text_value(ctr_cond.get("payment_terms")),
            _text_value(ctr_cond.get("scope")),
        ])
        if ctr_tax == "unknown":
            ctr_tax = fact_tax_fallback
        ctr_del = _cond_delivery_text(ctr_cond)
        for citem in ctr.get("items") or ():
            if not isinstance(citem, dict):
                continue
            eff_citem = citem
            if ("tax_regime" not in citem or citem.get("tax_regime") in (None, "unknown")) and ctr_tax != "unknown":
                eff_citem = dict(eff_citem)
                eff_citem["tax_regime"] = ctr_tax
            if not _text_value(citem.get("delivery_scope")) and ctr_del:
                eff_citem = dict(eff_citem)
                eff_citem["delivery_scope"] = ctr_del
            row = build_item_quote_row(
                fact_id=fact_id,
                fact_version=fact_version,
                snapshot_ref=snapshot_ref,
                revision_ref=revision_ref,
                source_id=source_id,
                notice_type="contract",
                project_id=project_id,
                cluster_id=cluster_id,
                lot_key_norm=lk_norm,
                quote_source="contract_item",
                row_ordinal=ordinal,
                item_dict=eff_citem,
                winner_name=s_name,
                winner_org_id=s_org_id,
                winner_evidence_ref=s_ev,
                buyer_name=buyer_name,
                buyer_org_id=buyer_org_id,
                region_code=region_code,
                province_code=province_code,
                categories=cats,
                published_at=pub_at,
                observed_at=obs_at,
                is_medical=is_medical,
                is_content_dup=is_content_dup,
            )
            if row is not None:
                rows.append(row)
                ordinal += 1

    return rows
