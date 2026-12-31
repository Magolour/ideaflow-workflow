"""T-ACC anti-shell: entry must import and call required modules."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc import anti_shell


def make_scaffold(modules: list[str]) -> dict:
    return {
        "root_package": "src/calc",
        "modules": [{"module_id": "MOD-CORE", "import_path": "calc.core"}],
        "assembly": {"entry_file": "src/calc/cli.py",
                     "must_import_modules": modules},
    }


class AntiShellTest(unittest.TestCase):
    def write(self, root: Path, source: str) -> Path:
        entry = root / "src" / "calc" / "cli.py"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(source, encoding="utf-8")
        return entry.parent.parent.parent

    def test_http_handler_reaches_only_called_api_functions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.write(Path(folder), """from http.server import ThreadingHTTPServer
from calc import api
class Handler:
    def route(self):
        api.dispatch()
    do_GET = do_POST = route
with ThreadingHTTPServer(('localhost', 0), Handler) as server:
    server.serve_forever()
""")
            package = root / "src/calc"
            (package / "api.py").write_text("from . import core, orphan\n"
                "def dispatch(): core.run()\ndef unused(): orphan.run()\n")
            (package / "core.py").write_text("def run(): pass")
            scaffold = make_scaffold(["MOD-CORE"])
            scaffold["modules"].append({"module_id": "API", "import_path": "calc.api"})
            result = anti_shell.check(root, scaffold, "src/calc/cli.py")
            self.assertEqual(result["status"], "passed", result)
            scaffold["modules"].append({"module_id": "OTHER", "import_path": "calc.orphan"})
            scaffold["assembly"]["must_import_modules"].append("OTHER")
            result = anti_shell.check(root, scaffold, "src/calc/cli.py")
            self.assertEqual([(i["module_id"], i["code"]) for i in result["issues"]],
                             [("OTHER", "MODULE_NOT_CALLED")])

    def test_import_and_call_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder),
                                 "from calc.core import add\nprint(add(1, 2))\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("passed", result["status"])

    def test_import_only_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder),
                                 "from calc.core import add\nprint('hi')\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            codes = {issue["code"] for issue in result["issues"]}
            self.assertIn("MODULE_NOT_CALLED", codes)

    def test_alias_call_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder),
                                 "import calc.core as core\nprint(core.add(1, 2))\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("passed", result["status"])

    def test_relative_import_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder),
                                 "from .core import add\nprint(add(1, 2))\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("passed", result["status"])

    def test_dead_branch_call_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(
                Path(folder),
                "from calc.core import add\nif False:\n    print(add(1, 2))\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])

    def test_uncalled_function_does_not_count_as_call(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(
                Path(folder),
                """from calc.core import add

def unused():
    return add(1, 2)

print(999)
""")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            codes = {issue["code"] for issue in result["issues"]}
            self.assertIn("MODULE_NOT_CALLED", codes)

    def test_class_based_entry_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """from calc.core import add

class Application:
    def run(self):
        print(add(1, 2))

if __name__ == "__main__":
    Application().run()
""")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("passed", result["status"], result["issues"])

    def test_instance_assignment_then_call_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """from calc.core import add

class Application:
    def run(self):
        print(add(1, 2))

app = Application()
app.run()
""")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("passed", result["status"], result["issues"])

    def test_uncalled_class_method_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """from calc.core import add

class Application:
    def unused(self):
        return add(1, 2)

    def run(self):
        print(999)

if __name__ == "__main__":
    Application().run()
""")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            codes = {issue["code"] for issue in result["issues"]}
            self.assertIn("MODULE_NOT_CALLED", codes)

    def test_dispatch_table_with_getattr_counts_module_call(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """import calc.core as core
from calc import orphan

ROUTES = {("GET", "/run"): (core, "add")}

def dispatch(key):
    module, name = ROUTES.get(key, (None, ""))
    handler = getattr(module, name)
    return handler(1, 2)

print(dispatch(("GET", "/run")))
""")
            package = project / "src/calc"
            (package / "core.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            (package / "orphan.py").write_text("def unused(): return 0\n", encoding="utf-8")
            scaffold = make_scaffold(["MOD-CORE"])
            self.assertEqual("passed", anti_shell.check(
                project, scaffold, "src/calc/cli.py")["status"])
            scaffold["modules"].append(
                {"module_id": "OTHER", "import_path": "calc.orphan"})
            scaffold["assembly"]["must_import_modules"].append("OTHER")
            result = anti_shell.check(project, scaffold, "src/calc/cli.py")
            self.assertEqual([(i["module_id"], i["code"]) for i in result["issues"]],
                             [("OTHER", "MODULE_NOT_CALLED")])

    def test_unused_table_and_unrelated_getattr_do_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """import calc.core as core

ROUTES = {("GET", "/run"): (core, "add")}

class Box:
    value = 1

def helper(box):
    return getattr(box, "value")

print(helper(Box()))
""")
            (project / "src/calc/core.py").write_text("def add(a, b): return a + b\n",
                                                       encoding="utf-8")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            self.assertIn("MODULE_NOT_CALLED",
                          {issue["code"] for issue in result["issues"]})

    def test_fetched_handler_without_call_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """import calc.core as core

ROUTES = {("GET", "/run"): (core, "add")}

def dispatch(key):
    module, name = ROUTES.get(key, (None, ""))
    handler = getattr(module, name)
    return handler

print(dispatch(("GET", "/run")))
""")
            (project / "src/calc/core.py").write_text("def add(a, b): return a + b\n",
                                                       encoding="utf-8")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            self.assertIn("MODULE_NOT_CALLED",
                          {issue["code"] for issue in result["issues"]})

    def test_missing_export_is_reported_and_not_called(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """import calc.core as core

ROUTES = {("GET", "/run"): (core, "missing")}

def dispatch(key):
    module, name = ROUTES.get(key, (None, ""))
    handler = getattr(module, name)
    return handler(1, 2)

print(dispatch(("GET", "/run")))
""")
            (project / "src/calc/core.py").write_text("def add(a, b): return a + b\n",
                                                       encoding="utf-8")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            codes = {issue["code"] for issue in result["issues"]}
            self.assertEqual("failed", result["status"])
            self.assertIn("EXPORT_NOT_FOUND", codes)
            self.assertIn("MODULE_NOT_CALLED", codes)

    def test_unresolved_dispatch_needs_runtime_route_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(Path(folder), """import calc.core as core

ROUTES = {("GET", "/run"): (core, "add")}

def dispatch(key, name):
    module, _ = ROUTES.get(key, (None, ""))
    handler = getattr(module, name)
    return handler(1, 2)

print(dispatch(("GET", "/run"), "add"))
""")
            (project / "src/calc/core.py").write_text("def add(a, b): return a + b\n",
                                                       encoding="utf-8")
            scaffold = make_scaffold(["MOD-CORE"])
            pending = anti_shell.check(project, scaffold, "src/calc/cli.py")
            self.assertEqual("failed", pending["status"])
            self.assertIn("DISPATCH_UNVERIFIED",
                          {issue["code"] for issue in pending["issues"]})
            self.assertTrue(pending["pending_verification"])
            confirmed = anti_shell.check(
                project, scaffold, "src/calc/cli.py",
                runtime_evidence=[{"method": "GET", "path": "/run"}])
            self.assertEqual("passed", confirmed["status"], confirmed["issues"])

    def test_dynamic_import_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = self.write(
                Path(folder),
                "import importlib\nmod = importlib.import_module('calc.core')\nprint(mod)\n")
            result = anti_shell.check(project, make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            codes = {issue["code"] for issue in result["issues"]}
            self.assertIn("DYNAMIC_IMPORT_UNSUPPORTED", codes)

    def test_missing_entry_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = anti_shell.check(Path(folder), make_scaffold(["MOD-CORE"]),
                                      "src/calc/cli.py")
            self.assertEqual("failed", result["status"])
            self.assertEqual("ENTRY_MISSING", result["code"])

    def test_nested_route_table_local_handlers_pass_only_when_called_and_real(self) -> None:
        """嵌套路由字典（route -> {'handler': _fn}）经入口真实调用时通过；未调用、if False 或空壳处理器仍拒绝。"""
        with tempfile.TemporaryDirectory() as folder:
            # 1. Positive: entry -> dispatch -> ROUTES[path]['handler'] -> calc.core.add
            project = self.write(Path(folder) / "ok", """
from calc import core

def _h_add(x, y):
    return core.add(x, y)

ROUTES = {
    "/api/add": {"method": "POST", "handler": _h_add},
}

def handle_request(path, x, y):
    spec = ROUTES[path]
    handler = spec["handler"]
    return handler(x, y)

print(handle_request("/api/add", 1, 2))
""")
            (project / "src/calc/core.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            res_ok = anti_shell.check(project, make_scaffold(["MOD-CORE"]), "src/calc/cli.py")
            self.assertEqual("passed", res_ok["status"], res_ok["issues"])

            # 2. Negative: route table looked up / handler fetched, but never called
            project_uncalled = self.write(Path(folder) / "uncalled", """
from calc import core

def _h_add(x, y):
    return core.add(x, y)

ROUTES = {"/api/add": {"handler": _h_add}}

def handle_request(path):
    spec = ROUTES[path]
    handler = spec["handler"]
    return bool(handler)

print(handle_request("/api/add"))
""")
            res_uncalled = anti_shell.check(project_uncalled, make_scaffold(["MOD-CORE"]), "src/calc/cli.py")
            self.assertEqual("failed", res_uncalled["status"])
            self.assertIn("MODULE_NOT_CALLED", {i["code"] for i in res_uncalled["issues"]})

            # 3. Negative: route table called, but handler is a stub that never calls calc.core
            project_stub = self.write(Path(folder) / "stub", """
from calc import core

def _h_add(x, y):
    return x + y

ROUTES = {"/api/add": {"handler": _h_add}}

def handle_request(path, x, y):
    return ROUTES[path]["handler"](x, y)

print(handle_request("/api/add", 1, 2))
""")
            res_stub = anti_shell.check(project_stub, make_scaffold(["MOD-CORE"]), "src/calc/cli.py")
            self.assertEqual("failed", res_stub["status"])
            self.assertIn("MODULE_NOT_CALLED", {i["code"] for i in res_stub["issues"]})

            # 4. Negative: route table only called inside `if False:`
            project_dead = self.write(Path(folder) / "dead", """
from calc import core

def _h_add(x, y):
    return core.add(x, y)

ROUTES = {"/api/add": {"handler": _h_add}}

if False:
    spec = ROUTES["/api/add"]
    spec["handler"](1, 2)
""")
            res_dead = anti_shell.check(project_dead, make_scaffold(["MOD-CORE"]), "src/calc/cli.py")
            self.assertEqual("failed", res_dead["status"])
            self.assertIn("MODULE_NOT_CALLED", {i["code"] for i in res_dead["issues"]})

    def test_single_file_entry_modules_pass_when_defined_and_fail_when_empty(self) -> None:
        scaffold = {
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "app.py", "import_path": "app"},
                {"module_id": "MOD-M-03", "file_path": "app.py", "import_path": "app"},
            ],
            "assembly": {"entry_file": "app.py", "must_import_modules": ["MOD-M-01", "MOD-M-03"]},
        }
        with tempfile.TemporaryDirectory() as folder:
            ok_dir = Path(folder) / "ok"
            ok_dir.mkdir()
            (ok_dir / "app.py").write_text(
                "class ScoreStore:\n    pass\n\ndef handle_request():\n    return 200\n",
                encoding="utf-8",
            )
            res_ok = anti_shell.check(ok_dir, scaffold, "app.py")
            self.assertEqual("passed", res_ok["status"], res_ok)
            self.assertEqual(len(res_ok["modules"]), 2)
            self.assertTrue(all(row["status"] == "passed" for row in res_ok["modules"]))

            empty_dir = Path(folder) / "empty"
            empty_dir.mkdir()
            (empty_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
            res_empty = anti_shell.check(empty_dir, scaffold, "app.py")
            self.assertEqual("failed", res_empty["status"])
            self.assertIn("ENTRY_EMPTY_SHELL", {i["code"] for i in res_empty["issues"]})


if __name__ == "__main__":
    unittest.main()
