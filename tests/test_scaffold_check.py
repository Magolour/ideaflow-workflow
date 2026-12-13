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


if __name__ == "__main__":
    unittest.main()
