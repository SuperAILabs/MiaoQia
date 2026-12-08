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
    if _matches_positive(spec, t) or (quote and _matches_positive(spec, quote)):
        return False
    return any(p.search(t) for p in spec.sec_neg_res)


def is_pure_guard_notice(title: str | None, quote: str = "") -> bool:
    t = title or ""
    if not t:
        return False
    spec = _compiled().spec_by_code.get("security_weak_current")
    if spec is None:
        return False
    if not any(p.search(t) for p in spec.neg_res):
        return False
    if spec.neg_override_re is not None:
        if spec.neg_override_re.search(t) or (quote and spec.neg_override_re.search(quote)):
            return False
    return True


def filter_blocked_categories(categories: list[str] | tuple[str, ...], title: str | None) -> list[str]:
    out = list(categories)
    t = title or ""
    if is_pure_guard_notice(t):
        out = [c for c in out if c not in ("security_weak_current", "it_software")]
    if is_non_medical_equipment_notice(t):
        out = [c for c in out if c != "medical_equipment"]
    return out


def classify_title_subject_categories(title: str | None) -> list[str]:
    text = (title or "").strip()
    if not text:
        return []
    codes: list[str] = []
    for spec in _compiled().subject_specs:
        if not _matches_positive(spec, text):
            continue
        if spec.code == "medical_equipment" and is_blocked_medical_title(text):
            continue
        if spec.code in ("security_weak_current", "it_software") and is_pure_guard_notice(text):
            continue
        codes.append(spec.code)
        if len(codes) >= 3:
            break
    return codes
