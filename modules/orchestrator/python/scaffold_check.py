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
    for key in ("integration_test_file", "integration_test", "test_file"):
        if isinstance(assembly.get(key), str):
            rows.append(assembly[key])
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


def _module_identity(item: dict, index: int) -> str:
    return str(item.get("module_id") or item.get("id") or item.get("name")
               or f"模块#{index + 1}")


def _module_path(item: dict) -> str:
    for key in ("file_path", "file", "path", "module"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _module_tokens(item: dict) -> set[str]:
    """把模块编号、实现路径和导入路径统一成可比对的标识。"""
    tokens: set[str] = set()
    for key in ("module_id", "id", "name"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            tokens.add(value.strip())
    relative = _module_path(item)
    if relative:
        path = Path(relative)
        tokens.update({relative, path.as_posix(), path.stem})
    import_path = item.get("import_path")
    if isinstance(import_path, str) and import_path.strip():
        tokens.add(import_path.strip())
    return {token for token in tokens if token}


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module)
                names.add(node.module.split(".")[0])
            elif node.level:
                for alias in node.names:
                    names.add(alias.name)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _allowed_tokens(item: dict, raw_allowed, modules: list[dict], *,
                    legacy_map=None) -> set[str]:
    """兼容旧版顶层 allowed_imports 映射与新版逐模块 module_id 列表。"""
    if raw_allowed is None and isinstance(legacy_map, dict):
        key = str(item.get("module_id") or item.get("id") or item.get("name") or "")
        permitted = legacy_map.get(key)
        if permitted is None:
            permitted = legacy_map.get(Path(_module_path(item)).stem)
        raw_allowed = permitted
    if isinstance(raw_allowed, dict):
        key = str(item.get("module_id") or item.get("id") or item.get("name") or "")
        permitted = raw_allowed.get(key)
        if permitted is None:
            permitted = raw_allowed.get(Path(_module_path(item)).stem)
        raw_allowed = permitted if isinstance(permitted, list) else []
    if not isinstance(raw_allowed, list):
        return set()
    by_identity: dict[str, dict] = {}
    for module in modules:
        for token in _module_tokens(module):
            by_identity[token] = module
    tokens: set[str] = set()
    for entry in raw_allowed:
        if not isinstance(entry, str) or not entry.strip():
            continue
        value = entry.strip()
        target = by_identity.get(value)
        if target is not None:
            tokens.update(_module_tokens(target))
        else:
            tokens.add(value)
            tokens.add(Path(value).stem)
    return tokens


def check_scaffold(out_dir) -> dict:
    """返回 status=missing/passed/failed 的关系级核验报告。"""
    out_dir = Path(out_dir)
    try:
        contract = load_contract(out_dir)
    except ValueError as exc:
        return {"status": "failed", "issues": [str(exc)]}
    if contract is None:
        return {"status": "missing", "issues": ["未找到 scaffold_contract.json"]}

    issues: list[str] = []
    raw_modules = contract.get("modules") if isinstance(contract.get("modules"), list) else []
    declared = len(raw_modules)
    modules = [item for item in raw_modules if isinstance(item, dict)]
    files: list[tuple[str, str, dict]] = []
    for index, item in enumerate(raw_modules):
        if not isinstance(item, dict):
            issues.append(f"模块声明 #{index + 1} 不是对象")
            continue
        name = _module_identity(item, index)
        relative = _module_path(item)
        if not relative:
            issues.append(f"模块 {name} 缺少文件路径（支持 file_path/file/path）")
            continue
        files.append((name, relative, item))

    if declared and not files:
        issues.append(f"骨架声明了 {declared} 个模块，但没有识别到任何模块文件（字段不兼容或路径为空）")
    if declared != len(files) and files:
        issues.append(f"声明模块数 {declared} 与实际可检查模块数 {len(files)} 不一致")

    checked = 0
    python_files: set[int] = set()
    for name, relative, item in files:
        target = out_dir / relative
        if not target.is_file():
            issues.append(f"模块 {name} 的文件不存在：{relative}")
            continue
        checked += 1
        language = str(item.get("language") or "").lower()
        if language and language != "python":
            continue
        if target.suffix.lower() != ".py":
            continue
        python_files.add(id(item))
        try:
            _imported_names(target)
        except SyntaxError as exc:
            issues.append(f"模块 {name} 语法错误：{relative}:{exc.lineno} {exc.msg}")

    if declared and checked == 0:
        issues.append(f"声明了 {declared} 个模块，但实际检查到 0 个模块文件")

    module_by_token: dict[str, dict] = {}
    for _name, _relative, item in files:
        for token in _module_tokens(item):
            module_by_token[token] = item
    sibling_tokens_by_module: dict[int, set[str]] = {}
    all_sibling_tokens: set[str] = set()
    for _name, _relative, item in files:
        tokens = _module_tokens(item)
        sibling_tokens_by_module[id(item)] = tokens
        all_sibling_tokens.update(tokens)

    for name, relative, item in files:
        target = out_dir / relative
        if not target.is_file() or id(item) not in python_files:
            continue
        try:
            imported = _imported_names(target)
        except SyntaxError:
            continue
        allowed = _allowed_tokens(item, item.get("allowed_imports"), modules,
                                   legacy_map=contract.get("allowed_imports"))
        own = sibling_tokens_by_module.get(id(item), _module_tokens(item))
        for other_name, _other_relative, other in files:
            if other is item:
                continue
            other_tokens = sibling_tokens_by_module.get(id(other), _module_tokens(other))
            if imported & other_tokens and not (other_tokens & allowed):
                issues.append(f"模块 {name} 引用了未授权的兄弟模块：{other_name}")

    assembly = contract.get("assembly") if isinstance(contract.get("assembly"), dict) else {}
    entry = (contract.get("entrypoint") or assembly.get("entry_file")
             or assembly.get("entrypoint"))
    must_import = [str(item) for item in assembly.get("must_import_modules") or []]
    if entry:
        entry_path = out_dir / str(entry)
        if not entry_path.is_file():
            issues.append(f"入口文件不存在：{entry}")
        elif must_import and entry_path.suffix.lower() == ".py":
            try:
                names = _imported_names(entry_path)
            except SyntaxError as exc:
                issues.append(f"入口文件语法错误：{entry}:{exc.lineno} {exc.msg}")
                names = set()
            for module in must_import:
                target_module = module_by_token.get(module)
                candidates = {module, Path(module).stem}
                if target_module is not None:
                    candidates.update(_module_tokens(target_module))
                if not (names & candidates):
                    issues.append(f"入口 {entry} 未真实引用模块：{module}")

    try:
        from delivery_files import unexpected_product_files
        extras = unexpected_product_files(out_dir, contract)
    except Exception:
        extras = []
    if extras:
        issues.append("发现未登记文件：" + "、".join(extras[:8])
                      + ("…" if len(extras) > 8 else ""))

    return {
        "status": "passed" if not issues else "failed",
        "modules": checked,
        "declared_modules": declared,
        "entrypoint": str(entry) if entry else None,
        "issues": issues,
    }
