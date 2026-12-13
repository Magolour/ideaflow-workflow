"""按 scaffold_contract.json 做关系级核验：文件存在、import 边界、入口真调用。"""

import ast
import hashlib
import json
from pathlib import Path


def test_files(contract: dict) -> list[str]:
    """收集契约声明的单测与集成测试文件，供防放水守卫使用。"""
    rows = []
    for item in contract.get("modules") or []:
        if isinstance(item, dict) and isinstance(item.get("test_file"), str):
            rows.append(item["test_file"])
    assembly = contract.get("assembly") if isinstance(contract.get("assembly"), dict) else {}
    if isinstance(assembly.get("integration_test_file"), str):
        rows.append(assembly["integration_test_file"])
    return sorted({row for row in rows if row})


def test_fingerprint(out_dir, contract: dict) -> dict[str, str]:
    """记录测试文件哈希；一级自修前后对比，防止改断言放水。"""
    out_dir = Path(out_dir)
    fingerprint = {}
    for relative in test_files(contract):
        path = out_dir / relative
        if path.is_file():
            fingerprint[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    tests_dir = out_dir / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("test_*.py")):
            relative = path.relative_to(out_dir).as_posix()
            fingerprint.setdefault(relative, hashlib.sha256(path.read_bytes()).hexdigest())
    return fingerprint


def test_mutations(out_dir, baseline: dict[str, str]) -> list[str]:
    out_dir = Path(out_dir)
    changed = []
    for relative, digest in baseline.items():
        path = out_dir / relative
        current = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        if current != digest:
            changed.append(relative)
    return changed


def load_contract(out_dir) -> dict | None:
    path = Path(out_dir) / "scaffold_contract.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"scaffold_contract.json 无法解析：{exc}") from None
    if not isinstance(data, dict):
        raise ValueError("scaffold_contract.json 顶层必须是对象")
    return data


def _module_files(contract: dict) -> list[tuple[str, str]]:
    rows = []
    for item in contract.get("modules") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("id") or item.get("name") or "")
        path = item.get("file") or item.get("path") or item.get("module")
        if name and isinstance(path, str) and path:
            rows.append((name, path))
    return rows


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def check_scaffold(out_dir) -> dict:
    """返回 status=missing/passed/failed 的关系级核验报告。"""
    out_dir = Path(out_dir)
    try:
        contract = load_contract(out_dir)
    except ValueError as exc:
        return {"status": "failed", "issues": [str(exc)]}
    if contract is None:
        return {"status": "missing", "issues": ["未找到 scaffold_contract.json"]}

    issues = []
    files = _module_files(contract)
    module_names = []
    for name, relative in files:
        module_names.append(Path(relative).stem)
        target = out_dir / relative
        if not target.is_file():
            issues.append(f"模块 {name} 的文件不存在：{relative}")
            continue
        try:
            _imported_names(target)
        except SyntaxError as exc:
            issues.append(f"模块 {name} 语法错误：{relative}:{exc.lineno} {exc.msg}")

    allowed = contract.get("allowed_imports")
    if isinstance(allowed, dict):
        for name, relative in files:
            target = out_dir / relative
            stem = Path(relative).stem
            permitted = allowed.get(name) or allowed.get(stem)
            if not permitted or not target.is_file():
                continue
            known = set(module_names) | {Path(item).stem for item in permitted
                                         if isinstance(item, str)}
            try:
                imported = _imported_names(target)
            except SyntaxError:
                continue
            for imported_name in sorted(imported & set(module_names) - known):
                issues.append(f"模块 {name} 引用了未授权的兄弟模块：{imported_name}")

    assembly = contract.get("assembly") if isinstance(contract.get("assembly"), dict) else {}
    entry = contract.get("entrypoint") or assembly.get("entrypoint")
    must_import = [str(item) for item in assembly.get("must_import_modules") or []]
    if entry:
        entry_path = out_dir / str(entry)
        if not entry_path.is_file():
            issues.append(f"入口文件不存在：{entry}")
        elif must_import:
            try:
                names = _imported_names(entry_path)
            except SyntaxError as exc:
                issues.append(f"入口文件语法错误：{entry}:{exc.lineno} {exc.msg}")
                names = set()
            for module in must_import:
                if Path(module).stem not in names:
                    issues.append(f"入口 {entry} 未真实引用模块：{module}")

    return {
        "status": "passed" if not issues else "failed",
        "modules": len(files),
        "entrypoint": str(entry) if entry else None,
        "issues": issues,
    }
