"""GB/T 2260 administrative region resolver, spatial normalizer, and portal fallback."""
from __future__ import annotations

from dataclasses import dataclass
import re

from .bundle import load_bundle
from .taxonomy import strip_agency_about_prefix

_PROJECT_CODE_REGION_RES = (
    re.compile(r"^[Ee]([1-6]\d{5})[0-9A-Za-z]{8,}"),
    re.compile(r"^([1-6]\d{5})-202\d-"),
    re.compile(r"^(?:20[1-3]\d|[1-3]\d(?:0[1-9]|1[0-2]))-([1-6]\d{5})-\d{2}-\d{2}-\d{6}(?:$|[^0-9])"),
)
_NATIONAL_SOURCE_KEY_REGION_RE = re.compile(r"^notice:00([1-6]\d)[0-9a-fA-F]{16,}$")


class _RegionLiteralMatcher:
    """Leftmost-longest literal matcher indexed by first character (matches Go regionLiteralMatcher)."""

    __slots__ = ("keys", "max_lens", "min_lens")

    def __init__(self, keys: dict[str, object]) -> None:
        self.keys = keys
        max_lens: dict[str, int] = {}
        min_lens: dict[str, int] = {}
        for k in keys:
            if not k:
                continue
            ch = k[0]
            ln = len(k)
            if ln > max_lens.get(ch, 0):
                max_lens[ch] = ln
            if ch not in min_lens or ln < min_lens[ch]:
                min_lens[ch] = ln
        self.max_lens = max_lens
        self.min_lens = min_lens

    def find_all_matches(self, text: str) -> list[tuple[int, int]]:
        n = len(text)
        if not n or not self.keys:
            return []
        out: list[tuple[int, int]] = []
        i = 0
        max_lens = self.max_lens
        min_lens = self.min_lens
        keys = self.keys
        while i < n:
            ch = text[i]
            mx = max_lens.get(ch)
            if mx is None:
                i += 1
                continue
            mn = min_lens[ch]
            if i + mn > n:
                i += 1
                continue
            hi = min(n - i, mx)
            matched = False
            for ln in range(hi, mn - 1, -1):
                if text[i : i + ln] in keys:
                    out.append((i, i + ln))
                    i += ln
                    matched = True
                    break
            if not matched:
                i += 1
        return out


@dataclass(frozen=True)
class _CompiledRegions:
    special_codes: dict[str, str]
    macro_regions: dict[str, tuple[str, ...]]
    provinces: dict[str, str]
    cities: dict[str, str]
    counties: dict[str, str]
    ambiguous_counties: dict[str, tuple[str, ...]]
    extract_codes: dict[str, str]
    name_to_code: dict[str, str]
    code_to_name: dict[str, str]
    source_fallback: dict[str, str]
    source_default_regions: dict[str, str]
    admin_unit_suffixes: tuple[str, ...]
    admin_prefix_boundary: frozenset[str]
    county_matcher: _RegionLiteralMatcher
    ambiguous_county_matcher: _RegionLiteralMatcher
    city_matcher: _RegionLiteralMatcher
    province_matcher: _RegionLiteralMatcher
    extract_matcher: _RegionLiteralMatcher
    cobrand_prefix_end_re: re.Pattern[str]
    cobrand_suffix_start_re: re.Pattern[str]
    road_landmark_suffix_re: re.Pattern[str]
    directional_landmark_suffix_re: re.Pattern[str]
    corridor_re: re.Pattern[str] | None
    central_soe_hq_re: re.Pattern[str]
    central_ministry_or_hq_re: re.Pattern[str]


_CACHE: _CompiledRegions | None = None


def _compiled() -> _CompiledRegions:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    reg = load_bundle()["regions"]
    provinces = dict(reg["provinces"])
    cities = dict(reg["cities"])
    counties = dict(reg["counties"])
    ambiguous_counties = {k: tuple(v) for k, v in (reg.get("ambiguous_counties") or {}).items()}
    extract_codes = {**provinces, **cities, **counties}

    _CACHE = _CompiledRegions(
        special_codes=dict(reg["special_codes"]),
        macro_regions={k: tuple(v) for k, v in reg["macro_regions"].items()},
        provinces=provinces,
        cities=cities,
        counties=counties,
        ambiguous_counties=ambiguous_counties,
        extract_codes=extract_codes,
        name_to_code=dict(reg["name_to_code"]),
        code_to_name=dict(reg["code_to_name"]),
        source_fallback=dict(reg["source_fallback_regions"]),
        source_default_regions=dict(reg.get("source_default_regions") or {}),
        admin_unit_suffixes=tuple(reg["admin_unit_suffixes"]),
        admin_prefix_boundary=frozenset(reg["admin_prefix_boundary"]),
        county_matcher=_RegionLiteralMatcher(counties),
        ambiguous_county_matcher=_RegionLiteralMatcher(ambiguous_counties),
        city_matcher=_RegionLiteralMatcher(cities),
        province_matcher=_RegionLiteralMatcher(provinces),
        extract_matcher=_RegionLiteralMatcher(extract_codes),
        cobrand_prefix_end_re=re.compile(f"{reg['cobrand_prefix_pattern']}$"),
        cobrand_suffix_start_re=re.compile(f"^(?:{reg['cobrand_suffix_pattern']})"),
        road_landmark_suffix_re=re.compile(reg["road_landmark_suffix_pattern"]),
        directional_landmark_suffix_re=re.compile(reg["directional_landmark_suffix_pattern"]),
        corridor_re=re.compile(reg["corridor_pattern"]) if reg.get("corridor_pattern") else None,
        central_soe_hq_re=re.compile(reg["central_soe_hq_pattern"]),
        central_ministry_or_hq_re=re.compile(reg["central_ministry_or_hq_pattern"]),
    )
    return _CACHE


def is_six_digits(value: str) -> bool:
    return isinstance(value, str) and len(value) == 6 and value.isascii() and value.isdigit()


def _valid_non_road_span(c: _CompiledRegions, text: str, start: int, end: int) -> bool:
    key = text[start:end]
    tail = text[end:]
    is_town_county = (key in c.counties or key in c.ambiguous_counties) and key.endswith(("镇", "街道"))
    if not key.endswith(c.admin_unit_suffixes) and not is_town_county:
        if tail.startswith(c.admin_unit_suffixes) or c.road_landmark_suffix_re.match(tail):
            return False
    if (
        not key.endswith(c.admin_unit_suffixes)
        and key[-1] in ("东", "西", "南", "北")
        and c.directional_landmark_suffix_re.match(tail)
    ):
        return False
    if len(key) == 2 and key[-1] in ("县", "区", "市") and start > 0:
        prev = text[start - 1]
        if "\u4e00" <= prev <= "\u9fff" and prev not in c.admin_prefix_boundary:
            return False
    if not key.endswith(c.admin_unit_suffixes) and start > 0 and key[0] in ("镇", "乡", "村", "县", "区", "市"):
        prev = text[start - 1]
        if "\u4e00" <= prev <= "\u9fff" and prev not in c.admin_prefix_boundary:
            return False
    return True


def _first_non_road_match(c: _CompiledRegions, matcher: _RegionLiteralMatcher, text: str) -> tuple[int, int] | None:
    for start, end in matcher.find_all_matches(text):
        if _valid_non_road_span(c, text, start, end):
            return start, end
    return None


def _disambiguate_county_code(
    key: str,
    candidates: tuple[str, ...],
    city_prefix4: str,
    prov_prefix2: str,
) -> str | None:
    if city_prefix4:
        hits = [code for code in candidates if code.startswith(city_prefix4)]
        if len(hits) == 1:
            return hits[0]
    # Generic 2-char *区 names (e.g. 东区/西区/矿区) require explicit prefecture city context.
    if len(key) == 2 and key.endswith("区"):
        return None
    if prov_prefix2:
        hits = [code for code in candidates if code.startswith(prov_prefix2)]
        if len(hits) == 1:
            return hits[0]
    return None


def _mask_corridors(c: _CompiledRegions, text: str) -> str:
    if c.corridor_re is None or not text:
        return text
    return c.corridor_re.sub(lambda m: " " * (m.end() - m.start()), text)


def _find_region_match_span_raw(c: _CompiledRegions, text: str, parent_code: str = "") -> tuple[str, int, int] | None:
    last_host: tuple[str, int, int] | None = None
    for r_start, r_end in c.extract_matcher.find_all_matches(text):
        win_start = max(0, r_start - 36)
        if c.cobrand_prefix_end_re.search(text[win_start:r_start]) and c.cobrand_suffix_start_re.match(text[r_end:]):
            last_host = (c.extract_codes[text[r_start:r_end]], r_start, r_end)
    if last_host is not None:
        return last_host
    if span := _first_non_road_match(c, c.county_matcher, text):
        s, e = span
        return c.counties[text[s:e]], s, e
    city_span = _first_non_road_match(c, c.city_matcher, text)
    prov_span = _first_non_road_match(c, c.province_matcher, text)
    city_p4 = ""
    prov_p2 = ""
    if city_span is not None:
        c_code = c.cities[text[city_span[0] : city_span[1]]]
        prov_p2 = c_code[:2]
        if not c_code.endswith("0000"):
            city_p4 = c_code[:4]
    elif prov_span is not None:
        prov_p2 = c.provinces[text[prov_span[0] : prov_span[1]]][:2]
    elif is_six_digits(parent_code) and parent_code not in ("000000", "100000"):
        prov_p2 = parent_code[:2]
        if not parent_code.endswith("0000"):
            city_p4 = parent_code[:4]
    if city_p4 or prov_p2:
        for s, e in c.ambiguous_county_matcher.find_all_matches(text):
            if not _valid_non_road_span(c, text, s, e):
                continue
            key = text[s:e]
            resolved = _disambiguate_county_code(key, c.ambiguous_counties.get(key, ()), city_p4, prov_p2)
            if resolved:
                return resolved, s, e
    if city_span is not None:
        cs, ce = city_span
        return c.cities[text[cs:ce]], cs, ce
    if prov_span is not None:
        ps, pe = prov_span
        return c.provinces[text[ps:pe]], ps, pe
    if m := c.central_ministry_or_hq_re.search(text):
        return "100000", m.start(), m.end()
    return None


def find_region_match_span_with_parent(text: str, parent_code: str = "") -> tuple[str, int, int] | None:
    """Resolve the best sub-span (code, start, end) inside raw text, optionally constrained by parent_code."""
    if not isinstance(text, str) or not text:
        return None
    c = _compiled()
    scan = _mask_corridors(c, text)
    return _find_region_match_span_raw(c, scan, parent_code)


def find_region_match_span(text: str) -> tuple[str, int, int] | None:
    """Resolve the best sub-span (code, start, end) inside raw text, or None."""
    return find_region_match_span_with_parent(text)


def is_central_soe_hq(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_compiled().central_soe_hq_re.fullmatch("".join(text.split())))


def resolve_region(name: str) -> str | None:
    """Resolve a Chinese region name or address string to a 6-digit GB/T 2260 code, or None."""
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    c = _compiled()
    if cleaned in c.extract_codes:
        return c.extract_codes[cleaned]
    matched = find_region_match_span(cleaned)
    return matched[0] if matched is not None else None


def region_matches(fact_code: str, query_code: str) -> bool:
    """Compare fact GB/T 2260 code against query code (000000 wildcard, 100000 exact central)."""
    if not query_code or query_code == "000000":
        return True
    if not fact_code:
        return False
    if fact_code == query_code:
        return True
    if query_code == "100000":
        return False
    if is_six_digits(fact_code) and is_six_digits(query_code):
        if query_code.endswith("0000"):
            return fact_code[:2] == query_code[:2]
        if query_code.endswith("00"):
            return fact_code[:4] == query_code[:4]
    return False


def region_matches_any(fact_code: str, query_codes: list[str] | tuple[str, ...]) -> bool:
    if not query_codes:
        return True
    return any(region_matches(fact_code, qc) for qc in query_codes)


def region_code_to_name(code: str) -> str:
    trimmed = code.strip() if isinstance(code, str) else ""
    if not trimmed:
        return ""
    c = _compiled()
    if trimmed in c.code_to_name:
        return c.code_to_name[trimmed]
    if is_six_digits(trimmed):
        pref = c.code_to_name.get(trimmed[:4] + "00")
        if pref:
            return pref
        prov = c.code_to_name.get(trimmed[:2] + "0000")
        if prov:
            return prov
    return ""


def region_display_name(code: str) -> str:
    """Format county/district codes with province/prefecture hierarchy (e.g., '湖南省长沙市开福区')."""
    trimmed = code.strip() if isinstance(code, str) else ""
    if not is_six_digits(trimmed) or trimmed in ("000000", "100000") or trimmed.endswith("00"):
        return region_code_to_name(trimmed)
    c = _compiled()
    leaf = c.code_to_name.get(trimmed, "")
    if not leaf:
        return region_code_to_name(trimmed)
    prov = c.code_to_name.get(trimmed[:2] + "0000", "")
    city = c.code_to_name.get(trimmed[:4] + "00", "")
    if city == prov or "直辖" in city:
        city = ""
    if prov and leaf.startswith(prov):
        return leaf
    if city and leaf.startswith(city):
        if prov and not city.startswith(prov):
            return prov + leaf
        return leaf
    return prov + city + leaf


def normalize_regions_slice(single: str, values: list[str] | tuple[str, ...] | None) -> tuple[str, list[str], str]:
    """Normalize search region filter inputs into (single_code, list_codes, conflict_message)."""
    c = _compiled()
    norm_single = single.strip() if isinstance(single, str) else ""
    macro_expanded = c.macro_regions.get(norm_single)
    single_is_macro = macro_expanded is not None
    if not single_is_macro and norm_single:
        norm_single = c.name_to_code.get(norm_single, norm_single)
    if norm_single == "000000":
        norm_single = ""

    raw_list = list(values or ())
    seen: set[str] = set()
    norm_list: list[str] = []
    has_empty_item = False
    has_wildcard = False

    def _append_unique(code: str) -> None:
        if code and code not in seen:
            seen.add(code)
            norm_list.append(code)

    for item in raw_list:
        trimmed = item.strip() if isinstance(item, str) else ""
        if not trimmed:
            has_empty_item = True
            norm_list.append("")
            continue
        if trimmed in c.macro_regions:
            for code in c.macro_regions[trimmed]:
                _append_unique(code)
            continue
        mapped = c.name_to_code.get(trimmed, trimmed)
        if mapped == "000000":
            has_wildcard = True
            continue
        _append_unique(mapped)

    if has_wildcard and not has_empty_item:
        norm_list = []

    if single_is_macro:
        if has_empty_item:
            return "", norm_list, ""
        assert macro_expanded is not None
        if not norm_list:
            return "", list(macro_expanded), ""
        intersected = [code for code in norm_list if region_matches_any(code, macro_expanded)]
        if not intersected:
            return "", [], f"query.region ({norm_single!r}) 与 query.regions 行政区划无交集"
        return "", intersected, ""

    if not norm_list:
        return norm_single, [], ""
    if not has_empty_item and norm_single:
        if not any(region_matches(norm_single, code) or region_matches(code, norm_single) for code in norm_list):
            return "", [], f"query.region ({norm_single!r}) 与 query.regions 行政区划无交集"
    return norm_single, norm_list, ""


def normalize_watch_region_list(values: list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize watch region entries (expands macros, preserves 000000 and empty sentinels)."""
    if not values:
        return []
    c = _compiled()
    seen: set[str] = set()
    out: list[str] = []

    def _append_unique(code: str) -> None:
        if code and code not in seen:
            seen.add(code)
            out.append(code)

    for raw in values:
        trimmed = raw.strip() if isinstance(raw, str) else ""
        if not trimmed:
            out.append("")
            continue
        if trimmed in c.macro_regions:
            for code in c.macro_regions[trimmed]:
                _append_unique(code)
            continue
        _append_unique(c.name_to_code.get(trimmed, trimmed))
    return out


def source_fallback_region(source_id: str | None) -> str | None:
    if not isinstance(source_id, str) or not source_id.strip():
        return None
    return _compiled().source_fallback.get(source_id.strip())


def source_default_region(source_id: str | None) -> str | None:
    if not isinstance(source_id, str) or not source_id.strip():
        return None
    return _compiled().source_default_regions.get(source_id.strip())


def _normalize_code6_hierarchy(c: _CompiledRegions, code6: str) -> str | None:
    if not is_six_digits(code6):
        return None
    if code6 in c.code_to_name:
        return code6
    pref = code6[:4] + "00"
    if pref in c.code_to_name:
        return pref
    prov = code6[:2] + "0000"
    if prov in c.code_to_name:
        return prov
    return None


def normalize_region_code6(code6: str | None) -> str | None:
    """Validate and normalize a 6-digit GB/T 2260 code against canonical code_to_name hierarchy."""
    if not isinstance(code6, str):
        return None
    return _normalize_code6_hierarchy(_compiled(), code6.strip())


def resolve_region_from_uscc(uscc: str | None) -> str | None:
    """Resolve GB/T 2260 region code from positions 3..8 of a valid 18-char Chinese USCC."""
    if not isinstance(uscc, str):
        return None
    cleaned = uscc.strip().upper()
    if len(cleaned) != 18:
        return None
    return _normalize_code6_hierarchy(_compiled(), cleaned[2:8])


def resolve_region_from_project_code(code: str | None) -> str | None:
    """Resolve GB/T 2260 region code embedded in structured engineering/approval project codes."""
    if not isinstance(code, str):
        return None
    cleaned = code.strip()
    if not cleaned:
        return None
    c = _compiled()
    for pat in _PROJECT_CODE_REGION_RES:
        m = pat.match(cleaned)
        if m:
            resolved = _normalize_code6_hierarchy(c, m.group(1))
            if resolved:
                return resolved
    return None


def resolve_region_from_source_key(source_id: str | None, source_key: str | None) -> str | None:
    """Resolve provincial GB/T 2260 region code from national-public-resources source_key (rejects 0067 central SOEs)."""
    if not isinstance(source_id, str) or source_id.strip() != "national-public-resources":
        return None
    if not isinstance(source_key, str):
        return None
    m = _NATIONAL_SOURCE_KEY_REGION_RE.match(source_key.strip())
    if not m:
        return None
    prov = m.group(1) + "0000"
    return prov if prov in _compiled().code_to_name else None


def _refine_province_district(code: str, texts: tuple[str | None, ...]) -> str:
    if not is_six_digits(code) or not code.endswith("00"):
        return code
    c = _compiled()
    prefix4 = "" if code.endswith("0000") else code[:4]
    prefix2 = code[:2]
    for txt in texts:
        if not isinstance(txt, str) or not txt:
            continue
        scan = _mask_corridors(c, txt)
        for s, e in c.ambiguous_county_matcher.find_all_matches(scan):
            if not _valid_non_road_span(c, scan, s, e):
                continue
            key = scan[s:e]
            resolved = _disambiguate_county_code(key, c.ambiguous_counties.get(key, ()), prefix4, prefix2)
            if resolved:
                return resolved
    return code


_DIRECT_MUNICIPALITY_PROVS = frozenset({"110000", "120000", "310000", "500000"})


def _has_corridor_code_hit(c: _CompiledRegions, code: str, texts: tuple[str | None, ...]) -> bool:
    if c.corridor_re is None or not is_six_digits(code) or code in ("000000", "100000"):
        return False
    if code.endswith("0000") and code not in _DIRECT_MUNICIPALITY_PROVS:
        return False
    pref = code[:2] if code in _DIRECT_MUNICIPALITY_PROVS else code[:4]
    matchers = (
        (c.county_matcher, c.counties),
        (c.city_matcher, c.cities),
        (c.province_matcher, c.provinces),
    )
    for t in texts:
        if not isinstance(t, str) or not t:
            continue
        for m in c.corridor_re.finditer(t):
            seg = m.group(0)
            for matcher, table in matchers:
                for s, e in matcher.find_all_matches(seg):
                    hit = table.get(seg[s:e], "")
                    if not is_six_digits(hit):
                        continue
                    if code in _DIRECT_MUNICIPALITY_PROVS:
                        if hit[:2] == pref:
                            return True
                    elif not hit.endswith("0000") and hit[:4] == pref:
                        return True
    return False


def _clean_region_hint(text: str | None) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    res = resolve_region(text)
    return None if res == "100000" else res


def effective_region_code(
    raw_code: str | None,
    *,
    source_id: str | None = None,
    rights_tags: tuple[str, ...] | list[str] = (),
    location_raw: str | None = None,
    buyer_name: str | None = None,
    buyer_uscc: str | None = None,
    project_owner_name: str | None = None,
    project_owner_uscc: str | None = None,
    condition_locations: tuple[str, ...] | list[str] = (),
    title: str | None = None,
    brief: str | None = None,
    project_code: str | None = None,
    notice_code: str | None = None,
    approval_code: str | None = None,
    source_key: str | None = None,
) -> str | None:
    """Resolve authoritative GB/T 2260 region code with single-portal cross-check, text/code/source_key hints, and central defaults."""
    sole_source = source_id.strip() if isinstance(source_id, str) and source_id.strip() else ""
    pub_sources: list[str] = []
    if not sole_source and rights_tags:
        pub_sources = [
            tag[len("public:"):]
            for tag in rights_tags
            if isinstance(tag, str) and tag.startswith("public:") and len(tag) > len("public:")
        ]
        if len(pub_sources) == 1:
            sole_source = pub_sources[0]
    fallback = source_fallback_region(sole_source)
    if not fallback and len(pub_sources) > 1:
        fb_set = {fb for fb in (source_fallback_region(s) for s in pub_sources) if fb}
        if len(fb_set) == 1:
            fallback = next(iter(fb_set))
    sk_prov = resolve_region_from_source_key(sole_source, source_key)

    raw_title = title if isinstance(title, str) else ""
    title_core = strip_agency_about_prefix(raw_title) if raw_title.strip() else ""
    agency_prefix_code: str | None = None
    if title_core and title_core != raw_title.strip():
        pos = raw_title.find(title_core)
        if pos > 0:
            ap = resolve_region(raw_title[:pos])
            if ap and ap != "100000":
                agency_prefix_code = ap

    pcode_region = (
        resolve_region_from_project_code(project_code)
        or resolve_region_from_project_code(notice_code)
        or resolve_region_from_project_code(approval_code)
    )
    refine_texts: tuple[str | None, ...] = (
        location_raw,
        *condition_locations,
        buyer_name,
        project_owner_name,
        title_core,
    )

    code = raw_code.strip() if isinstance(raw_code, str) else ""
    if code:
        if fallback and is_six_digits(code) and is_six_digits(fallback) and code[:2] != fallback[:2]:
            return _refine_province_district(fallback, refine_texts)
        if sk_prov and is_six_digits(code) and is_six_digits(sk_prov) and code[:2] != sk_prov[:2]:
            code = sk_prov
        if is_six_digits(code):
            loc_code = _clean_region_hint(location_raw)
            title_code = _clean_region_hint(title_core)
            buyer_code = (
                _clean_region_hint(buyer_name)
                if (buyer_name and not is_central_soe_hq(buyer_name))
                else None
            )
            owner_code = (
                _clean_region_hint(project_owner_name)
                if (project_owner_name and not is_central_soe_hq(project_owner_name))
                else None
            )
            cond_codes = [cc for cc in (_clean_region_hint(t) for t in condition_locations) if cc]
            corridor_check = _has_corridor_code_hit(_compiled(), code, (title_core, location_raw, *condition_locations))
            if corridor_check:
                is_muni_prov = code in _DIRECT_MUNICIPALITY_PROVS
                same_target = (lambda sig: sig[:2] == code[:2]) if is_muni_prov else (lambda sig: not sig.endswith("0000") and sig[:4] == code[:4])
                diff_target = (lambda sig: sig[:2] != code[:2]) if is_muni_prov else (lambda sig: sig[:4] != code[:4])
                non_corridor_match = any(
                    is_six_digits(sig) and same_target(sig)
                    for sig in (loc_code, title_code, buyer_code, owner_code, pcode_region, *cond_codes)
                )
                if not non_corridor_match:
                    for repl in (title_code, loc_code, *cond_codes, pcode_region, buyer_code, owner_code, fallback, sk_prov):
                        if is_six_digits(repl) and repl not in ("000000", "100000") and diff_target(repl):
                            return _refine_province_district(repl, refine_texts)
            if is_six_digits(loc_code) and loc_code[:2] == code[:2] and not loc_code.endswith("0000") and loc_code[:4] != code[:4]:
                return _refine_province_district(loc_code, refine_texts)
            if not fallback and not sk_prov and is_six_digits(title_code) and title_code[:2] != code[:2]:
                code_corroborated = (
                    (is_six_digits(buyer_code) and buyer_code[:2] == code[:2])
                    or (is_six_digits(owner_code) and owner_code[:2] == code[:2])
                )
                if not code_corroborated:
                    if (
                        is_six_digits(buyer_code)
                        and buyer_code[:2] == title_code[:2]
                        and not buyer_code.endswith("0000")
                        and title_code.endswith("0000")
                    ):
                        return _refine_province_district(buyer_code, refine_texts)
                    return _refine_province_district(title_code, refine_texts)
            agency_contaminated = is_six_digits(agency_prefix_code) and agency_prefix_code[:4] == code[:4]
            if (
                is_six_digits(title_code)
                and title_code[:2] == code[:2]
                and not title_code.endswith("0000")
                and title_code[:4] != code[:4]
            ):
                pref_corroborated = (
                    (not code.endswith("0000") and not agency_contaminated and is_six_digits(loc_code) and loc_code[:4] == code[:4])
                    or (is_six_digits(buyer_code) and not buyer_code.endswith("0000") and buyer_code[:4] == code[:4])
                    or (is_six_digits(owner_code) and not owner_code.endswith("0000") and owner_code[:4] == code[:4])
                )
                if agency_contaminated or not pref_corroborated:
                    return _refine_province_district(title_code, refine_texts)
            if agency_contaminated or (sk_prov and code == sk_prov):
                for same_prov in (
                    loc_code,
                    pcode_region,
                    title_code,
                    buyer_code,
                    owner_code,
                ):
                    if (
                        is_six_digits(same_prov)
                        and same_prov[:2] == code[:2]
                        and not same_prov.endswith("0000")
                        and (same_prov[:4] != code[:4] or code.endswith("0000"))
                    ):
                        return _refine_province_district(same_prov, refine_texts)
            if (
                fallback
                and code == fallback
                and is_six_digits(pcode_region)
                and pcode_region[:2] == code[:2]
                and not pcode_region.endswith("0000")
                and pcode_region[:4] != code[:4]
                and not (is_six_digits(buyer_code) and buyer_code[:4] == code[:4])
                and not (is_six_digits(title_code) and title_code[:4] == code[:4])
            ):
                return _refine_province_district(pcode_region, refine_texts)
        return _refine_province_district(code, refine_texts)

    if fallback:
        fb_candidates: list[str | None] = [
            location_raw,
            *condition_locations,
            None if (buyer_name and is_central_soe_hq(buyer_name)) else buyer_name,
            None if (project_owner_name and is_central_soe_hq(project_owner_name)) else project_owner_name,
            title_core,
            brief,
        ]
        for txt in fb_candidates:
            resolved = _clean_region_hint(txt)
            if resolved and resolved[:2] == fallback[:2] and not resolved.endswith("0000"):
                return _refine_province_district(resolved, refine_texts)
        if pcode_region and pcode_region[:2] == fallback[:2] and not pcode_region.endswith("0000"):
            return _refine_province_district(pcode_region, refine_texts)
        for uscc_val, org_nm in ((buyer_uscc, buyer_name), (project_owner_uscc, project_owner_name)):
            if uscc_val and not is_central_soe_hq(org_nm or ""):
                uc = resolve_region_from_uscc(uscc_val)
                if uc and uc[:2] == fallback[:2] and not uc.endswith("0000"):
                    return _refine_province_district(uc, refine_texts)
        return _refine_province_district(fallback, refine_texts)

    if sk_prov:
        sk_candidates: list[str | None] = [location_raw, *condition_locations, buyer_name, project_owner_name, title_core, brief]
        for txt in sk_candidates:
            resolved = _clean_region_hint(txt)
            if resolved and resolved[:2] == sk_prov[:2] and not resolved.endswith("0000"):
                return _refine_province_district(resolved, refine_texts)
        if pcode_region and pcode_region[:2] == sk_prov[:2] and not pcode_region.endswith("0000"):
            return _refine_province_district(pcode_region, refine_texts)
        for uscc_val, org_nm in ((buyer_uscc, buyer_name), (project_owner_uscc, project_owner_name)):
            if uscc_val and not is_central_soe_hq(org_nm or ""):
                uc = resolve_region_from_uscc(uscc_val)
                if uc and uc[:2] == sk_prov[:2] and not uc.endswith("0000"):
                    return _refine_province_district(uc, refine_texts)
        return _refine_province_district(sk_prov, refine_texts)

    central_hit: str | None = None
    candidates: list[tuple[bool, str | None]] = [(True, location_raw)]
    for cloc in condition_locations:
        candidates.append((True, cloc))
    candidates.extend(((True, buyer_name), (True, project_owner_name), (False, title_core), (False, brief)))
    for is_structured, candidate_text in candidates:
        if not isinstance(candidate_text, str) or not candidate_text.strip():
            continue
        resolved = resolve_region(candidate_text)
        if resolved == "100000":
            # Only trust "100000" from structured location/buyer/owner fields, not generic free-text titles.
            if is_structured and central_hit is None:
                central_hit = "100000"
        elif resolved:
            return _refine_province_district(resolved, refine_texts)
    if pcode_region:
        return _refine_province_district(pcode_region, refine_texts)
    if central_hit is None and (is_central_soe_hq(buyer_name or "") or is_central_soe_hq(project_owner_name or "")):
        central_hit = "100000"
    if buyer_uscc and not is_central_soe_hq(buyer_name or ""):
        uscc_code = resolve_region_from_uscc(buyer_uscc)
        if uscc_code:
            return _refine_province_district(uscc_code, refine_texts)
    if project_owner_uscc and not is_central_soe_hq(project_owner_name or ""):
        uscc_code = resolve_region_from_uscc(project_owner_uscc)
        if uscc_code:
            return _refine_province_district(uscc_code, refine_texts)
    if central_hit:
        return central_hit
    return source_default_region(sole_source)
