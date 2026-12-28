"""Deterministic structured review for module review tasks (T{n}R).

Structure checks (style, exports, signatures, dependencies, test quality) are
kept separate from behavior evidence.  Asset files are dispatched by language
and never enter the Python AST checker.  Behavior is verified from frozen
tests/acceptance or an explicit behavior checker so a structurally clean but
semantically wrong implementation cannot be reported as a passed review.
"""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import codegen
from execution_loop import _decode, unittest_passed
import style_gate
from process_capture import run_command

REVIEW_VERSION = "deterministic-review-v2"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _issue(rule: str, severity: str, file: str, line, column, message: str, *,
           module: dict | None = None, spec: dict | None = None,
           evidence: str = "") -> dict:
    module = module or {}
    spec = spec or {}
    seed = f"{rule}|{file}|{line}|{column}|{message}"
    source_ref = spec.get("hash") or f"{spec.get('spec_id', '')}:{spec.get('version', '')}"
    return {
        "id": f"ISS-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}",
        "rule": rule,
        "severity": severity,
        "file": file,
        "line": line,
        "column": column,
        "message": message,
        "requirement_refs": list(module.get("requirement_ids") or []),
        "acceptance_refs": list(module.get("acceptance_ids") or []),
        "source_version": source_ref,
        "evidence": evidence or message,
        "fix_scope": [file] if file else [],
        "recheck": "修订后重新运行审查",
        "status": "open",
    }


def _language(module: dict, relative: str) -> str:
    declared = str(module.get("language") or "").strip().lower()
    if declared:
        return declared
    suffix = Path(relative).suffix.lower()
    return {".py": "python", ".html": "html", ".htm": "html", ".css": "css",
            ".js": "javascript", ".mjs": "javascript"}.get(suffix, "other")


def _module_files(module: dict) -> list[str]:
    files: list[str] = []
    for key in ("file_path", "test_file"):
        relative = str(module.get(key) or "")
        if relative and relative not in files:
            files.append(relative)
    for value in module.get("artifacts") or module.get("targets") or []:
        if isinstance(value, dict):
            relative = str(value.get("file_path") or value.get("path") or "")
        else:
            relative = str(value or "")
        if relative and relative not in files:
            files.append(relative)
    return files


def _run_module_tests(root: Path, module: dict) -> dict:
    test_relative = str(module.get("test_file") or "")
    if not test_relative:
        return {"status": "not_verified", "detail": "没有可执行测试文件"}
    test_path = root / test_relative
    if not test_path.is_file():
        return {"status": "not_verified", "detail": f"测试文件不存在：{test_relative}"}
    test_dir = test_path.parent.relative_to(root).as_posix()
    command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", test_dir,
               "-p", test_path.name, "-v"]
    import os as _os
    python_paths = [str(root)]
    file_parts = Path(str(module.get("file_path") or "").replace("\\", "/")).parts
    import_parts = str(module.get("import_path") or "").split(".")
    prefix_len = max(0, len(file_parts) - len(import_parts))
    if prefix_len:
        prefix = root / Path(*file_parts[:prefix_len])
        if prefix.is_dir():
            python_paths.insert(0, str(prefix))
    run_env = {**_os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    existing = run_env.get("PYTHONPATH", "")
    run_env["PYTHONPATH"] = _os.pathsep.join(python_paths + ([existing] if existing else []))
    try:
        completed = run_command(command, cwd=root, timeout=60, env=run_env)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "command": command, "exit_code": 124,
                "detail": "模块行为测试超时"}
    stderr = _decode(completed.stderr)
    output = _decode(completed.stdout) + "\n" + stderr
    passed = unittest_passed(completed.returncode, stderr)
    return {
        "status": "verified" if passed else "failed",
        "command": command,
        "exit_code": completed.returncode,
        "detail": "模块行为测试通过" if passed else output[-2000:],
    }


def _behavior_findings(root: Path, module: dict, spec: dict | None,
                       behavior_checker=None) -> tuple[list[dict], dict]:
    issues: list[dict] = []
    language = _language(module, str(module.get("file_path") or ""))
    if behavior_checker is not None:
        try:
            outcome = behavior_checker(root, module, spec or {})
        except Exception as exc:  # noqa: BLE001
            return [{
                "rule": "BEHAVIOR-REVIEW-ERROR", "severity": "blocking",
                "file": str(module.get("file_path") or ""), "line": None, "column": None,
                "message": f"行为审查执行失败：{type(exc).__name__}: {exc}",
            }], {"status": "failed", "detail": str(exc)}
        rows = outcome.get("issues") if isinstance(outcome, dict) else outcome
        status = outcome.get("status") if isinstance(outcome, dict) else None
        for row in rows or []:
            if isinstance(row, dict):
                issues.append(row)
        return issues, {"status": status or ("failed" if issues else "verified"),
                        "detail": str(outcome.get("detail") or "") if isinstance(outcome, dict) else ""}
    if language != "python":
        return [], {"status": "not_applicable",
                    "detail": f"{language} 资源由资产检查器与集成验收验证"}
    if not module.get("test_file"):
        if spec and (module.get("acceptance_ids") or spec.get("acceptance")):
            return [{
                "rule": "BEHAVIOR-UNVERIFIED", "severity": "blocking",
                "file": str(module.get("file_path") or ""), "line": None, "column": None,
                "message": "模块缺少行为测试证据，不能仅凭结构检查判定业务通过",
            }], {"status": "not_verified", "detail": "缺少行为测试证据"}
        return [], {"status": "not_verified", "detail": "没有测试文件"}
    result = _run_module_tests(root, module)
    if result["status"] == "failed":
        issues.append({
            "rule": "BEHAVIOR-TEST", "severity": "blocking",
            "file": str(module.get("test_file") or module.get("file_path") or ""),
            "line": None, "column": None,
            "message": "模块行为测试未通过：" + str(result.get("detail") or "")[-600:],
        })
    return issues, result


def validate_test_edit(original, candidate, module, scaffold):
    def body(data):
        tree = ast.parse(data)
        imports = {}
        for node in tree.body:
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            base = "." * node.level + (node.module or "") if isinstance(node, ast.ImportFrom) else ""
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == "*" or bound in imports:
                    raise ValueError("AMBIGUOUS_TEST_IMPORT")
                imports[bound] = (base, alias.name)
        tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
        return ast.dump(tree), imports

    old, before = body(original)
    new, after = body(candidate)
    if old != new:
        raise ValueError("TEST_BODY_CHANGED")
    # Never let an import rebind an assertion helper or shadow a builtin.
    for name, binding in after.items():
        if before.get(name) != binding:
            base, symbol = binding
            if (base or symbol) != module["import_path"] or name not in before:
                raise ValueError("TEST_IMPORT_REBOUND")
    source = candidate.decode("utf-8")
    if style_gate.check_source(source, module["test_file"]) or _test_quality(source, module, scaffold):
        raise ValueError("TEST_QUALITY_FAILED")


def _assert_method(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr.startswith("assert"):
        return func.attr
    return ""


def _skip_markers(tree: ast.AST) -> list[str]:
    markers: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                dumped = ast.dump(decorator)
                if any(token in dumped.lower() for token in ("skip", "expectedfailure")):
                    markers.append(dumped)
        elif isinstance(node, ast.Attribute) and node.attr in {
                "skip", "skipTest", "skipIf", "skipUnless", "expectedFailure"}:
            markers.append(ast.dump(node))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else (
                func.id if isinstance(func, ast.Name) else "")
            if name in {"skip", "skipTest", "skipIf", "skipUnless"}:
                markers.append(ast.dump(node))
    return markers


def validate_test_expectation_edit(original, candidate, module, scaffold):
    """只允许修正测试期望值，冻结用例结构、步骤、导入和实际行为表达式。"""
    def decode(data):
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)

    old_source, new_source = decode(original), decode(candidate)
    try:
        old_tree, new_tree = ast.parse(old_source), ast.parse(new_source)
    except SyntaxError as exc:
        raise ValueError("TEST_SYNTAX_INVALID") from exc

    def imports(tree):
        return [ast.dump(node) for node in tree.body
                if isinstance(node, (ast.Import, ast.ImportFrom))]

    if imports(old_tree) != imports(new_tree):
        raise ValueError("TEST_IMPORTS_CHANGED")
    if len(_skip_markers(new_tree)) > len(_skip_markers(old_tree)):
        raise ValueError("TEST_SKIP_ADDED")
    old_other = [ast.dump(node) for node in old_tree.body
                 if not isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom))]
    new_other = [ast.dump(node) for node in new_tree.body
                 if not isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom))]
    if old_other != new_other:
        raise ValueError("TEST_MODULE_CHANGED")
    old_classes = [node for node in old_tree.body if isinstance(node, ast.ClassDef)]
    new_classes = [node for node in new_tree.body if isinstance(node, ast.ClassDef)]
    if len(old_classes) != len(new_classes):
        raise ValueError("TEST_CLASSES_CHANGED")
    for old_cls, new_cls in zip(old_classes, new_classes):
        if (old_cls.name != new_cls.name
                or [ast.dump(item) for item in old_cls.bases]
                != [ast.dump(item) for item in new_cls.bases]
                or [ast.dump(item) for item in old_cls.decorator_list]
                != [ast.dump(item) for item in new_cls.decorator_list]):
            raise ValueError("TEST_CLASSES_CHANGED")
        old_static = [ast.dump(node) for node in old_cls.body
                      if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        new_static = [ast.dump(node) for node in new_cls.body
                      if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if old_static != new_static:
            raise ValueError("TEST_FIXTURE_CHANGED")
        old_methods = {node.name: node for node in old_cls.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        new_methods = {node.name: node for node in new_cls.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if set(old_methods) != set(new_methods):
            raise ValueError("TEST_METHODS_CHANGED")
        for name, old_fn in old_methods.items():
            new_fn = new_methods[name]
            if not name.startswith("test_"):
                if ast.dump(old_fn) != ast.dump(new_fn):
                    raise ValueError("TEST_FIXTURE_CHANGED")
                continue
            old_asserts = [node for node in ast.walk(old_fn)
                           if isinstance(node, ast.Call) and _assert_method(node)]
            new_asserts = [node for node in ast.walk(new_fn)
                           if isinstance(node, ast.Call) and _assert_method(node)]
            if len(new_asserts) < len(old_asserts):
                raise ValueError("TEST_ASSERT_REMOVED")
            if [_assert_method(node) for node in new_asserts[:len(old_asserts)]] != [
                    _assert_method(node) for node in old_asserts]:
                raise ValueError("TEST_ASSERT_WEAKENED")
            for old_call, new_call in zip(old_asserts, new_asserts):
                if old_call.args:
                    if (not new_call.args
                            or ast.dump(old_call.args[0]) != ast.dump(new_call.args[0])):
                        raise ValueError("TEST_ACTUAL_CHANGED")
    source = new_source
    if style_gate.check_source(source, module["test_file"]) or _test_quality(source, module, scaffold):
        raise ValueError("TEST_QUALITY_FAILED")


def _expr_roots(node: ast.AST) -> set[str]:
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def validate_test_revision_edit(original, candidate, module, scaffold):
    """受控测试修订：保留用例结构、断言数量与调用对象，允许修正测试辅助逻辑与 API 形状断言。"""
    def decode(data):
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)

    old_source, new_source = decode(original), decode(candidate)
    try:
        old_tree, new_tree = ast.parse(old_source), ast.parse(new_source)
    except SyntaxError as exc:
        raise ValueError("TEST_SYNTAX_INVALID") from exc

    def imports(tree):
        return [ast.dump(node) for node in tree.body
                if isinstance(node, (ast.Import, ast.ImportFrom))]

    if imports(old_tree) != imports(new_tree):
        raise ValueError("TEST_IMPORTS_CHANGED")
    if len(_skip_markers(new_tree)) > len(_skip_markers(old_tree)):
        raise ValueError("TEST_SKIP_ADDED")
    old_other = [ast.dump(node) for node in old_tree.body
                 if not isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom))]
    new_other = [ast.dump(node) for node in new_tree.body
                 if not isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom))]
    if old_other != new_other:
        raise ValueError("TEST_MODULE_CHANGED")
    old_classes = [node for node in old_tree.body if isinstance(node, ast.ClassDef)]
    new_classes = [node for node in new_tree.body if isinstance(node, ast.ClassDef)]
    if len(old_classes) != len(new_classes):
        raise ValueError("TEST_CLASSES_CHANGED")
    for old_cls, new_cls in zip(old_classes, new_classes):
        if (old_cls.name != new_cls.name
                or [ast.dump(item) for item in old_cls.bases]
                != [ast.dump(item) for item in new_cls.bases]
                or [ast.dump(item) for item in old_cls.decorator_list]
                != [ast.dump(item) for item in new_cls.decorator_list]):
            raise ValueError("TEST_CLASSES_CHANGED")
        old_static = [ast.dump(node) for node in old_cls.body
                      if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        new_static = [ast.dump(node) for node in new_cls.body
                      if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if old_static != new_static:
            raise ValueError("TEST_FIXTURE_CHANGED")
        old_methods = {node.name: node for node in old_cls.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        new_methods = {node.name: node for node in new_cls.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if set(old_methods) != set(new_methods):
            raise ValueError("TEST_METHODS_CHANGED")
        for name, old_fn in old_methods.items():
            if not name.startswith("test_"):
                continue
            new_fn = new_methods[name]
            old_asserts = [node for node in ast.walk(old_fn)
                           if isinstance(node, ast.Call) and _assert_method(node)]
            new_asserts = [node for node in ast.walk(new_fn)
                           if isinstance(node, ast.Call) and _assert_method(node)]
            if len(new_asserts) < len(old_asserts):
                raise ValueError("TEST_ASSERT_REMOVED")
            if [_assert_method(node) for node in new_asserts[:len(old_asserts)]] != [
                    _assert_method(node) for node in old_asserts]:
                raise ValueError("TEST_ASSERT_WEAKENED")
            for old_call, new_call in zip(old_asserts, new_asserts):
                if old_call.args:
                    if not new_call.args:
                        raise ValueError("TEST_ACTUAL_CHANGED")
                    old_roots = _expr_roots(old_call.args[0])
                    new_roots = _expr_roots(new_call.args[0])
                    if not old_roots <= new_roots:
                        raise ValueError("TEST_ACTUAL_CHANGED")
    if style_gate.check_source(new_source, module["test_file"]) or _test_quality(
            new_source, module, scaffold):
        raise ValueError("TEST_QUALITY_FAILED")


def _test_quality(source: str, module: dict, scaffold: dict) -> list[str]:
    problems = codegen.validate_test_source_quality(source, module)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return problems

    paths = {item["module_id"]: item["import_path"] for item in scaffold.get("modules", [])}
    allowed = {module["import_path"]}
    allowed.update(paths[mid] for mid in module.get("allowed_imports") or [] if mid in paths)
    test_file = str(module.get("test_file") or "").replace("\\", "/").casefold()
    integration_file = str((scaffold.get("assembly") or {}).get("integration_test_file") or "").replace(
        "\\", "/").casefold()
    if integration_file and test_file == integration_file:
        # 集成测试明确允许调用跨模块入口与协作者。
        allowed.update(paths.values())
    # 验收项由多个模块共同承担时，单测需要调用同一验收的协作者做前置/后置动作。
    own_acceptance = set(module.get("acceptance_ids") or [])
    for item in scaffold.get("modules", []):
        mid = item.get("module_id")
        if mid == module.get("module_id"):
            continue
        if own_acceptance & set(item.get("acceptance_ids") or []):
            allowed.add(item.get("import_path"))
    # 模块公开接口参数引用了其他模块导出的领域类型（如 auth.require_actor -> Actor）时，
    # 允许单测导入该类型提供方以构造真实输入对象。
    domain_param_types = {
        str(p.get("type") or "").strip()
        for exp in module.get("exports") or []
        for p in (exp.get("params") or [])
        if codegen._DOMAIN_TYPE_IDENT.match(str(p.get("type") or "").strip())
        and str(p.get("type") or "").strip() not in codegen._STRICT_PASCAL_TYPES
    }
    if domain_param_types:
        for item in scaffold.get("modules", []):
            if item.get("module_id") == module.get("module_id"):
                continue
            item_returns = {
                str((exp.get("returns") or {}).get("type") or "").strip()
                for exp in item.get("exports") or []
            }
            if domain_param_types & item_returns:
                allowed.add(item.get("import_path"))
    packages = {path.rpartition(".")[0] for path in paths.values() if "." in path}
    business_roots = {path.split(".")[0] for path in paths.values()}

    # The generator lacks the scaffold. Replace only its import diagnostics at review time.
    prefix = "单测越权 import 业务模块："
    problems = [problem for problem in problems if not problem.startswith(prefix)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                problems.append(prefix + "." * node.level + base)
                continue
            if base in packages and base not in paths.values():
                names = [f"{base}.{alias.name}" for alias in node.names]
            else:
                names = [base]
        else:
            continue
        for name in names:
            if name in allowed:
                continue
            if name.split(".")[0] not in business_roots and codegen._stdlib_root(name):
                continue
            problems.append(prefix + name)
    return problems


def _review_single(root: Path, module: dict, scaffold: dict, *, task_id: str,
                   spec: dict | None, profile: dict | None,
                   run_tests: bool, behavior_checker, web_quality_policy) -> dict:
    root = Path(root)
    issues: list[dict] = []
    files: list[str] = []
    sources: dict[str, str] = {}
    for relative in _module_files(module):
        files.append(relative)
        path = root / relative
        if not path.is_file():
            issues.append(_issue("REVIEW-FILE-MISSING", "blocking", relative, 1, 1,
                                 "评审目标文件不存在", module=module, spec=spec))
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            issues.append(_issue("REVIEW-FILE-UNREADABLE", "blocking", relative, 1, 1,
                                 str(exc), module=module, spec=spec))
            continue
        if path.suffix == ".py":
            from web_quality_probes import check_single_threaded_server_ast
            for match in check_single_threaded_server_ast(path):
                severity = "blocking" if web_quality_policy == "v2" else "advisory"
                issues.append(_issue(match["rule"], severity, relative, match["line"],
                                     match["column"], "Use ThreadingHTTPServer",
                                     module=module, spec=spec))
        sources[relative] = text
        if not text.strip():
            issues.append(_issue("REVIEW-FILE-EMPTY", "blocking", relative, 1, 1,
                                 "评审目标文件为空", module=module, spec=spec))
    module_path = str(module.get("file_path") or "")
    test_path = str(module.get("test_file") or "")
    for relative, source in sources.items():
        if relative == module_path and module.get("language"):
            language = str(module.get("language"))
        else:
            language = _language({}, relative)
        if language == "python":
            for row in style_gate.check_source(source, relative):
                issues.append(_issue(row["rule"], "blocking", relative, row.get("line"),
                                     row.get("column"), row["message"],
                                     module=module, spec=spec,
                                     evidence=source.splitlines()[row["line"] - 1]
                                     if isinstance(row.get("line"), int)
                                     and 0 < row["line"] <= len(source.splitlines()) else ""))
            if relative == module_path:
                for problem in codegen.validate_module_source(source, module, scaffold):
                    issues.append(_issue("CONTRACT", "blocking", relative, None, None,
                                         problem, module=module, spec=spec))
            if relative == test_path:
                for problem in _test_quality(source, module, scaffold):
                    issues.append(_issue("TEST-QUALITY", "blocking", relative, None, None,
                                         problem, module=module, spec=spec))
        else:
            problems = codegen.validate_asset_source(source, language)
            for problem in problems:
                issues.append(_issue("ASSET-CONTRACT", "blocking", relative, None, None,
                                     problem, module=module, spec=spec))
    if run_tests:
        behavior_issues, behavior = _behavior_findings(
            root, module, spec, behavior_checker=behavior_checker)
        for row in behavior_issues:
            row = dict(row or {})
            row.setdefault("severity", "blocking")
            row.setdefault("file", str(module.get("file_path") or ""))
            row.setdefault("line", None)
            row.setdefault("column", None)
            row.setdefault("message", "行为审查未通过")
            row.setdefault("rule", "BEHAVIOR")
            if "id" not in row:
                row = {**row, "id": f"ISS-{hashlib.sha256((str(row.get('rule')) + str(row.get('file')) + str(row.get('message'))).encode('utf-8')).hexdigest()[:12]}",
                       "requirement_refs": list(module.get("requirement_ids") or []),
                       "acceptance_refs": list(module.get("acceptance_ids") or []),
                       "source_version": (spec or {}).get("hash") or "",
                       "evidence": row.get("evidence") or row.get("message"),
                       "fix_scope": [row.get("file")] if row.get("file") else [],
                       "recheck": "修订后重新运行审查", "status": "open"}
            issues.append(row)
    else:
        behavior = {"status": "skipped", "detail": "未要求行为检查"}
    issues.sort(key=lambda item: (item["severity"] != "blocking", item["file"],
                                  item.get("line") or 0, item.get("column") or 0,
                                  item["rule"]))
    blocking = sum(1 for item in issues if item["severity"] == "blocking")
    structure_issues = [row for row in issues if not str(row["rule"]).startswith("BEHAVIOR")]
    structure_blocking = sum(1 for row in structure_issues if row["severity"] == "blocking")
    behavior_failed = behavior.get("status") == "failed"
    return {
        "schema_version": "1.0",
        "review_version": REVIEW_VERSION,
        "task_id": task_id,
        "module_id": module.get("module_id"),
        "reviewer": "deterministic-style-contract+behavior",
        "style_version": style_gate.STYLE_VERSION,
        "files": sorted(files),
        "issues": issues,
        "counts": {"blocking": blocking, "advisory": len(issues) - blocking,
                   "total": len(issues)},
        "structure": {"status": "passed" if structure_blocking == 0 else "failed",
                      "blocking": structure_blocking},
        "behavior": behavior,
        "status": "passed" if blocking == 0 and not behavior_failed else "failed",
        "created_at": _now(),
    }


def review_module(root, module, scaffold: dict, *, task_id: str = "",
                  spec: dict | None = None, profile: dict | None = None,
                  run_tests: bool = True, behavior_checker=None, web_quality_policy="legacy") -> dict:
    """Review one module or every module in a declared multi-target list."""
    if isinstance(module, (list, tuple)):
        modules = [item for item in module if isinstance(item, dict)]
        if not modules:
            raise ValueError("review_module 没有可审查模块")
        reports = [_review_single(Path(root), item, scaffold, task_id=task_id,
                                  spec=spec, profile=profile, run_tests=run_tests,
                                  behavior_checker=behavior_checker, web_quality_policy=web_quality_policy)
                   for item in modules]
        issues = [row for report in reports for row in report["issues"]]
        issues.sort(key=lambda item: (item["severity"] != "blocking", item["file"],
                                      item.get("line") or 0, item.get("column") or 0,
                                      item["rule"]))
        blocking = sum(1 for item in issues if item["severity"] == "blocking")
        behaviors = [report["behavior"] for report in reports]
        behavior = {
            "status": ("failed" if any(item.get("status") == "failed" for item in behaviors)
                       else "verified" if all(item.get("status") in {"verified", "not_applicable"}
                                              for item in behaviors)
                       else "not_verified"),
            "modules": [{"module_id": report["module_id"], **report["behavior"]}
                        for report in reports],
        }
        structure_blocking = sum(
            1 for report in reports for row in report["issues"]
            if not str(row.get("rule") or "").startswith("BEHAVIOR")
            and row.get("severity") == "blocking")
        return {
            "schema_version": "1.0",
            "review_version": REVIEW_VERSION,
            "task_id": task_id,
            "module_id": modules[0].get("module_id") if len(modules) == 1 else None,
            "module_ids": [item.get("module_id") for item in modules],
            "reviewer": "deterministic-style-contract+behavior",
            "style_version": style_gate.STYLE_VERSION,
            "files": sorted({row for report in reports for row in report["files"]}),
            "issues": issues,
            "counts": {"blocking": blocking, "advisory": len(issues) - blocking,
                       "total": len(issues)},
            "structure": {"status": "passed" if structure_blocking == 0 else "failed",
                          "blocking": structure_blocking},
            "behavior": behavior,
            "status": "passed" if blocking == 0 and behavior["status"] != "failed" else "failed",
            "created_at": _now(),
        }
    return _review_single(Path(root), module, scaffold, task_id=task_id,
                          spec=spec, profile=profile, run_tests=run_tests,
                          behavior_checker=behavior_checker, web_quality_policy=web_quality_policy)


def render(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)


def summary_text(report: dict) -> str:
    lines = [f"review {report.get('status')} module={report.get('module_id')} "
             f"blocking={report['counts']['blocking']} total={report['counts']['total']}"]
    for item in report.get("issues") or []:
        line = item.get("line") if item.get("line") is not None else "?"
        column = item.get("column") if item.get("column") is not None else "?"
        lines.append(f"[{item['rule']}] {item['file']}:{line}:{column} {item['message']}")
    return "\n".join(lines)


def report_path(root, task_id: str) -> tuple[Path, str]:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(task_id)) or "review"
    relative = f"reviews/{safe}.json"
    return Path(root) / relative, relative


def write_report(root, task_id: str, report: dict) -> str:
    path, relative = report_path(root, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(report), encoding="utf-8", newline="\n")
    return relative


def report_hash(report: dict) -> str:
    return hashlib.sha256(render(report).encode("utf-8")).hexdigest()
