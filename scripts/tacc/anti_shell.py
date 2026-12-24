"""T-ACC anti-shell check: the entry must import and call upstream modules."""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
from typing import Any


def check_static(scaffold, cases, results):
    """A file on disk is insufficient. Require a completed browser assertion."""
    by_id = {r["case_id"]: r for r in results}
    verified = []
    for case in cases:
        result = by_id.get(case["case_id"], {})
        if (case.get("executor") != "browser" or result.get("status") != "passed"
                or not result.get("exec_complete")):
            continue
        evidence = (result.get("web_evidence") or {}).get("web") or {}
        actions = {s.get("action", "") for s in evidence.get("steps", []) if s.get("status") == "passed"}
        if ("goto" in actions and any(a.startswith("expect_") for a in actions)
                and not evidence.get("console_errors")):
            verified.append(case["case_id"])
    issues = [] if verified else [{"code": "STATIC_BROWSER_REQUIRED",
                                  "detail": "缺少无加载或脚本错误的浏览器断言证据"}]
    return {"status": "passed" if verified else "failed",
            "code": "OK" if verified else issues[0]["code"],
            "message": "静态入口浏览器验证通过" if verified else issues[0]["detail"],
            "issues": issues, "browser_cases": verified,
            "modules": [row["module_id"] for m in scaffold["modules"]
                        for row in m.get("shared_tasks") or [m]]}


def _module_paths(scaffold: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for module in scaffold.get("modules") or []:
        if isinstance(module, dict) and isinstance(module.get("module_id"), str):
            path = module.get("import_path")
            if isinstance(path, str) and path:
                mapping[module["module_id"]] = path
    return mapping


def _package_of(entry_rel: str, root_package: str | None) -> str:
    if root_package:
        if "/" in root_package or "\\" in root_package:
            parts = [part for part in root_package.replace("\\", "/").split("/") if part]
            return parts[-1] if parts else ""
        return root_package.strip(".")
    parts = Path(entry_rel).with_suffix("").parts
    if parts and parts[0] in {"src", "lib"}:
        parts = parts[1:]
    return ".".join(parts[:-1])


def _aliases(tree: ast.AST, package: str, dynamic: list[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.asname:
                    aliases[item.asname] = item.name
                else:
                    top = item.name.split(".")[0]
                    aliases[top] = top
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".") if package else []
                keep = len(base) - node.level + 1
                prefix = ".".join(base[:keep]) if keep > 0 else ""
                source = node.module or ""
                module = ".".join(part for part in (prefix, source) if part)
            else:
                module = node.module or ""
            for item in node.names:
                if item.name == "*":
                    continue
                target = ".".join(part for part in (module, item.name) if part)
                aliases[item.asname or item.name] = target
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            path = _call_path(node.value.func, aliases)
            if path:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in aliases:
                        aliases[target.id] = path
        elif isinstance(node, ast.Call):
            func = node.func
            name = None
            if isinstance(func, ast.Name) and func.id in {"__import__", "import_module"}:
                name = func.id
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id == "importlib" and func.attr == "import_module":
                    name = "importlib.import_module"
            if name and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                dynamic.append(node.args[0].value)
    return aliases


def _call_path(node: ast.AST, aliases: dict[str, str]) -> str | None:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Call):
        base = _call_path(current.func, aliases)
        if base is None:
            return None
    elif isinstance(current, ast.Name):
        base = aliases.get(current.id, current.id)
    else:
        return None
    return ".".join([base, *reversed(parts)])


class _CallCollector(ast.NodeVisitor):
    def __init__(self, aliases: dict[str, str], *, skip_defs: bool) -> None:
        self.aliases = aliases
        self.skip_defs = skip_defs
        self.paths: list[str] = []
        self.disabled = 0

    def _visit_def(self, node: ast.AST) -> None:
        if self.skip_defs:
            return
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_def(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_def(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_def(node)

    def visit_If(self, node: ast.If) -> None:
        constant = isinstance(node.test, ast.Constant) and node.test.value is False
        if constant:
            self.disabled += 1
            for child in node.body:
                self.visit(child)
            self.disabled -= 1
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        constant = isinstance(node.test, ast.Constant) and node.test.value is False
        if constant:
            self.disabled += 1
            for child in node.body:
                self.visit(child)
            self.disabled -= 1
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if not self.disabled:
            path = _call_path(node.func, self.aliases)
            if path:
                self.paths.append(path)
                if path in {"http.server.HTTPServer", "http.server.ThreadingHTTPServer"}:
                    handler = (node.args[1] if len(node.args) > 1 else next(
                        (kw.value for kw in node.keywords if kw.arg == "RequestHandlerClass"), None))
                    if isinstance(handler, ast.Name):
                        self.paths.append(f"{handler.id}.do_*")
        self.generic_visit(node)


def _module_defs(tree: ast.Module) -> dict[str, ast.AST]:
    defs: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defs[f"{node.name}.{child.name}"] = child
                elif isinstance(child, ast.Assign) and isinstance(child.value, ast.Name):
                    for target in child.targets:
                        method = defs.get(f"{node.name}.{child.value.id}")
                        if isinstance(target, ast.Name) and method:
                            defs[f"{node.name}.{target.id}"] = method
    return defs


def _reachable_calls(tree: ast.Module, aliases: dict[str, str], entry: str = "") -> list[str]:
    """Only calls reachable from module level or entry functions count."""
    defs = _module_defs(tree)
    paths: list[str] = []
    pending: list[str] = [entry] if entry else []
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        collector = _CallCollector(aliases, skip_defs=True)
        collector.visit(statement)
        paths.extend(collector.paths)
        for path in collector.paths:
            if path in defs or path.endswith(".do_*"):
                pending.append(path)
            if f"{path}.__init__" in defs:
                pending.append(f"{path}.__init__")
            head = path.split(".", 1)[0]
            if head in defs:
                pending.append(head)
            if f"{head}.__init__" in defs:
                pending.append(f"{head}.__init__")
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name.endswith(".do_*"):
            pending.extend(key for key in defs if key.startswith(name[:-1]))
            continue
        if name in seen or name not in defs:
            continue
        seen.add(name)
        local_aliases = dict(aliases)
        if "." in name:
            owner = name.rsplit(".", 1)[0]
            local_aliases["self"] = owner
            local_aliases["cls"] = owner
        collector = _CallCollector(local_aliases, skip_defs=True)
        for statement in getattr(defs[name], "body", []):
            collector.visit(statement)
        paths.extend(collector.paths)
        for path in collector.paths:
            if (path in defs or path.endswith(".do_*")) and path not in seen:
                pending.append(path)
            if f"{path}.__init__" in defs and f"{path}.__init__" not in seen:
                pending.append(f"{path}.__init__")
            head = path.split(".", 1)[0]
            if head in defs and head not in seen:
                pending.append(head)
            if f"{head}.__init__" in defs and f"{head}.__init__" not in seen:
                pending.append(f"{head}.__init__")
    return paths


def _project_calls(root, scaffold, tree, aliases, dynamic):
    files = {}
    for module in scaffold.get("modules") or []:
        if not isinstance(module, dict):
            continue
        name = module.get("import_path")
        if not isinstance(name, str) or not all(p.isidentifier() for p in name.split(".")):
            continue
        rel = name.replace(".", "/") + ".py"
        declared = module.get("file_path")
        candidates = [declared] if declared else ["src/" + rel, rel]
        for candidate in candidates:
            source = (root / candidate).resolve()
            if source.is_relative_to(root.resolve()) and source.is_file():
                files[name] = source
                break

    imported = set(aliases.values())
    calls = set()
    queue = deque(_reachable_calls(tree, aliases))
    parsed = {}
    while queue:
        call = queue.popleft()
        if call in calls:
            continue
        calls.add(call)
        name, _, member = call.rpartition(".")
        if name not in files:
            continue
        if name not in parsed:
            try:
                child = ast.parse(files[name].read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, SyntaxError):
                continue
            bindings = _aliases(child, name.rpartition(".")[0], dynamic)
            imported.update(bindings.values())
            parsed[name] = child, bindings
        child, bindings = parsed[name]
        queue.extend(_reachable_calls(child, bindings, member))
    return imported, calls


def check(project_root: str | Path, scaffold: dict[str, Any],
          entry_rel: str) -> dict[str, Any]:
    root = Path(project_root)
    assembly = scaffold.get("assembly") or {}
    required_ids = [str(item) for item in assembly.get("must_import_modules") or []]
    paths = _module_paths(scaffold)
    entry = root / entry_rel
    issues: list[dict[str, str]] = []

    if not entry.is_file():
        return {"status": "failed", "code": "ENTRY_MISSING",
                "message": f"入口文件不存在：{entry_rel}", "issues": [],
                "modules": []}
    try:
        source = entry.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(entry))
    except (OSError, UnicodeDecodeError, SyntaxError) as error:
        return {"status": "failed", "code": "ENTRY_UNREADABLE",
                "message": f"入口不可解析：{error}", "issues": [], "modules": []}

    package = _package_of(entry_rel, scaffold.get("root_package"))
    dynamic: list[str] = []
    aliases = _aliases(tree, package, dynamic)
    imports, call_paths = _project_calls(root, scaffold, tree, aliases, dynamic)

    for module in scaffold.get("modules", []):
        if module.get("scope_kind") != "package":
            continue
        from symbol_resolver import resolve_export
        try:
            for export in module["exports"]:
                resolve_export(root, module, export["name"])
            if not any(module["import_path"] + "." + e["name"] in call_paths
                       for e in module["exports"]):
                raise ValueError("PUBLIC_API_NOT_CALLED")
        except (ValueError, OSError, SyntaxError) as exc:
            issues.append({"code": "INVALID_PACKAGE", "detail": str(exc)})
    module_rows = []
    for module_id in required_ids:
        imported_path = paths.get(module_id)
        if not imported_path:
            issues.append({"code": "MODULE_UNKNOWN", "module_id": module_id,
                           "detail": "骨架契约未给出 import_path"})
            module_rows.append({"module_id": module_id, "status": "failed"})
            continue
        imported = any(
            value == imported_path
            or value.startswith(imported_path + ".")
            or imported_path.startswith(value + ".")
            for value in imports
        )
        called = any(
            path == imported_path or path.startswith(imported_path + ".")
            for path in call_paths
        )
        if not imported:
            issues.append({"code": "MODULE_NOT_IMPORTED", "module_id": module_id,
                           "module": imported_path})
        if not called:
            issues.append({"code": "MODULE_NOT_CALLED", "module_id": module_id,
                           "module": imported_path})
        module_rows.append({
            "module_id": module_id, "module": imported_path,
            "imported": imported, "called": called,
            "status": "passed" if imported and called else "failed",
        })

    if dynamic:
        issues.append({"code": "DYNAMIC_IMPORT_UNSUPPORTED",
                       "detail": "入口使用动态导入，防套壳无法静态确认：" + "、".join(dynamic[:3])})

    status = "passed" if not issues and module_rows else "failed"
    return {
        "status": status,
        "code": "OK" if status == "passed" else "ANTI_SHELL_FAILED",
        "message": ("入口真实导入并调用上游模块" if status == "passed"
                    else "入口未真实调用上游模块：" + "、".join(
                        sorted({issue["code"] for issue in issues}))),
        "issues": issues,
        "modules": module_rows,
        "entry": entry_rel,
    }
