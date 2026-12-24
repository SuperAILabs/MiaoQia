"""Canonical Tier A / B / C brand classification, normalization, and text extraction."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

from .bundle import load_bundle
from .orgs import _compiled as _compiled_orgs, strip_cjk_inner_spaces, to_halfwidth_ascii


@dataclass(frozen=True)
class BrandClassification:
    tier: Literal["A", "B", "C"]
    canonical: str | None
    raw: str


@dataclass(frozen=True)
class _BrandPatternSpec:
    canonical: str
    aliases: tuple[str, ...]
    strong_aliases: tuple[str, ...]
    exclude_res: tuple[re.Pattern[str], ...]
    medical_context_aliases: tuple[str, ...]
    owner_orgs: tuple[str, ...]


@dataclass(frozen=True)
class _CompiledBrands:
    tier_a_exact: dict[str, str]
    tier_a_medical_exact: dict[str, str]
    tier_a_aliases_by_canonical: dict[str, tuple[str, ...]]
    owner_orgs_by_canonical: dict[str, tuple[str, ...]]
    owner_brands_by_org_key: dict[str, tuple[str, ...]]
    conglomerate_shared: frozenset[str]
    specs: tuple[_BrandPatternSpec, ...]
    model_prefixes: tuple[tuple[str, str, bool], ...]
    noise_exact_folded: frozenset[str]
    noise_substrings: tuple[str, ...]
    noise_patterns: tuple[re.Pattern[str], ...]
    pai_exempt: frozenset[str]
    geo_prefixes: tuple[str, ...]
    geo_prefix_set: frozenset[str]
    min_runes: int
    max_runes: int
    max_bytes: int
    corp_tail_starts: frozenset[str]
    corp_legal_tail_starts: frozenset[str]
    corp_prefix_allow: tuple[str, ...]
    translit_tail_chars: frozenset[str]
    translit_modifier_allow: tuple[str, ...]


_CACHE: _CompiledBrands | None = None
_DENG_EXEMPT_STEMS = frozenset({
    "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
    "特", "优", "同", "平", "中", "初", "高", "上", "下", "低",
})
_GENERIC_GEO_REM_NOUNS = frozenset({
    "公司", "医疗", "器械", "设备", "仪器", "科技", "生物", "系统", "电子", "产品", "品牌", "国产品牌",
})
_BRAND_GEO_SEP_RE = re.compile(r"^([^\s/／·\-—]{2,8})[\s/／·\-—]+(.+)$")


def _is_ascii_alnum(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def _strip_deng_and_pai(text: str, pai_exempt: frozenset[str]) -> str:
    s = text.strip()
    for _ in range(2):
        prev = s
        if s.endswith("等品牌") and len(s) >= 5:
            s = s[:-3].strip()
        elif s.endswith("等") and len(s) >= 3:
            stem = s[:-1].strip()
            if len(stem) >= 2 and stem not in _DENG_EXEMPT_STEMS:
                s = stem
        if len(s) >= 3 and s.endswith("牌") and not s.endswith("品牌") and s not in pai_exempt:
            s = s[:-1].strip()
        if s == prev:
            break
    return s


def _clean_brand_surface(
    raw: str,
    *,
    pai_exempt: frozenset[str],
    tier_a_exact: dict[str, str] | None = None,
    geo_prefix_set: frozenset[str] = frozenset(),
    geo_prefixes: tuple[str, ...] = (),
) -> str:
    spaced = " ".join(to_halfwidth_ascii(raw).split())
    base = _strip_deng_and_pai(spaced, pai_exempt)
    if not base:
        return ""
    compact = strip_cjk_inner_spaces(base)
    if tier_a_exact and compact.lower() in tier_a_exact:
        return compact
    if geo_prefix_set and (gm := _BRAND_GEO_SEP_RE.match(base)):
        left, right = gm.group(1), gm.group(2)
        if left in geo_prefix_set:
            rem = strip_cjk_inner_spaces(_strip_deng_and_pai(right, pai_exempt))
            if len(rem) >= 2 and rem not in _GENERIC_GEO_REM_NOUNS:
                return rem
    if tier_a_exact and geo_prefixes:
        for pref in geo_prefixes:
            if len(compact) > len(pref) + 1 and compact.startswith(pref):
                tail = compact[len(pref) :]
                if tail.lower() in tier_a_exact:
                    return tail
    return compact


def clean_model_surface(raw: str | None) -> str | None:
    """Strip trailing enumeration suffix ('等'/'等型号') from product model strings."""
    if not isinstance(raw, str):
        return None
    s = " ".join(raw.split())
    if not s:
        return None
    if s.endswith("等型号") and len(s) >= 5:
        s = s[:-3].strip()
    elif s.endswith("等") and len(s) >= 3:
        stem = s[:-1].strip()
        if stem and stem not in _DENG_EXEMPT_STEMS and (
            any(_is_ascii_alnum(ch) for ch in stem) or len(stem) >= 3
        ):
            s = stem
    return s or None


def _compiled() -> _CompiledBrands:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    cfg = load_bundle()["brands"]
    pai_exempt = frozenset(cfg.get("strip_trailing_pai_exempt") or ())
    tier_a_exact: dict[str, str] = {}
    tier_a_medical_exact: dict[str, str] = {}
    aliases_by_can: dict[str, tuple[str, ...]] = {}
    owner_orgs_by_can: dict[str, tuple[str, ...]] = {}
    owner_brands_tmp: dict[str, list[str]] = {}
    specs: list[_BrandPatternSpec] = []
    model_prefixes_tmp: list[tuple[str, str, bool]] = []

    for item in cfg["tier_a_brands"]:
        canonical = item["canonical"]
        aliases = tuple(item["aliases"])
        strong = tuple(item["strong_text_aliases"])
        med_ctx = tuple((item.get("context_aliases") or {}).get("medical") or ())
        excludes = tuple(re.compile(p, re.IGNORECASE) for p in (item.get("exclude_patterns") or ()))
        owners = tuple(str(o).strip() for o in (item.get("owner_orgs") or ()) if isinstance(o, str) and str(o).strip())
        if owners:
            owner_orgs_by_can[canonical] = owners
            for owner in owners:
                ok = strip_cjk_inner_spaces(owner).lower()
                if ok:
                    blist = owner_brands_tmp.setdefault(ok, [])
                    if canonical not in blist:
                        blist.append(canonical)
        ordered_unique: list[str] = []
        seen_out: set[str] = set()
        for a in (canonical, *aliases):
            if a not in seen_out:
                seen_out.add(a)
                ordered_unique.append(a)
        aliases_by_can[canonical] = tuple(ordered_unique)
        can_folded = strip_cjk_inner_spaces(canonical).lower()
        tier_a_exact[can_folded] = canonical
        for a in aliases:
            folded = strip_cjk_inner_spaces(a).lower()
            tier_a_exact[folded] = canonical
        for ma in med_ctx:
            folded = strip_cjk_inner_spaces(ma).lower()
            tier_a_medical_exact[folded] = canonical
        for mp in (item.get("model_prefixes") or ()):
            mp_low = strip_cjk_inner_spaces(to_halfwidth_ascii(str(mp))).lower()
            if mp_low:
                model_prefixes_tmp.append((mp_low, canonical, False))
        for mp in ((item.get("context_model_prefixes") or {}).get("medical") or ()):
            mp_low = strip_cjk_inner_spaces(to_halfwidth_ascii(str(mp))).lower()
            if mp_low:
                model_prefixes_tmp.append((mp_low, canonical, True))
        specs.append(
            _BrandPatternSpec(
                canonical=canonical,
                aliases=tuple(sorted(aliases, key=len, reverse=True)),
                strong_aliases=tuple(sorted(strong, key=len, reverse=True)),
                exclude_res=excludes,
                medical_context_aliases=tuple(sorted(med_ctx, key=len, reverse=True)),
                owner_orgs=owners,
            )
        )

    noise_folded = frozenset(
        strip_cjk_inner_spaces(x).lower() for x in cfg["tier_b_noise_exact"]
    )
    policy = cfg["tier_c_policy"]
    cjk_b = cfg.get("cjk_boundary_rules") or {}
    geo_prefs = _compiled_orgs().region_prefixes
    _CACHE = _CompiledBrands(
        tier_a_exact=tier_a_exact,
        tier_a_medical_exact=tier_a_medical_exact,
        tier_a_aliases_by_canonical=aliases_by_can,
        owner_orgs_by_canonical=owner_orgs_by_can,
        owner_brands_by_org_key={k: tuple(v) for k, v in owner_brands_tmp.items()},
        conglomerate_shared=frozenset(
            str(x).strip() for x in (cfg.get("conglomerate_shared_brands") or ()) if str(x).strip()
        ),
        specs=tuple(specs),
        model_prefixes=tuple(sorted(model_prefixes_tmp, key=lambda t: len(t[0]), reverse=True)),
        noise_exact_folded=noise_folded,
        noise_substrings=tuple(x.lower() for x in cfg["tier_b_noise_substrings"]),
        noise_patterns=tuple(re.compile(p, re.IGNORECASE) for p in cfg["tier_b_noise_patterns"]),
        pai_exempt=pai_exempt,
        geo_prefixes=geo_prefs,
        geo_prefix_set=frozenset(geo_prefs),
        min_runes=int(policy["min_runes"]),
        max_runes=int(policy["max_runes"]),
        max_bytes=int(policy["max_bytes"]),
        corp_tail_starts=frozenset(str(x) for x in (cjk_b.get("corp_tail_starts") or ())),
        corp_legal_tail_starts=frozenset(str(x) for x in (cjk_b.get("corp_legal_tail_starts") or ())),
        corp_prefix_allow=tuple(str(x) for x in (cjk_b.get("corp_prefix_allow") or ())),
        translit_tail_chars=frozenset(str(cjk_b.get("translit_tail_chars") or "")),
        translit_modifier_allow=tuple(str(x) for x in (cjk_b.get("translit_modifier_allow") or ())),
    )
    return _CACHE


def normalize_brand(raw: str, *, is_medical: bool = False) -> str:
    """Normalize a brand string to Tier A canonical name when known, else return cleaned surface."""
    if not isinstance(raw, str):
        return ""
    c = _compiled()
    cleaned = _clean_brand_surface(
        raw,
        pai_exempt=c.pai_exempt,
        tier_a_exact=c.tier_a_exact,
        geo_prefix_set=c.geo_prefix_set,
        geo_prefixes=c.geo_prefixes,
    )
    if not cleaned:
        return ""
    low = cleaned.lower()
    if low in c.tier_a_exact:
        return c.tier_a_exact[low]
    if is_medical and low in c.tier_a_medical_exact:
        return c.tier_a_medical_exact[low]
    return cleaned


def classify_brand(raw: str | None, *, is_medical: bool = False) -> BrandClassification:
    """Classify a raw brand string strictly into Tier A (canonical), B (noise), or C (unverified)."""
    if not isinstance(raw, str):
        return BrandClassification("B", None, "")
    c = _compiled()
    cleaned = _clean_brand_surface(
        raw,
        pai_exempt=c.pai_exempt,
        tier_a_exact=c.tier_a_exact,
        geo_prefix_set=c.geo_prefix_set,
        geo_prefixes=c.geo_prefixes,
    )
    if not cleaned:
        return BrandClassification("B", None, raw)
    low = cleaned.lower()
    if low in c.tier_a_exact:
        return BrandClassification("A", c.tier_a_exact[low], raw)
    if is_medical and low in c.tier_a_medical_exact:
        return BrandClassification("A", c.tier_a_medical_exact[low], raw)
    if (
        len(cleaned) < c.min_runes
        or len(cleaned) > c.max_runes
        or len(cleaned.encode("utf-8")) > c.max_bytes
        or low in c.noise_exact_folded
        or any(sub in low for sub in c.noise_substrings)
        or any(pat.search(cleaned) for pat in c.noise_patterns)
    ):
        return BrandClassification("B", None, raw)
    return BrandClassification("C", None, raw)


def is_junk_brand(raw: str | None, *, is_medical: bool = False) -> bool:
    return classify_brand(raw, is_medical=is_medical).tier == "B"


def _is_cjk_char(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _alias_matches_with_boundaries(hay: str, hay_low: str, alias: str) -> bool:
    if not alias:
        return False
    c = _compiled()
    alias_low = alias.lower()
    alen = len(alias_low)
    hlen = len(hay_low)
    need_left = _is_ascii_alnum(alias_low[0])
    need_right = _is_ascii_alnum(alias_low[-1])
    is_two_char_cjk = (alen == 2 and _is_cjk_char(alias_low[0]) and _is_cjk_char(alias_low[1]))
    pos = 0
    while True:
        idx = hay_low.find(alias_low, pos)
        if idx < 0:
            return False
        ok_left = (not need_left) or idx == 0 or (not _is_ascii_alnum(hay_low[idx - 1]))
        ok_right = (not need_right) or (idx + alen == hlen) or (not _is_ascii_alnum(hay_low[idx + alen]))
        if ok_left and ok_right and is_two_char_cjk:
            end = idx + alen
            if end < hlen and _is_cjk_char(hay_low[end]):
                rem = hay_low[end:]
                if not rem.startswith(c.corp_prefix_allow):
                    if len(rem) >= 3 and _is_cjk_char(rem[0]) and rem[1:3] in c.corp_tail_starts:
                        ok_right = False
                    elif (
                        len(rem) >= 4
                        and _is_cjk_char(rem[0])
                        and _is_cjk_char(rem[1])
                        and rem[2:4] in c.corp_legal_tail_starts
                    ):
                        ok_right = False
                if ok_right and rem[0] in c.translit_tail_chars and not rem.startswith(c.translit_modifier_allow):
                    ok_right = False
        if ok_left and ok_right:
            return True
        pos = idx + 1


def extract_brands_from_text(text: str, *, strong_only: bool = False, is_medical: bool = False) -> list[str]:
    """Extract deduplicated Tier A canonical brand names from free text (zero double emission)."""
    if not isinstance(text, str) or not text:
        return []
    c = _compiled()
    norm_text = strip_cjk_inner_spaces(text)
    out: list[str] = []
    seen: set[str] = set()
    for spec in c.specs:
        hay = norm_text
        for ex_re in spec.exclude_res:
            if ex_re.search(hay):
                hay = ex_re.sub(lambda m: " " * len(m.group(0)), hay)
        hay_low = hay.lower()
        candidates = spec.strong_aliases if strong_only else spec.aliases
        matched = any(_alias_matches_with_boundaries(hay, hay_low, alias) for alias in candidates)
        if not matched and is_medical and spec.medical_context_aliases:
            matched = any(_alias_matches_with_boundaries(hay, hay_low, alias) for alias in spec.medical_context_aliases)
        if matched and spec.canonical not in seen:
            seen.add(spec.canonical)
            out.append(spec.canonical)
    return out


def expand_brand_aliases(raw: str, *, is_medical: bool = False) -> list[str]:
    """Expand a brand query term into canonical + all known Tier A aliases for bidirectional search."""
    if not isinstance(raw, str):
        return []
    c = _compiled()
    cleaned = _clean_brand_surface(raw, pai_exempt=c.pai_exempt)
    if not cleaned:
        return []
    canonical = normalize_brand(cleaned, is_medical=is_medical)
    if canonical in c.tier_a_aliases_by_canonical:
        return list(c.tier_a_aliases_by_canonical[canonical])
    return [cleaned]


def _is_ascii_alpha(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def infer_brand_from_model(text: str | None, *, is_medical: bool = False) -> str | None:
    """Infer canonical Tier A brand from curated model/series prefixes without modifying aliases."""
    if not isinstance(text, str) or not text.strip():
        return None
    hay_low = strip_cjk_inner_spaces(to_halfwidth_ascii(text)).lower()
    hlen = len(hay_low)
    for prefix_low, canonical, medical_only in _compiled().model_prefixes:
        if medical_only and not is_medical:
            continue
        plen = len(prefix_low)
        start = 0
        while True:
            idx = hay_low.find(prefix_low, start)
            if idx < 0:
                break
            ok_left = idx == 0 or not _is_ascii_alnum(hay_low[idx - 1])
            end = idx + plen
            if end == hlen:
                ok_right = True
            else:
                nxt = hay_low[end]
                last_ch = prefix_low[-1]
                # Allow glued digits after ASCII letter or CJK (e.g. PLD7600XD, 新东方1000N2, uCT760).
                ok_right = (not _is_ascii_alnum(nxt)) or (("0" <= nxt <= "9") and (_is_ascii_alpha(last_ch) or ord(last_ch) > 127))
            if ok_left and ok_right:
                return canonical
            start = idx + 1
    return None


def brand_owner_orgs(brand_name: str | None, *, is_medical: bool = True) -> tuple[str, ...]:
    """Return curated legal OEM organization names owning a Tier A brand."""
    if not isinstance(brand_name, str) or not brand_name.strip():
        return ()
    c = _compiled()
    canonical = normalize_brand(brand_name, is_medical=is_medical)
    return c.owner_orgs_by_canonical.get(canonical, ())


def owner_brands_for_org(org_name: str | None) -> tuple[str, ...]:
    """Return canonical Tier A brands curated as owned by the given organization name."""
    if not isinstance(org_name, str) or not org_name.strip():
        return ()
    c = _compiled()
    key = strip_cjk_inner_spaces(org_name).lower()
    if not key:
        return ()
    return c.owner_brands_by_org_key.get(key, ())


def is_conglomerate_shared_brand(canonical: str | None) -> bool:
    """Return True if canonical Tier A brand spans multiple unrelated divisions (never auto-attribute owner_org)."""
    if not isinstance(canonical, str) or not canonical.strip():
        return False
    return canonical.strip() in _compiled().conglomerate_shared
