#!/usr/bin/env python3
"""Procurement Source Discovery Registry CLI (`validate`, `check`, `gaps`, `stats`).

Prevents duplicate portal exploration across 3-tier procurement sources
(National Ministries/SOEs, Provincial 31x2 Matrix, Municipal) and supports
systematic gap auditing (`查漏补缺`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import yaml
except ImportError as exc:  # pragma: no cover - runtime guard for bare python3
    raise SystemExit(
        "PyYAML is required. Run with `data/.venv/bin/python tools/dev/source_discovery.py ...`"
    ) from exc

ROOT = Path(__file__).resolve().parents[2]
DISCOVERY_DIR = ROOT / "packs/information_domains/procurement/discovery"
SCHEMA_PATH = DISCOVERY_DIR / "schema.json"
SOURCES_YAML_PATH = ROOT / "packs/information_domains/procurement/sources.yaml"

EXPECTED_PARTITIONS = (
    "01-national-ministries",
    "02-national-soes",
    "03-provincial",
    "04-municipal",
)

PROVINCE_CODES_31: dict[str, str] = {
    "110000": "北京",
    "120000": "天津",
    "130000": "河北",
    "140000": "山西",
    "150000": "内蒙古",
    "210000": "辽宁",
    "220000": "吉林",
    "230000": "黑龙江",
    "310000": "上海",
    "320000": "江苏",
    "330000": "浙江",
    "340000": "安徽",
    "350000": "福建",
    "360000": "江西",
    "370000": "山东",
    "410000": "河南",
    "420000": "湖北",
    "430000": "湖南",
    "440000": "广东",
    "450000": "广西",
    "460000": "海南",
    "500000": "重庆",
    "510000": "四川",
    "520000": "贵州",
    "530000": "云南",
    "540000": "西藏",
    "610000": "陕西",
    "620000": "甘肃",
    "630000": "青海",
    "640000": "宁夏",
    "650000": "新疆",
}

PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "none": 4}


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a parsed YAML structure against the local JSON Schema subset."""
    errors: list[str] = []

    expected_types = schema.get("type")
    if expected_types is not None:
        type_list = [expected_types] if isinstance(expected_types, str) else list(expected_types)
        if not any(_matches_json_type(value, item) for item in type_list):
            errors.append(f"{path}: expected type {type_list}, got {type(value).__name__}")
            return errors

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string length {len(value)} < minLength {schema['minLength']}")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            errors.append(f"{path}: string {value!r} does not match pattern {schema['pattern']!r}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: array length {len(value)} < minItems {schema['minItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                errors.extend(validate_against_schema(item, item_schema, f"{path}[{idx}]"))

    if isinstance(value, dict):
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                errors.append(f"{path}: missing required key {key!r}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                errors.append(f"{path}: unexpected keys {unknown}")
        for key, prop_schema in properties.items():
            if key in value:
                errors.extend(validate_against_schema(value[key], prop_schema, f"{path}.{key}"))

    return errors


def load_partition_files(discovery_dir: Path = DISCOVERY_DIR) -> list[tuple[Path, dict[str, Any]]]:
    """Load sorted partition YAML files from the discovery directory."""
    files = sorted(discovery_dir.glob("0[1-4]-*.yaml"))
    loaded: list[tuple[Path, dict[str, Any]]] = []
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected YAML mapping at document root")
        loaded.append((path, data))
    return loaded


def load_sources_map(sources_path: Path = SOURCES_YAML_PATH) -> dict[str, dict[str, Any]]:
    """Load procurement sources.yaml indexed by `source_id`."""
    raw = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    entries = raw.get("sources", []) if isinstance(raw, dict) else raw
    result: dict[str, dict[str, Any]] = {}
    if isinstance(entries, dict):
        for sid, spec in entries.items():
            item = dict(spec) if isinstance(spec, dict) else {"value": spec}
            item.setdefault("source_id", sid)
            result[sid] = item
    elif isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and "source_id" in item:
                result[str(item["source_id"])] = item
    return result


def iter_portals(partitions: list[tuple[Path, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """Flatten portals with their partition key."""
    rows: list[tuple[str, dict[str, Any]]] = []
    for path, data in partitions:
        part_name = str(data.get("partition") or path.stem)
        for portal in data.get("portals", []):
            rows.append((part_name, portal))
    return rows


def run_validate(
    discovery_dir: Path = DISCOVERY_DIR,
    schema_path: Path = SCHEMA_PATH,
    sources_path: Path = SOURCES_YAML_PATH,
) -> tuple[list[str], list[str], int]:
    """Run full schema, uniqueness, 31x2 provincial matrix, and sources.yaml reconciliation checks."""
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    partitions = load_partition_files(discovery_dir)
    sources_map = load_sources_map(sources_path)

    errors: list[str] = []
    warnings: list[str] = []

    found_partitions = [path.stem for path, _ in partitions]
    missing_partitions = [p for p in EXPECTED_PARTITIONS if p not in found_partitions]
    if missing_partitions:
        errors.append(f"Missing partition files: {missing_partitions}")

    seen_portal_ids: dict[str, str] = {}
    seen_domain_tracks: dict[tuple[str, str], str] = {}
    linked_source_map: dict[str, str] = {}
    all_portals: list[tuple[str, dict[str, Any]]] = []

    for path, data in partitions:
        rel_name = path.name
        schema_errors = validate_against_schema(data, schema, path=rel_name)
        errors.extend(schema_errors)

        if data.get("partition") != path.stem:
            errors.append(
                f"{rel_name}: top-level partition {data.get('partition')!r} != filename stem {path.stem!r}"
            )

        for idx, portal in enumerate(data.get("portals", [])):
            if not isinstance(portal, dict):
                continue
            pid = str(portal.get("portal_id", f"<idx:{idx}>"))
            all_portals.append((str(data.get("partition", path.stem)), portal))

            if pid in seen_portal_ids:
                errors.append(f"Duplicate portal_id {pid!r} in {rel_name} (already in {seen_portal_ids[pid]})")
            else:
                seen_portal_ids[pid] = rel_name

            domain = str(portal.get("primary_domain", ""))
            track = str(portal.get("track", ""))
            dt_key = (domain, track)
            if dt_key in seen_domain_tracks:
                errors.append(
                    f"Duplicate (primary_domain, track)={dt_key!r} on {pid!r} (already on {seen_domain_tracks[dt_key]!r})"
                )
            else:
                seen_domain_tracks[dt_key] = pid

            linked_sid = portal.get("linked_source_id")
            if linked_sid is not None:
                if linked_sid in linked_source_map:
                    errors.append(
                        f"Duplicate linked_source_id {linked_sid!r} on {pid!r} (already on {linked_source_map[linked_sid]!r})"
                    )
                else:
                    linked_source_map[linked_sid] = pid

    # Validate migrated_to targets exist
    for _, portal in all_portals:
        target = portal.get("migrated_to")
        if target is not None and target not in seen_portal_ids:
            errors.append(f"{portal.get('portal_id')}: migrated_to target {target!r} does not exist")

    # Validate 31x2 provincial matrix in 03-provincial
    prov_tracks: dict[str, set[str]] = defaultdict(set)
    for part_name, portal in all_portals:
        if part_name != "03-provincial":
            continue
        code = str(portal.get("region", {}).get("province_code", ""))
        track = str(portal.get("track", ""))
        if code in PROVINCE_CODES_31 and track in {"ggzy", "ccgp"}:
            prov_tracks[code].add(track)

    for code, pname in PROVINCE_CODES_31.items():
        present = prov_tracks.get(code, set())
        for req_track in ("ggzy", "ccgp"):
            if req_track not in present:
                errors.append(f"03-provincial: missing {req_track!r} entry for province {code} ({pname})")

    # Reconcile linked_source_id <-> sources.yaml
    unknown_linked = sorted(set(linked_source_map) - set(sources_map))
    if unknown_linked:
        errors.append(f"linked_source_id(s) not found in sources.yaml: {unknown_linked}")

    missing_in_discovery = sorted(set(sources_map) - set(linked_source_map))
    if missing_in_discovery:
        errors.append(f"sources.yaml source_id(s) missing from discovery registry: {missing_in_discovery}")

    for sid, pid in sorted(linked_source_map.items()):
        if sid not in sources_map:
            continue
        admission = sources_map[sid].get("admission", "active")
        portal = next(p for _, p in all_portals if p["portal_id"] == pid)
        d_status = portal["status"]
        if d_status == "active" and admission != "active":
            errors.append(f"{pid} ({sid}): discovery status is 'active' but sources.yaml admission is {admission!r}")
        elif d_status == "staged" and admission != "staged":
            errors.append(f"{pid} ({sid}): discovery status is 'staged' but sources.yaml admission is {admission!r}")
        elif admission == "active" and d_status != "active":
            warnings.append(
                f"{pid} ({sid}): sources.yaml admission='active' while discovery status={d_status!r} (runtime/blocker state)"
            )

    return errors, warnings, len(all_portals)


def _normalize_search_tokens(raw_query: str) -> list[str]:
    q = raw_query.strip().lower()
    tokens = [q]
    if "://" in q:
        host = urlparse(q).netloc.lower()
        if host:
            tokens.append(host)
            if host.startswith("www."):
                tokens.append(host[4:])
    elif q.startswith("www."):
        tokens.append(q[4:])
    # Deduplicate preserving order
    return list(dict.fromkeys(t for t in tokens if t))


def _recommend_action(portal: dict[str, Any]) -> str:
    status = portal["status"]
    probes = portal["probes"]
    recheck = probes.get("recheck_after")
    if status == "active":
        return f"SKIP probe — already active as linked_source_id={portal['linked_source_id']}"
    if status == "staged":
        return f"ONBOARDED (staged) — linked_source_id={portal['linked_source_id']}; fix blocker before activating"
    if status == "deferred_access_review":
        reason = probes.get("blocker_reason") or "access_gated"
        tail = f" (recheck_after={recheck})" if recheck else ""
        return f"DEFERRED FOR LATER REVIEW — access-gated ({reason}); do NOT bypass, review official/authorized access later{tail}"
    if status in {"blocked", "retiring", "decommissioned"}:
        tail = f" (recheck_after={recheck})" if recheck else ""
        mig = f"; migrated_to={portal['migrated_to']}" if portal.get("migrated_to") else ""
        return f"SKIP duplicate probe — {status}{tail}{mig}"
    if status == "ready_cn_verified":
        return f"READY TO ONBOARD — engine={portal['tech']['engine_family']}, CN VPS verified"
    if status == "ready_local_needs_vps_ipv4":
        return f"VERIFY CN VPS IPv4 FIRST — do not re-discover structure (engine={portal['tech']['engine_family']})"
    if status == "partial_needs_1step":
        return f"FINISH 1 REMAINING STEP — list or detail endpoint partly known (engine={portal['tech']['engine_family']})"
    if status == "spa_js_only":
        return "SKIP HTTP adapter — requires browser/JS rendering or encrypted API reverse-engineering"
    return "NEEDS INITIAL PROBE — unprobed backlog item"


def cmd_validate(_args: argparse.Namespace) -> int:
    errors, warnings, total = run_validate()
    print(f"Checked {total} portals across {len(EXPECTED_PARTITIONS)} partitions.")
    for w in warnings:
        print(f"WARN: {w}")
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"Validation FAILED with {len(errors)} error(s).", file=sys.stderr)
        return 1
    print("Validation PASSED (0 errors).")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    partitions = load_partition_files()
    all_portals = iter_portals(partitions)
    tokens = _normalize_search_tokens(args.query)

    matches: list[tuple[str, dict[str, Any]]] = []
    for part_name, portal in all_portals:
        region = portal.get("region", {})
        endpoints = portal.get("tech", {}).get("endpoints", {})
        haystack = " ".join(
            str(x)
            for x in [
                portal.get("portal_id", ""),
                portal.get("name", ""),
                portal.get("primary_domain", ""),
                " ".join(portal.get("alt_domains", [])),
                portal.get("linked_source_id") or "",
                region.get("province_name", ""),
                region.get("city_name") or "",
                endpoints.get("home_url") or "",
                endpoints.get("list_url") or "",
                portal.get("notes", ""),
            ]
        ).lower()
        if any(tok in haystack for tok in tokens):
            matches.append((part_name, portal))

    if not matches:
        print(f"No registry matches for {args.query!r}. Safe to run initial probe and add an entry afterward.")
        return 0

    print(f"Found {len(matches)} match(es) for {args.query!r}:")
    for part_name, portal in matches:
        tech = portal["tech"]
        probes = portal["probes"]
        region = portal["region"]
        loc = f"{region['province_name']}" + (f"/{region['city_name']}" if region.get("city_name") else "")
        print(f"\n- [{portal['portal_id']}] {portal['name']} ({part_name})")
        print(
            f"  domain={portal['primary_domain']} | tier={portal['tier']} | track={portal['track']} "
            f"| region={loc} ({region['economic_zone']})"
        )
        print(
            f"  status={portal['status']} | priority={portal['priority']} "
            f"| engine={tech['engine_family']} | access={tech['access_mode']} "
            f"| linked_source_id={portal['linked_source_id']}"
        )
        print(
            f"  probed={probes['last_probed_at']} | mac={probes['local_mac_result']} "
            f"| cn_vps={probes['cn_vps_result']} | detail_verified={probes['detail_verified']}"
        )
        if probes.get("blocker_reason"):
            print(f"  blocker={probes['blocker_reason']}")
        if portal.get("migrated_to"):
            print(f"  migrated_to={portal['migrated_to']}")
        print(f"  action: {_recommend_action(portal)}")
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    partitions = load_partition_files()
    sources_map = load_sources_map()
    all_portals = iter_portals(partitions)

    by_partition = Counter(part for part, _ in all_portals)
    by_status = Counter(p["status"] for _, p in all_portals)
    by_engine = Counter(p["tech"]["engine_family"] for _, p in all_portals)
    by_zone = Counter(p["region"]["economic_zone"] for _, p in all_portals)
    linked = [p for _, p in all_portals if p["linked_source_id"] is not None]

    print(f"=== Source Discovery Registry Stats (total={len(all_portals)} portals) ===")
    print(
        f"Linked to sources.yaml: {len(linked)}/{len(sources_map)} "
        f"(sources active={sum(1 for s in sources_map.values() if s.get('admission', 'active') == 'active')}, "
        f"staged={sum(1 for s in sources_map.values() if s.get('admission', 'active') == 'staged')})"
    )

    print("\nBy Partition:")
    for part in EXPECTED_PARTITIONS:
        print(f"  {part:<24} {by_partition.get(part, 0):>3}")

    print("\nBy Status:")
    for status, cnt in by_status.most_common():
        print(f"  {status:<28} {cnt:>3}")

    print("\nBy Engine Family:")
    for engine, cnt in by_engine.most_common():
        print(f"  {engine:<22} {cnt:>3}")

    print("\nBy Economic Zone:")
    for zone, cnt in by_zone.most_common():
        print(f"  {zone:<20} {cnt:>3}")
    return 0


def _sort_portal_key(item: tuple[str, dict[str, Any]]) -> tuple[int, str]:
    _, portal = item
    return (PRIORITY_ORDER.get(portal["priority"], 9), portal["portal_id"])


def cmd_gaps(_args: argparse.Namespace) -> int:
    partitions = load_partition_files()
    all_portals = iter_portals(partitions)
    today = dt.date.today().isoformat()

    # 1. Provincial 31x2 matrix
    matrix: dict[str, dict[str, list[dict[str, Any]]]] = {
        code: {"ggzy": [], "ccgp": []} for code in PROVINCE_CODES_31
    }
    for part, portal in all_portals:
        if part != "03-provincial":
            continue
        code = portal["region"]["province_code"]
        track = portal["track"]
        if code in matrix and track in {"ggzy", "ccgp"}:
            matrix[code][track].append(portal)

    zero_active_provs: list[str] = []
    ready_cn_provs: list[str] = []
    print("=== 1. Provincial 31x2 Coverage Matrix (03-provincial) ===")
    print(f"{'Code':<7} {'Province':<7} {'GGZY Status':<30} {'CCGP Status':<30}")
    print("-" * 78)
    for code, pname in PROVINCE_CODES_31.items():
        ggzy_list = matrix[code]["ggzy"]
        ccgp_list = matrix[code]["ccgp"]
        g_str = ",".join(f"{p['status']}({p['priority']})" for p in ggzy_list)
        c_str = ",".join(f"{p['status']}({p['priority']})" for p in ccgp_list)
        print(f"{code:<7} {pname:<6}  {g_str:<30} {c_str:<30}")
        has_active = any(p["status"] == "active" for p in ggzy_list + ccgp_list)
        if not has_active:
            zero_active_provs.append(f"{pname}({code})")
        for p in ggzy_list + ccgp_list:
            if p["status"] == "ready_cn_verified":
                ready_cn_provs.append(f"{p['portal_id']} [{p['tech']['engine_family']}]")

    print(f"\nProvinces with 0 active portals ({len(zero_active_provs)}/31): {', '.join(zero_active_provs)}")
    print(f"Provincial ready_cn_verified quick-wins ({len(ready_cn_provs)}): {', '.join(ready_cn_provs)}")

    # 2. Batchable engine queue
    print("\n=== 2. Actionable Onboarding & Verification Queue by Engine Family ===")
    for target_status in ("ready_cn_verified", "ready_local_needs_vps_ipv4", "partial_needs_1step"):
        grouped: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for part, portal in all_portals:
            if portal["status"] == target_status:
                grouped[portal["tech"]["engine_family"]].append((part, portal))
        total_cnt = sum(len(v) for v in grouped.values())
        print(f"\n[{target_status}] ({total_cnt} portals)")
        if not grouped:
            print("  (none)")
            continue
        for engine, items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            items_sorted = sorted(items, key=_sort_portal_key)
            summary = ", ".join(f"{p['portal_id']}({p['priority']})" for _, p in items_sorted)
            print(f"  - {engine} ({len(items_sorted)}): {summary}")

    # 3. Unprobed backlog
    unprobed = [(part, p) for part, p in all_portals if p["status"] == "unprobed"]
    print(f"\n=== 3. Unprobed Backlog ({len(unprobed)} portals) ===")
    for part, p in sorted(unprobed, key=lambda x: (PRIORITY_ORDER.get(x[1]["priority"], 9), x[0], x[1]["portal_id"])):
        print(f"  - [{p['priority']}] {p['portal_id']} ({part}) | {p['name']} | {p['primary_domain']}")

    # 4. Deferred access/compliance review queue & 5. Technical blockers
    deferred_items = [
        (part, p)
        for part, p in all_portals
        if p["status"] == "deferred_access_review"
    ]
    print(f"\n=== 4. Deferred Access/Compliance Review Queue (deferred_access_review: {len(deferred_items)} portals) ===")
    if not deferred_items:
        print("  (none)")
    else:
        for part, p in sorted(
            deferred_items,
            key=lambda x: (
                PRIORITY_ORDER.get(x[1]["priority"], 9),
                x[1]["probes"].get("recheck_after") or "9999-99-99",
                x[1]["portal_id"],
            ),
        ):
            recheck = p["probes"].get("recheck_after")
            tag = (f"DUE {recheck}" if recheck <= today else f"WAIT {recheck}") if recheck else "UNSCHEDULED"
            print(
                f"  - [{p['priority']}] [{tag}] {p['portal_id']} ({part}, linked={p['linked_source_id']}): "
                f"{p['probes'].get('blocker_reason')}"
            )

    recheck_items = [
        (part, p)
        for part, p in all_portals
        if p["status"] != "deferred_access_review" and (p["status"] == "blocked" or p["probes"].get("recheck_after") is not None)
    ]
    print(f"\n=== 5. Technical Blockers & Other Scheduled Rechecks (today={today}) ===")
    for part, p in sorted(
        recheck_items,
        key=lambda x: (x[1]["probes"].get("recheck_after") or "9999-99-99", x[1]["portal_id"]),
    ):
        recheck = p["probes"].get("recheck_after")
        due_tag = (f"DUE {recheck}" if recheck <= today else f"WAIT {recheck}") if recheck else "UNSCHEDULED"
        print(
            f"  - [{due_tag}] {p['portal_id']} "
            f"(status={p['status']}, linked={p['linked_source_id']}): {p['probes'].get('blocker_reason')}"
        )

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="source_discovery.py",
        description="Validate, search, and audit the MiaoQia procurement source discovery registry.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate YAML files against schema, 31x2 matrix, and sources.yaml.")
    p_val.set_defaults(func=cmd_validate)

    p_chk = sub.add_parser("check", help="Check if a domain, URL, city, or source_id is already registered.")
    p_chk.add_argument("query", help="Domain, URL, portal_id, city/province name, or source_id fragment.")
    p_chk.set_defaults(func=cmd_check)

    p_gaps = sub.add_parser("gaps", help="Audit 31x2 provincial matrix, engine-family queues, and unprobed backlog.")
    p_gaps.set_defaults(func=cmd_gaps)

    p_stats = sub.add_parser("stats", help="Print portal breakdown by partition, status, engine, and economic zone.")
    p_stats.set_defaults(func=cmd_stats)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
