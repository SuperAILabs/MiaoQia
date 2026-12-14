"""Canonical procurement taxonomy mappings and RE2-safe title subject classifier."""
from __future__ import annotations

from dataclasses import dataclass
import re

from .bundle import load_bundle


def _is_ascii_alnum(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def _token_matches_with_boundaries(hay: str, hay_low: str, token: str) -> bool:
    if not token:
        return False
    tok_low = token.lower()
    need_left = _is_ascii_alnum(tok_low[0])
    need_right = _is_ascii_alnum(tok_low[-1])
    tlen = len(tok_low)
    hlen = len(hay_low)
    pos = 0
    while True:
        idx = hay_low.find(tok_low, pos)
        if idx < 0:
            return False
        ok_left = (not need_left) or idx == 0 or (not _is_ascii_alnum(hay_low[idx - 1]))
        ok_right = (not need_right) or (idx + tlen == hlen) or (not _is_ascii_alnum(hay_low[idx + tlen]))
        if ok_left and ok_right:
            return True
        pos = idx + 1


@dataclass(frozen=True)
class _CompiledSubjectSpec:
    code: str
    positive_res: tuple[re.Pattern[str], ...]
    ascii_tokens: tuple[str, ...]
    mask_res: tuple[re.Pattern[str], ...]
    uncond_neg_res: tuple[re.Pattern[str], ...]
    neg_res: tuple[re.Pattern[str], ...]
    neg_override_re: re.Pattern[str] | None
    sec_neg_res: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class _CompiledDisqualificationRules:
    reason_re: re.Pattern[str] | None
    hard_cues: tuple[str, ...]
    soft_cues: tuple[str, ...]
    prospective_cues: tuple[str, ...]
    stop_headings: tuple[str, ...]


@dataclass(frozen=True)
class _CompiledITTagSpec:
    tag: str
    block_on_dev_cue: bool
    goods_software_fallback: bool
    cues: tuple[str, ...]
    ascii_tokens: tuple[str, ...]


@dataclass(frozen=True)
class _CompiledITSubcategoryRules:
    eligible_categories: frozenset[str]
    cots_dev_block_cues: tuple[str, ...]
    tags: tuple[_CompiledITTagSpec, ...]


@dataclass(frozen=True)
class _CompiledTaxonomy:
    notice_types: dict[str, str]
    procurement_categories: dict[str, str]
    methods: dict[str, str]
    multi_method_aliases: dict[str, tuple[str, ...]]
    trading_systems: dict[str, str]
    evaluation_methods: dict[str, str]
    project_stages: dict[str, str]
    subject_aliases: dict[str, str]
    subject_specs: tuple[_CompiledSubjectSpec, ...]
    spec_by_code: dict[str, _CompiledSubjectSpec]
    disqualification: _CompiledDisqualificationRules
    it_subcategories: _CompiledITSubcategoryRules


_CACHE: _CompiledTaxonomy | None = None


def _build_ci_map(raw: dict[str, str]) -> dict[str, str]:
    out = dict(raw)
    for k, v in raw.items():
        low = k.lower()
        if low not in out:
            out[low] = v
    return out


def _compiled() -> _CompiledTaxonomy:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    tax = load_bundle()["taxonomy"]
    specs: list[_CompiledSubjectSpec] = []
    by_code: dict[str, _CompiledSubjectSpec] = {}
    for item in tax["subject_categories"]["specs"]:
        spec = _CompiledSubjectSpec(
            code=item["code"],
            positive_res=tuple(re.compile(p, re.IGNORECASE) for p in item["positive_patterns"]),
            ascii_tokens=tuple(item["ascii_boundary_tokens"]),
            mask_res=tuple(re.compile(p, re.IGNORECASE) for p in item["positive_mask_patterns"]),
            uncond_neg_res=tuple(re.compile(p, re.IGNORECASE) for p in item["unconditional_negative_guards"]),
            neg_res=tuple(re.compile(p, re.IGNORECASE) for p in item["negative_guards"]),
            neg_override_re=(re.compile(item["negative_override_cues"], re.IGNORECASE) if item["negative_override_cues"] else None),
            sec_neg_res=tuple(re.compile(p, re.IGNORECASE) for p in item["secondary_negative_guards"]),
        )
        specs.append(spec)
        by_code[spec.code] = spec

    disq_raw = tax.get("disqualification_rules") or {}
    disq_pat = str(disq_raw.get("reason_pattern") or "")
    disqualification = _CompiledDisqualificationRules(
        reason_re=(re.compile(disq_pat) if disq_pat else None),
        hard_cues=tuple(str(x) for x in (disq_raw.get("hard_cues") or ())),
        soft_cues=tuple(str(x) for x in (disq_raw.get("soft_cues") or ())),
        prospective_cues=tuple(str(x) for x in (disq_raw.get("prospective_cues") or ())),
        stop_headings=tuple(str(x) for x in (disq_raw.get("stop_headings") or ())),
    )
    it_raw = tax.get("it_subcategory_rules") or {}
    it_subcategories = _CompiledITSubcategoryRules(
        eligible_categories=frozenset(str(x) for x in (it_raw.get("eligible_categories") or ())),
        cots_dev_block_cues=tuple(str(x) for x in (it_raw.get("cots_dev_block_cues") or ())),
        tags=tuple(
            _CompiledITTagSpec(
                tag=str(item["tag"]),
                block_on_dev_cue=bool(item.get("block_on_dev_cue", False)),
                goods_software_fallback=bool(item.get("goods_software_fallback", False)),
                cues=tuple(str(c) for c in (item.get("cues") or ())),
                ascii_tokens=tuple(str(a) for a in (item.get("ascii_tokens") or ())),
            )
            for item in (it_raw.get("tags") or ())
        ),
    )

    _CACHE = _CompiledTaxonomy(
        notice_types=_build_ci_map(tax["notice_types"]["aliases"]),
        procurement_categories=_build_ci_map(tax["procurement_categories"]["aliases"]),
        methods=_build_ci_map(tax["methods"]["aliases"]),
        multi_method_aliases={k: tuple(v) for k, v in tax["multi_method_aliases"].items()},
        trading_systems=_build_ci_map(tax["trading_systems"]["aliases"]),
        evaluation_methods=_build_ci_map(tax["evaluation_methods"]["aliases"]),
        project_stages=_build_ci_map(tax["project_stages"]["aliases"]),
        subject_aliases=_build_ci_map(tax["subject_categories"]["aliases"]),
        subject_specs=tuple(specs),
        spec_by_code=by_code,
        disqualification=disqualification,
        it_subcategories=it_subcategories,
    )
    return _CACHE


def _map_scalar(raw: str | None, table: dict[str, str]) -> str:
    trimmed = raw.strip() if isinstance(raw, str) else ""
    if not trimmed:
        return ""
    if trimmed in table:
        return table[trimmed]
    return table.get(trimmed.lower(), trimmed)


def map_notice_type(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().notice_types)


def map_procurement_category(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().procurement_categories)


def map_subject_category(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().subject_aliases)


def map_method(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().methods)


def normalize_methods_slice(single: str, values: list[str] | tuple[str, ...] | None) -> tuple[str, list[str], str]:
    c = _compiled()
    trimmed_single = single.strip() if isinstance(single, str) else ""
    expanded_single = c.multi_method_aliases.get(trimmed_single)
    norm_single = "" if expanded_single is not None else _map_scalar(single, c.methods)
    raw_list = list(values or ())
    if not raw_list:
        if expanded_single is not None:
            return "", list(expanded_single), ""
        return norm_single, [], ""

    seen: set[str] = set()
    out: list[str] = []
    has_empty = False

    def _append(v: str) -> None:
        nonlocal has_empty
        if not v:
            has_empty = True
            out.append("")
            return
        if v not in seen:
            seen.add(v)
            out.append(v)

    for item in raw_list:
        t = item.strip() if isinstance(item, str) else ""
        if t in c.multi_method_aliases:
            for m in c.multi_method_aliases[t]:
                _append(m)
        else:
            _append(_map_scalar(item, c.methods))

    if expanded_single is not None:
        if has_empty:
            return "", out, ""
        allowed = set(expanded_single)
        intersected = [m for m in out if m in allowed]
        if not intersected:
            return "", [], f"query.method ({trimmed_single!r}) 与 query.methods 采购方式无交集"
        return "", intersected, ""
    return norm_single, out, ""


def map_trading_system(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().trading_systems)


def map_evaluation_method(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().evaluation_methods)


def map_project_stage(raw: str | None) -> str:
    return _map_scalar(raw, _compiled().project_stages)


def _matches_positive(spec: _CompiledSubjectSpec, text: str) -> bool:
    if not text or (not spec.positive_res and not spec.ascii_tokens):
        return False
    masked = text
    for mask_re in spec.mask_res:
        if mask_re.search(masked):
            masked = mask_re.sub(lambda m: " " * len(m.group(0)), masked)
    if any(p.search(masked) for p in spec.positive_res):
        return True
    if spec.ascii_tokens:
        low = masked.lower()
        if any(_token_matches_with_boundaries(masked, low, tok) for tok in spec.ascii_tokens):
            return True
    return False


def is_non_medical_equipment_notice(title: str | None) -> bool:
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get("medical_equipment")
    if spec is None:
        return False
    if any(p.search(t) for p in spec.uncond_neg_res):
        return True
    if any(p.search(t) for p in spec.neg_res):
        if spec.neg_override_re is not None and spec.neg_override_re.search(t):
            return False
        return True
    return False


def is_blocked_medical_title(title: str | None, quote: str = "") -> bool:
    t = title or ""
    if not t:
        return False
    if is_non_medical_equipment_notice(t):
        return True
    spec = _compiled().spec_by_code.get("medical_equipment")
    if spec is None:
        return False
    if _matches_positive(spec, t):
        return False
    if (
        quote
        and quote not in t
        and ("配套采购" in t or "设备采购" in t)
        and _matches_positive(spec, quote)
        and not is_non_medical_equipment_notice(quote)
        and not any(p.search(quote) for p in spec.sec_neg_res)
    ):
        return False
    return any(p.search(t) for p in spec.sec_neg_res)


def is_blocked_medical_consumables_title(title: str | None, quote: str = "") -> bool:
    """Return True when title/quote is disqualified from standalone medical_consumables (SPD/industrial/office/bundled equipment)."""
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get("medical_consumables")
    if spec is None:
        return False
    if any(p.search(t) for p in spec.uncond_neg_res):
        return True
    if spec.neg_res and any(p.search(t) for p in spec.neg_res):
        if spec.neg_override_re is None or not (spec.neg_override_re.search(t) or (quote and spec.neg_override_re.search(quote))):
            return True
    if _matches_positive(spec, t):
        return False
    if quote and _matches_positive(spec, quote) and not any(p.search(quote) for p in spec.uncond_neg_res):
        return False
    return any(p.search(t) for p in spec.sec_neg_res)


def _is_spec_blocked_title(code: str, title: str | None, quote: str = "") -> bool:
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get(code)
    if spec is None:
        return False
    if any(p.search(t) for p in spec.uncond_neg_res):
        return True
    if not any(p.search(t) for p in spec.neg_res):
        return False
    if spec.neg_override_re is not None:
        if spec.neg_override_re.search(t) or (quote and spec.neg_override_re.search(quote)):
            return False
    return True


def is_blocked_it_software_title(title: str | None, quote: str = "") -> bool:
    """Return True when title/quote is disqualified from it_software."""
    return _is_spec_blocked_title("it_software", title, quote)


def is_blocked_security_weak_current_title(title: str | None, quote: str = "") -> bool:
    """Return True when title/quote is disqualified from physical security_weak_current."""
    return _is_spec_blocked_title("security_weak_current", title, quote)


def is_pure_guard_notice(title: str | None, quote: str = "") -> bool:
    return is_blocked_it_software_title(title, quote) and is_blocked_security_weak_current_title(title, quote)


def is_blocked_office_supplies_title(title: str | None, quote: str = "") -> bool:
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get("office_supplies")
    if spec is None or not spec.neg_res:
        return False
    if not any(p.search(t) for p in spec.neg_res):
        return False
    if spec.neg_override_re is not None:
        if spec.neg_override_re.search(t) or (quote and spec.neg_override_re.search(quote)):
            return False
    return True


_NON_IT_PRIMARY_TITLE_CATS = frozenset({
    "medical_equipment",
    "medical_consumables",
    "consulting_design",
    "financial_legal_admin",
    "industrial_equipment",
    "education_research",
    "electrical_power",
    "transport_logistics",
    "construction_engineering",
    "municipal_infrastructure",
    "water_conservancy_agriculture",
    "environmental_protection",
    "office_supplies",
    "food_catering",
    "vehicles_fuel",
    "building_materials",
    "property_service",
    "security_weak_current",
})
_IT_WORKS_ALLOW_RE = re.compile(
    r"数据中心|智算|算力|信息化|软件|智慧校园|智慧医院|智慧城市|智慧政务|智慧园区|智慧交通|弱电|智能化|机房建设|机房工程"
)
_IT_EXPLICIT_SOFT_HW_RE = re.compile(
    r"软件|系统开发|算力设备|服务器|GPU|超节点|集群设备|信息化平台|数据平台|云平台|网络设备|网络安全|等保|信创"
)
_IT_CIVIL_HARD_RE = re.compile(r"土建|房建|主体工程|机电安装")
_CIVIL_EPC_NON_IT_RE = re.compile(
    r"(?:高速公路|公路|市政道路|道路|桥梁|隧道|住宅|安置房|保障房|小区|产业园|工业园|厂房|水库|海堤|海塘|河道|航道|热力|供热|植物园|生态园|农业基地|科普基地|数据中心|智算中心|算力中心|云计算中心|大数据中心|学校|校区|校园|学院|大学|医院|场馆|大楼|大厦|园区|片区|基础设施|配套工程|土建|房建|机电安装).{0,48}(?:EPC|EPCO|工程总承包|施工总承包|总承包|施工|土建|机电安装|养护)"
    r"|(?:学校|中学|小学|学院|大学|医院|校区).{0,12}(?:迁建|整体搬迁|新建校区)"
)


def strip_agency_about_prefix(title: str | None) -> str:
    """Strip leading procurement-agency '...有限公司关于' prefix without removing the core project title."""
    t = (title or "").strip()
    if not t:
        return ""
    stripped = _AGENCY_ABOUT_PREFIX_RE.sub("", t, count=1).strip()
    return stripped or t


def _is_allowed_security_category(title: str, t_work: str, procurement_category: str | None) -> bool:
    if is_blocked_security_weak_current_title(title):
        return False
    spec = _compiled().spec_by_code.get("security_weak_current")
    if procurement_category == "works":
        if _CIVIL_EPC_NON_IT_RE.search(t_work):
            return False
        return spec is not None and _matches_positive(spec, t_work)
    if t_work and (spec is None or not _matches_positive(spec, t_work)):
        return False
    return True


def _is_allowed_it_software_category(
    title: str,
    t_work: str,
    procurement_category: str | None,
    surviving_other: list[str] | tuple[str, ...],
) -> bool:
    if is_blocked_it_software_title(title):
        return False
    spec = _compiled().spec_by_code.get("it_software")
    if procurement_category == "works":
        if _CIVIL_EPC_NON_IT_RE.search(t_work):
            if not (_IT_EXPLICIT_SOFT_HW_RE.search(t_work) and not _IT_CIVIL_HARD_RE.search(t_work)):
                return False
        t_masked = t_work
        if spec is not None and spec.mask_res:
            for mr in spec.mask_res:
                t_masked = mr.sub(lambda m: " " * len(m.group(0)), t_masked)
        return bool(_IT_WORKS_ALLOW_RE.search(t_masked))
    if _CIVIL_EPC_NON_IT_RE.search(t_work) and not _IT_EXPLICIT_SOFT_HW_RE.search(t_work):
        return False
    if spec is None or not _matches_positive(spec, t_work):
        med_spec = _compiled().spec_by_code.get("medical_equipment")
        if (
            med_spec is not None
            and (
                any(r.search(t_work) for r in med_spec.mask_res)
                or any(r.search(title) for r in med_spec.mask_res)
                or _matches_positive(med_spec, t_work)
                or _matches_positive(med_spec, title)
            )
            and (is_blocked_medical_title(title) or is_blocked_medical_title(t_work))
        ):
            return False
        if t_work:
            if any(c in _NON_IT_PRIMARY_TITLE_CATS for c in surviving_other):
                return False
            if any(c in _NON_IT_PRIMARY_TITLE_CATS for c in classify_title_subject_categories(t_work)):
                return False
    return True


def filter_blocked_categories(
    categories: list[str] | tuple[str, ...],
    title: str | None,
    *,
    procurement_category: str | None = None,
) -> list[str]:
    t = title or ""
    t_work = strip_agency_about_prefix(t)
    # Pass 1: filter non-IT categories first so Pass 2 sees surviving primary non-IT categories.
    out: list[str] = []
    for c in categories:
        if c == "consulting_design":
            if t_work != t:
                cs_spec = _compiled().spec_by_code.get("consulting_design")
                if cs_spec is None or not _matches_positive(cs_spec, t_work):
                    continue
        elif c == "security_weak_current":
            if not _is_allowed_security_category(t, t_work, procurement_category):
                continue
        elif c == "medical_equipment":
            if is_blocked_medical_title(t) or procurement_category in ("works", "services"):
                continue
        elif c == "medical_consumables":
            if is_blocked_medical_consumables_title(t) or procurement_category in ("works", "services"):
                continue
        elif c == "office_supplies":
            if is_blocked_office_supplies_title(t):
                continue
        out.append(c)

    # Pass 2: filter it_software with visibility into surviving non-IT primary categories.
    if "it_software" in out:
        surviving_other = [c for c in out if c != "it_software"]
        if not _is_allowed_it_software_category(t, t_work, procurement_category, surviving_other):
            out = [c for c in out if c != "it_software"]
    return out


def classify_title_subject_categories(title: str | None) -> list[str]:
    text = strip_agency_about_prefix(title)
    if not text:
        return []
    codes: list[str] = []
    for spec in _compiled().subject_specs:
        if not _matches_positive(spec, text):
            continue
        if spec.code == "medical_equipment" and is_blocked_medical_title(text):
            continue
        if spec.code == "medical_consumables" and is_blocked_medical_consumables_title(text):
            continue
        if spec.code == "it_software" and is_blocked_it_software_title(text):
            continue
        if spec.code == "security_weak_current" and is_blocked_security_weak_current_title(text):
            continue
        if spec.code == "office_supplies" and is_blocked_office_supplies_title(text):
            continue
        codes.append(spec.code)
        if len(codes) >= 3:
            break
    return codes


_PURE_ENG_SERVICE_TITLE_RE = re.compile(
    r"监理|造价咨询|全过程(?:工程)?咨询|工程咨询|工程造价|造价审核|造价服务|全过程造价|结算审核|决算审核|预算评审|预算编制|工程量清单编制"
    r"|工程勘察|地质勘察|岩土勘察|岩土工程勘察|水文勘察|勘察设计|勘察[、及与和]设计|勘察(?:招标|采购|项目|标段|标包|合同|服务|比选|结果|中标|候选人|公示|公告|$)|勘测(?:服务|项目)|物探|管线探测|航测"
    r"|方案设计|初步设计|施工图设计|施工图审查|图审|工程设计|施工图及相关专项设计|专项设计|可行性报告编制"
    r"|工程检测|试验检测|质量检测|第三方检测|桩基检测|基坑监测|变形监测|安全监测|交工检测|竣工检测|消防检测|防雷检测|环境监测|监测服务|检测服务|检测项目|检验检测|见证取样|无损检测|实体检测|地基基础检测|钢结构检测|沉降观测"
    r"|消防维保|消防设施(?:维保|检测|维护)|维保检测|安全评估|风险评估|稳定性评估|抗震鉴定|安全鉴定|检测评估|检测鉴定|检测(?:服务|项目|招标|采购|标段|标包|机构|合同)"
    r"|工程测绘|测绘服务|地形测绘|竣工测绘|不动产测绘|可行性研究|可研|招标代理|项目管理(?:服务)?|代建(?:服务|项目)?|跟踪审计|第三方评估|后评价|咨询服务|前期咨询"
    r"|环境影响评价|环评|环境保护技术服务|水土保持(?:监测|方案)|安全评价|评估咨询|项目评估|防洪评价|交通影响评价|规划编制|专项规划"
    r"|运行维护|运维服务|系统运维|信息化运维|网络运维|机房运维|设备运维|数据中心运维|安全运维|云运维|IT运维|技术运维|代维(?:服务)?|综合代维|代维|年度运维|驻场运维|运维保障|运维外包|无人机运维|运维(?:服务|项目|招标|采购|标段|标包|合同)"
    r"|(?:网络|线路|通信|光缆|基站|设备|系统|平台|机房|站点|监控|安防|弱电|电力|空调|电梯|暖通|水务|污水|排水)(?:维护|运维|维保|代维)|维修维护|综合维护|维护服务|维护项目"
    r"|(?:机电|公路|道路|桥梁|隧道|绿化|市政|河道|航道|园林|照明|路灯|交通|设施|管网|日常)(?:养护|管养|维护|维保)|养护服务|养护项目|维保(?:服务|项目|招标|采购|合同)?"
    r"|软件开发|定制开发|系统开发|应用开发|平台开发|研发服务|技术开发|信息系统建设|信息化建设|数据平台建设|数字孪生|人工智能平台|大模型(?:建设|服务)?|云算力(?:服务|租赁)?|算力服务|算力租赁|云服务|云资源(?:租赁|服务)?|系统集成(?:服务)?|集成服务|信息系统集成|等保测评|密码测评|密评|信息安全服务|网络安全服务"
    r"|继续教育|业务培训|培训服务|培训项目|宣传服务|宣传片|媒体宣传|广告宣传"
    r"|文艺汇演|演出服务|晚会|校车|班车|通勤车|接送服务|车辆租赁"
    r"|物业管理|物业服务|保安服务|安保服务|保洁服务|法律顾问|法律服务|财务审计|会计师事务所|体检服务|健康体检"
    r"|设计服务|设计咨询|项目设计|(?:工程|项目|标段|一期|二期|三期)[）)]?\s*设计(?:[/／、，,\s（(]|招标|采购|中标|成交|结果|候选人|合同|比选|竞争性|公开|邀请|询价|服务|标段|标包|$)"
    r"|(?:规划|建筑|景观|园林|室内|装饰|装修|市政|水利|电力|照明|幕墙|暖通|机电|深化|概念|总体|详细|优化|改造|修缮|改扩建|勘测|道路|公路|桥梁|隧道|管网|排水|给排水|房建|土建|工艺|消防|弱电|智能化|结构|展陈|人防|装配式)设计|设计(?:招标|采购|标段|标包|项目|合同)|[（(]设计[）)]"
    r"|化粪池(?:清掏|清理|抽粪|吸污|疏通|运维|运营|维护|管护|维修|服务)?|清掏|抽粪|吸污|清淤疏通|管网疏通|管道疏通|管网(?:清淤|运维|管护|养护|维护)|设施(?:运维|管护|养护|运营)|(?:污水|排水|环卫|公厕|农村改厕).{0,8}(?:清掏|运维|运营|管护|养护|维护|托管)|日常(?:运维|维护|管护|养护|保洁)"
    r"|物业化管理|平台运维|运维项目|运营维护|维保项目|维保服务",
    re.IGNORECASE,
)
_WORKS_CONSTRUCTION_EXEMPT_RE = re.compile(
    r"施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|建筑安装|施工及监理|施工、监理|设计施工|设计[及、与+]施工(?:$|[^图])|勘察设计施工|采购施工"
)
_EPC_TAIL_SERVICE_RE = re.compile(
    r"(?:EPC|EPCO|工程总承包|施工总承包|施工招标|施工标段|建筑安装|设计施工)[^。]{0,64}(?:监理|全过程(?:工程)?咨询|工程咨询|造价咨询|招标代理|代理|工程检测|试验检测|质量检测|第三方检测|基坑监测|变形监测|监测|测绘|图审|施工图审查|项目管理|代建|造价审核|结算审核|跟踪审计|审计|运营维护|运维|维保|维护|养护|安全评估|评估|鉴定|勘察|设计|环评|水保)(?!总承包|施工)"
)
_PURE_MATERIAL_GOODS_PROC_RE = re.compile(
    r"(?:材料|物资|设备|货物|块石|砂石|石料|碎石|混凝土|水泥|钢筋|钢材|管材|电缆材料|电缆|沥青|构件|管片|商品混凝土|苗木|管件|建材|钢结构构件|预制构件|机电设备|消防设备|照明灯具|柴油|汽油|燃油|润滑油|燃料油|工程桩|管桩|钢绞线|桥梁支座|伸缩缝).{0,12}(?:框架)?(?:采购|招标|供应|供货)"
)
_WORKS_MATERIAL_EXEMPT_RE = re.compile(
    r"施工|安装工程|总承包|EPC|EPCO|劳务分包|土建|房建|装修|修缮|改造工程|维修工程|零星工程|绿化工程|拆除工程|含[^）)]{0,8}(?:设备|材料|物资)"
)
_CIVIL_WORKS_SAFEGUARD_RE = re.compile(
    r"施工|工程总承包|施工总承包|EPC|EPCO|土建|房建|建筑工程|改扩建|迁建|机电工程|安装工程|机房建设|装修|修缮|管网|道路|桥梁|隧道|水利"
)
_JOINT_WORKS_SUP_RE = re.compile(r"施工[及、与]监理")
_WORKS_INFER_TITLE_RE = re.compile(
    r"施工总承包|工程总承包|EPC|EPCO|施工招标|施工标段|施工采购|施工工程|设计[及、与+]施工(?:$|[^图])|建筑安装|土建工程|房建工程|市政工程|道路工程"
    r"|桥梁工程|水利工程|改扩建工程|新建工程"
    r"|建设工程(?!咨询|项目管理|管理|监理|招标代理|代理|有限公司|有限责任公司|集团|公司|事务所|中心)"
    r"|改造工程|修缮工程|加固工程|装修工程|装饰装修|管网工程|高标准农田建设|工程施工"
    r"|(?:运动场|操场|体育馆|教学楼|办公楼|宿舍楼|厂房|仓库|基础设施)建设"
    r"|提升工程|治理工程|整治工程|修复工程|除险加固|雨污分流|生态修复|基坑支护|土石方工程|绿化工程|景观工程|照明工程|消防工程|机电工程|安装工程|排水工程|给排水工程|供水工程|污水处理工程|防洪工程|电力工程|变电工程|输变电工程|暖通工程|弱电工程|智能化工程|幕墙工程|钢结构工程|桩基工程|农田建设"
    r"|老旧小区|配套基础设施|基础设施改造|基础设施升级|拆迁重建|(?:用房|房屋|建筑|屋面|外墙|道路|桥梁|管网|校舍|教学楼|办公楼|宿舍楼|食堂)维修|维修改造|局部更新改造|无障碍设施(?:提升|改造)"
    r"|装修改造|智能化改造|保护提升|改造提升|压缩中转站|和美乡村|周转房改造|公寓改造|燃气管网|室外配套工程|零星工程|改造更新工程|施工总价承包"
    r"|提升改造|配套提升|美化工程|实验室改造|项目施工"
    r"|扩容工程|完善工程|水毁修复|配套工程|水泵房采购安装|排污口整治|配电深化工程|菜田建设|保障性租赁住房|预舾装工场"
)
_AGENCY_ABOUT_PREFIX_RE = re.compile(
    r"^[^。；;，,\n]{2,48}?(?:招标代理|工程咨询|造价咨询|项目管理|设备招标|工程招标|招投标|招标|咨询|代理|建设工程(?:咨询|项目管理|监理|招标)?)(?:有限)?(?:责任)?公司(?:[（(][^）)]{1,12}[）)])?(?:受[^。；;，,\n]{1,30}?委托)?关于"
)
_EXPLICIT_GOODS_PURCHASE_RE = re.compile(
    r"设备采购|仪器采购|货物采购|物资采购|硬件采购|服务器采购|电脑采购|终端采购|家具采购|车辆采购|耗材采购|药品采购|食材采购|设备更新|设备购置|仪器购置|软件采购|信息系统采购|监控系统采购|视频监管系统采购"
)
_PACKAGED_SOFTWARE_GOODS_RE = re.compile(
    r"(?:WPS|OFD|办公软件|正版软件|版式软件|操作系统|数据库软件|杀毒软件|防病毒软件|安全软件|工具软件|通用软件|商业软件|CAD软件|软件许可|软件授权|正版化|信创数据库|国产数据库"
    r"|Adobe|Microsoft|Windows|Office|SQL\s*Server|Oracle|VMware|AutoCAD|MATLAB|SPSS|SAS|Ansys|SolidWorks|CATIA|ArcGIS|Photoshop"
    r"|中望CAD|浩辰CAD|达梦数据库|人大金仓|南大通用|高斯数据库|麒麟(?:操作系统|软件)|统信(?:UOS|操作系统|软件)|中间件|虚拟化软件|备份软件|终端安全软件|正版(?:办公|系统|工具|杀毒)?软件|软件(?:使用权|订阅|License|授权许可)|数据库(?:采购|授权|许可))",
    re.IGNORECASE,
)
_CUSTOM_SOFTWARE_DEV_RE = re.compile(
    r"开发|定制|运维|维保|升级改造|对接开发|系统建设|运行维护|技术服务|咨询服务|整合项目|系统整合|云算力(?:服务|租赁)?|算力服务|算力租赁|系统集成(?:服务)?|集成服务|信息系统集成|云资源(?:租赁|服务)"
)
_SERVICES_INFER_TITLE_RE = re.compile(
    r"物业管理|物业服务|保安服务|安保服务|保洁服务|环卫保洁|运维服务|运行维护|维保服务|维护服务|软件开发|信息化运维|无人机运维"
    r"|技术服务|咨询服务|审计服务|法律服务|检测服务|检验服务|评估服务|培训服务|租赁服务|车辆租赁|运输服务|物流服务|配送服务|代理服务|服务采购|服务项目"
    r"|运维项目|系统运维|信息系统|管理系统|质控平台|管理平台|服务平台|云服务平台|视频会议系统|升级改造|适配改造|对接开发|系统开发|系统建设|功能扩展|软件采购|数据中心|整合项目|系统整合"
    r"|智慧校园|智慧医院|智慧政务|智慧城市|智慧园区|智慧交通|数字化转型|数字化建设|大数据平台|数据平台|云平台|AI平台|人工智能|大模型|智能体|系统集成|集成服务|信息系统集成|网络安全|信息安全|等保|等级保护|密评|信创改造|国产化替代|国产化改造|OA系统|ERP|HIS|PACS|LIS|EMR|电子病历|互联网医院|网站建设|门户建设|专线|宽带接入|数据治理|云算力|算力租赁|云主机|云存储|云资源"
    r"|政府采购服务|经办服务|保险服务|餐饮服务|食堂服务|清运服务|清扫服务|垃圾清运|卫生保洁|绿化养护|管养服务|养护服务|运营服务|托管服务|外包服务|金融服务|印刷服务|广告服务|会议服务|会务服务|翻译服务|安保|保安|物业|保洁|溯源项目|监测项目|监测服务|代建服务|评估及训练|第三方服务|技术支持服务|维保|维修保养"
    r"|决算审核|财务决算|审计项目|专项审计|造价审核|预算评审|服务系统|服务门户|资源配置建设|能力建设|土地承包|洗涤服务|布类洗涤|管护项目|管护服务|绿化管护|行道树管护|运行服务|污染溯源"
    r"|信息化建设|照护服务|养护管理|中转运营|运营项目|变更调查|调查项目|水生态调查|调查与评估|增殖放流|培育项目|服务外包|辅助服务|定点会议场所|会议场所|第三方检测|研究项目"
    r"|平台服务|管理服务|后勤服务|服务保障|道路养护|养护项目|风险普查|数据更新|系统升级|划界复核|复核项目|可行性报告|报告编制"
    r"|安全鉴定|抗震鉴定|辅警服务|交通辅警|广告投放|运输外包|委办运输|作业服务|环卫作业|链路租赁|电子期刊数据库|期刊数据库|设备维护|安全秩序管理",
    re.IGNORECASE,
)
_GOODS_INFER_TITLE_RE = re.compile(
    r"医疗设备|医疗器械|医用设备|设备采购|仪器采购|物资采购|货物采购|材料采购|家具采购|图书采购|教材采购|车辆采购|公务用车"
    r"|食材采购|粮油采购|耗材采购|药品采购|办公用品|办公设备|计算机采购|服务器采购|空调采购|电梯采购|彩超|磁共振|核磁|呼吸机|监护仪|分析仪|内窥镜"
    r"|PCR仪|荧光定量PCR|病房基础设备|耳鼻喉科设备|口腔设备|检验设备|监护设备|消毒供应|内镜系统|骨科设备|康复类?设备|正电子发射|PET-?CT"
    r"|测试仪|测定仪|衍射仪|显微镜|切片机|测序仪|质谱仪|色谱仪|光谱仪|试验机|实验设备|科研设备|教学设备|仪器设备|成像设备|影像设备"
    r"|服务器|超融合|交换机|路由器|负载均衡|存储设备|算力设备|智算设备|集群设备|超节点|信创终端|信创电脑|安全设备|密码机|堡垒机|拼接屏|监控设备|摄像机|门禁设备|机柜|UPS|视频会议设备|防火墙|空调机组|制冷机组|灭火器|冰箱|冷柜|电梯|钢丝绳|阀门|导轨|EDA工具|训练系统|测量系统|测试系统|地胶|健身器材|换笼柜|生物安全柜|器具|信号源|肥料"
    r"|相机|蓄水罐|水罐|无人机|食材|奶粉|零食|办公家具|教学家具|网络设备|安防设备|消防设备|专用设备|通用设备|空调|电脑|计算机|打印机|投影仪|一体机|显示屏|LED屏|大屏|车辆|救护车|消防车|环卫车|清洗车|垃圾车|乘用车|客车|货车|图书|教材|被装|服装|校服|家具|厨具|厨房设备|净水设备|照明灯具|灯具|电缆|管材|管道|变压器|配电柜|开关柜|水泵|风机|锅炉|制冷设备|发电设备|充电桩"
    r"|设施设备|声光电设备|食品设备|设备更新|含设备|设备一批|一批设备|记录仪|刺激仪|复苏机|灭菌器|玩教具|教具|慰问品|面粉|米面|食用油|粮油|接触线|部件|器材|仪器|质谱|医疗耗材|检测试剂|试剂|腹腔镜|宫腔镜"
    r"|X射线|胃镜|肠镜|执法装备|救援装备|特种装备|号牌|慰问项目|会员福利|职工福利|奖牌|奖杯|奖状|牵引车|直放站设备|健身驿站|数控车削中心|政府采购货物|取证终端"
    r"|米、面、油|试验装置|潜标系统|救生类?器材|生日蛋糕|块石|石料|碎石|材料框架采购|物资框架采购",
    re.IGNORECASE,
)
_GOODS_EXCLUDE_RE = re.compile(r"施工|工程|维保|维修|保养|维护|运维|运营|服务|监理|设计|咨询|检测|代理|租赁")
_INSTITUTIONAL_BUYER_SUFFIX_RE = re.compile(
    r"(?:检验检测|检测|综合服务|事务服务|便民服务|政务服务|管理服务|技术服务|保障服务|卫生服务|服务)中心|设计(?:研究)?院"
    r"|(?:[一-龥]{0,10})?工程(?:大学|学院|职业技术(?:大学|学院)|职业学院|技术学院|技术大学|系|研究院|研究所|中心|技术研究中心|实验室)"
    r"|(?:EPC|EPCO|工程|施工)总承包项目部"
)
_GOODS_SUBJECT_CATS = frozenset({
    "medical_equipment", "medical_consumables", "industrial_equipment", "building_materials", "office_supplies", "food_catering", "vehicles_fuel",
})


def is_disqualification_reason_text(value: object) -> bool:
    """Return True if value describes a bidder disqualification/rejection rationale rather than prospective eligibility."""
    if not isinstance(value, str) or not value.strip():
        return False
    s = value.strip()
    rules = _compiled().disqualification
    if any(k in s for k in rules.hard_cues):
        return True
    if rules.reason_re is None or not rules.reason_re.search(s):
        return False
    return not any(k in s for k in rules.prospective_cues)


def is_tender_disqualification_block(value: object) -> bool:
    """Return True if a tender requirement block represents a disqualification clause rather than prospective eligibility."""
    if not isinstance(value, str) or not value.strip():
        return False
    s = value.strip()
    rules = _compiled().disqualification
    if any(k in s for k in rules.hard_cues):
        return True
    return any(k in s for k in rules.soft_cues) and not any(k in s for k in rules.prospective_cues)


def disqualification_stop_headings() -> tuple[str, ...]:
    """Return section heading markers that terminate tender qualification block scans."""
    return _compiled().disqualification.stop_headings


def derive_it_subcategory_tags(
    title: str,
    item_names: list[str] | tuple[str, ...] = (),
    categories: list[str] | tuple[str, ...] = (),
    procurement_category: str | None = None,
) -> list[str]:
    """Derive deterministic IT subcategory tags from canonical canon_bundle rules."""
    rules = _compiled().it_subcategories
    if not any(c in rules.eligible_categories for c in categories):
        return []
    hay_raw = f"{title or ''} {' '.join(item_names[:8])}".strip()
    if not hay_raw:
        return []
    hay_low = hay_raw.lower()
    has_dev_cue = any(k in hay_raw for k in rules.cots_dev_block_cues)
    tags: list[str] = []
    for spec in rules.tags:
        matched = any(k in hay_low for k in spec.cues) or any(
            _token_matches_with_boundaries(hay_raw, hay_low, tok) for tok in spec.ascii_tokens
        )
        if spec.block_on_dev_cue:
            if (matched and not has_dev_cue) or (
                spec.goods_software_fallback
                and procurement_category == "goods"
                and "软件" in hay_raw
                and not has_dev_cue
            ):
                tags.append(spec.tag)
        elif matched:
            tags.append(spec.tag)
    return tags


def is_pure_ancillary_title(title: str) -> bool:
    """Return True if a procurement title represents pure ancillary/consulting/O&M/support services rather than construction works."""
    t = _INSTITUTIONAL_BUYER_SUFFIX_RE.sub("", _AGENCY_ABOUT_PREFIX_RE.sub("", title or ""))
    t = t.replace("检验检测设备", "设备").replace("检验检测仪器", "仪器")
    epc_tail_svc = bool(_EPC_TAIL_SERVICE_RE.search(t) and not _JOINT_WORKS_SUP_RE.search(t))
    return bool(_PURE_ENG_SERVICE_TITLE_RE.search(t) and (not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t) or epc_tail_svc))


def normalize_procurement_category(
    raw_cat: str | None,
    title: str,
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
    """Normalize explicit procurement_category and infer unambiguous missing categories symmetrically."""
    cat = raw_cat.strip() if isinstance(raw_cat, str) else ""
    t = title or ""
    t_core = strip_agency_about_prefix(t)
    t_work = _INSTITUTIONAL_BUYER_SUFFIX_RE.sub(
        "",
        t_core.replace("检验检测设备", "设备").replace("检验检测仪器", "仪器"),
    ) or t_core
    cs_spec = _compiled().spec_by_code.get("consulting_design")
    is_pure_eng_svc = is_pure_ancillary_title(t)
    is_consulting_only_svc = (
        "consulting_design" in subject_categories
        and not _CIVIL_WORKS_SAFEGUARD_RE.search(t_work)
        and (t_core == t.strip() or (cs_spec is not None and _matches_positive(cs_spec, t_work)))
    )
    is_packaged_sw = bool(
        _PACKAGED_SOFTWARE_GOODS_RE.search(t)
        and not _CUSTOM_SOFTWARE_DEV_RE.search(t)
        and not _WORKS_INFER_TITLE_RE.search(t_work)
    )
    is_pure_material_goods = bool(
        _PURE_MATERIAL_GOODS_PROC_RE.search(t_work)
        and not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t_work)
        and not _WORKS_MATERIAL_EXEMPT_RE.search(t_work)
    )
    is_explicit_goods_no_civil = bool(
        _EXPLICIT_GOODS_PURCHASE_RE.search(t_work)
        and not _WORKS_CONSTRUCTION_EXEMPT_RE.search(t_work)
        and not _CIVIL_WORKS_SAFEGUARD_RE.search(t_work)
        and not _CUSTOM_SOFTWARE_DEV_RE.search(t_work)
    )
    if cat == "works" and (is_pure_eng_svc or (is_consulting_only_svc and not is_packaged_sw)):
        return "services"
    if cat == "works" and (is_pure_material_goods or is_explicit_goods_no_civil):
        return "goods"
    if cat == "services" and is_packaged_sw and not is_pure_eng_svc:
        return "goods"
    if cat == "goods" and is_pure_eng_svc and not _EXPLICIT_GOODS_PURCHASE_RE.search(t_work):
        return "services"
    t_goods = t.replace("无服务器", "")
    if (
        cat == "goods"
        and not is_pure_eng_svc
        and not is_consulting_only_svc
        and not is_packaged_sw
        and not is_pure_material_goods
        and _WORKS_INFER_TITLE_RE.search(t_work)
        and not _EXPLICIT_GOODS_PURCHASE_RE.search(t_work)
        and not _GOODS_INFER_TITLE_RE.search(t_goods)
    ):
        return "works"
    if cat in ("goods", "works", "services"):
        return cat
    if is_pure_eng_svc or (is_consulting_only_svc and not is_packaged_sw):
        return "services"
    if is_pure_material_goods or is_explicit_goods_no_civil:
        return "goods"
    if _WORKS_INFER_TITLE_RE.search(t_work):
        return "works"
    if is_packaged_sw:
        return "goods"
    t_exc = _INSTITUTIONAL_BUYER_SUFFIX_RE.sub(
        "",
        _AGENCY_ABOUT_PREFIX_RE.sub("", t)
        .replace("服务器", "")
        .replace("检验检测设备", "设备")
        .replace("检验检测仪器", "仪器"),
    )
    goods_excluded = bool(_GOODS_EXCLUDE_RE.search(t_exc))
    if _GOODS_INFER_TITLE_RE.search(t_goods) and not goods_excluded:
        return "goods"
    if _SERVICES_INFER_TITLE_RE.search(t):
        return "services"
    if any(sc in _GOODS_SUBJECT_CATS for sc in subject_categories) and not goods_excluded:
        return "goods"
    return None
