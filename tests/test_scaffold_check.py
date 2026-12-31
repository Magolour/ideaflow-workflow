import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

# 用模块前缀调用，避免 pytest 把 test_ 前缀的辅助函数当成用例收集
import scaffold_check  # noqa: E402


class ScaffoldCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        path = self.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def contract(self, payload):
        (self.out / "scaffold_contract.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_missing_contract_is_skipped(self):
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "missing")

    def test_entry_must_really_import_modules(self):
        self.contract({
            "modules": [{"id": "M-01", "file": "parser.py"}],
            "assembly": {"entrypoint": "arith.py", "must_import_modules": ["parser"]},
        })
        self.write("parser.py", "def parse(expr):\n    return expr\n")
        self.write("arith.py", "def main():\n    return 1\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("未真实引用" in issue for issue in report["issues"]))

    def test_importing_entry_passes(self):
        self.contract({
            "modules": [{"id": "M-01", "file": "parser.py"}],
            "assembly": {"entrypoint": "arith.py", "must_import_modules": ["parser"]},
        })
        self.write("parser.py", "def parse(expr):\n    return expr\n")
        self.write("arith.py", "import parser\n\ndef main(expr):\n    return parser.parse(expr)\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["modules"], 1)

    def test_entry_reaches_store_through_api(self):
        self.contract({
            "modules": [
                {"id": "M-01", "file_path": "store.py"},
                {"id": "M-02", "file_path": "api.py", "allowed_imports": ["M-01"]},
            ],
            "assembly": {"entry_file": "main.py", "must_import_modules": ["M-01", "M-02"]},
        })
        self.write("main.py", "import api\n")
        self.write("api.py", "import store\n")
        self.write("store.py", "records = {}\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "passed", report["issues"])

    def test_package_import_leaves_orphan_unreachable(self):
        self.contract({
            "modules": [
                {"id": "M-01", "file_path": "app/api.py", "import_path": "app.api"},
                {"id": "M-02", "file_path": "app/orphan.py", "import_path": "app.orphan"},
            ],
            "assembly": {"entry_file": "main.py", "must_import_modules": ["M-01", "M-02"]},
        })
        self.write("main.py", "from app import api\n")
        self.write("app/api.py", "records = {}\n")
        self.write("app/orphan.py", "import app.orphan\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["issues"], ["入口 main.py 未真实引用模块：M-02"])

    def test_syntax_error_in_module_is_reported(self):
        self.contract({"modules": [{"id": "M-01", "file": "parser.py"}]})
        self.write("parser.py", "def broken(:\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("语法错误" in issue for issue in report["issues"]))

    def test_allowed_sibling_import_passes(self):
        self.contract({
            "modules": [{"id": "M-01", "file": "parser.py"},
                        {"id": "M-02", "file": "formatter.py"}],
            "allowed_imports": {"M-02": ["parser"]},
        })
        self.write("parser.py", "def parse(expr):\n    return expr\n")
        self.write("formatter.py", "import parser\n\ndef fmt(expr):\n    return parser.parse(expr)\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "passed")

    def test_sibling_import_outside_allowlist_is_rejected(self):
        self.contract({
            "modules": [{"id": "M-01", "file": "parser.py"},
                        {"id": "M-02", "file": "formatter.py"}],
            "allowed_imports": {"M-02": []},
        })
        self.write("parser.py", "def parse(expr):\n    return expr\n")
        self.write("formatter.py", "import parser\n\ndef fmt(expr):\n    return parser.parse(expr)\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("未授权的兄弟模块" in issue for issue in report["issues"]))

    def test_new_contract_fields_are_checked(self):
        self.contract({
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "src/app/tokenizer.py",
                 "import_path": "app.tokenizer", "allowed_imports": []},
                {"module_id": "MOD-M-02", "file_path": "src/app/stats.py",
                 "import_path": "app.stats", "allowed_imports": ["MOD-M-01"]},
            ],
            "directories": ["src/app", "tests"],
            "assembly": {
                "entry_file": "main.py",
                "must_import_modules": ["MOD-M-01", "MOD-M-02"],
            },
        })
        self.write("src/app/__init__.py", "")
        self.write("src/app/tokenizer.py", "def split(text):\n    return text.split()\n")
        self.write("src/app/stats.py", "from app.tokenizer import split\n\ndef stats(text):\n    return len(split(text))\n")
        self.write("main.py", "from app.tokenizer import split\nfrom app.stats import stats\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "passed", report["issues"])
        self.assertEqual(report["modules"], 2)
        self.assertEqual(report["entrypoint"], "main.py")

    def test_static_web_contract_is_not_parsed_as_python(self):
        self.contract({
            "app_type": "web",
            "modules": [{
                "module_id": "MOD-M-01", "file_path": "index.html",
                "language": "html", "import_path": "index.html",
            }],
            "directories": ["tests"],
            "assembly": {
                "entry_file": "index.html",
                "must_import_modules": ["MOD-M-01"],
            },
        })
        self.write("index.html", "<!doctype html><html><body><button id='inc'>加一</button></body></html>")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "passed", report["issues"])
        self.assertEqual(report["modules"], 1)
        self.assertEqual(report["entrypoint"], "index.html")

    def test_unexpected_file_is_reported(self):
        self.contract({
            "modules": [{"module_id": "MOD-M-01", "file_path": "src/app/a.py"}],
            "directories": ["src/app"],
            "assembly": {"entry_file": "main.py", "must_import_modules": ["MOD-M-01"]},
        })
        self.write("src/app/a.py", "def a():\n    return 1\n")
        self.write("src/app/__init__.py", "")
        self.write("main.py", "from app.a import a\n")
        self.write("old_stale.py", "print('stale')\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("old_stale.py" in issue for issue in report["issues"]))

    def test_declared_modules_but_zero_checked_fails(self):
        self.contract({
            "modules": [{"module_id": "MOD-M-01"}, {"module_id": "MOD-M-02"}],
            "assembly": {"entry_file": "main.py", "must_import_modules": ["MOD-M-01"]},
        })
        self.write("main.py", "print('ok')\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["modules"], 0)
        self.assertTrue(any("0 个模块" in issue for issue in report["issues"]))

    def test_test_files_change_is_detected(self):
        contract = {"modules": [{"id": "M-01", "file": "parser.py",
                                 "test_file": "tests/test_parser.py"}]}
        self.contract(contract)
        self.write("tests/test_parser.py", "def test_a():\n    assert True\n")
        baseline = scaffold_check.test_fingerprint(self.out, contract)
        self.assertEqual(scaffold_check.test_mutations(self.out, baseline), [])
        self.write("tests/test_parser.py", "def test_a():\n    assert 1 == 1\n")
        self.assertEqual(scaffold_check.test_mutations(self.out, baseline),
                         ["tests/test_parser.py"])

    def test_zero_declared_modules_is_rejected(self):
        self.contract({"modules": [], "assembly": {"entry_file": "main.py"}})
        self.write("main.py", "print('ok')\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("declared_modules=0" in issue for issue in report["issues"]))

    def test_language_mismatch_and_zero_test_cases_are_rejected(self):
        self.contract({
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "src/app/a.py",
                 "language": "html", "test_file": "tests/test_a.py"},
            ],
            "assembly": {"entry_file": "main.py", "must_import_modules": ["MOD-M-01"]},
        })
        self.write("src/app/a.py", "def a():\n    return 1\n")
        self.write("tests/test_a.py", "import unittest\n\nclass EmptyTest(unittest.TestCase):\n    pass\n")
        self.write("tests/t_acc_cases.json", json.dumps({"cases": []}))
        self.write("main.py", "from app.a import a\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checked_modules"], 0)
        self.assertTrue(any("语言声明" in issue for issue in report["issues"]))
        self.assertTrue(any("用例数为 0" in issue for issue in report["issues"]))

    def test_html_entry_must_reference_non_entry_web_assets(self):
        self.contract({
            "app_type": "web",
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "index.html", "language": "html"},
                {"module_id": "MOD-M-02", "file_path": "app.js", "language": "javascript"},
            ],
            "assembly": {"entry_file": "index.html", "must_import_modules": ["MOD-M-01", "MOD-M-02"]},
        })
        self.write("index.html", "<!doctype html><html><body><div>hi</div></body></html>")
        self.write("app.js", "console.log('hi');\n")
        report = scaffold_check.check_scaffold(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any("app.js" in issue for issue in report["issues"]))

    def test_shared_file_path_allowed_only_when_frozen_in_spec(self):
        self.contract({
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "app.py", "language": "python", "import_path": "app"},
                {"module_id": "MOD-M-02", "file_path": "app.py", "language": "python", "import_path": "app"},
            ],
            "assembly": {"entry_file": "app.py", "must_import_modules": ["MOD-M-01", "MOD-M-02"]},
        })
        self.write("app.py", "def handle():\n    return 200\n")
        # Without spec.json declaring shared write_paths, duplicate file_path is still rejected
        failed = scaffold_check.check_scaffold(self.out)
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(any("重复的模块文件路径" in issue for issue in failed["issues"]))
        # When frozen spec.json explicitly assigns both modules to app.py, scaffold_check passes
        self.write("spec.json", json.dumps({
            "spec_id": "SPEC-SHARED",
            "modules": [
                {"id": "M-01", "write_paths": ["app.py"]},
                {"id": "M-02", "write_paths": ["app.py"]},
            ],
        }))
        passed = scaffold_check.check_scaffold(self.out)
        self.assertEqual(passed["status"], "passed", passed["issues"])


if __name__ == "__main__":
    unittest.main()
