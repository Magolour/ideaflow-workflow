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


if __name__ == "__main__":
    unittest.main()
