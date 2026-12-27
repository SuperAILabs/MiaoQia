"""Canonical procurement taxonomy mappings and RE2-safe title subject classifier."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..title_parser import extract_core_subject_title, extract_core_subject_title_with_meta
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
class _CompiledProcurementCategoryRules:
    non_it_primary_title_cats: frozenset[str]
    it_works_allow_terms: tuple[str, ...]
    it_explicit_soft_hw_terms: tuple[str, ...]
    it_civil_hard_terms: tuple[str, ...]
    civil_epc_scope_terms: tuple[str, ...]
    civil_epc_role_terms: tuple[str, ...]
    civil_relocate_org_terms: tuple[str, ...]
    civil_relocate_action_terms: tuple[str, ...]
    agency_suffix_roles: tuple[str, ...]
    portal_title_prefixes: tuple[str, ...]
    institutional_strip_terms: tuple[str, ...]
    construction_agency_suffixes: tuple[str, ...]
    goods_subject_cats: frozenset[str]
    pure_eng_service_terms: tuple[str, ...]
    pure_eng_action_combos: tuple[str, ...]
    pure_eng_maint_combos: tuple[str, ...]
    pure_eng_design_prefixes: tuple[str, ...]
    pure_eng_bare_prefix_tails: tuple[tuple[str, tuple[str, ...]], ...]
    pure_eng_sewage_prefixes: tuple[str, ...]
    pure_eng_sewage_suffixes: tuple[str, ...]
    works_construction_exempt_terms: tuple[str, ...]
    epc_tail_anchors: tuple[str, ...]
    epc_tail_service_terms: tuple[str, ...]
    epc_tail_disqualify_terms: tuple[str, ...]
    joint_works_sup_terms: tuple[str, ...]
    pure_material_goods_terms: tuple[str, ...]
    material_purchase_action_terms: tuple[str, ...]
    works_material_exempt_terms: tuple[str, ...]
    epc_material_goods_terms: tuple[str, ...]
    epc_material_verb_prefixes: tuple[str, ...]
    epc_material_disqualify_tails: tuple[str, ...]
    civil_works_safeguard_terms: tuple[str, ...]
    works_infer_terms: tuple[str, ...]
    works_infer_construct_targets: tuple[str, ...]
    works_infer_repair_targets: tuple[str, ...]
    explicit_goods_purchase_terms: tuple[str, ...]
    packaged_software_goods_terms: tuple[str, ...]
    custom_software_dev_terms: tuple[str, ...]
    services_infer_terms: tuple[str, ...]
    goods_infer_terms: tuple[str, ...]
    goods_exclude_terms: tuple[str, ...]
    goods_cues: tuple[str, ...]
    goods_exclude_cues: tuple[str, ...]
    services_cues: tuple[str, ...]
    services_exclude_cues: tuple[str, ...]
    works_cues: tuple[str, ...]
    works_exclude_cues: tuple[str, ...]
    body_works_cues: tuple[str, ...]
    body_goods_cues: tuple[str, ...]
    body_goods_head_exclude_cues: tuple[str, ...]
    body_services_cues: tuple[str, ...]
    body_services_exclude_cues: tuple[str, ...]
    service_budget_cues: tuple[str, ...]
    subproject_ancillary_prefixes: tuple[str, ...]


@dataclass(frozen=True)
class _CompiledTradingSystemRules:
    gp_source_substrings: tuple[str, ...]
    construction_source_substrings: tuple[str, ...]
    soe_source_ids: frozenset[str]
    public_resource_source_substrings: tuple[str, ...]
    gp_project_code_prefixes: tuple[str, ...]
    gp_methods: frozenset[str]
    gp_title_cues: tuple[str, ...]
    soe_buyer_cues: tuple[str, ...]
    construction_title_cues: tuple[str, ...]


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
    catalog_code_mappings: tuple[tuple[str, str, tuple[str, ...]], ...]
    pcat: _CompiledProcurementCategoryRules
    ts_rules: _CompiledTradingSystemRules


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

    raw_cat_map = tax.get("catalog_code_mappings") or ()
    cat_entries = [
        (
            str(item.get("prefix") or "").strip().upper(),
            str(item.get("procurement_category") or "").strip(),
            tuple(str(sc) for sc in (item.get("subject_categories") or ()) if str(sc).strip()),
        )
        for item in raw_cat_map
        if isinstance(item, dict) and str(item.get("prefix") or "").strip()
    ]
    cat_entries.sort(key=lambda e: len(e[0]), reverse=True)

    pr = tax.get("procurement_category_rules") or {}
    rl = pr.get("raw_label_cues") or {}
    inst_terms = [
        *(str(x) for x in (pr.get("institutional_service_centers") or ()) if str(x)),
        *(str(x) for x in (pr.get("institutional_org_tails") or ()) if str(x)),
    ]
    inst_terms.sort(key=len, reverse=True)
    action_combos = tuple(
        f"{p}{s}"
        for p in (pr.get("pure_eng_action_prefixes") or ())
        for s in (pr.get("pure_eng_action_suffixes") or ())
    )
    maint_combos = tuple(
        f"{p}{s}"
        for p in (pr.get("pure_eng_maint_prefixes") or ())
        for s in (pr.get("pure_eng_maint_suffixes") or ())
    )
    bare_tails = tuple(
        (str(entry["stem"]), tuple(str(x) for x in (entry.get("suffixes") or ())))
        for entry in (pr.get("pure_eng_bare_prefix_tails") or ())
        if isinstance(entry, dict) and entry.get("stem")
    )
    pcat_rules = _CompiledProcurementCategoryRules(
        non_it_primary_title_cats=frozenset(str(x) for x in (pr.get("non_it_primary_title_cats") or ())),
        it_works_allow_terms=tuple(str(x) for x in (pr.get("it_works_allow_terms") or ())),
        it_explicit_soft_hw_terms=tuple(str(x) for x in (pr.get("it_explicit_soft_hw_terms") or ())),
        it_civil_hard_terms=tuple(str(x) for x in (pr.get("it_civil_hard_terms") or ())),
        civil_epc_scope_terms=tuple(str(x) for x in (pr.get("civil_epc_scope_terms") or ())),
        civil_epc_role_terms=tuple(str(x) for x in (pr.get("civil_epc_role_terms") or ())),
        civil_relocate_org_terms=tuple(str(x) for x in (pr.get("civil_relocate_org_terms") or ())),
        civil_relocate_action_terms=tuple(str(x) for x in (pr.get("civil_relocate_action_terms") or ())),
        agency_suffix_roles=tuple(sorted((str(x) for x in (pr.get("agency_suffix_roles") or ())), key=len, reverse=True)),
        portal_title_prefixes=tuple(str(x) for x in (pr.get("portal_title_prefixes") or ())),
        institutional_strip_terms=tuple(inst_terms),
        construction_agency_suffixes=tuple(str(x) for x in (pr.get("construction_agency_suffixes") or ())),
        goods_subject_cats=frozenset(str(x) for x in (pr.get("goods_subject_cats") or ())),
        pure_eng_service_terms=tuple(str(x).lower() for x in (pr.get("pure_eng_service_terms") or ())),
        pure_eng_action_combos=tuple(x.lower() for x in action_combos),
        pure_eng_maint_combos=tuple(x.lower() for x in maint_combos),
        pure_eng_design_prefixes=tuple(str(x) for x in (pr.get("pure_eng_design_prefixes") or ())),
        pure_eng_bare_prefix_tails=bare_tails,
        pure_eng_sewage_prefixes=tuple(str(x) for x in (pr.get("pure_eng_sewage_prefixes") or ())),
        pure_eng_sewage_suffixes=tuple(str(x) for x in (pr.get("pure_eng_sewage_suffixes") or ())),
        works_construction_exempt_terms=tuple(str(x) for x in (pr.get("works_construction_exempt_terms") or ())),
        epc_tail_anchors=tuple(str(x) for x in (pr.get("epc_tail_anchors") or ())),
        epc_tail_service_terms=tuple(str(x) for x in (pr.get("epc_tail_service_terms") or ())),
        epc_tail_disqualify_terms=tuple(str(x) for x in (pr.get("epc_tail_disqualify_terms") or ())),
        joint_works_sup_terms=tuple(str(x) for x in (pr.get("joint_works_sup_terms") or ())),
        pure_material_goods_terms=tuple(sorted((str(x) for x in (pr.get("pure_material_goods_terms") or ())), key=len, reverse=True)),
        material_purchase_action_terms=tuple(str(x) for x in (pr.get("material_purchase_action_terms") or ())),
        works_material_exempt_terms=tuple(str(x) for x in (pr.get("works_material_exempt_terms") or ())),
        epc_material_goods_terms=tuple(sorted((str(x) for x in (pr.get("epc_material_goods_terms") or ())), key=len, reverse=True)),
        epc_material_verb_prefixes=tuple(sorted((str(x) for x in (pr.get("epc_material_verb_prefixes") or ())), key=len, reverse=True)),
        epc_material_disqualify_tails=tuple(str(x) for x in (pr.get("epc_material_disqualify_tails") or ())),
        civil_works_safeguard_terms=tuple(str(x) for x in (pr.get("civil_works_safeguard_terms") or ())),
        works_infer_terms=tuple(str(x) for x in (pr.get("works_infer_terms") or ())),
        works_infer_construct_targets=tuple(str(x) for x in (pr.get("works_infer_construct_targets") or ())),
        works_infer_repair_targets=tuple(str(x) for x in (pr.get("works_infer_repair_targets") or ())),
        explicit_goods_purchase_terms=tuple(str(x) for x in (pr.get("explicit_goods_purchase_terms") or ())),
        packaged_software_goods_terms=tuple(str(x).lower() for x in (pr.get("packaged_software_goods_terms") or ())),
        custom_software_dev_terms=tuple(str(x).lower() for x in (pr.get("custom_software_dev_terms") or ())),
        services_infer_terms=tuple(str(x).lower() for x in (pr.get("services_infer_terms") or ())),
        goods_infer_terms=tuple(str(x).lower() for x in (pr.get("goods_infer_terms") or ())),
        goods_exclude_terms=tuple(str(x) for x in (pr.get("goods_exclude_terms") or ())),
        goods_cues=tuple(str(x) for x in (rl.get("goods_cues") or ())),
        goods_exclude_cues=tuple(str(x) for x in (rl.get("goods_exclude_cues") or ())),
        services_cues=tuple(str(x) for x in (rl.get("services_cues") or ())),
        services_exclude_cues=tuple(str(x) for x in (rl.get("services_exclude_cues") or ())),
        works_cues=tuple(str(x) for x in (rl.get("works_cues") or ())),
        works_exclude_cues=tuple(str(x) for x in (rl.get("works_exclude_cues") or ())),
        body_works_cues=tuple(str(x) for x in (rl.get("body_works_cues") or ())),
        body_goods_cues=tuple(str(x) for x in (rl.get("body_goods_cues") or ())),
        body_goods_head_exclude_cues=tuple(str(x) for x in (rl.get("body_goods_head_exclude_cues") or ())),
        body_services_cues=tuple(str(x) for x in (rl.get("body_services_cues") or ())),
        body_services_exclude_cues=tuple(str(x) for x in (rl.get("body_services_exclude_cues") or ())),
        service_budget_cues=tuple(str(x) for x in (rl.get("service_budget_cues") or ())),
        subproject_ancillary_prefixes=tuple(str(x) for x in (rl.get("subproject_ancillary_prefixes") or ())),
    )

    tsd = tax.get("trading_system_derivation") or {}
    ts_rules = _CompiledTradingSystemRules(
        gp_source_substrings=tuple(str(x).strip().lower() for x in (tsd.get("gp_source_substrings") or ()) if str(x).strip()),
        construction_source_substrings=tuple(str(x).strip().lower() for x in (tsd.get("construction_source_substrings") or ()) if str(x).strip()),
        soe_source_ids=frozenset(str(x).strip().lower() for x in (tsd.get("soe_source_ids") or ()) if str(x).strip()),
        public_resource_source_substrings=tuple(str(x).strip().lower() for x in (tsd.get("public_resource_source_substrings") or ()) if str(x).strip()),
        gp_project_code_prefixes=tuple(str(x).strip().upper() for x in (tsd.get("gp_project_code_prefixes") or ()) if str(x).strip()),
        gp_methods=frozenset(str(x).strip().lower() for x in (tsd.get("gp_methods") or ()) if str(x).strip()),
        gp_title_cues=tuple(str(x).strip() for x in (tsd.get("gp_title_cues") or ()) if str(x).strip()),
        soe_buyer_cues=tuple(str(x).strip() for x in (tsd.get("soe_buyer_cues") or ()) if str(x).strip()),
        construction_title_cues=tuple(str(x).strip().lower() for x in (tsd.get("construction_title_cues") or ()) if str(x).strip()),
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
        catalog_code_mappings=tuple(cat_entries),
        pcat=pcat_rules,
        ts_rules=ts_rules,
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


_HERITAGE_NON_MEDICAL_CUES = ("博物馆", "博物院", "文物", "考古", "石窟", "遗址", "古籍", "非遗")
_EXPLICIT_MEDICAL_SUBJECT_CUES = ("医用", "医疗", "临床", "医院", "病床", "诊所", "体检", "卫生院")


def is_non_medical_equipment_notice(title: str | None) -> bool:
    t = title or ""
    if not t:
        return False
    if any(c in t for c in _HERITAGE_NON_MEDICAL_CUES) and not any(m in t for m in _EXPLICIT_MEDICAL_SUBJECT_CUES):
        return True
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


_PROPERTY_SERVICE_EXPLICIT_CUES: tuple[str, ...] = (
    "物业管理",
    "物业服务",
    "物业综合服务",
    "保洁服务",
    "环卫保洁",
    "垃圾清运",
    "绿化保洁",
    "园区物业",
)


def is_blocked_property_service_title(title: str | None, quote: str = "") -> bool:
    """Return True when title triggers property_service.negative_guards (e.g. cybersec/infosec)."""
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get("property_service")
    if spec is None or not spec.neg_res:
        return False
    if not any(p.search(t) for p in spec.neg_res):
        return False
    if any(cue in t for cue in _PROPERTY_SERVICE_EXPLICIT_CUES) or (
        quote and any(cue in quote for cue in _PROPERTY_SERVICE_EXPLICIT_CUES)
    ):
        return False
    if spec.neg_override_re is not None:
        if spec.neg_override_re.search(t) or (quote and spec.neg_override_re.search(quote)):
            return False
    return True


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


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    return bool(text) and any(t in text for t in terms)


def _has_pair_within(text: str, anchors: tuple[str, ...], follows: tuple[str, ...], max_gap: int) -> bool:
    if not text:
        return False
    for a in anchors:
        pos = 0
        while (idx := text.find(a, pos)) >= 0:
            after = text[idx + len(a) : idx + len(a) + max_gap + 20]
            nl = after.find("\n")
            if nl >= 0:
                after = after[:nl]
            for f in follows:
                f_idx = after.find(f)
                if 0 <= f_idx <= max_gap:
                    return True
            pos = idx + len(a)
    return False


def _matches_civil_epc_non_it(text: str, rules: _CompiledProcurementCategoryRules) -> bool:
    return _has_pair_within(text, rules.civil_epc_scope_terms, rules.civil_epc_role_terms, 48) or _has_pair_within(
        text, rules.civil_relocate_org_terms, rules.civil_relocate_action_terms, 12
    )


def _strip_institutional_suffixes(text: str, rules: _CompiledProcurementCategoryRules) -> str:
    out = text
    for term in rules.institutional_strip_terms:
        if term in out:
            out = out.replace(term, "")
    return out


def _iter_positions(text: str, sub: str) -> list[int]:
    out: list[int] = []
    pos = 0
    while (idx := text.find(sub, pos)) >= 0:
        out.append(idx)
        pos = idx + len(sub)
    return out


def strip_agency_about_prefix(title: str | None) -> str:
    """Strip leading portal AI tags and procurement-agency '...有限公司关于' prefix without removing core project title."""
    t = (title or "").strip()
    if not t:
        return ""
    rules = _compiled().pcat
    changed = True
    while changed and t:
        changed = False
        for pref in rules.portal_title_prefixes:
            if t.startswith(pref):
                t = t[len(pref) :].strip()
                changed = True
                break
    for sep_pos in _iter_positions(t, "关于"):
        if sep_pos < 4 or sep_pos > 110:
            continue
        left = t[:sep_pos].rstrip()
        if any(ch in left for ch in "。；;\n"):
            continue
        if left.endswith("委托"):
            entrust_idx = left.rfind("受")
            if entrust_idx <= 0 or "，" in left[entrust_idx:] or "," in left[entrust_idx:]:
                continue
            mid = left[entrust_idx + 1 : -2]
            if not (1 <= len(mid) <= 30):
                continue
            company_part = left[:entrust_idx].rstrip()
        else:
            company_part = left
        if any(ch in company_part for ch in "，,"):
            continue
        if company_part.endswith((")", "）")):
            open_idx = max(company_part.rfind("（"), company_part.rfind("("))
            if open_idx <= 0 or not (1 <= len(company_part) - open_idx - 2 <= 12):
                continue
            company_part = company_part[:open_idx]
        if not company_part.endswith("公司"):
            continue
        stem = company_part[:-2]
        if stem.endswith("责任"):
            stem = stem[:-2]
        if stem.endswith("有限"):
            stem = stem[:-2]
        matched_role = ""
        for role in rules.agency_suffix_roles:
            if stem.endswith(role):
                matched_role = role
                break
        if not matched_role:
            continue
        org_head = stem[: -len(matched_role)]
        if 2 <= len(org_head) <= 48:
            rest = t[sep_pos + 2 :].strip()
            return rest or t
    return t


_BUYER_ABOUT_INST_SUFFIXES = (
    "局", "厅", "委", "委员会", "院", "研究院", "检验院", "医院", "中心", "总站", "监督站",
    "站", "办", "办公室", "所", "研究所", "学校", "大学", "学院", "馆", "公司", "集团",
    "银行", "联合会", "协会", "政府", "镇", "街道", "支队", "大队",
)
_NON_SUBJECT_BUYER_PREFIX_RE = re.compile(
    r"^.{2,24}?(?:医疗器械检验(?:研究)?院|食品药品检验(?:研究)?院|药品检验(?:研究)?院|建设工程[\u4e00-\u9fff]{0,12}(?:总站|监督站|管理站|中心|局))"
)
_NON_SUBJECT_IT_ADMIN_CUE_RE = re.compile(
    r"(?:院务|政务|应用|软件|系统|国产适配|信创|办公软件|网上超市|电子卖场|信息化|网站|物业|保洁|保安|食堂|餐饮|法律|审计|档案)"
)
_NON_SUBJECT_DOMAIN_GUARD_RE = re.compile(r"(?:医疗器械|检测试剂|检验设备|施工|工程总承包)")
_EMALL_GOODS_CUES = ("网上超市", "电子卖场")


def strip_buyer_or_agency_about_prefix(title: str | None) -> str:
    """Strip agency prefix plus generic '<BuyerInstitution>关于<Subject>' prefixes for subject/category classification."""
    t = strip_agency_about_prefix(title)
    if not t:
        return ""
    for sep_pos in _iter_positions(t, "关于"):
        if sep_pos < 4 or sep_pos > 48:
            continue
        left = t[:sep_pos]
        if any(ch in left for ch in "。；;\n，,"):
            continue
        if left.endswith((")", "）")):
            open_idx = max(left.rfind("（"), left.rfind("("))
            if open_idx > 0 and 1 <= len(left) - open_idx - 2 <= 12:
                left = left[:open_idx]
        if any(left.endswith(suf) for suf in _BUYER_ABOUT_INST_SUFFIXES):
            rest = t[sep_pos + 2 :].strip()
            if len(rest) >= 6:
                return rest
    return t


def _mask_non_subject_buyer_prefix(text: str) -> str:
    m = _NON_SUBJECT_BUYER_PREFIX_RE.match(text)
    if m is None:
        return text
    after = text[m.end() :].strip()
    if (
        len(after) >= 6
        and _NON_SUBJECT_IT_ADMIN_CUE_RE.search(after)
        and not _NON_SUBJECT_DOMAIN_GUARD_RE.search(after)
    ):
        return after
    return text


def _classification_subject_title(title: str | None) -> str:
    """Isolate classification subject text by stripping buyer/agency prefixes and host construction lot headers."""
    buyer_stripped = strip_buyer_or_agency_about_prefix(title)
    if not buyer_stripped:
        return ""
    masked = _mask_non_subject_buyer_prefix(buyer_stripped)
    return extract_core_subject_title(masked)


def _is_allowed_security_category(title: str, t_work: str, procurement_category: str | None) -> bool:
    if is_blocked_security_weak_current_title(title):
        return False
    c = _compiled()
    spec = c.spec_by_code.get("security_weak_current")
    if procurement_category == "works":
        if _matches_civil_epc_non_it(t_work, c.pcat):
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
    c = _compiled()
    rules = c.pcat
    spec = c.spec_by_code.get("it_software")
    if procurement_category == "works":
        if _matches_civil_epc_non_it(t_work, rules):
            if not (_contains_any(t_work, rules.it_explicit_soft_hw_terms) and not _contains_any(t_work, rules.it_civil_hard_terms)):
                return False
        t_masked = t_work
        if spec is not None and spec.mask_res:
            for mr in spec.mask_res:
                t_masked = mr.sub(lambda m: " " * len(m.group(0)), t_masked)
        return _contains_any(t_masked, rules.it_works_allow_terms)
    if _matches_civil_epc_non_it(t_work, rules) and not _contains_any(t_work, rules.it_explicit_soft_hw_terms):
        return False
    if spec is None or not _matches_positive(spec, t_work):
        med_spec = c.spec_by_code.get("medical_equipment")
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
            if any(cat in rules.non_it_primary_title_cats for cat in surviving_other):
                return False
            if any(cat in rules.non_it_primary_title_cats for cat in classify_title_subject_categories(t_work)):
                return False
    return True


_HOST_WORKS_SUBCONTRACT_CUES: tuple[str, ...] = ("劳务分包", "专业分包", "工程分包")
_BUILDING_AGENCY_SUFFIXES: tuple[str, ...] = (
    "有限公司", "有限责任公司", "集团", "公司", "咨询", "监理", "代理", "设计", "学院", "项目管理", "管理", "事务所", "中心"
)
_GOODS_EXC_STRIP_TERMS: tuple[str, ...] = (
    "服务器", "检测试剂", "检测系统", "服务能力提升", "强基工程", "诊疗服务能力", "综合服务能力"
)
_GOODS_ACQUIRE_VERBS: tuple[str, ...] = ("购置",)
_GOODS_ACQUIRE_TARGETS: tuple[str, ...] = ("设备", "仪器", "物资", "货物", "车辆")
_SERVICES_FALLBACK_CATS: frozenset[str] = frozenset({"it_software", "property_service", "financial_legal_admin"})
_SERVICES_FALLBACK_BLOCK_CUES: tuple[str, ...] = ("用具", "装备", "器材", "修缮", "工作餐", "蓄电池")
_WORKS_FALLBACK_BLOCK_CUES: tuple[str, ...] = ("采购项目", "招标采购", "波纹管", "涂料")
_CIVIL_PROJECT_NON_WORKS_CUES: tuple[str, ...] = (
    "信息化", "信息系统", "软件", "平台", "数据", "能力建设", "品牌", "文化",
    "课程", "学科", "物资", "材料", "设备", "装备", "仪器", "器械", "备件", "耗材", "联合采购",
)


def _clean_work_title(t_core: str, rules: _CompiledProcurementCategoryRules) -> str:
    cleaned = _strip_institutional_suffixes(
        t_core.replace("检验检测设备", "设备").replace("检验检测仪器", "仪器"),
        rules,
    )
    return cleaned or t_core


_MEDICAL_CONSUMABLES_SERVICES_ALLOW_RE = re.compile(r"体外诊断|检[测验]试剂|医用试剂|医用耗材|血液透析")
_EPC_MATERIAL_RESULT_TAILS = ("中标结果", "中标候选人", "中标公告", "中标公示", "成交结果", "成交公告", "结果公告", "结果公示")


def filter_blocked_categories(
    categories: list[str] | tuple[str, ...],
    title: str | None,
    *,
    procurement_category: str | None = None,
) -> list[str]:
    t = title or ""
    raw_trimmed = t.strip()
    buyer_stripped = strip_buyer_or_agency_about_prefix(t)
    stripped_prefix = (
        raw_trimmed[: len(raw_trimmed) - len(buyer_stripped)]
        if buyer_stripped and len(raw_trimmed) > len(buyer_stripped) and raw_trimmed.endswith(buyer_stripped)
        else ""
    )
    masked = _mask_non_subject_buyer_prefix(buyer_stripped)
    t_work, host_isolated = extract_core_subject_title_with_meta(masked)
    host_isolated_non_works = host_isolated and not _contains_any(t_work, _HOST_WORKS_SUBCONTRACT_CUES)
    t_work_inst = _clean_work_title(t_work, _compiled().pcat)
    # Pass 1: filter non-IT categories first so Pass 2 sees surviving primary non-IT categories.
    out: list[str] = []
    for c in categories:
        if c == "consulting_design":
            if procurement_category == "works":
                continue
            if t_work_inst != raw_trimmed:
                cs_spec = _compiled().spec_by_code.get("consulting_design")
                if cs_spec is None or not _matches_positive(cs_spec, t_work_inst):
                    continue
        elif c == "construction_engineering":
            if is_pure_ancillary_title(t_work) or is_epc_material_goods_title(t_work) or host_isolated_non_works:
                continue
        elif c in ("water_conservancy_agriculture", "municipal_infrastructure"):
            spec = _compiled().spec_by_code.get(c)
            if spec is not None and any(p.search(t) for p in spec.uncond_neg_res):
                continue
            if host_isolated_non_works and (spec is None or not _matches_positive(spec, t_work)):
                continue
        elif c == "security_weak_current":
            if not _is_allowed_security_category(t, t_work, procurement_category):
                continue
        elif c == "medical_equipment":
            if is_blocked_medical_title(t) or procurement_category in ("works", "services"):
                continue
            med_spec = _compiled().spec_by_code.get("medical_equipment")
            if masked != buyer_stripped or (
                stripped_prefix and med_spec is not None and _matches_positive(med_spec, stripped_prefix)
            ):
                if med_spec is None or not _matches_positive(med_spec, masked):
                    continue
        elif c == "medical_consumables":
            if is_blocked_medical_consumables_title(t) or procurement_category == "works":
                continue
            if procurement_category == "services" and not _MEDICAL_CONSUMABLES_SERVICES_ALLOW_RE.search(t):
                continue
        elif c == "office_supplies":
            if is_blocked_office_supplies_title(t) or procurement_category == "works":
                continue
        elif c == "property_service":
            if is_blocked_property_service_title(masked) or procurement_category == "works":
                continue
        elif c in ("building_materials", "food_catering"):
            if procurement_category == "works":
                continue
        out.append(c)

    # Pass 2: capital-equipment precedence over accessory/catalog consumables bleed when title explicitly
    # signals medical_equipment without naming medical_consumables.
    if "medical_equipment" in out and "medical_consumables" in out:
        med_eq_spec = _compiled().spec_by_code.get("medical_equipment")
        med_con_spec = _compiled().spec_by_code.get("medical_consumables")
        if (
            med_eq_spec is not None
            and not is_blocked_medical_title(t)
            and _matches_positive(med_eq_spec, masked)
            and (med_con_spec is None or not _matches_positive(med_con_spec, masked))
        ):
            out = [c for c in out if c != "medical_consumables"]

    # Pass 3: filter it_software with visibility into surviving non-IT primary categories.
    if "it_software" in out:
        surviving_other = [c for c in out if c != "it_software"]
        if not _is_allowed_it_software_category(t, t_work, procurement_category, surviving_other):
            out = [c for c in out if c != "it_software"]
    return out


def classify_title_subject_categories(title: str | None) -> list[str]:
    text = _classification_subject_title(title)
    if not text:
        return []
    t_work = _clean_work_title(text, _compiled().pcat)
    codes: list[str] = []
    for spec in _compiled().subject_specs:
        target_text = t_work if spec.code == "consulting_design" else text
        if not _matches_positive(spec, target_text):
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
        if spec.code == "property_service" and is_blocked_property_service_title(text):
            continue
        if spec.code == "water_conservancy_agriculture" and any(p.search(text) for p in spec.uncond_neg_res):
            continue
        if spec.code == "construction_engineering" and (is_pure_ancillary_title(t_work) or is_epc_material_goods_title(t_work)):
            continue
        codes.append(spec.code)
        if len(codes) >= 3:
            break
    return codes


def reconcile_notice_categories(
    raw_cats: list[str] | tuple[str, ...],
    title: str | None,
    *,
    procurement_category: str | None = None,
    masked_title: str | None = None,
    max_cats: int = 4,
) -> list[str]:
    """Single-canon reconciliation merging filtered persisted categories with title-derived categories."""
    t = title or ""
    merged = filter_blocked_categories(raw_cats, t, procurement_category=procurement_category)
    seen = set(merged)
    title_cats = classify_title_subject_categories(masked_title if masked_title is not None else t)
    if not merged:
        for tc in title_cats:
            if tc not in seen:
                merged.append(tc)
                seen.add(tc)
    else:
        for tc in title_cats:
            if tc in ("it_software", "security_weak_current") and tc not in seen:
                merged.append(tc)
                seen.add(tc)
    out = filter_blocked_categories(merged, t, procurement_category=procurement_category)
    if max_cats > 0 and len(out) > max_cats:
        out = out[:max_cats]
    return out


def _has_design_and_construction_joint(text: str) -> bool:
    for sep in ("及", "、", "与", "+"):
        pat = f"设计{sep}施工"
        pos = 0
        while (idx := text.find(pat, pos)) >= 0:
            nxt_pos = idx + len(pat)
            if nxt_pos >= len(text) or text[nxt_pos] != "图":
                return True
            pos = nxt_pos
    return False


def _has_works_construction_exempt(text: str, rules: _CompiledProcurementCategoryRules) -> bool:
    return _contains_any(text, rules.works_construction_exempt_terms) or _has_design_and_construction_joint(text)


def _has_epc_tail_service(
    text: str,
    rules: _CompiledProcurementCategoryRules,
    *,
    max_gap: int = 64,
    service_terms: tuple[str, ...] | None = None,
) -> bool:
    if _contains_any(text, rules.joint_works_sup_terms):
        return False
    svc_list = service_terms if service_terms is not None else rules.epc_tail_service_terms
    for anchor in rules.epc_tail_anchors:
        pos = 0
        while (idx := text.find(anchor, pos)) >= 0:
            tail = text[idx + len(anchor) : idx + len(anchor) + max_gap + 16]
            stop = tail.find("。")
            if stop >= 0:
                tail = tail[:stop]
            for svc in svc_list:
                s_pos = 0
                while (s_idx := tail.find(svc, s_pos)) >= 0:
                    if s_idx <= max_gap:
                        after = tail[s_idx + len(svc) :]
                        if not any(after.startswith(d) for d in rules.epc_tail_disqualify_terms):
                            return True
                    s_pos = s_idx + len(svc)
            pos = idx + len(anchor)
    return False


def _has_pure_eng_service_title(text: str, rules: _CompiledProcurementCategoryRules) -> bool:
    if not text:
        return False
    low = text.lower()
    if any(k in low for k in rules.pure_eng_service_terms):
        return True
    if any(k in low for k in rules.pure_eng_action_combos):
        return True
    if any(k in low for k in rules.pure_eng_maint_combos):
        return True
    if _has_pair_within(text, rules.pure_eng_sewage_prefixes, rules.pure_eng_sewage_suffixes, 8):
        return True
    for pref in rules.pure_eng_design_prefixes:
        if f"{pref}设计" in text:
            return True
    if "设计" in text:
        if "（设计）" in text or "(设计)" in text:
            return True
        pos = 0
        while (idx := text.find("设计", pos)) >= 0:
            after = text[idx + 2 :]
            if after.startswith(("招标", "采购", "标段", "标包", "项目", "合同")):
                return True
            before = text[:idx].rstrip()
            in_open_paren = before.endswith(("(", "（"))
            if before.endswith((")", "）", "(", "（")):
                before = before[:-1]
            if before.endswith(("工程", "项目", "标段", "一期", "二期", "三期")):
                if in_open_paren:
                    close_rel = min((p for p in (after.find(")"), after.find("）")) if p >= 0), default=-1)
                    if 0 <= close_rel <= 12 and not _has_works_construction_exempt(after[:close_rel], rules):
                        return True
                elif not after or after[0] in "/／、，, \t（(" or after.startswith(
                    ("招标", "采购", "中标", "成交", "结果", "候选人", "合同", "比选", "竞争性", "公开", "邀请", "询价", "服务", "标段", "标包")
                ):
                    return True
            pos = idx + 2
    for stem, suffixes in rules.pure_eng_bare_prefix_tails:
        pos = 0
        while (idx := text.find(stem, pos)) >= 0:
            after = text[idx + len(stem) :]
            if (stem in ("勘察", "化粪池") and not after) or any(after.startswith(suf) for suf in suffixes):
                return True
            pos = idx + len(stem)
    return False


def is_epc_material_goods_title(title: str | None) -> bool:
    """Return True when title describes material/equipment procurement under a construction/EPC envelope."""
    t_core = strip_agency_about_prefix(title)
    if not t_core:
        return False
    rules = _compiled().pcat
    t = _clean_work_title(t_core, rules)
    if _has_pair_within(t, ("含",), ("设备", "材料", "物资"), 8):
        return False
    for mat in rules.epc_material_goods_terms:
        pos = 0
        while (idx := t.find(mat, pos)) >= 0:
            if mat in ("物资", "材料"):
                prefix = t[max(0, idx - 12) : idx]
                if any(wk in prefix for wk in ("施工总承包", "工程总承包", "总承包", "EPC", "EPCO")):
                    pos = idx + len(mat)
                    continue
            after = t[idx + len(mat) : idx + len(mat) + 24]
            nl = after.find("\n")
            if nl >= 0:
                after = after[:nl]
            after_stripped = re.sub(r"^\s*[（(][^）)\n]{1,20}[）)]\s*", "", after)
            has_leading_paren_spec = after_stripped != after
            if has_leading_paren_spec and _contains_any(after[: len(after) - len(after_stripped)], ("施工", "安装", "工程", "维保", "维修")):
                pos = idx + len(mat)
                continue
            if mat in ("物资", "材料") and has_leading_paren_spec and re.match(r"^\s*(?:采购|招标|供应|供货|集采|中标|成交|结果|$)", after_stripped):
                tail = t[idx + len(mat) :]
                if not any(dt in tail for dt in rules.epc_material_disqualify_tails):
                    return True
            for act in rules.material_purchase_action_terms:
                a_idx = after_stripped.find(act)
                if 0 <= a_idx <= 16:
                    tail = t[idx + len(mat) :]
                    if not any(dt in tail for dt in rules.epc_material_disqualify_tails):
                        return True
            for rtail in _EPC_MATERIAL_RESULT_TAILS:
                r_idx = after_stripped.find(rtail)
                if 0 <= r_idx <= 4:
                    tail = t[idx + len(mat) :]
                    if not any(dt in tail for dt in rules.epc_material_disqualify_tails) and not _contains_any(after_stripped[:r_idx], ("施工", "安装", "工程", "维保", "维修")):
                        return True
            pos = idx + len(mat)
    for verb in rules.epc_material_verb_prefixes:
        pos = 0
        while (idx := t.find(verb, pos)) >= 0:
            v_end = idx + len(verb)
            after = t[v_end:]
            nl = after.find("\n")
            if nl >= 0:
                after = after[:nl]
            for mat in rules.epc_material_goods_terms:
                m_idx = after.find(mat)
                if 0 <= m_idx <= 8:
                    tail = t[v_end + m_idx + len(mat) :]
                    if not any(dt in tail for dt in rules.epc_material_disqualify_tails):
                        return True
            pos = v_end
    return False


def _has_pure_material_goods(t_work: str, rules: _CompiledProcurementCategoryRules) -> bool:
    if not _has_pair_within(t_work, rules.pure_material_goods_terms, ("采购", "招标", "供应", "供货"), 16):
        return False
    if _has_works_construction_exempt(t_work, rules):
        return False
    if _contains_any(t_work, rules.works_material_exempt_terms):
        return False
    if _has_pair_within(t_work, ("含",), ("设备", "材料", "物资"), 8):
        return False
    return True


def _matches_works_infer_title(t_work: str, rules: _CompiledProcurementCategoryRules) -> bool:
    if _contains_any(t_work, rules.works_infer_terms) or _has_design_and_construction_joint(t_work):
        return True
    if any(f"{tgt}建设" in t_work for tgt in rules.works_infer_construct_targets):
        return True
    if any(f"{tgt}维修" in t_work for tgt in rules.works_infer_repair_targets):
        return True
    pos = 0
    while (idx := t_work.find("建设工程", pos)) >= 0:
        after = t_work[idx + 4 :]
        if not any(after.startswith(suf) for suf in rules.construction_agency_suffixes):
            return True
        pos = idx + 4
    pos = 0
    while (idx := t_work.find("建筑工程", pos)) >= 0:
        after = t_work[idx + 4 :]
        if not any(after.startswith(suf) for suf in _BUILDING_AGENCY_SUFFIXES):
            return True
        pos = idx + 4
    return False


def is_pure_ancillary_title(title: str) -> bool:
    """Return True if a procurement title represents pure ancillary/consulting/O&M/support services rather than construction works."""
    rules = _compiled().pcat
    t = _strip_institutional_suffixes(_classification_subject_title(title), rules)
    t = t.replace("检验检测设备", "设备").replace("检验检测仪器", "仪器")
    epc_tail_svc = _has_epc_tail_service(t, rules)
    return _has_pure_eng_service_title(t, rules) and (not _has_works_construction_exempt(t, rules) or epc_tail_svc)


_EXPLICIT_EPC_WORKS_RE = re.compile(
    r"(?:EPC|EPCO)总承包|设计[-—/、]?施工总承包|设计[-—/、]?采购[-—/、]?施工总承包|工程总承包[（(]?EPC",
    re.IGNORECASE,
)


def normalize_procurement_category(
    raw_cat: str | None,
    title: str,
    subject_categories: list[str] | tuple[str, ...] = (),
) -> str | None:
    """Normalize explicit procurement_category and infer unambiguous missing categories symmetrically."""
    rules = _compiled().pcat
    cat = raw_cat.strip() if isinstance(raw_cat, str) else ""
    t = title or ""
    buyer_stripped = strip_buyer_or_agency_about_prefix(t)
    masked = _mask_non_subject_buyer_prefix(buyer_stripped)
    t_core, host_isolated = extract_core_subject_title_with_meta(masked)
    t_work = _clean_work_title(t_core, rules)
    cs_spec = _compiled().spec_by_code.get("consulting_design")
    is_pure_eng_svc = is_pure_ancillary_title(t)
    is_consulting_only_svc = (
        "consulting_design" in subject_categories
        and not _contains_any(t_work, rules.civil_works_safeguard_terms)
        and (t_work == t.strip() or (cs_spec is not None and _matches_positive(cs_spec, t_work)))
    )
    t_low = t_core.lower()
    t_work_low = t_work.lower()
    is_packaged_sw = (
        any(k in t_low for k in rules.packaged_software_goods_terms)
        and not any(k in t_low for k in rules.custom_software_dev_terms)
        and not _matches_works_infer_title(t_work, rules)
    )
    is_pure_material_goods = _has_pure_material_goods(t_work, rules)
    is_epc_material_goods = is_epc_material_goods_title(t)
    is_emall_goods = (
        _contains_any(t_work, _EMALL_GOODS_CUES)
        and not _has_works_construction_exempt(t_work, rules)
        and not _contains_any(t_work, rules.civil_works_safeguard_terms)
    )
    is_host_works_subcontract = host_isolated and _contains_any(t_work, _HOST_WORKS_SUBCONTRACT_CUES)
    is_host_stripped_svc = (
        host_isolated
        and not is_host_works_subcontract
        and (is_pure_eng_svc or any(k in t_low for k in rules.services_infer_terms))
    )
    is_host_stripped_goods = (
        host_isolated
        and not is_host_stripped_svc
        and not is_host_works_subcontract
        and not _has_works_construction_exempt(t_work, rules)
    )
    is_explicit_goods_no_civil = (
        _contains_any(t_work, rules.explicit_goods_purchase_terms)
        and not _has_works_construction_exempt(t_work, rules)
        and not _contains_any(t_work, rules.civil_works_safeguard_terms)
        and not any(k in t_work_low for k in rules.custom_software_dev_terms)
    )
    if cat == "works" and (is_pure_eng_svc or is_host_stripped_svc or (is_consulting_only_svc and not is_packaged_sw)):
        return "services"
    if cat == "works" and (
        is_pure_material_goods or is_explicit_goods_no_civil or is_epc_material_goods or is_packaged_sw or is_emall_goods or is_host_stripped_goods
    ):
        return "goods"
    if cat == "services" and is_packaged_sw and not is_pure_eng_svc:
        return "goods"
    if cat == "goods" and is_pure_eng_svc and not _contains_any(t_work, rules.explicit_goods_purchase_terms):
        return "services"
    t_goods_low = t_core.replace("无服务器", "").lower()
    if (
        cat == "goods"
        and not is_pure_eng_svc
        and not is_host_stripped_svc
        and not is_consulting_only_svc
        and not is_packaged_sw
        and not is_pure_material_goods
        and not is_epc_material_goods
        and not is_emall_goods
        and not is_host_stripped_goods
        and _matches_works_infer_title(t_work, rules)
        and not _contains_any(t_work, rules.explicit_goods_purchase_terms)
        and not any(k in t_goods_low for k in rules.goods_infer_terms)
    ):
        return "works"
    if (
        cat != "works"
        and _EXPLICIT_EPC_WORKS_RE.search(t_work)
        and not is_pure_eng_svc
        and not is_epc_material_goods
        and not is_pure_material_goods
        and not is_host_stripped_svc
        and not is_host_stripped_goods
    ):
        return "works"
    if cat in ("goods", "works", "services"):
        return cat
    if is_pure_eng_svc or is_host_stripped_svc or (is_consulting_only_svc and not is_packaged_sw):
        return "services"
    if is_pure_material_goods or is_explicit_goods_no_civil or is_epc_material_goods or is_emall_goods or is_host_stripped_goods:
        return "goods"
    if _matches_works_infer_title(t_work, rules):
        return "works"
    if is_packaged_sw:
        return "goods"
    t_exc = t_core.replace("检验检测设备", "设备").replace("检验检测仪器", "仪器")
    for s in _GOODS_EXC_STRIP_TERMS:
        t_exc = t_exc.replace(s, "")
    t_exc = _strip_institutional_suffixes(t_exc, rules)
    goods_excluded = _contains_any(t_exc, rules.goods_exclude_terms)
    if (
        any(k in t_goods_low for k in rules.goods_infer_terms)
        or _has_pair_within(t_core, _GOODS_ACQUIRE_VERBS, _GOODS_ACQUIRE_TARGETS, 10)
    ) and not goods_excluded:
        return "goods"
    if any(k in t_low for k in rules.services_infer_terms):
        return "services"
    if any(sc in rules.goods_subject_cats for sc in subject_categories) and not goods_excluded:
        return "goods"
    if any(sc in _SERVICES_FALLBACK_CATS for sc in subject_categories) and not _contains_any(t_core, _SERVICES_FALLBACK_BLOCK_CUES):
        return "services"
    if "construction_engineering" in subject_categories and not _contains_any(t_work, _WORKS_FALLBACK_BLOCK_CUES):
        return "works"
    if "建设项目" in t_work and not _contains_any(t_work, _CIVIL_PROJECT_NON_WORKS_CUES):
        return "works"
    return None


def classify_catalog_code(raw_code: str | None) -> tuple[str | None, tuple[str, ...]]:
    """Map an official CGP catalog prefix (e.g. A0201, B02, C16, GC) to (procurement_category, subject_categories)."""
    code = (raw_code or "").strip().upper()
    if not code:
        return None, ()
    for prefix, proc_cat, subj_cats in _compiled().catalog_code_mappings:
        if code.startswith(prefix):
            return (proc_cat or None), subj_cats
    return None, ()


def detect_raw_procurement_category_label(raw_label: str | None) -> str | None:
    """Classify an explicit procurement-category form field label value using canonical YAML cues."""
    val = "".join((raw_label or "").split())
    if not val:
        return None
    rules = _compiled().pcat
    if _contains_any(val, rules.goods_cues) and not _contains_any(val, rules.goods_exclude_cues):
        return "goods"
    if _contains_any(val, rules.services_cues) and not _contains_any(val, rules.services_exclude_cues):
        return "services"
    if _contains_any(val, rules.works_cues) and not _contains_any(val, rules.works_exclude_cues):
        return "works"
    return None


def detect_body_procurement_category(hay: str | None) -> str | None:
    """Infer procurement_category from unambiguous notice body metadata cues."""
    if not hay:
        return None
    rules = _compiled().pcat
    compact = re.sub(r"\s*([/>])\s*", r"\1", hay)
    if _contains_any(compact, rules.body_works_cues):
        return "works"
    if _contains_any(compact, rules.body_goods_cues) and not _contains_any(hay[:400], rules.body_goods_head_exclude_cues):
        return "goods"
    if _contains_any(compact, rules.body_services_cues) and not _contains_any(compact, rules.body_services_exclude_cues):
        return "services"
    return None


def is_service_budget_title(title: str | None) -> bool:
    """Return True if title indicates an ancillary consulting/design/supervision/technical service fee rather than construction works."""
    raw = title or ""
    rules = _compiled().pcat
    if not _contains_any(raw, rules.service_budget_cues):
        return False
    stripped = _strip_institutional_suffixes(_classification_subject_title(raw), rules)
    return not _has_works_construction_exempt(stripped, rules) or _has_epc_tail_service(stripped, rules)


def _strip_leading_agency_prefix(t: str, rules) -> str:
    """Strip a leading '<agency company>' prefix even when the title omits '关于'."""
    if not t:
        return t
    for co_suf in ("有限责任公司", "有限公司"):
        idx = t.find(co_suf)
        if idx < 4 or idx > 48:
            continue
        head = t[:idx]
        if any(ch in head for ch in "，,。；;\n"):
            continue
        matched_role = False
        for role in rules.agency_suffix_roles:
            if head.endswith(role) and 2 <= len(head) - len(role) <= 32:
                matched_role = True
                break
        if not matched_role:
            continue
        rest = t[idx + len(co_suf) :].lstrip()
        if len(rest) >= 6 and not rest.startswith(("招标代理", "采购代理", "代理机构")):
            return rest
    return t


def classify_project_scope_from_title(title: str | None) -> str:
    """Partition ancillary procurement (supervision, design, audit, agency, testing) from main works/goods."""
    rules = _compiled().pcat
    t = _strip_leading_agency_prefix(
        _strip_institutional_suffixes(_classification_subject_title(title or ""), rules),
        rules,
    )
    if not _contains_any(t, rules.subproject_ancillary_prefixes):
        return "main"
    epc_tail_svc = _has_epc_tail_service(
        t,
        rules,
        max_gap=20,
        service_terms=("监理", "全过程工程咨询", "全过程咨询", "造价咨询", "招标代理", "工程检测", "跟踪审计"),
    )
    if _has_works_construction_exempt(t, rules) and not epc_tail_svc:
        return "main"
    if "监理" in t:
        return "ancillary:supervision"
    if _contains_any(t, ("造价", "跟踪审计", "审计", "评估")):
        return "ancillary:cost_audit"
    if _contains_any(t, ("勘察", "设计")):
        return "ancillary:design"
    if _contains_any(t, ("检测", "监测", "测绘", "图审", "施工图审查")):
        is_hw_only = _contains_any(
            t, ("检测设备", "检测系统", "检测仪", "监测设备", "监测系统", "监测仪")
        ) and not _contains_any(
            t, ("检测服务", "监测服务", "工程检测", "工程质量检测", "外委质量检测", "质量检测服务", "环境监测", "第三方检测", "测绘", "图审", "施工图审查")
        )
        if not is_hw_only:
            return "ancillary:testing"
    if _contains_any(t, ("招标代理", "代理服务", "全过程工程咨询", "全过程咨询", "工程咨询", "项目管理服务")):
        return "ancillary:agency"
    return "main"


def is_ancillary_engineering_split_title(title: str | None) -> bool:
    """Return True when title describes ancillary construction consulting/survey/design/supervision/audit/study scope."""
    if classify_project_scope_from_title(title) != "main":
        return True
    rules = _compiled().pcat
    t = _strip_leading_agency_prefix(
        _strip_institutional_suffixes(_classification_subject_title(title or ""), rules),
        rules,
    )
    if "可研" not in t and "可行性研究" not in t:
        return False
    epc_tail_svc = _has_epc_tail_service(
        t,
        rules,
        max_gap=20,
        service_terms=("监理", "全过程工程咨询", "全过程咨询", "造价咨询", "招标代理", "工程检测", "跟踪审计"),
    )
    return not _has_works_construction_exempt(t, rules) or epc_tail_svc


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
            hay_sw_fallback = hay_raw.replace("软件无线电", "")
            if (matched and not has_dev_cue) or (
                spec.goods_software_fallback
                and procurement_category == "goods"
                and "软件" in hay_sw_fallback
                and not has_dev_cue
            ):
                tags.append(spec.tag)
        elif matched:
            tags.append(spec.tag)
    return tags


_VALID_TRADING_SYSTEMS = frozenset({"government_procurement", "construction_bidding", "soe_procurement"})


def derive_trading_system(
    raw_trading_system: str | None = None,
    *,
    source_id: str | None = None,
    project_code: str | None = None,
    method: str | None = None,
    procurement_category: str | None = None,
    title: str | None = None,
    buyer_name: str | None = None,
) -> str | None:
    """Deterministically derive trading_system from Canon rules (zero-fabrication)."""
    raw = (raw_trading_system or "").strip()
    if raw in _VALID_TRADING_SYSTEMS:
        return raw
    rules = _compiled().ts_rules
    sid = (source_id or "").strip().lower()
    if sid:
        if any(sub in sid for sub in rules.gp_source_substrings):
            return "government_procurement"
        if any(sub in sid for sub in rules.construction_source_substrings):
            return "construction_bidding"
        if sid in rules.soe_source_ids:
            return "soe_procurement"
    pcode = (project_code or "").strip().upper()
    if pcode and any(pcode.startswith(pref) for pref in rules.gp_project_code_prefixes):
        return "government_procurement"
    buyer = (buyer_name or "").strip()
    if buyer and any(cue in buyer for cue in rules.soe_buyer_cues):
        return "soe_procurement"
    meth = (method or "").strip().lower()
    if meth and meth in rules.gp_methods:
        return "government_procurement"
    t = (title or "").strip()
    if t and any(cue in t for cue in rules.gp_title_cues):
        return "government_procurement"
    if not sid or any(sub in sid for sub in rules.public_resource_source_substrings):
        pcat = (procurement_category or "").strip().lower()
        t_low = t.lower()
        if pcat == "works" or (t_low and any(cue in t_low for cue in rules.construction_title_cues)):
            return "construction_bidding"
    return None
