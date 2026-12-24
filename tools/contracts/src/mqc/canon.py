"""Canonical alias & taxonomy compiler and cross-language invariant checks."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from .repo import Repo, load_yaml
from .report import Report

CANON_BUNDLE_TARGETS = (
    Path("data/sdk/src/miaoqia/sdk/canon/canon_bundle.json"),
    Path("services/contracts/canon/canon_bundle.json"),
)

MAX_CANON_REGEXES = 180
MAX_CANON_REGEX_BRANCHES = 3600
MAX_CANON_KEYWORDS = 600

_SIX_DIGIT_RE = re.compile(r"^[0-9]{6}$")

_RE2_CHECK_GO = r"""package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"regexp"
)

type item struct {
	Where   string `json:"where"`
	Pattern string `json:"pattern"`
}

func main() {
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	var items []item
	if err := json.Unmarshal(raw, &items); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	bad := []string{}
	for _, it := range items {
		if _, err := regexp.Compile(it.Pattern); err != nil {
			bad = append(bad, fmt.Sprintf("%s: %v", it.Where, err))
		}
	}
	out, _ := json.Marshal(bad)
	_, _ = os.Stdout.Write(out)
}
"""


def _canon_paths(repo: Repo) -> dict[str, Path]:
    base = repo.contracts / "canon"
    return {
        "regions": base / "regions.yaml",
        "brands": base / "brands.yaml",
        "orgs": base / "orgs.yaml",
        "taxonomy": base / "taxonomy.yaml",
        "golden_cases": base / "golden_cases.yaml",
    }


def _discover_source_fallback_regions(repo: Repo, regions_doc: dict) -> dict[str, str]:
    provinces = regions_doc.get("provinces") or {}
    cities = regions_doc.get("cities") or {}
    counties = regions_doc.get("counties") or {}
    name_lookup = {**provinces, **cities, **counties}

    derived: dict[str, str] = {}
    disc_dir = repo.root / "packs/information_domains/procurement/discovery"
    if disc_dir.is_dir():
        for path in sorted(disc_dir.glob("*.yaml")):
            doc = load_yaml(path) or {}
            for portal in doc.get("portals") or ():
                if not isinstance(portal, dict):
                    continue
                sid = portal.get("linked_source_id")
                tier = portal.get("tier")
                reg = portal.get("region") or {}
                prov_code = str(reg.get("province_code") or "").strip()
                if not isinstance(sid, str) or not sid.strip():
                    continue
                if tier not in ("L2_provincial", "L3_municipal"):
                    continue
                if not prov_code or prov_code == "000000":
                    continue
                city_name = str(reg.get("city_name") or "").strip()
                code = name_lookup.get(city_name) if city_name else None
                derived[sid.strip()] = code or prov_code

    overrides = regions_doc.get("source_fallback_overrides") or {}
    for sid, code in overrides.items():
        derived[str(sid).strip()] = str(code).strip()
    return dict(sorted(derived.items()))


def _build_code_to_region_name(regions_doc: dict, name_to_code: dict[str, str]) -> dict[str, str]:
    out = {str(k): str(v) for k, v in (regions_doc.get("code_labels_override") or {}).items()}
    suffixes = ("市", "省", "自治区", "自治州", "县", "盟", "地区")
    for name, code in name_to_code.items():
        if code in ("000000", "100000"):
            continue
        cur = out.get(code)
        if cur is None or (any(name.endswith(s) for s in suffixes) and len(name) >= len(cur)):
            out[code] = name
    for name, codes in (regions_doc.get("ambiguous_counties") or {}).items():
        for raw_code in codes or ():
            code = str(raw_code)
            if code in ("000000", "100000"):
                continue
            if code not in out:
                out[code] = str(name)
    return dict(sorted(out.items()))


def compile_canon_bundle(repo: Repo) -> dict:
    """Compile contracts/canon/*.yaml + procurement discovery metadata into one canonical bundle dict."""
    paths = _canon_paths(repo)
    regions_doc = load_yaml(paths["regions"]) or {}
    brands_doc = load_yaml(paths["brands"]) or {}
    orgs_doc = load_yaml(paths["orgs"]) or {}
    tax_doc = load_yaml(paths["taxonomy"]) or {}

    special_codes = {str(k): str(v) for k, v in (regions_doc.get("special_codes") or {}).items()}
    special_aliases = {str(k): str(v) for k, v in (regions_doc.get("special_aliases") or {}).items()}
    macro_regions = {str(k): [str(c) for c in v] for k, v in (regions_doc.get("macro_regions") or {}).items()}
    provinces = {str(k): str(v) for k, v in (regions_doc.get("provinces") or {}).items()}
    cities = {str(k): str(v) for k, v in (regions_doc.get("cities") or {}).items()}
    counties = {str(k): str(v) for k, v in (regions_doc.get("counties") or {}).items()}
    ambiguous_counties = {
        str(k): sorted({str(c) for c in (v or ())})
        for k, v in sorted((regions_doc.get("ambiguous_counties") or {}).items())
    }
    filter_only = {str(k): str(v) for k, v in (regions_doc.get("filter_only_aliases") or {}).items()}

    extract_region_codes = {**provinces, **cities, **counties}
    name_to_code = {**special_aliases, **extract_region_codes, **filter_only}
    code_to_name = _build_code_to_region_name(regions_doc, name_to_code)
    source_fallback_regions = _discover_source_fallback_regions(repo, regions_doc)

    # Tier B brand noise exact set + auto-merged region names.
    noise_cfg = brands_doc.get("tier_b_noise") or {}
    noise_exact: set[str] = {str(x) for x in (noise_cfg.get("exact") or ())}
    if noise_cfg.get("auto_include_regions", False):
        noise_exact.update(extract_region_codes.keys())
        noise_exact.update(ambiguous_counties.keys())

    regions_out = {
        "special_codes": special_codes,
        "special_aliases": special_aliases,
        "macro_regions": macro_regions,
        "provinces": provinces,
        "cities": cities,
        "counties": counties,
        "ambiguous_counties": ambiguous_counties,
        "filter_only_aliases": filter_only,
        "name_to_code": dict(sorted(name_to_code.items())),
        "code_to_name": code_to_name,
        "source_fallback_regions": source_fallback_regions,
        "source_default_regions": {
            str(k): str(v) for k, v in sorted((regions_doc.get("source_default_regions") or {}).items())
        },
        "location_labels": [str(x) for x in (regions_doc.get("location_labels") or ())],
        "admin_unit_suffixes": [str(x) for x in (regions_doc.get("admin_unit_suffixes") or ())],
        "admin_prefix_boundary": [str(x) for x in (regions_doc.get("admin_prefix_boundary") or ())],
        "road_landmark_suffix_pattern": str(regions_doc.get("road_landmark_suffix_pattern") or ""),
        "directional_landmark_suffix_pattern": str(regions_doc.get("directional_landmark_suffix_pattern") or ""),
        "corridor_pattern": str(regions_doc.get("corridor_pattern") or ""),
        "central_soe_hq_pattern": str(regions_doc.get("central_soe_hq_pattern") or ""),
        "central_ministry_or_hq_pattern": str(regions_doc.get("central_ministry_or_hq_pattern") or ""),
        "cobrand_prefix_pattern": str(regions_doc.get("cobrand_prefix_pattern") or ""),
        "cobrand_suffix_pattern": str(regions_doc.get("cobrand_suffix_pattern") or ""),
    }

    tier_a_brands = []
    seen_model_prefixes: dict[str, str] = {}
    for item in brands_doc.get("tier_a_brands") or ():
        canonical = str(item["canonical"])
        aliases = [str(a) for a in (item.get("aliases") or ())]
        model_prefixes = [str(p) for p in (item.get("model_prefixes") or ())]
        context_model_prefixes = {
            str(ctx_k): [str(v) for v in ctx_vals]
            for ctx_k, ctx_vals in (item.get("context_model_prefixes") or {}).items()
        }
        for mp in model_prefixes:
            key = ("*", mp.strip().lower())
            if key in seen_model_prefixes and seen_model_prefixes[key] != canonical:
                raise ValueError(f"brands.yaml model_prefixes collision on {mp!r}: {seen_model_prefixes[key]} vs {canonical}")
            seen_model_prefixes[key] = canonical
        for ctx_k, vals in context_model_prefixes.items():
            for mp in vals:
                key = (ctx_k, mp.strip().lower())
                if key in seen_model_prefixes and seen_model_prefixes[key] != canonical:
                    raise ValueError(f"brands.yaml context_model_prefixes[{ctx_k}] collision on {mp!r}: {seen_model_prefixes[key]} vs {canonical}")
                seen_model_prefixes[key] = canonical
        tier_a_brands.append({
            "canonical": canonical,
            "aliases": aliases,
            "strong_text_aliases": [str(a) for a in (item.get("strong_text_aliases") or ())],
            "exclude_patterns": [str(p) for p in (item.get("exclude_patterns") or ())],
            "owner_orgs": [str(o) for o in (item.get("owner_orgs") or ())],
            "context_aliases": {
                str(ctx_k): [str(v) for v in ctx_vals]
                for ctx_k, ctx_vals in (item.get("context_aliases") or {}).items()
            },
            "model_prefixes": model_prefixes,
            "context_model_prefixes": context_model_prefixes,
        })

    cjk_b_raw = brands_doc.get("cjk_boundary_rules") or {}
    brands_out = {
        "tier_c_policy": dict(brands_doc.get("tier_c_policy") or {"min_runes": 2, "max_runes": 32, "max_bytes": 96}),
        "strip_trailing_pai_exempt": [str(x) for x in (brands_doc.get("strip_trailing_pai_exempt") or ())],
        "conglomerate_shared_brands": [str(x) for x in (brands_doc.get("conglomerate_shared_brands") or ())],
        "tier_a_brands": tier_a_brands,
        "tier_b_noise_exact": sorted(noise_exact),
        "tier_b_noise_substrings": [str(x) for x in (noise_cfg.get("substrings") or ())],
        "tier_b_noise_patterns": [str(x) for x in (noise_cfg.get("patterns") or ())],
        "cjk_boundary_rules": {
            "corp_tail_starts": [str(x) for x in (cjk_b_raw.get("corp_tail_starts") or ())],
            "corp_legal_tail_starts": [str(x) for x in (cjk_b_raw.get("corp_legal_tail_starts") or ())],
            "corp_prefix_allow": [str(x) for x in (cjk_b_raw.get("corp_prefix_allow") or ())],
            "translit_tail_chars": str(cjk_b_raw.get("translit_tail_chars") or ""),
            "translit_modifier_allow": [str(x) for x in (cjk_b_raw.get("translit_modifier_allow") or ())],
        },
    }

    org_v_raw = orgs_doc.get("validation_rules") or {}
    orgs_out = {
        "parenthesis_style": str(orgs_doc.get("parenthesis_style") or "halfwidth_match_key"),
        "junk_headers": [str(x) for x in (orgs_doc.get("junk_headers") or ())],
        "bare_generic_suffixes": [str(x) for x in (orgs_doc.get("bare_generic_suffixes") or ())],
        "non_org_legal_form_suffixes": [str(x) for x in (orgs_doc.get("non_org_legal_form_suffixes") or ())],
        "patterns": {str(k): str(v) for k, v in (orgs_doc.get("patterns") or {}).items()},
        "validation_rules": {
            "country_brand_origins": [str(x) for x in (org_v_raw.get("country_brand_origins") or ())],
            "bad_org_prefixes": [str(x) for x in (org_v_raw.get("bad_org_prefixes") or ())],
            "ascii_org_suffix_tokens": [str(x) for x in (org_v_raw.get("ascii_org_suffix_tokens") or ())],
        },
        "canonical_org_aliases": [
            {"canonical": str(x["canonical"]), "aliases": [str(a) for a in (x.get("aliases") or ())]}
            for x in (orgs_doc.get("canonical_org_aliases") or ())
        ],
        "canonical_write_aliases": [
            {"canonical": str(x["canonical"]), "aliases": [str(a) for a in (x.get("aliases") or ())]}
            for x in (orgs_doc.get("canonical_write_aliases") or ())
        ],
        "canonical_write_prefix_aliases": [
            {
                "canonical_prefix": str(x["canonical_prefix"]),
                "alias_prefixes": [str(a) for a in (x.get("alias_prefixes") or ())],
            }
            for x in (orgs_doc.get("canonical_write_prefix_aliases") or ())
        ],
        "umbrella_org_query_aliases": [
            {
                "triggers": [str(t) for t in (x.get("triggers") or ())],
                "expands_to": [str(e) for e in (x.get("expands_to") or ())],
                "excludes": [str(ex) for ex in (x.get("excludes") or ())],
            }
            for x in (orgs_doc.get("umbrella_org_query_aliases") or ())
        ],
    }

    def _compile_enum_group(entries: list[dict]) -> dict:
        labels: dict[str, str] = {}
        aliases: dict[str, str] = {}
        for entry in entries:
            code = str(entry["code"])
            label = str(entry["label"])
            labels[code] = label
            aliases[label] = code
            aliases[code] = code
            for al in entry.get("aliases") or ():
                aliases[str(al)] = code
        return {"labels": labels, "aliases": aliases}

    subj_specs = []
    subj_labels: dict[str, str] = {}
    subj_aliases: dict[str, str] = {}
    for entry in tax_doc.get("subject_categories") or ():
        code = str(entry["code"])
        label = str(entry["label"])
        subj_labels[code] = label
        subj_aliases[label] = code
        subj_aliases[code] = code
        for al in entry.get("query_aliases") or ():
            subj_aliases[str(al)] = code
        subj_specs.append({
            "code": code,
            "label": label,
            "query_aliases": [str(a) for a in (entry.get("query_aliases") or ())],
            "positive_patterns": [str(p) for p in (entry.get("positive_patterns") or ())],
            "ascii_boundary_tokens": [str(t) for t in (entry.get("ascii_boundary_tokens") or ())],
            "positive_mask_patterns": [str(p) for p in (entry.get("positive_mask_patterns") or ())],
            "unconditional_negative_guards": [str(p) for p in (entry.get("unconditional_negative_guards") or ())],
            "negative_guards": [str(p) for p in (entry.get("negative_guards") or ())],
            "negative_override_cues": str(entry.get("negative_override_cues") or ""),
            "secondary_negative_guards": [str(p) for p in (entry.get("secondary_negative_guards") or ())],
        })

    disq_raw = tax_doc.get("disqualification_rules") or {}
    disqualification_rules = {
        "reason_pattern": str(disq_raw.get("reason_pattern") or ""),
        "hard_cues": [str(x) for x in (disq_raw.get("hard_cues") or ())],
        "soft_cues": [str(x) for x in (disq_raw.get("soft_cues") or ())],
        "prospective_cues": [str(x) for x in (disq_raw.get("prospective_cues") or ())],
        "stop_headings": [str(x) for x in (disq_raw.get("stop_headings") or ())],
    }
    it_sub_raw = tax_doc.get("it_subcategory_rules") or {}
    it_subcategory_rules = {
        "eligible_categories": [str(x) for x in (it_sub_raw.get("eligible_categories") or ())],
        "cots_dev_block_cues": [str(x) for x in (it_sub_raw.get("cots_dev_block_cues") or ())],
        "tags": [
            {
                "tag": str(item["tag"]),
                "block_on_dev_cue": bool(item.get("block_on_dev_cue", False)),
                "goods_software_fallback": bool(item.get("goods_software_fallback", False)),
                "cues": [str(c) for c in (item.get("cues") or ())],
                "ascii_tokens": [str(a) for a in (item.get("ascii_tokens") or ())],
            }
            for item in (it_sub_raw.get("tags") or ())
        ],
    }

    taxonomy_out = {
        "notice_types": _compile_enum_group(tax_doc.get("notice_types") or ()),
        "procurement_categories": _compile_enum_group(tax_doc.get("procurement_categories") or ()),
        "methods": _compile_enum_group(tax_doc.get("methods") or ()),
        "multi_method_aliases": {
            str(k): [str(m) for m in v]
            for k, v in (tax_doc.get("multi_method_aliases") or {}).items()
        },
        "multi_category_aliases": {
            str(k): [str(c) for c in v]
            for k, v in (tax_doc.get("multi_category_aliases") or {}).items()
        },
        "trading_systems": _compile_enum_group(tax_doc.get("trading_systems") or ()),
        "evaluation_methods": _compile_enum_group(tax_doc.get("evaluation_methods") or ()),
        "project_stages": _compile_enum_group(tax_doc.get("project_stages") or ()),
        "subject_categories": {
            "labels": subj_labels,
            "aliases": subj_aliases,
            "specs": subj_specs,
        },
        "disqualification_rules": disqualification_rules,
        "it_subcategory_rules": it_subcategory_rules,
        "sme_policy_rules": dict(tax_doc.get("sme_policy_rules") or {}),
        "oem_auth_rules": dict(tax_doc.get("oem_auth_rules") or {}),
        "junk_lot_name_rules": dict(tax_doc.get("junk_lot_name_rules") or {}),
        "catalog_code_mappings": [
            {
                "prefix": str(item["prefix"]),
                "procurement_category": str(item["procurement_category"]),
                "subject_categories": [str(sc) for sc in (item.get("subject_categories") or ())],
            }
            for item in (tax_doc.get("catalog_code_mappings") or ())
        ],
        "procurement_category_rules": dict(tax_doc.get("procurement_category_rules") or {}),
        "trading_system_derivation": dict(tax_doc.get("trading_system_derivation") or {}),
    }

    return {
        "schema_version": "1.0",
        "regions": regions_out,
        "brands": brands_out,
        "orgs": orgs_out,
        "taxonomy": taxonomy_out,
    }


def render_canon_bundle(repo: Repo) -> bytes:
    bundle = compile_canon_bundle(repo)
    return (json.dumps(bundle, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _collect_regexes(regions_doc: dict, brands_doc: dict, orgs_doc: dict, tax_doc: dict) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for k in (
        "road_landmark_suffix_pattern",
        "directional_landmark_suffix_pattern",
        "corridor_pattern",
        "central_soe_hq_pattern",
        "central_ministry_or_hq_pattern",
        "cobrand_prefix_pattern",
        "cobrand_suffix_pattern",
    ):
        pat = regions_doc.get(k)
        if pat:
            out.append({"where": f"regions.yaml:{k}", "pattern": str(pat)})
    for spec in brands_doc.get("tier_a_brands") or ():
        for idx, pat in enumerate(spec.get("exclude_patterns") or ()):
            out.append({"where": f"brands.yaml:tier_a[{spec.get('canonical')}].exclude_patterns[{idx}]", "pattern": str(pat)})
    for idx, pat in enumerate((brands_doc.get("tier_b_noise") or {}).get("patterns") or ()):
        out.append({"where": f"brands.yaml:tier_b_noise.patterns[{idx}]", "pattern": str(pat)})
    for k, pat in (orgs_doc.get("patterns") or {}).items():
        if pat:
            out.append({"where": f"orgs.yaml:patterns.{k}", "pattern": str(pat)})
    for spec in tax_doc.get("subject_categories") or ():
        code = spec.get("code")
        for field in (
            "positive_patterns",
            "positive_mask_patterns",
            "unconditional_negative_guards",
            "negative_guards",
            "secondary_negative_guards",
        ):
            for idx, pat in enumerate(spec.get(field) or ()):
                out.append({"where": f"taxonomy.yaml:{code}.{field}[{idx}]", "pattern": str(pat)})
        if spec.get("negative_override_cues"):
            out.append({"where": f"taxonomy.yaml:{code}.negative_override_cues", "pattern": str(spec["negative_override_cues"])})
    disq_pat = (tax_doc.get("disqualification_rules") or {}).get("reason_pattern")
    if disq_pat:
        out.append({"where": "taxonomy.yaml:disqualification_rules.reason_pattern", "pattern": str(disq_pat)})
    return out


def _check_go_re2(regexes: list[dict[str, str]], r: Report) -> None:
    if not regexes:
        return
    for item in regexes:
        try:
            re.compile(item["pattern"])
        except re.error as exc:
            r.error(item["where"], f"C1 Python 正则编译失败：{exc}")
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "re2check.go"
        script.write_text(_RE2_CHECK_GO, encoding="utf-8")
        proc = subprocess.run(
            ["go", "run", str(script)],
            input=json.dumps(regexes, ensure_ascii=False),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            r.error("canon/re2", f"C1 Go RE2 检查进程失败：{proc.stderr.strip()}")
            return
        try:
            bad = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            r.error("canon/re2", f"C1 Go RE2 输出解析失败：{exc}")
            return
        for msg in (bad or ()):
            where, _, detail = str(msg).partition(": ")
            r.error(where, f"C1 不兼容 Go RE2 正则语法（禁止 lookbehind/lookahead）：{detail}")


def check_canon(repo: Repo) -> Report:
    r = Report()
    paths = _canon_paths(repo)
    missing = [str(p.relative_to(repo.root)) for p in paths.values() if not p.exists()]
    if missing:
        for m in missing:
            r.error(m, "C0 缺少规范词典契约文件")
        return r

    regions_doc = load_yaml(paths["regions"]) or {}
    brands_doc = load_yaml(paths["brands"]) or {}
    orgs_doc = load_yaml(paths["orgs"]) or {}
    tax_doc = load_yaml(paths["taxonomy"]) or {}
    golden_doc = load_yaml(paths["golden_cases"]) or {}

    # 1. Golden vector count check (>= 200)
    total_golden = sum(
        len(golden_doc.get(k) or ())
        for k in ("region_resolve", "region_filter", "brand_classify", "brand_extract_text", "org_clean", "taxonomy")
    )
    if total_golden < 200:
        r.error("contracts/canon/golden_cases.yaml", f"C0 黄金测试用例不足 200 条：当前 {total_golden}")

    # 2. Region integrity & override checks
    provinces = regions_doc.get("provinces") or {}
    cities = regions_doc.get("cities") or {}
    counties = regions_doc.get("counties") or {}
    ambiguous_counties = regions_doc.get("ambiguous_counties") or {}
    extract_codes = {**provinces, **cities, **counties}
    for tier_name, mapping in (("provinces", provinces), ("cities", cities), ("counties", counties)):
        for k, code in mapping.items():
            if not _SIX_DIGIT_RE.fullmatch(str(code)):
                r.error("contracts/canon/regions.yaml", f"C0 {tier_name}[{k!r}] 非法行政区划编码：{code!r}")
    for k, codes in ambiguous_counties.items():
        if str(k) in counties:
            r.error("contracts/canon/regions.yaml", f"C0 ambiguous_counties[{k!r}] 与 counties 冲突")
        if not isinstance(codes, list) or not codes:
            r.error("contracts/canon/regions.yaml", f"C0 ambiguous_counties[{k!r}] 必须为非空编码列表")
            continue
        norm_codes = [str(c) for c in codes]
        if norm_codes != sorted(set(norm_codes)) or any(not _SIX_DIGIT_RE.fullmatch(c) for c in norm_codes):
            r.error("contracts/canon/regions.yaml", f"C0 ambiguous_counties[{k!r}] 须为有序唯一6位编码：{codes!r}")
    for k, code in (regions_doc.get("source_fallback_overrides") or {}).items():
        if not _SIX_DIGIT_RE.fullmatch(str(code)):
            r.error("contracts/canon/regions.yaml", f"C0 source_fallback_overrides[{k!r}] 非法编码：{code!r}")

    # 3. RE2 regex compatibility gate
    regexes = _collect_regexes(regions_doc, brands_doc, orgs_doc, tax_doc)
    _check_go_re2(regexes, r)

    # 4. Brand Tier A collision & Tier A/B overlap gate
    noise_cfg = brands_doc.get("tier_b_noise") or {}
    noise_exact = {str(x) for x in (noise_cfg.get("exact") or ())}
    if noise_cfg.get("auto_include_regions", False):
        noise_exact.update(extract_codes.keys())
        noise_exact.update(str(k) for k in ambiguous_counties.keys())
    noise_folded = {" ".join(x.split()).lower(): x for x in noise_exact}

    seen_canonicals: set[str] = set()
    seen_aliases: dict[str, str] = {}
    for spec in brands_doc.get("tier_a_brands") or ():
        canonical = str(spec.get("canonical") or "").strip()
        if not canonical:
            r.error("contracts/canon/brands.yaml", "C2 Tier A 品牌缺少 canonical")
            continue
        if canonical in seen_canonicals:
            r.error("contracts/canon/brands.yaml", f"C2 Tier A 规范品牌名重复：{canonical!r}")
        seen_canonicals.add(canonical)
        aliases = [str(a) for a in (spec.get("aliases") or ())]
        if canonical not in aliases:
            aliases.append(canonical)
        alias_set = set(aliases)
        for st in spec.get("strong_text_aliases") or ():
            if str(st) not in alias_set:
                r.error("contracts/canon/brands.yaml", f"C2 {canonical} 的 strong_text_aliases[{st!r}] 未在 aliases 中声明")
        all_check_terms = list(aliases)
        for ctx_vals in (spec.get("context_aliases") or {}).values():
            all_check_terms.extend(str(v) for v in ctx_vals)
        for term in all_check_terms:
            folded = " ".join(term.split()).lower()
            if folded in seen_aliases and seen_aliases[folded] != canonical:
                r.error("contracts/canon/brands.yaml", f"C2 品牌别名冲突：{term!r} 同时指向 {seen_aliases[folded]!r} 与 {canonical!r}")
            else:
                seen_aliases[folded] = canonical
            if folded in noise_folded:
                r.error("contracts/canon/brands.yaml", f"C2 Tier A 别名 {term!r}（{canonical}）与 Tier B 噪声词/行政区划 {noise_folded[folded]!r} 冲突")

    # 5. Taxonomy positive-vs-negative contradiction gate
    seen_tax_aliases: dict[str, str] = {}
    for spec in tax_doc.get("subject_categories") or ():
        code = str(spec.get("code") or "")
        uncond = [re.compile(str(p), re.IGNORECASE) for p in (spec.get("unconditional_negative_guards") or ())]
        neg = [re.compile(str(p), re.IGNORECASE) for p in (spec.get("negative_guards") or ())]
        sec_neg = [re.compile(str(p), re.IGNORECASE) for p in (spec.get("secondary_negative_guards") or ())]
        override_re = re.compile(str(spec["negative_override_cues"]), re.IGNORECASE) if spec.get("negative_override_cues") else None
        for alias in spec.get("query_aliases") or ():
            al = str(alias)
            low = al.lower()
            if low in seen_tax_aliases:
                r.error("contracts/canon/taxonomy.yaml", f"C3 品类别名 {al!r} 在 {seen_tax_aliases[low]} 与 {code} 间冲突")
            else:
                seen_tax_aliases[low] = code
            if any(p.search(al) for p in uncond):
                r.error("contracts/canon/taxonomy.yaml", f"C3 {code}.query_aliases 中的 {al!r} 命中自身无条件否定守卫")
            has_override = override_re is not None and bool(override_re.search(al))
            if not has_override and any(p.search(al) for p in neg):
                r.error("contracts/canon/taxonomy.yaml", f"C3 {code}.query_aliases 中的 {al!r} 命中自身否定守卫且无临床/弱电覆盖线索")
            if any(p.search(al) for p in sec_neg):
                r.error("contracts/canon/taxonomy.yaml", f"C3 {code}.query_aliases 中的 {al!r} 命中自身负向品类守卫（如药品/体检/医院基建）")

    valid_subj_codes = {
        str(spec.get("code") or "")
        for spec in (tax_doc.get("subject_categories") or ())
        if spec.get("code")
    }
    for macro_k, macro_vals in (tax_doc.get("multi_category_aliases") or {}).items():
        low_k = str(macro_k).strip().lower()
        if low_k in seen_tax_aliases:
            r.error("contracts/canon/taxonomy.yaml", f"C3 multi_category_aliases key {macro_k!r} 与单一品类别名冲突")
        for target_code in macro_vals or ():
            if str(target_code) not in valid_subj_codes:
                r.error("contracts/canon/taxonomy.yaml", f"C3 multi_category_aliases[{macro_k!r}] 包含未知品类 {target_code!r}")

    # 6. Source fallback coverage check against sources.yaml + discovery
    sources_yaml = repo.root / "packs/information_domains/procurement/sources.yaml"
    disc_dir = repo.root / "packs/information_domains/procurement/discovery"
    bundle = compile_canon_bundle(repo)
    sfr = bundle["regions"]["source_fallback_regions"]
    if sources_yaml.exists() and disc_dir.is_dir():
        disc_by_sid: dict[str, dict] = {}
        for p in sorted(disc_dir.glob("*.yaml")):
            for portal in (load_yaml(p) or {}).get("portals") or ():
                if isinstance(portal, dict) and portal.get("linked_source_id"):
                    disc_by_sid[str(portal["linked_source_id"]).strip()] = portal
        for src in (load_yaml(sources_yaml) or {}).get("sources") or ():
            sid = str((src or {}).get("source_id") or "").strip()
            portal = disc_by_sid.get(sid)
            if portal and portal.get("tier") in ("L2_provincial", "L3_municipal"):
                prov = str(((portal.get("region") or {}).get("province_code")) or "")
                if prov and prov != "000000" and not _SIX_DIGIT_RE.fullmatch(sfr.get(sid, "")):
                    r.error("contracts/canon/regions.yaml", f"C4 区域来源 {sid} 缺少有效的 source_fallback_regions 映射")

    # 7. Bundle sync gate (sandbox-safe: only compares existing workspace files)
    rendered = (json.dumps(bundle, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    for rel in CANON_BUNDLE_TARGETS:
        target = repo.root / rel
        if target.exists() and target.read_bytes() != rendered:
            r.error(str(rel), "C5 编译产物 canon_bundle.json 与契约不一致，请运行 mqc generate 并提交")

    regex_branches = sum(item["pattern"].count("|") + 1 for item in regexes)
    disq_doc = tax_doc.get("disqualification_rules") or {}
    it_sub_doc = tax_doc.get("it_subcategory_rules") or {}
    keyword_count = (
        len(disq_doc.get("hard_cues") or ())
        + len(disq_doc.get("soft_cues") or ())
        + len(disq_doc.get("prospective_cues") or ())
        + len(disq_doc.get("stop_headings") or ())
        + len(it_sub_doc.get("cots_dev_block_cues") or ())
        + sum(len(t.get("cues") or ()) + len(t.get("ascii_tokens") or ()) for t in (it_sub_doc.get("tags") or ()))
        + len(noise_cfg.get("exact") or ())
        + len(noise_cfg.get("substrings") or ())
        + len(orgs_doc.get("junk_headers") or ())
    )
    if len(regexes) > MAX_CANON_REGEXES:
        r.error("contracts/canon/taxonomy.yaml", f"C6 RE2 正则总数 {len(regexes)} 超过上限 {MAX_CANON_REGEXES}")
    if regex_branches > MAX_CANON_REGEX_BRANCHES:
        r.error("contracts/canon/taxonomy.yaml", f"C6 RE2 正则分支总数 {regex_branches} 超过上限 {MAX_CANON_REGEX_BRANCHES}")
    if keyword_count > MAX_CANON_KEYWORDS:
        r.error("contracts/canon/taxonomy.yaml", f"C6 规则关键词总数 {keyword_count} 超过上限 {MAX_CANON_KEYWORDS}")

    r.note(
        f"规范别名词典检查：{len(regexes)} 条 RE2 正则（{regex_branches} 分支），"
        f"{keyword_count} 条规则关键词，{total_golden} 条黄金用例，{len(bundle['brands']['tier_a_brands'])} 个 Tier A 品牌"
    )
    return r
