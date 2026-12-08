"""Shared low-RAM helpers for Phase 4 quality gates, admission checks, and golden benchmarks."""
from __future__ import annotations

import json
import os
import re
import resource
import ssl
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.engine import make_url

from miaoqia.acquisition.application import sources as acq_sources
from miaoqia.kernel import db
from miaoqia.sdk.canon import (
    classify_brand,
    is_bare_generic_org_suffix,
    is_junk_org,
)

EV_REF_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")
HEADER_OR_EXPERT_NOISE_RE = re.compile(
    r"^(?:(?:评标|评审)?专家\s*\d+|招标人代表\s*\d+|综合评估得分|综合评标得分|职务|岗位|姓名|投标人名称|中标人名称|中标候选人名称)$"
)
NAV_TITLE_RE = re.compile(
    r"^(?:首页(?:\s*[-/>→]+\s*\S+)+|交易信息|采购公告|中标公告|系统首页|信息公开|通知公告|返回首页)$"
)


def peak_rss_mb() -> float:
    """Return current process peak RSS in MiB (normalized across Linux KiB and macOS bytes)."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(rss / (1024 * 1024), 2)
    return round(rss / 1024.0, 2)


def open_pg_database(dsn: str, *, pool_size: int = 1) -> db.Database:
    url = make_url(dsn).update_query_dict({"connect_timeout": "5"})
    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
        raise ValueError("DSN must use a PostgreSQL driver")
    return db.Database(url.render_as_string(hide_password=False), pool_size=pool_size, pool_timeout=2.0)


def collect_ev_refs(node: Any, out: set[str] | None = None) -> set[str]:
    """Recursively collect all ev_* evidence IDs inside an extraction fact dict/list."""
    if out is None:
        out = set()
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "evidence_ref" and isinstance(v, str) and EV_REF_RE.fullmatch(v):
                out.add(v)
            else:
                collect_ev_refs(v, out)
    elif isinstance(node, list):
        for item in node:
            collect_ev_refs(item, out)
    elif isinstance(node, str) and EV_REF_RE.fullmatch(node):
        out.add(node)
    return out


def load_source_catalog_sets(packs_dir: str | Path) -> tuple[set[str], set[str]]:
    """Return (active_sources, non_active_sources) using acquisition's shared catalog rules."""
    packs_path = Path(packs_dir)
    proc_dir = packs_path / "information_domains/procurement"
    sources_path = proc_dir / "sources.yaml"
    if not sources_path.is_file():
        return set(), set()
    if (proc_dir / "source-inventory.yaml").is_file():
        cat = acq_sources.catalog(packs_path)
        active = {sid for sid, entry in cat.items() if entry.admission == "active"}
        staged = {sid for sid, entry in cat.items() if entry.admission != "active"}
        return active, staged
    data = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
    active = set()
    staged = set()
    for entry in data.get("sources") or ():
        sid = entry.get("source_id")
        if not isinstance(sid, str) or not sid:
            continue
        admission = entry.get("admission", "active")
        access_mode = entry.get("reference_access_mode", "public")
        if admission == "active" and access_mode == "public":
            active.add(sid)
        else:
            staged.add(sid)
    return active, staged


def check_brand_list_hygiene(items: Iterable[str]) -> dict[str, Any]:
    """Validate a list of brand buckets against miaoqia.sdk.canon Tier A/B rules."""
    junk: list[str] = []
    unnormalized_aliases: list[dict[str, str]] = []
    by_canonical: dict[str, list[str]] = defaultdict(list)
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw in items:
        if not isinstance(raw, str) or not raw.strip() or raw in seen_set:
            continue
        seen_set.add(raw)
        seen.append(raw)
        c_gen = classify_brand(raw, is_medical=False)
        c_med = classify_brand(raw, is_medical=True)
        if c_gen.tier == "B" and c_med.tier == "B":
            junk.append(raw)
        elif c_gen.tier == "A" and c_gen.canonical is not None:
            by_canonical[c_gen.canonical].append(raw)
            if c_gen.canonical != raw:
                unnormalized_aliases.append({"raw": raw, "canonical": c_gen.canonical})
    splits = {can: vals for can, vals in by_canonical.items() if len(vals) > 1}
    return {
        "checked": len(seen),
        "junk_brands": junk,
        "unnormalized_aliases": unnormalized_aliases,
        "alias_splits": splits,
    }


def is_junk_procurement_org(raw: str | None) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return True
    s = raw.strip()
    return bool(is_junk_org(s) or is_bare_generic_org_suffix(s) or HEADER_OR_EXPERT_NOISE_RE.match(s))


def check_org_list_hygiene(items: Iterable[str]) -> list[str]:
    bad: list[str] = []
    for raw in items:
        if not isinstance(raw, str) or is_junk_procurement_org(raw):
            bad.append(str(raw))
    return bad


def resolve_bearer(token: str | None, bearer_file: str | None) -> str | None:
    if token and token.strip():
        return token.strip()
    if bearer_file:
        p = Path(bearer_file)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip() or None
    env_tok = os.environ.get("MIAOQIA_GATEWAY_BEARER", "").strip()
    return env_tok or None


def build_ssl_context(
    cafile: str | None = None,
    certfile: str | None = None,
    keyfile: str | None = None,
) -> ssl.SSLContext | None:
    """Build an SSLContext when a custom CA and/or mTLS client certificate is supplied."""
    if not cafile and not certfile and not keyfile:
        return None
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    if certfile:
        ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return ctx


def http_json(
    method: str,
    url: str,
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, Any]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            return resp.status, json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", errors="replace")[:300]
        return exc.code, parsed
