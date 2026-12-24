"""Shared structural noise filters for item `model` and `spec` fields."""
from __future__ import annotations

import re

_PLACEHOLDER_SPEC_RE = re.compile(
    r"^(?:无|/|\\|—+|-+|_+|\*+|暂无|不涉及|未明确|略|见上|同上|见下|待定|国产|进口|合格|正常|常规|通用|标准|默认|(?:按需|非标|来样)?定制(?:款|版|型|品)?|非标)$"
)

# Boilerplate cross-references & generic compliance clauses that describe no physical SKU spec/model.
_BOILERPLATE_REF_RE = re.compile(
    r"(?:详见|见附件|见清单|见报价|见招标|见采购|见投标|见图纸|按招标|按采购|按合同|按响应|"
    r"符合(?:国家|行业|地方|采购|招标|相关)|满足(?:采购|招标|用户|临床|使用)?需求|"
    r"国家现行|现行(?:国家|行业)|质量(?:标准|要求|目标)|验收(?:标准|合格)|以(?:实际|最终))"
)

# Multi-clause / construction / supervision / qualification / service prose (observed in Stage 0B false fills).
_CONSTRUCTION_OR_SERVICE_PROSE_RE = re.compile(
    r"(?:主要建设内容|建设规模|工程(?:规模|概况|范围)|包括但不限于|总占地|占地面积|建筑面积|总建筑面积|"
    r"投资控制|施工前期|施工图设计|图纸会审|质量保修期|审计过程|各阶段监理|工程监理|监理范围|"
    r"检测涉及的业务|配套(?:入户|设施|管网|路面|停车|绿化|照明|电力|排水|工程)|"
    r"(?:安装|配套|改造|新建).{0,16}(?:等设施|设施设备|管网|路面|停车|绿化|照明)|"
    r"(?:工程设计|施工总承包|专业承包|资质).{0,16}(?:甲级|乙级|丙级|一级|二级|三级)|"
    r"改造升级|蓄水池|取水泵站|拦河堰|供水工程|恢复混凝土)"
)

_NUMBERED_CLAUSES_RE = re.compile(r"(?:^|[；;\s])[（(]?[1-9][、.)）].{4,}[；;\s][（(]?[2-9][、.)）]")
_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")

_MAX_MODEL_LEN = 80
_MAX_SPEC_LEN = 100

_NON_SKU_CATEGORY_EXACT = frozenset({
    "货物", "服务", "工程", "施工", "监理", "勘察", "设计", "采购", "招标", "其他",
    "设计施工总承包", "施工总承包", "工程总承包", "总承包", "EPC", "EPC总承包",
    "运维服务", "维保服务", "物业服务", "保洁服务", "保安服务", "咨询服务",
})
_PROSE_SUBSTRINGS = (
    "核心产品为", "核心产品：", "核心产品:", "承诺提供", "承诺", "规定", "清单中",
    "服务内容", "服务范围", "施工范围", "采购内容", "采购范围", "采购需求",
    "生产的", "公司生产", "投标人", "供应商", "采购人", "招标人",
    "维保服务", "技术支持", "售后服务", "质保服务", "运维服务",
    "监测设备", "配套设备", "设施设备",
)
_SERVICE_CONTRACT_SUFFIXES = (
    "服务", "工程", "总承包", "施工", "监理", "咨询", "运维", "维护", "培训",
    "保洁", "保安", "物业", "采购", "项目",
)


_GENERIC_HW_SPEC_TOKENS_UPPER = (
    "千兆电口", "万兆光口", "电口", "光口", "NVME", "RDIMM", "UDIMM",
    "DDR4", "DDR5", "DDR3", "U.2", "M.2", "SATA", "SAS", "SFP+",
    "QSFP", "PCIE", "RAID", "千兆网口", "万兆网口", "内存条", "固态硬盘", "机械硬盘",
)


def is_valid_model_or_spec(raw: str | None, *, is_model: bool) -> bool:
    """Return True when raw text looks like a concrete SKU model/spec rather than construction prose or boilerplate."""
    txt = re.sub(r"\s+", " ", raw or "").strip()
    if not txt:
        return False
    if txt in _NON_SKU_CATEGORY_EXACT:
        return False
    if _PLACEHOLDER_SPEC_RE.fullmatch(txt):
        return False
    max_len = _MAX_MODEL_LEN if is_model else _MAX_SPEC_LEN
    if len(txt) > max_len:
        return False
    if _BOILERPLATE_REF_RE.search(txt):
        return False
    if _NUMBERED_CLAUSES_RE.search(txt):
        return False
    if "。" in txt:
        return False
    if any(tok in txt for tok in _PROSE_SUBSTRINGS):
        return False
    if txt.endswith(_SERVICE_CONTRACT_SUFFIXES) and not any(ch.isdigit() for ch in txt):
        return False
    if _CONSTRUCTION_OR_SERVICE_PROSE_RE.search(txt):
        return False
    if is_model:
        txt_upper = txt.upper()
        if any(tok in txt_upper for tok in _GENERIC_HW_SPEC_TOKENS_UPPER):
            return False
        if txt.count(",") + txt.count("，") + txt.count(";") + txt.count("；") >= 2:
            return False
    if len(txt) > 14 and not _ASCII_ALNUM_RE.search(txt):
        return False
    return True
