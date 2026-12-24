"""Shared procurement catalog loader for non-active/non-public source exclusion."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path

import yaml


def find_procurement_pack_dir(packs_dir: str | Path | None = None) -> Path | None:
    if packs_dir is not None and str(packs_dir).strip():
        cand = Path(str(packs_dir).strip()) / "information_domains/procurement"
        if (cand / "sources.yaml").is_file():
            return cand
        return None
    packs_env = os.environ.get("MIAOQIA_PACKS_DIR", "").strip()
    if packs_env:
        cand = Path(packs_env) / "information_domains/procurement"
        if (cand / "sources.yaml").is_file():
            return cand
    for parent in Path(__file__).resolve().parents:
        for rel in ("packs/information_domains/procurement", "src/packs/information_domains/procurement"):
            cand = parent / rel
            if (cand / "sources.yaml").is_file():
                return cand
    return None


@lru_cache(maxsize=16)
def _load_default_excluded_sources_cached(packs_key: str) -> frozenset[str]:
    pack_dir = find_procurement_pack_dir(packs_key or None)
    if pack_dir is None:
        return frozenset()
    excluded: set[str] = set()
    declared_ids: set[str] = set()
    active_ids: set[str] = set()
    sources_path = pack_dir / "sources.yaml"
    if sources_path.is_file():
        data = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
        for entry in data.get("sources") or ():
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("source_id") or "").strip()
            if not sid:
                continue
            declared_ids.add(sid)
            if entry.get("admission", "active") != "active" or entry.get("reference_access_mode", "public") != "public":
                excluded.add(sid)
            else:
                active_ids.add(sid)
    inv_path = pack_dir / "source-inventory.yaml"
    if inv_path.is_file():
        inv = yaml.safe_load(inv_path.read_text(encoding="utf-8")) or {}
        for entry in inv.get("sources") or ():
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("source_id") or "").strip()
            if not sid:
                continue
            if (declared_ids and sid not in declared_ids) or entry.get("reference_access_mode", "public") != "public":
                excluded.add(sid)
    discovery_dir = pack_dir / "discovery"
    if discovery_dir.is_dir():
        for yml in sorted(discovery_dir.glob("*.yaml")):
            loaded = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
            for entry in loaded.get("portals") or loaded.get("entries") or ():
                if not isinstance(entry, dict):
                    continue
                if entry.get("status") not in ("deferred_access_review", "decommissioned"):
                    continue
                for key in ("linked_source_id", "source_id", "portal_id"):
                    sid = str(entry.get(key) or "").strip()
                    if sid and sid not in active_ids:
                        excluded.add(sid)
    return frozenset(excluded)


def load_default_excluded_sources(packs_dir: str | Path | None = None) -> frozenset[str]:
    """Return frozen set of non-active or non-public procurement source_ids."""
    key = str(Path(packs_dir)) if packs_dir is not None and str(packs_dir).strip() else os.environ.get("MIAOQIA_PACKS_DIR", "").strip()
    return _load_default_excluded_sources_cached(key)
