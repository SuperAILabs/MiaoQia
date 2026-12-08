"""Build merged public OpenAPI 3.1.0 JSON specification from gateway & search contracts."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys

import yaml

ROOT = Path(__file__).resolve().parents[2]
GATEWAY_SPEC = ROOT / "contracts/apis/gateway/openapi.yaml"
SEARCH_SPEC = ROOT / "contracts/apis/search/openapi.yaml"
TARGET_JSON = ROOT / "services/contracts/publicspec/openapi.json"


def build_spec() -> dict:
    gw = yaml.safe_load(GATEWAY_SPEC.read_text(encoding="utf-8"))
    sr = yaml.safe_load(SEARCH_SPEC.read_text(encoding="utf-8"))

    paths: dict = {}
    paths.update(copy.deepcopy(gw.get("paths", {})))
    for path, ops in (sr.get("paths") or {}).items():
        if path in paths:
            raise ValueError(f"duplicate public path in OpenAPI specs: {path}")
        paths[path] = copy.deepcopy(ops)

    schemas: dict = {}
    gw_schemas = gw.get("components", {}).get("schemas", {})
    sr_schemas = sr.get("components", {}).get("schemas", {})
    for name, schema in gw_schemas.items():
        schemas[name] = copy.deepcopy(schema)
    for name, schema in sr_schemas.items():
        if name == "Problem":
            continue  # Gateway Problem schema is a strict superset of search Problem
        if name in schemas:
            raise ValueError(f"duplicate component schema: {name}")
        schemas[name] = copy.deepcopy(schema)

    security_schemes: dict = {}
    for src in (gw, sr):
        for name, scheme in (src.get("components", {}).get("securitySchemes") or {}).items():
            security_schemes[name] = copy.deepcopy(scheme)

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "妙洽 (MiaoQia) 公共招投标与采购情报 API",
            "version": gw.get("info", {}).get("version", "0.0.0"),
            "description": "统一的公共检索、分析统计、检索订阅、采购项目对象页、公告详情与溯源证据访问接口。",
        },
        "servers": copy.deepcopy(gw.get("servers", [{"url": "/"}])),
        "paths": paths,
        "components": {
            "securitySchemes": security_schemes,
            "schemas": schemas,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Verify openapi.json matches contracts without writing")
    args = parser.parse_args(argv)

    spec = build_spec()
    rendered = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.check:
        if not TARGET_JSON.exists() or TARGET_JSON.read_text(encoding="utf-8") != rendered:
            print(f"{TARGET_JSON.relative_to(ROOT)} is out of sync; run build_public_openapi.py", file=sys.stderr)
            return 1
        return 0

    TARGET_JSON.parent.mkdir(parents=True, exist_ok=True)
    TARGET_JSON.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
