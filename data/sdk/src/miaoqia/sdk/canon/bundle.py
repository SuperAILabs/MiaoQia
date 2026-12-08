"""Loader for the compiled canonical alias and taxonomy bundle."""
from __future__ import annotations

from functools import lru_cache
from importlib import resources
import json


@lru_cache(maxsize=1)
def load_bundle() -> dict:
    """Load the immutable compiled canon_bundle.json bundled inside miaoqia.sdk.canon."""
    raw = resources.files("miaoqia.sdk.canon").joinpath("canon_bundle.json").read_text(encoding="utf-8")
    return json.loads(raw)
