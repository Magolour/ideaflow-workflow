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


def _aliases(tree: ast.AST, package: str, dynamic: list[str], *, source_label: str = "") -> dict[str, str]:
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
                target_mod = node.args[0].value
                dynamic.append(f"{source_label} -> {target_mod}" if source_label else target_mod)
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


def _static_module_name(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return _call_path(node, aliases)
    return None


def _route_key(node: ast.AST | None) -> tuple[str, ...] | None:
    if node is None:
        return None
    if isinstance(node, ast.Tuple):
        values: list[str] = []
        for element in node.elts:
            if not isinstance(element, ast.Constant):
                return None
            values.append(str(element.value))
        if not values:
            return None
        if len(values) == 2:
            values[0] = values[0].upper()
        return tuple(values)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    return None


def _dispatch_tables(tree: ast.Module, aliases: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """模块级路由表：以 (模块对象, '导出名') 登记的条目及可选路由键。"""
    tables: dict[str, list[dict[str, Any]]] = {}

    def pair(node: ast.AST) -> tuple[str, str, bool] | None:
        if isinstance(node, ast.Attribute):
            full = _call_path(node, aliases)
            if full and "." in full:
                mod, _, exp = full.rpartition(".")
                if mod and exp:
                    return mod, exp, True
            return None
        if not isinstance(node, (ast.Tuple, ast.List)) or not node.elts:
            return None
        if len(node.elts) >= 2:
            module = _static_module_name(node.elts[0], aliases)
            export = node.elts[1]
            if module and isinstance(export, ast.Constant) and isinstance(export.value, str):
                return module, export.value, False
        for elt in node.elts:
            if isinstance(elt, ast.Attribute):
                full = _call_path(elt, aliases)
                if full and "." in full:
                    mod, _, exp = full.rpartition(".")
                    if mod and exp:
                        return mod, exp, True
        return None

    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        entries: list[dict[str, Any]] = []
        if isinstance(value, ast.Dict):
            for key, item in zip(value.keys, value.values):
                found = pair(item)
                if found:
                    entries.append({"module": found[0], "export": found[1],
                                    "route": _route_key(key), "direct": found[2]})
        elif isinstance(value, (ast.Tuple, ast.List)):
            for item in value.elts:
                found = pair(item)
                if found:
                    entries.append({"module": found[0], "export": found[1],
                                    "route": None, "direct": found[2]})
        if not entries:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                tables[target.id] = entries
    return tables


def _local_dispatch_tables(tree: ast.Module, defs: dict[str, ast.AST]) -> dict[str, set[str]]:
    """模块级本地路由表：登记本模块内函数名（含单层嵌套配置字典中的 handler）。"""
    tables: dict[str, set[str]] = {}

    def collect_names(node: ast.AST | None, depth: int = 0) -> set[str]:
        if node is None or depth > 2:
            return set()
        if isinstance(node, ast.Name) and node.id in defs:
            return {node.id}
        if isinstance(node, ast.Dict):
            found: set[str] = set()
            for item in node.values:
                found.update(collect_names(item, depth + 1))
            return found
        if isinstance(node, (ast.Tuple, ast.List)):
            found = set()
            for item in node.elts:
                found.update(collect_names(item, depth + 1))
            return found
        return set()

    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if not isinstance(value, (ast.Dict, ast.Tuple, ast.List)):
            continue
        names = collect_names(value, 0)
        if not names:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                tables[target.id] = set(names)
    return tables


def _module_exports(tree: ast.Module) -> set[str]:
    exports: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            exports.add(node.name)
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        exports.add(f"{node.name}.{child.name}")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    exports.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            exports.add(node.target.id)
    return exports


def _normalize_runtime_evidence(runtime_evidence):
    calls: set[str] = set()
    routes: set[tuple[str, ...]] = set()
    if not runtime_evidence:
        return calls, routes
    items = (runtime_evidence if isinstance(runtime_evidence, (list, tuple, set, frozenset))
             else [runtime_evidence])
    for item in items:
        if isinstance(item, str):
            if item.startswith("/"):
                routes.add(("/", ) if item == "/" else (item,))
            elif "." in item:
                calls.add(item)
        elif isinstance(item, dict):
            module, export = item.get("module"), item.get("export")
            if isinstance(module, str) and isinstance(export, str):
                calls.add(f"{module}.{export}")
            route = item.get("route")
            if isinstance(route, (tuple, list)) and route:
                routes.add(_route_key(ast.Constant(value=str(route[0]))) if len(route) == 1
                           else tuple(str(part).upper() if index == 0 and len(route) == 2
                                      else str(part) for index, part in enumerate(route)))
            method, path = item.get("method"), item.get("path")
            if isinstance(path, str) and path:
                routes.add((str(method or "GET").upper(), path))
        elif isinstance(item, (tuple, list)) and item:
            if len(item) == 2:
                routes.add((str(item[0]).upper(), str(item[1])))
            elif len(item) == 1:
                routes.add((str(item[0]),))
    return calls, routes


def _passthrough_guards(defs: dict[str, ast.AST]) -> set[str]:
    """Identify local guard helpers like `def _require_module(mod, ...): ...; return mod`."""
    guards: set[str] = set()
    for name, node in defs.items():
        if "." in name or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = getattr(node.args, "posonlyargs", []) + getattr(node.args, "args", [])
        if not args:
            continue
        first_arg = args[0].arg
        returns = [n for n in ast.walk(node) if isinstance(n, ast.Return)]
        if returns and all(isinstance(r.value, ast.Name) and r.value.id == first_arg for r in returns):
            guards.add(name)
    return guards


class _CallCollector(ast.NodeVisitor):
    def __init__(self, aliases: dict[str, str], *, skip_defs: bool,
                 tables: dict[str, list[dict[str, Any]]] | None = None,
                 local_tables: dict[str, set[str]] | None = None,
                 passthrough_guards: set[str] | None = None,
                 server_classes: set[str] | None = None) -> None:
        self.aliases = aliases
        self.skip_defs = skip_defs
        self.tables = tables or {}
        self.local_tables = local_tables or {}
        self.passthrough_guards = passthrough_guards or set()
        self.server_classes = set(server_classes or {"http.server.HTTPServer", "http.server.ThreadingHTTPServer"})
        self.server_vars: set[str] = set()
        self.paths: list[str] = []
        self.disabled = 0
        self.table_vars: dict[str, str] = {}
        self.handler_vars: dict[str, str] = {}
        self.lookup_tables: set[str] = set()
        self.called_tables: set[str] = set()
        self.fetched_tables: set[str] = set()
        self.unresolved_tables: set[str] = set()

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

    def _lookup_table(self, node: ast.AST) -> str | None:
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.attr in {"get", "pop", "setdefault"}
                and (node.func.value.id in self.tables or node.func.value.id in self.local_tables)):
            return node.func.value.id
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and (node.value.id in self.tables or node.value.id in self.local_tables)):
            return node.value.id
        return None

    def _lookup_table_field(self, node: ast.AST) -> str | None:
        """Recognize nested field extraction from a looked-up route entry (e.g. spec['handler'])."""
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            return self.table_vars.get(node.value.id)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.attr in {"get", "pop"}):
            return self.table_vars.get(node.func.value.id)
        return None

    def _find_getattr(self, node: ast.AST) -> tuple[str | None, str | None]:
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name) and isinstance(node.args[1], ast.Name)):
            module_table = self.table_vars.get(node.args[0].id)
            name_table = self.table_vars.get(node.args[1].id)
            if module_table and module_table == name_table:
                return "resolved", module_table
            if module_table or name_table:
                self.unresolved_tables.update(
                    table for table in (module_table, name_table) if table)
                return "unresolved", None
            return None, None
        status = None
        table = None
        for child in ast.iter_child_nodes(node):
            child_status, child_table = self._find_getattr(child)
            if child_status == "resolved":
                return child_status, child_table
            if child_status == "unresolved":
                status = child_status
        return status, table

    def _set_table_vars(self, target: ast.AST, table: str) -> None:
        if isinstance(target, ast.Name):
            self.table_vars[target.id] = table
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._set_table_vars(item, table)

    def _set_handler_vars(self, target: ast.AST, table: str) -> None:
        if isinstance(target, ast.Name):
            self.handler_vars[target.id] = table
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._set_handler_vars(item, table)

    def _is_server_expr(self, node: ast.AST) -> bool:
        path = _call_path(node, self.aliases)
        if path and path in self.server_classes:
            return True
        if isinstance(node, ast.Name) and node.id in self.server_vars:
            return True
        if isinstance(node, ast.IfExp):
            return self._is_server_expr(node.body) or self._is_server_expr(node.orelse)
        return False

    def _bind(self, target: ast.AST, value: ast.AST) -> None:
        if (isinstance(target, ast.Name) and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id in self.passthrough_guards and value.args):
            mod_name = _static_module_name(value.args[0], self.aliases)
            if mod_name:
                self.aliases[target.id] = mod_name
        if isinstance(target, ast.Name) and self._is_server_expr(value):
            self.server_vars.add(target.id)
        table = self._lookup_table(value)
        if table:
            self.lookup_tables.add(table)
            self._set_table_vars(target, table)
            return
        if isinstance(value, ast.Name) and value.id in self.table_vars:
            table = self.table_vars[value.id]
            self.lookup_tables.add(table)
            self._set_table_vars(target, table)
            return
        field_table = self._lookup_table_field(value)
        if field_table:
            self.fetched_tables.add(field_table)
            self._set_handler_vars(target, field_table)
            return
        status, table = self._find_getattr(value)
        if status == "resolved" and table:
            self.fetched_tables.add(table)
            self._set_handler_vars(target, table)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self.disabled:
            return
        self.visit(node.value)
        for target in node.targets:
            self._bind(target, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self.disabled or node.value is None:
            return
        self.visit(node.value)
        self._bind(node.target, node.value)

    def visit_Call(self, node: ast.Call) -> None:
        if not self.disabled:
            if (isinstance(node.func, ast.Name) and node.func.id == "getattr"
                    and len(node.args) >= 2):
                status, table = self._find_getattr(node)
                if status == "resolved" and table:
                    self.fetched_tables.add(table)
            if isinstance(node.func, ast.Name) and node.func.id in self.handler_vars:
                self.called_tables.add(self.handler_vars[node.func.id])
            elif isinstance(node.func, ast.Name) and node.func.id in self.table_vars:
                table = self.table_vars[node.func.id]
                if (any(entry.get("direct") for entry in self.tables.get(table, []))
                        or table in self.local_tables):
                    self.called_tables.add(table)
            elif self._lookup_table(node.func):
                table = self._lookup_table(node.func)
                if table and (any(entry.get("direct") for entry in self.tables.get(table, []))
                              or table in self.local_tables):
                    self.called_tables.add(table)
            elif self._lookup_table_field(node.func):
                table = self._lookup_table_field(node.func)
                if table and (any(entry.get("direct") for entry in self.tables.get(table, []))
                              or table in self.local_tables):
                    self.called_tables.add(table)
            elif isinstance(node.func, ast.Call):
                status, table = self._find_getattr(node.func)
                if status == "resolved" and table:
                    self.called_tables.add(table)
            path = _call_path(node.func, self.aliases)
            if path:
                self.paths.append(path)
                if path in self.server_classes or (
                        isinstance(node.func, ast.Name) and node.func.id in self.server_vars):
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


def _server_classes(tree: ast.Module, aliases: dict[str, str]) -> set[str]:
    classes = {"http.server.HTTPServer", "http.server.ThreadingHTTPServer"}
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name in classes:
                continue
            for base in node.bases:
                base_path = _call_path(base, aliases)
                if base_path in classes:
                    classes.add(node.name)
                    changed = True
                    break
    return classes


def _reachable_calls(tree: ast.Module, aliases: dict[str, str],
                     entry: str = "") -> tuple[list[str], dict[str, Any]]:
    """Only calls reachable from module level or entry functions count."""
    defs = _module_defs(tree)
    tables = _dispatch_tables(tree, aliases)
    local_tables = _local_dispatch_tables(tree, defs)
    guards = _passthrough_guards(defs)
    servers = _server_classes(tree, aliases)
    merged = {"called": set(), "fetched": set(), "lookup": set(), "unresolved": set()}

    def merge(collector: _CallCollector) -> None:
        merged["called"].update(collector.called_tables)
        merged["fetched"].update(collector.fetched_tables)
        merged["lookup"].update(collector.lookup_tables)
        merged["unresolved"].update(collector.unresolved_tables)

    paths: list[str] = []
    pending: list[str] = [entry] if entry else []
    module_collector = _CallCollector(
        dict(aliases), skip_defs=True, tables=tables, local_tables=local_tables,
        passthrough_guards=guards, server_classes=servers)
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        module_collector.visit(statement)
    merge(module_collector)
    for tbl in module_collector.called_tables:
        for fn_name in sorted(local_tables.get(tbl, ())):
            if fn_name in defs:
                pending.append(fn_name)
    module_paths = list(module_collector.paths)
    paths.extend(module_paths)
    for path in module_paths:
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
        collector = _CallCollector(
            local_aliases, skip_defs=True, tables=tables, local_tables=local_tables,
            passthrough_guards=guards, server_classes=servers)
        for statement in getattr(defs[name], "body", []):
            collector.visit(statement)
        merge(collector)
        for tbl in collector.called_tables:
            for fn_name in sorted(local_tables.get(tbl, ())):
                if fn_name in defs and fn_name not in seen:
                    pending.append(fn_name)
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
    return paths, {"tables": tables, **merged}


def _project_calls(root, scaffold, tree, aliases, dynamic, runtime_evidence=None):
    files: dict[str, Path] = {}
    module_ids: dict[str, str] = {}
    for module in scaffold.get("modules") or []:
        if not isinstance(module, dict):
            continue
        name = module.get("import_path")
        if not isinstance(name, str) or not all(p.isidentifier() for p in name.split(".")):
            continue
        if isinstance(module.get("module_id"), str):
            module_ids[name] = module["module_id"]
        rel = name.replace(".", "/") + ".py"
        declared = module.get("file_path")
        candidates = [declared] if declared else ["src/" + rel, rel]
        for candidate in candidates:
            source = (root / candidate).resolve()
            if source.is_relative_to(root.resolve()) and source.is_file():
                files[name] = source
                break

    runtime_calls, runtime_routes = _normalize_runtime_evidence(runtime_evidence)
    imported = set(aliases.values())
    calls: set[str] = set()
    parsed: dict[str, tuple[ast.Module, dict[str, str]]] = {}
    extra_issues: list[dict[str, Any]] = []
    seen_issues: set[tuple[Any, ...]] = set()
    pending_entries: dict[tuple[Any, ...], dict[str, Any]] = {}

    def add_issue(code: str, module: str, export: str | None, route, detail: str) -> None:
        key = (code, module, export, route)
        if key in seen_issues:
            return
        seen_issues.add(key)
        row: dict[str, Any] = {"code": code, "module_id": module_ids.get(module, module),
                               "module": module, "detail": detail}
        if export:
            row["export"] = export
        if route is not None:
            row["route"] = list(route)
        extra_issues.append(row)

    def ensure_parsed(module: str):
        if module in parsed:
            return parsed[module]
        if module not in files:
            return None
        try:
            child = ast.parse(files[module].read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, SyntaxError):
            return None
        rel_label = files[module].relative_to(root.resolve()).as_posix() if files[module].is_relative_to(root.resolve()) else module
        bindings = _aliases(child, module.rpartition(".")[0], dynamic, source_label=rel_label)
        imported.update(bindings.values())
        parsed[module] = child, bindings
        return parsed[module]

    queue: deque[str] = deque()
    accepted: set[str] = set()

    def accept(entry: dict[str, Any]) -> None:
        module, export = entry["module"], entry["export"]
        target = ensure_parsed(module)
        if target is None:
            return
        if export not in _module_exports(target[0]):
            add_issue("EXPORT_NOT_FOUND", module, export, entry.get("route"),
                      f"路由表登记的导出不存在：{module}.{export}")
            return
        path = f"{module}.{export}"
        if path in calls or path in accepted:
            return
        accepted.add(path)
        queue.append(path)

    def handle_dynamic(info: dict[str, Any]) -> None:
        tables = info.get("tables") or {}
        called = set(info.get("called") or ())
        fetched = set(info.get("fetched") or ())
        lookup = set(info.get("lookup") or ())
        unresolved = set(info.get("unresolved") or ())
        for table_name in sorted(called):
            for entry in tables.get(table_name, []):
                accept(entry)
        fetched_only = fetched - called
        pending = (lookup | unresolved) - called - fetched_only
        for table_name in sorted(pending):
            for entry in tables.get(table_name, []):
                key = (entry["module"], entry["export"], entry.get("route"))
                pending_entries.setdefault(key, entry)

    def drain() -> None:
        while queue:
            call = queue.popleft()
            if call in calls:
                continue
            calls.add(call)
            name, _, member = call.rpartition(".")
            if name not in files:
                continue
            target = ensure_parsed(name)
            if target is None:
                continue
            child, bindings = target
            child_paths, child_info = _reachable_calls(child, bindings, member)
            queue.extend(child_paths)
            handle_dynamic(child_info)

    paths, info = _reachable_calls(tree, aliases)
    queue.extend(paths)
    handle_dynamic(info)
    drain()

    pending_unverified: list[dict[str, Any]] = []
    for entry in pending_entries.values():
        confirmed = (f"{entry['module']}.{entry['export']}" in runtime_calls
                     or (entry.get("route") is not None
                         and tuple(entry["route"]) in runtime_routes))
        if confirmed:
            accept(entry)
        else:
            pending_unverified.append(entry)
            add_issue("DISPATCH_UNVERIFIED", entry["module"], entry["export"],
                      entry.get("route"),
                      "无法静态确认动态分发且缺少真实路由运行证据："
                      f"{entry['module']}.{entry['export']}")
    drain()
    return imported, calls, extra_issues, pending_unverified


def check(project_root: str | Path, scaffold: dict[str, Any],
          entry_rel: str, *, runtime_evidence=None) -> dict[str, Any]:
    root = Path(project_root)
    assembly = scaffold.get("assembly") or {}
    required_ids = [str(item) for item in assembly.get("must_import_modules") or []]
    paths = _module_paths(scaffold)
    entry = root / entry_rel
    issues: list[dict[str, str]] = []

    if not entry.is_file():
        return {"status": "failed", "code": "ENTRY_MISSING",
                "message": f"入口文件不存在：{entry_rel}",
                "issues": [{"code": "ENTRY_MISSING", "detail": f"入口文件不存在：{entry_rel}"}],
                "modules": [], "pending_verification": []}
    try:
        source = entry.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(entry))
    except (OSError, UnicodeDecodeError, SyntaxError) as error:
        return {"status": "failed", "code": "ENTRY_UNREADABLE",
                "message": f"入口不可解析：{error}",
                "issues": [{"code": "ENTRY_UNREADABLE", "detail": f"入口不可解析：{error}"}],
                "modules": [], "pending_verification": []}

    package = _package_of(entry_rel, scaffold.get("root_package"))
    dynamic: list[str] = []
    aliases = _aliases(tree, package, dynamic)
    imports, call_paths, extra_issues, pending_unverified = _project_calls(
        root, scaffold, tree, aliases, dynamic, runtime_evidence=runtime_evidence)
    issues.extend(extra_issues)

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
    entry_norm = Path(str(entry_rel)).as_posix()
    file_by_id = {
        str(m.get("module_id") or ""): Path(str(m.get("file_path") or "")).as_posix()
        for m in scaffold.get("modules", []) if isinstance(m, dict)
    }
    module_rows = []
    for module_id in required_ids:
        if file_by_id.get(module_id) == entry_norm:
            has_defs = any(
                isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                for n in tree.body
            )
            if not has_defs:
                issues.append({
                    "code": "ENTRY_EMPTY_SHELL",
                    "module_id": module_id,
                    "detail": f"入口文件 {entry_rel} 缺少模块 {module_id} 的实际函数或类定义",
                })
            module_rows.append({
                "module_id": module_id, "module": paths.get(module_id) or entry_rel,
                "imported": True, "called": has_defs,
                "status": "passed" if has_defs else "failed",
            })
            continue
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

    if not module_rows and not issues:
        issues.append({"code": "NO_REQUIRED_MODULES",
                       "detail": "骨架未声明任何必须检查的上游模块"})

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
        "pending_verification": pending_unverified,
    }
