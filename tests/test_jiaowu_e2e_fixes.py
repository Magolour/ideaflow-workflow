"""Regression tests for engine fixes discovered during live web_service E2E testing."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ORCH_PY = ROOT / "modules" / "orchestrator" / "python"
REQ_PY = ROOT / "modules" / "requirements"
TACC_PY = ROOT / "scripts" / "tacc"
for _p in (ORCH_PY, REQ_PY, TACC_PY):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import anti_shell  # noqa: E402
import codegen  # noqa: E402
import delivery_files  # noqa: E402
import project_review  # noqa: E402
import scaffold_check  # noqa: E402
from ideaflow import baseline  # noqa: E402


class JiaowuE2EFixesTest(unittest.TestCase):
    def test_codegen_normalized_annotation_aliases(self):
        self.assertEqual(codegen._normalized_annotation("string"), "str")
        self.assertEqual(codegen._normalized_annotation("enum"), "str")
        self.assertEqual(codegen._normalized_annotation("int | null"), "int | None")
        self.assertEqual(codegen._normalized_annotation("Optional[string]"), "str | None")
        self.assertEqual(codegen._normalized_annotation("List[boolean]"), "list[bool]")

    def test_baseline_rel_entry_rejects_urls(self):
        self.assertEqual(baseline._rel_entry("app.py", "entry"), "app.py")
        with self.assertRaises(baseline.ContractError):
            baseline._rel_entry("http://127.0.0.1:8000/", "entry")
        with self.assertRaises(baseline.ContractError):
            baseline._rel_entry("https://example.com/app", "entry")

    def test_anti_shell_handles_bom_server_subclass_and_direct_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "biz.py").write_text("def query():\n    return {}\n", encoding="utf-8")
            app_src = (
                "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
                "import biz\n"
                "ROUTES = {'q': (biz.query, False)}\n"
                "def dispatch(name):\n"
                "    fn, _ = ROUTES[name]\n"
                "    return fn()\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        dispatch('q')\n"
                "class LocalServer(ThreadingHTTPServer):\n"
                "    pass\n"
                "class LocalIPv6Server(LocalServer):\n"
                "    pass\n"
                "def main(v6=False):\n"
                "    server_type = LocalIPv6Server if v6 else LocalServer\n"
                "    srv = server_type(('127.0.0.1', 8000), Handler)\n"
                "    srv.serve_forever()\n"
                "if __name__ == '__main__':\n"
                "    main()\n"
            )
            # Write with UTF-8 BOM to simulate Windows PowerShell / Codex output
            (root / "app.py").write_bytes(b"\xef\xbb\xbf" + app_src.encode("utf-8"))
            scaffold = {
                "assembly": {"entry_file": "app.py", "must_import_modules": ["MOD-M-01", "MOD-M-02"]},
                "modules": [
                    {"module_id": "MOD-M-01", "file_path": "app.py", "import_path": "app"},
                    {"module_id": "MOD-M-02", "file_path": "biz.py", "import_path": "biz"},
                ],
            }
            res = anti_shell.check(root, scaffold, "app.py")
            self.assertEqual(res["status"], "passed", res)
            self.assertEqual(res["issues"], [])
            # ENTRY_MISSING must include structured issues (prevents REPORT_FAILURE_MISSING)
            missing = anti_shell.check(root, scaffold, "nope.py")
            self.assertEqual(missing["status"], "failed")
            self.assertTrue(missing["issues"])

    def test_delivery_files_honors_spec_declared_deliverables(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "seed").mkdir()
            (root / "seed" / "terms.json").write_text("{}", encoding="utf-8")
            (root / "app.py").write_text("pass\n", encoding="utf-8")
            (root / "spec.json").write_text(json.dumps({
                "modules": [{"id": "M-01", "write_paths": ["app.py", "seed/terms.json"]}],
                "deliverables": {"files": [{"path": "seed/terms.json", "required": True}]},
            }), encoding="utf-8")
            contract = {
                "assembly": {"entry_file": "app.py", "must_import_modules": ["MOD-M-01"]},
                "modules": [{"module_id": "MOD-M-01", "file_path": "app.py", "import_path": "app"}],
            }
            self.assertEqual(delivery_files.unexpected_product_files(root, contract), [])
            self.assertIn("seed/terms.json", delivery_files.canonical_product_files(root, contract))

    def test_scaffold_check_skips_self_import_for_python_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (root / "tests" / "t_acc_cases.json").write_text(json.dumps({"cases": [{"id": "C1"}]}), encoding="utf-8")
            contract = {
                "assembly": {"entry_file": "app.py", "must_import_modules": ["MOD-M-01"]},
                "modules": [{
                    "module_id": "MOD-M-01", "file_path": "app.py", "import_path": "app",
                    "test_file": "tests/test_app.py",
                }],
            }
            (root / "scaffold_contract.json").write_text(json.dumps(contract), encoding="utf-8")
            res = scaffold_check.check_scaffold(root)
            self.assertEqual(res["status"], "passed", res)

    def test_project_review_shard_file_map_avoids_4500_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create >6 files so small-project branch is NOT taken
            for idx in range(8):
                (root / f"mod_{idx}.py").write_text("# " + ("x" * 100 + "\n") * 80, encoding="utf-8")
            fmap = project_review._load_full_file_map(root)
            self.assertFalse(fmap["mod_0.py"]["truncated"])
            self.assertGreater(len(fmap["mod_0.py"]["content"]), 8000)


if __name__ == "__main__":
    unittest.main()
