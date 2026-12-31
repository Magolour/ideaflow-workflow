"""按 scaffold_contract.json 做关系级核验：文件存在、import 边界、入口真调用。"""

import ast
import hashlib
import json
from collections import deque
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


def _imported_names(path: Path, *, imports_only: bool = False) -> set[str]:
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
                if imports_only:
                    names.update(f"{node.module}.{alias.name}" for alias in node.names)
            elif node.level:
                for alias in node.names:
                    names.add(alias.name)
        elif not imports_only and isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _reachable_imports(entry_path: Path, imports_by_token: dict[str, set[str]]) -> set[str]:
    names = _imported_names(entry_path, imports_only=True)
    pending = deque(names)
    while pending:
        token = pending.popleft()
        for imported in imports_by_token.get(token, ()):
            if imported not in names:
                names.add(imported)
                pending.append(imported)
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


_LANGUAGE_EXTENSIONS: dict[str, set[str]] = {
    "python": {".py"},
    "html": {".html", ".htm"},
    "htm": {".html", ".htm"},
    "javascript": {".js", ".mjs"},
    "js": {".js", ".mjs"},
    "css": {".css"},
}


def _count_python_tests(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            count += 1
    return count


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
    if declared == 0:
        issues.append("骨架未声明任何模块（declared_modules=0，禁止零模块通过）")

    spec_shared_paths: set[str] = set()
    spec_path = out_dir / "spec.json"
    if spec_path.is_file():
        try:
            spec_doc = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            spec_doc = None
        if isinstance(spec_doc, dict) and isinstance(spec_doc.get("modules"), list):
            path_owners: dict[str, set[str]] = {}
            for mod in spec_doc["modules"]:
                if not isinstance(mod, dict):
                    continue
                mid = str(mod.get("id") or mod.get("module_id") or "").strip()
                for wp in mod.get("write_paths") or []:
                    wp_str = str(wp or "").strip()
                    if wp_str:
                        key = Path(wp_str).as_posix().casefold()
                        path_owners.setdefault(key, set()).add(mid or str(id(mod)))
            spec_shared_paths = {k for k, owners in path_owners.items() if len(owners) > 1}

    files: list[tuple[str, str, dict]] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for index, item in enumerate(raw_modules):
        if not isinstance(item, dict):
            issues.append(f"模块声明 #{index + 1} 不是对象")
            continue
        has_id = any(isinstance(item.get(k), str) and item.get(k).strip()
                     for k in ("module_id", "id", "name"))
        name = _module_identity(item, index)
        if not has_id:
            issues.append(f"模块声明 #{index + 1} 缺少 module_id")
        elif name in seen_ids:
            issues.append(f"重复的模块标识：{name}")
        else:
            seen_ids.add(name)
        relative = _module_path(item)
        if not relative:
            issues.append(f"模块 {name} 缺少文件路径（支持 file_path/file/path）")
            continue
        norm_rel = Path(relative).as_posix().casefold()
        if norm_rel in seen_paths and norm_rel not in spec_shared_paths:
            issues.append(f"重复的模块文件路径：{relative}")
        else:
            seen_paths.add(norm_rel)
        files.append((name, relative, item))

    if declared and not files:
        issues.append(f"骨架声明了 {declared} 个模块，但没有识别到任何模块文件（字段不兼容或路径为空）")
    if declared != len(files) and files:
        issues.append(f"声明模块数 {declared} 与实际可检查模块数 {len(files)} 不一致")

    checked = 0
    python_files: set[int] = set()
    imports_by_token: dict[str, set[str]] = {}
    project_root = out_dir.resolve()
    for name, relative, item in files:
        target = out_dir / relative
        if not target.is_file():
            issues.append(f"模块 {name} 的文件不存在：{relative}")
            continue
        language = str(item.get("language") or "").strip().lower()
        suffix = target.suffix.lower()
        if language and language in _LANGUAGE_EXTENSIONS and suffix not in _LANGUAGE_EXTENSIONS[language]:
            issues.append(f"模块 {name} 语言声明 {language} 与文件扩展名 {suffix or '(无)'} 不匹配：{relative}")
            continue
        if language and language not in _LANGUAGE_EXTENSIONS:
            issues.append(f"模块 {name} 声明了不支持的语言分派：{language}")
            continue
        if language == "python" or (not language and suffix == ".py"):
            checked += 1
            python_files.add(id(item))
            try:
                imports = _imported_names(target, imports_only=True)
                if suffix == ".py" and target.resolve().is_relative_to(project_root):
                    for token in _module_tokens(item):
                        imports_by_token[token] = imports
            except SyntaxError as exc:
                issues.append(f"模块 {name} 语法错误：{relative}:{exc.lineno} {exc.msg}")
        else:
            try:
                content = target.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                issues.append(f"模块 {name} 无法按 UTF-8 读取：{relative}（{exc}）")
                continue
            if not content.strip():
                issues.append(f"模块 {name} 文件内容为空：{relative}")
                continue
            if (language in {"html", "htm"} or suffix in {".html", ".htm"}) and ("<" not in content or ">" not in content):
                issues.append(f"模块 {name} HTML 标记无效：{relative}")
                continue
            checked += 1

    if declared and checked == 0:
        issues.append(f"声明了 {declared} 个模块，但实际检查到 0 个模块文件")
    elif declared and checked != declared and not any("不一致" in msg for msg in issues):
        issues.append(f"声明模块数 {declared} 与实际检查模块数 {checked} 不一致")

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
            if Path(_other_relative).as_posix().casefold() == Path(relative).as_posix().casefold():
                continue
            other_tokens = sibling_tokens_by_module.get(id(other), _module_tokens(other))
            if imported & other_tokens and not (other_tokens & allowed):
                issues.append(f"模块 {name} 引用了未授权的兄弟模块：{other_name}")

    assembly = contract.get("assembly") if isinstance(contract.get("assembly"), dict) else {}
    entry = (contract.get("entrypoint") or assembly.get("entry_file")
             or assembly.get("entrypoint"))
    must_import = [str(item) for item in assembly.get("must_import_modules") or []]
    if must_import and not entry:
        issues.append("骨架声明了 must_import_modules，但缺少入口文件声明（entry_file）")
    if entry:
        entry_path = out_dir / str(entry)
        if not entry_path.is_file():
            issues.append(f"入口文件不存在：{entry}")
        elif must_import and entry_path.suffix.lower() == ".py":
            try:
                names = _reachable_imports(entry_path, imports_by_token)
            except SyntaxError as exc:
                issues.append(f"入口文件语法错误：{entry}:{exc.lineno} {exc.msg}")
                names = set()
            entry_norm = Path(str(entry)).as_posix()
            for module in must_import:
                target_module = module_by_token.get(module)
                if target_module is not None and Path(_module_path(target_module)).as_posix() == entry_norm:
                    continue
                candidates = {module, Path(module).stem}
                if target_module is not None:
                    candidates.update(_module_tokens(target_module))
                if not (names & candidates):
                    issues.append(f"入口 {entry} 未真实引用模块：{module}")
        elif must_import and entry_path.suffix.lower() in {".html", ".htm"}:
            try:
                html_text = entry_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                issues.append(f"入口文件无法读取：{entry}（{exc}）")
                html_text = ""
            entry_norm = Path(str(entry)).as_posix()
            for module in must_import:
                target_module = module_by_token.get(module)
                if target_module is None:
                    continue
                mod_path = Path(_module_path(target_module)).as_posix()
                if not mod_path or mod_path == entry_norm:
                    continue
                if mod_path not in html_text and Path(mod_path).name not in html_text:
                    issues.append(f"HTML 入口 {entry} 未引用模块资源：{mod_path}")

    for name, _relative, item in files:
        test_rel = item.get("test_file")
        if isinstance(test_rel, str) and test_rel.strip():
            test_path = out_dir / test_rel.strip()
            if test_path.is_file() and test_path.suffix.lower() == ".py":
                try:
                    case_count = _count_python_tests(test_path)
                except SyntaxError as exc:
                    issues.append(f"模块 {name} 测试文件语法错误：{test_rel}:{exc.lineno} {exc.msg}")
                else:
                    if case_count == 0:
                        issues.append(f"模块 {name} 测试文件 {test_rel} 用例数为 0（禁止零用例通过）")

    cases_path = out_dir / "tests" / "t_acc_cases.json"
    if cases_path.is_file():
        try:
            cases_doc = json.loads(cases_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            issues.append(f"tests/t_acc_cases.json 无法解析：{exc}")
        else:
            cases_list = cases_doc.get("cases") if isinstance(cases_doc, dict) else None
            if not isinstance(cases_list, list) or len(cases_list) == 0:
                issues.append("tests/t_acc_cases.json 用例数为 0（禁止零用例通过）")

    try:
        from delivery_files import unexpected_product_files
        extras = unexpected_product_files(out_dir, contract)
    except Exception as exc:
        issues.append(f"INVENTORY_CHECK_FAILED: {exc}")
    else:
        if extras:
            issues.append("发现未登记文件：" + "、".join(extras[:8])
                          + ("…" if len(extras) > 8 else ""))

    return {
        "status": "passed" if not issues else "failed",
        "modules": checked,
        "checked_modules": checked,
        "declared_modules": declared,
        "entrypoint": str(entry) if entry else None,
        "issues": issues,
    }
