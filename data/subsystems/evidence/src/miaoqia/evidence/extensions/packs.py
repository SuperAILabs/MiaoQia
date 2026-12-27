"""信息领域包解析器的注册：按包清单（pack.yaml 的 provides.extractors 与 semantic_validator）加载。

入口必须位于该包的 src/ 下（加载与来源核对见 miaoqia.sdk.entrypoints.load_pack_module）；
代码型领域包必须登记领域语义校验（与语料评测路径一致，见 miaoqia.sdk.corpus）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Protocol, TypeVar

import yaml

from miaoqia.acquisition.api.handlers import GroupSelector
from miaoqia.sdk import Document, Extractor
from miaoqia.sdk.entrypoints import (ENTRY_PATTERN, load_pack_module, resolve_semantic_validator,
                                     validate_loaded_semantic_validator)

_TSchema = TypeVar("_TSchema")


class StructuredLLMProposerPort(Protocol):
    """Domain-agnostic streaming structured-output LLM port (POST /v1/responses)."""

    model: str

    def stream_structured(
        self,
        *,
        instructions: str,
        input_text: str,
        text_format: type[_TSchema],
        reasoning_effort: str | None = None,
    ) -> tuple[_TSchema | None, dict[str, int], int, str | None]:
        ...


class PackEnrichmentCleanerPort(Protocol):
    """Domain-agnostic SPI registered via pack.yaml `provides.enrichment_cleaner`."""

    pack_id: str
    default_full_schema: type[Any]
    default_full_instructions: str
    semantic_validator: Callable

    def diagnose_ambiguities(self, doc: Document, rule_fact: Mapping[str, Any]) -> list[str]:
        ...

    def select_micro_arbiters(
        self,
        ambiguities: Sequence[str],
        *,
        tiered: bool = False,
    ) -> list[str]:
        ...

    def prompt_version_for_kind(self, kind: str) -> str:
        ...

    def estimated_tokens_for_kind(self, kind: str) -> int:
        ...

    def field_tier(
        self,
        field_name: str,
        field_value: object,
        *,
        ambiguities: Sequence[str] = (),
    ) -> str:
        ...

    def apply_overlay(
        self,
        composed: dict[str, Any],
        overlay_facts: Mapping[str, Any],
        *,
        ambiguities: Sequence[str] = (),
    ) -> tuple[list[str], list[str]]:
        ...

    def verify_raw_proposal(
        self,
        kind: str,
        doc: Document,
        rule_fact: Mapping[str, Any],
        raw_candidate: Mapping[str, Any],
        *,
        model: str = "cached",
        reasoning_effort: str = "medium",
        prompt_ver: str | None = None,
    ) -> dict[str, Any]:
        ...

    def build_legacy_bridge_overlay(
        self,
        doc: Document,
        rule_fact: Mapping[str, Any],
        legacy_fact: Mapping[str, Any],
        snapshot_evidence: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any]:
        ...

    def arbitrate_micro(
        self,
        kind: str,
        doc: Document,
        rule_fact: Mapping[str, Any],
        proposer: StructuredLLMProposerPort,
        *,
        stop_event: Any = None,
    ) -> dict[str, Any]:
        ...


def load_enrichment_cleaner(
    packs_dir: str | Path,
    *,
    pack_id: str | None = None,
) -> PackEnrichmentCleanerPort | None:
    """Load the registered `provides.enrichment_cleaner` SPI implementation from pack.yaml."""
    for manifest in sorted(Path(packs_dir).glob("information_domains/*/pack.yaml")):
        pack = yaml.safe_load(manifest.read_text(encoding="utf-8"))["pack"]
        if pack_id is not None and pack.get("id") != pack_id:
            continue
        provides = pack.get("provides", {})
        ref = provides.get("enrichment_cleaner")
        if not ref:
            continue
        if not isinstance(ref, str) or not ENTRY_PATTERN.fullmatch(ref):
            raise ValueError(f"{manifest.parent.name}: enrichment_cleaner 入口格式无效：{ref}")
        module, cls = ref.split(":")
        return getattr(load_pack_module(manifest.parent, module), cls)()
    return None


@dataclass(frozen=True)
class PackExtractor:
    pack_id: str
    pack_version: str
    extractor: Extractor
    semantic_validator: Callable

    @property
    def ref(self) -> str:
        return f"{self.extractor.id}@{self.extractor.version}"


def load(packs_dir: str | Path) -> list[PackExtractor]:
    out: list[PackExtractor] = []
    for manifest in sorted(Path(packs_dir).glob("information_domains/*/pack.yaml")):
        pack = yaml.safe_load(manifest.read_text(encoding="utf-8"))["pack"]
        provides = pack.get("provides", {})
        refs = provides.get("extractors", [])
        if not refs:
            continue
        if "semantic_validator" not in provides:
            raise ValueError(f"{manifest.parent.name}: 代码型领域包未登记 semantic_validator")
        module, name, source = resolve_semantic_validator(manifest.parent, provides["semantic_validator"])
        validator = getattr(load_pack_module(manifest.parent, module), name)
        validate_loaded_semantic_validator(validator, source, provides["semantic_validator"])
        for ref in refs:
            if not isinstance(ref, str) or not ENTRY_PATTERN.fullmatch(ref):
                raise ValueError(f"{manifest.parent.name}: 解析器入口格式无效：{ref}")
            module, cls = ref.split(":")
            extractor = getattr(load_pack_module(manifest.parent, module), cls)()
            for attr in ("id", "version", "fact_types", "applies", "extract"):
                if not hasattr(extractor, attr):
                    raise ValueError(f"{manifest.parent.name}: 解析器 {ref} 缺少 {attr}")
            out.append(PackExtractor(pack["id"], pack["version"], extractor, validator))
    refs = [p.ref for p in out]
    if len(refs) != len(set(refs)):
        raise ValueError("解析器标识与版本重复")
    return out


@dataclass(frozen=True)
class PackCleaner:
    pack_id: str
    pack_version: str
    verify: Callable
    merge: Callable
    is_complete: Callable
    semantic_validator: Callable
    diff: Callable | None = None
    tier_stats: Callable | None = None
    overlay: Callable | None = None
    sanitize_llm_only: Callable | None = None
    normalize_category: Callable | None = None
    diagnose_gap: Callable | None = None


def load_llm_cleaner(packs_dir: str | Path) -> PackCleaner | None:
    """Load standalone Extract-then-Verify cleaner callbacks from the procurement information domain pack."""
    for manifest in sorted(Path(packs_dir).glob("information_domains/*/pack.yaml")):
        pack = yaml.safe_load(manifest.read_text(encoding="utf-8"))["pack"]
        provides = pack.get("provides", {})
        if "semantic_validator" not in provides:
            continue
        llm_path = manifest.parent / "src" / f"miaoqia_pack_{manifest.parent.name}" / "extractors" / "llm_verified.py"
        if not llm_path.is_file():
            continue
        module, name, source = resolve_semantic_validator(manifest.parent, provides["semantic_validator"])
        validator = getattr(load_pack_module(manifest.parent, module), name)
        validate_loaded_semantic_validator(validator, source, provides["semantic_validator"])
        mod = load_pack_module(manifest.parent, f"miaoqia_pack_{manifest.parent.name}.extractors.llm_verified")
        verify_fn = getattr(mod, "verify_model_extraction", None)
        merge_fn = getattr(mod, "merge_verified_fact", None)
        complete_fn = getattr(mod, "is_complete_notice_fact", None)
        diff_fn = getattr(mod, "compute_rule_llm_diff", None)
        tier_stats_fn = getattr(mod, "summarize_verification_tiers", None)
        overlay_fn = getattr(mod, "extract_model_only_overlay", None)
        sanitize_llm_only_fn = getattr(mod, "sanitize_llm_only_fact", None)
        norm_cat_fn = getattr(mod, "normalize_fact_procurement_category", None)
        diagnose_fn = getattr(mod, "diagnose_notice_gap", None)
        if callable(verify_fn) and callable(merge_fn) and callable(complete_fn):
            return PackCleaner(
                pack_id=pack["id"],
                pack_version=pack["version"],
                verify=verify_fn,
                merge=merge_fn,
                is_complete=complete_fn,
                semantic_validator=validator,
                diff=diff_fn if callable(diff_fn) else None,
                tier_stats=tier_stats_fn if callable(tier_stats_fn) else None,
                overlay=overlay_fn if callable(overlay_fn) else None,
                sanitize_llm_only=sanitize_llm_only_fn if callable(sanitize_llm_only_fn) else None,
                normalize_category=norm_cat_fn if callable(norm_cat_fn) else None,
                diagnose_gap=diagnose_fn if callable(diagnose_fn) else None,
            )
    return None


@dataclass(frozen=True)
class DocumentAdapter:
    """Admit prebuilt browser projections or adapt original responses to HTML."""

    source_id: str
    media_type: str
    to_html: Callable[[bytes], str] | None = None
    live_parse: bool | None = None
    to_selected_html: SelectedHtml | None = None
    browser_projection: bool = False


class SelectedHtml(Protocol):
    def __call__(self, raw: bytes, selector: GroupSelector, *, published_on: date, record_digest: str) -> str: ...


def load_documents(packs_dir: str | Path) -> dict[str, DocumentAdapter]:
    """Sources without an adapter deliver HTML originals. Omitted live_parse preserves pass-through."""
    out: dict[str, DocumentAdapter] = {}
    required = {"source_id", "media_type"}
    entrypoints = {"adapter", "selection_adapter"}
    for manifest in sorted(Path(packs_dir).glob("information_domains/*/pack.yaml")):
        ref = yaml.safe_load(manifest.read_text(encoding="utf-8"))["pack"].get("provides", {}).get("documents")
        if ref is None:
            continue
        for item in yaml.safe_load((manifest.parent / ref).read_text(encoding="utf-8"))["documents"]:
            if not required <= item.keys() <= required | entrypoints | {"live_parse", "browser_projection"}:
                raise ValueError(f"{manifest.parent.name}: invalid document adapter fields")
            if "live_parse" in item and type(item["live_parse"]) is not bool:
                raise ValueError(f"{manifest.parent.name}: document adapter live_parse must be a boolean")
            browser = "browser_projection" in item
            if browser:
                if item["browser_projection"] is not True or entrypoints & item.keys():
                    raise ValueError(f"{manifest.parent.name}: browser_projection must be true and used alone")
                if not isinstance(item["media_type"], str) or not item["media_type"]:
                    raise ValueError(f"{manifest.parent.name}: browser_projection requires an original media_type")
                if "live_parse" not in item:
                    raise ValueError(f"{manifest.parent.name}: browser_projection requires explicit live_parse")
            elif not entrypoints & item.keys():
                raise ValueError(f"{manifest.parent.name}: document adapter requires an adapter entry")
            if "selection_adapter" in item and "live_parse" not in item:
                raise ValueError(f"{manifest.parent.name}: selection_adapter requires explicit live_parse")
            source = item["source_id"]
            if source in out:
                raise ValueError(f"{manifest.parent.name}: duplicate document adapter for {source}")
            functions = {}
            for key in entrypoints & item.keys():
                entry = item[key]
                if not isinstance(entry, str) or not ENTRY_PATTERN.fullmatch(entry):
                    raise ValueError(f"{manifest.parent.name}: invalid document adapter entry {entry!r}")
                module, name = entry.split(":")
                fn = getattr(load_pack_module(manifest.parent, module), name)
                if not callable(fn):
                    raise ValueError(f"{manifest.parent.name}: document adapter entry is not callable")
                functions[key] = fn
            out[source] = DocumentAdapter(source, item["media_type"], functions.get("adapter"),
                                          item.get("live_parse"), functions.get("selection_adapter"), browser)
    return out
