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


def _test_quality(source: str, module: dict, scaffold: dict) -> list[str]:
    problems = codegen.validate_test_source_quality(source, module)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return problems

    paths = {item["module_id"]: item["import_path"] for item in scaffold.get("modules", [])}
    allowed = {module["import_path"]}
    allowed.update(paths[mid] for mid in module.get("allowed_imports") or [] if mid in paths)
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
                   run_tests: bool, behavior_checker) -> dict:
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
                  run_tests: bool = True, behavior_checker=None) -> dict:
    """Review one module or every module in a declared multi-target list."""
    if isinstance(module, (list, tuple)):
        modules = [item for item in module if isinstance(item, dict)]
        if not modules:
            raise ValueError("review_module 没有可审查模块")
        reports = [_review_single(Path(root), item, scaffold, task_id=task_id,
                                  spec=spec, profile=profile, run_tests=run_tests,
                                  behavior_checker=behavior_checker)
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
                          behavior_checker=behavior_checker)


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
