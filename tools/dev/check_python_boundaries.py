"""R4 信息领域包静态导入；R3 SDK、kernel和生成契约不能反向静态依赖领域包。

只检查静态源码，不证明动态加载、网络或数据库访问隔离。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_CANON_PACKAGE_PREFIX = "data/sdk/src/miaoqia/sdk/canon/"
_GB2260_CODE_RE = re.compile(r"^[1-8]\d{5}$")
_RE_REGION_CODES_IN_PAT = re.compile(r"(?<!\d)[1-8]\d{5}(?!\d)")
_FORBIDDEN_RE_MARKER_GROUPS: tuple[tuple[str, ...], ...] = (
    ("专门面向", "预留"),
    ("原厂", "制造商", "授权"),
    ("医疗设备", "医疗器械"),
    ("施工总承包", "工程总承包", "建筑安装"),
    ("高值耗材", "低值耗材"),
)
_SME_NEG_MARKERS = frozenset({
    "非专门面向",
    "不属于专门面向",
    "不专门面向",
    "不是专门面向",
    "未专门面向",
    "未预留",
    "不预留",
    "不适用",
    "不宜专门面向",
    "不适宜专门面向",
})


def _eval_str_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_str_expr(node.left)
        right = _eval_str_expr(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_re_compile(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr == "compile" and isinstance(func.value, ast.Name) and func.value.id == "re"


def _collect_container_strings(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set", "tuple", "list") and node.args:
        return _collect_container_strings(node.args[0])
    out: list[str] = []
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        elts = node.elts
    elif isinstance(node, ast.Dict):
        elts = [*node.keys, *node.values]
    else:
        return out
    for elt in elts:
        if elt is None:
            continue
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            out.append(elt.value)
        elif (s := _eval_str_expr(elt)) is not None:
            out.append(s)
    return out


def check_canon_table_isolation(source: str, rel_path: str) -> list[str]:
    """Reject duplicated canonical alias tables, GB/T 2260 region maps, or domain taxonomy/policy regexes outside miaoqia.sdk.canon."""
    norm_path = rel_path.replace("\\", "/")
    if norm_path.startswith(_CANON_PACKAGE_PREFIX):
        return []
    tree = ast.parse(source)
    errors: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
            value = stmt.value
            lineno = stmt.lineno
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value = stmt.value
            lineno = stmt.lineno
        else:
            continue
        tname = targets[0].id if len(targets) == 1 and isinstance(targets[0], ast.Name) else "<expr>"
        if _is_re_compile(value) and value.args:
            pat = _eval_str_expr(value.args[0])
            if pat:
                for grp in _FORBIDDEN_RE_MARKER_GROUPS:
                    if all(tok in pat for tok in grp):
                        errors.append(f"{lineno}: M2.1-D 禁止在 sdk.canon 外重复定义正则常量 {tname} ({'+'.join(grp)})")
                        break
                else:
                    codes = set(_RE_REGION_CODES_IN_PAT.findall(pat))
                    if len(codes) >= 10:
                        errors.append(f"{lineno}: M2.1-D 禁止在 sdk.canon 外重复定义行政区划正则常量 {tname} ({len(codes)} 个码)")
        strings = _collect_container_strings(value)
        if strings:
            codes = {s for s in strings if _GB2260_CODE_RE.match(s)}
            if len(codes) >= 8:
                errors.append(f"{lineno}: M2.1-D 禁止在 sdk.canon 外重复定义行政区划码表 {tname} ({len(codes)} 个码)")
            sme_hits = {s for s in strings if s in _SME_NEG_MARKERS}
            if len(sme_hits) >= 6:
                errors.append(f"{lineno}: M2.1-D 禁止在 sdk.canon 外重复定义 SME 否定词表 {tname} ({len(sme_hits)} 条)")
    return errors

# R4“被扩展子系统”：按包种类取 docs/03-architecture/04-extensibility.md 第 1 节表中的 Python 子系统。
EXTENDED_SUBSYSTEMS = {
    "information_domain": ("acquisition", "evidence", "domain-intelligence", "entity-graph"),
}


def check_source(source: str, package: str, apis: set[str], *, sdk=False, pack_roots=frozenset()) -> list[str]:
    errors = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level > len(package.split(".")):
                    errors.append(f"{node.lineno}: 相对导入越过本包")
                continue  # 本包内相对导入；其目标文件同样接受检查。
            names = [node.module or ""]
            if node.module == "miaoqia" or any(api.rsplit(".", 1)[0] == node.module for api in apis):
                names = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            if sdk:
                bad = name.startswith("miaoqia_pack_") or name.startswith("miaoqia.miaoqia_pack_") or any(name == root or name.startswith(root + ".") for root in pack_roots)
            else:
                allowed = {package.split(".")[0], "miaoqia.sdk", *apis}
                bad = (name.split(".")[0] not in sys.stdlib_module_names
                       and not any(name == prefix or name.startswith(prefix + ".") for prefix in allowed))
            if bad:
                errors.append(f"{node.lineno}: {'R3' if sdk else 'R4'} 禁止导入 {name}")
    return errors


def check(root=ROOT) -> list[str]:
    import yaml
    registry = yaml.safe_load((root / "deploy/subsystems.yaml").read_text())["subsystems"]
    all_apis = {"miaoqia." + name.replace("-", "_") + ".api"
                for name, spec in registry.items() if spec["language"] == "python"}
    errors = []
    manifests = sorted((root / "packs/information_domains").glob("*/pack.yaml"))
    pack_roots = {path.relative_to(manifest.parent / "src").parts[0].removesuffix(".py")
                  for manifest in manifests for path in (manifest.parent / "src").rglob("*.py")}
    collisions = pack_roots & ({"miaoqia"} | sys.stdlib_module_names)
    for name in sorted(collisions):
        errors.append(f"R4 领域包根命名空间不得覆盖平台或标准库：{name}")
    for manifest in manifests:
        kind = yaml.safe_load(manifest.read_text())["pack"].get("kind")
        extended = EXTENDED_SUBSYSTEMS.get(kind)
        if extended is None or any(registry.get(name, {}).get("language") != "python" for name in extended):
            errors.append(f"{manifest.relative_to(root)}: R4 未登记包种类 {kind!r} 的被扩展 Python 子系统")
            continue
        apis = {"miaoqia." + name.replace("-", "_") + ".api" for name in extended}
        for path in sorted((manifest.parent / "src").rglob("*.py")):
            parts = path.relative_to(manifest.parent / "src").with_suffix("").parts
            package = ".".join(parts[:-1])
            for error in check_source(path.read_text(), package, apis):
                errors.append(f"{path.relative_to(root)}:{error}")
    for shared in ("sdk", "kernel", "contracts"):
        for path in (root / f"data/{shared}/src").rglob("*.py"):
            for error in check_source(path.read_text(), f"miaoqia.{shared}", all_apis, sdk=True, pack_roots=pack_roots):
                errors.append(f"{path.relative_to(root)}:{error}")
    for py_tree_glob in (
        "packs/information_domains/*/src",
        "data/sdk/src",
        "data/subsystems/*/src",
        "data/runtimes/*/src",
    ):
        for src_dir in sorted(root.glob(py_tree_glob)):
            for path in sorted(src_dir.rglob("*.py")):
                rel = str(path.relative_to(root))
                for error in check_canon_table_isolation(path.read_text(), rel):
                    errors.append(f"{rel}:{error}")
    for path in sorted((root / "data/subsystems").glob("*/src/**/*.py")):
        rel = str(path.relative_to(root))
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if "to_regclass" in line:
                errors.append(f"{rel}:{lineno}: 禁止使用 to_regclass 运行时兜底（zero-trust schema）")
    for guarded_rel in (
        "data/runtimes/data/src/miaoqia/runtime_data/db_prune.py",
        "data/runtimes/data/src/miaoqia/runtime_data/golden_bench.py",
        "data/runtimes/data/src/miaoqia/runtime_data/award_lines_backfill.py",
    ):
        path = root / guarded_rel
        if path.exists():
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                if "to_regclass" in line:
                    errors.append(f"{guarded_rel}:{lineno}: 禁止使用 to_regclass 运行时兜底（zero-trust schema）")
    rt_rel = "data/subsystems/domain-intelligence/src/miaoqia/domain_intelligence/application/read_transport.py"
    rt_path = root / rt_rel
    if rt_path.exists():
        for node in ast.walk(ast.parse(rt_path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "hasattr"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in {"facts", "org_profiles"}
            ):
                errors.append(f"{rt_rel}:{node.lineno}: 禁止对 {node.args[0].id} 使用 hasattr 运行时兼容性垫片")
    return errors


if __name__ == "__main__":
    errors = check()
    for error in errors:
        print(error, file=sys.stderr)
    print(f"Python R3/R4 静态边界：{len(errors)} 个违规")
    raise SystemExit(bool(errors))
