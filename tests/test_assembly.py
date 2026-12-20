import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import assembly  # noqa: E402
import scaffold_contract as sc  # noqa: E402
import testgen  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def load_spec(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


def load_profile(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.app.json").read_text(encoding="utf-8"))


def prepare_workspace(tmp: str, name: str = "calculator"):
    """复刻阶段 1/2 的产物：两份契约 + 兄弟模块 + 配对单测。"""
    spec, profile = load_spec(name), load_profile(name)
    root = Path(tmp)
    result = sc.write_stage1(root, spec, profile=profile)
    contract = result["scaffold"]
    replies = SPECS / "replies" / name
    for module in contract["modules"]:
        source = (replies / Path(module["file_path"]).name).read_text(encoding="utf-8")
        target = root / module["file_path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8", newline="\n")
    plan = testgen.plan_unit_tests(spec, contract, profile)
    for module in contract["modules"]:
        source = testgen.build_unit_test_source(module, plan[module["module_id"]])
        target = root / module["test_file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8", newline="\n")
    return spec, profile, contract, plan


class EntryGenerationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec, self.profile, self.contract, _ = prepare_workspace(self.tmp.name)

    def test_entry_imports_and_calls_every_must_module(self):
        source = assembly.generate_entry_source(self.contract, self.profile)
        self.assertIn("from calccore.parser import tokenize", source)
        self.assertIn("from calccore.ops import evaluate", source)
        self.assertIn("from calccore.formatting import format_result", source)
        self.assertIn("tokenize(expression)", source)
        self.assertIn("result = evaluate(expression)", source)
        self.assertIn("print(format_result(result))", source)
        self.assertIn("except ZeroDivisionError:", source)
        self.assertEqual([], assembly.check_entry_calls(source, self.contract))

    def test_exception_export_receives_exception_and_controls_stderr_and_exit(self):
        module = next(m for m in self.contract["modules"] if m["module_id"] == "MOD-M-03")
        module["exports"].append({"name": "describe_failure"})
        root = Path(self.tmp.name)
        with (root / module["file_path"]).open("a", encoding="utf-8") as handle:
            handle.write("\n\ndef describe_failure(exc):\n    return type(exc).__name__, 7\n")
        cli = self.profile["cli"]
        cli["exceptions"] = [{"exception": "ValueError", "module": "M-03", "function": "describe_failure"}]
        cli["steps"][0]["args"] = ["int('invalid')"]
        source = assembly.generate_entry_source(self.contract, self.profile)
        self.assertEqual([], assembly.check_entry_calls(source, self.contract))
        (root / "main.py").write_text(source, encoding="utf-8")
        result = subprocess.run([sys.executable, "main.py", "input"], cwd=root, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, "", "ValueError\n"))
        cli["exceptions"][0]["function"] = "unknown"
        with self.assertRaisesRegex(assembly.AssemblyError, "UNKNOWN_EXPORT"):
            assembly.generate_entry_source(self.contract, self.profile)

    def test_exception_only_module_requires_its_own_import_and_direct_call(self):
        self.contract["modules"].append({
            "module_id": "MOD-ERR", "file_path": "errors.py", "import_path": "errors",
            "exports": [{"name": "describe_failure"}],
        })
        self.contract["assembly"]["must_import_modules"].append("MOD-ERR")
        self.profile["cli"]["exceptions"] = [
            dict(exception="ValueError", module="ERR", function="describe_failure")]
        source = assembly.generate_entry_source(self.contract, self.profile)
        self.assertEqual([], assembly.check_entry_calls(source, self.contract))
        for tampered in (source.replace("from errors import", "from unrelated import"),
                         source.replace("describe_failure(_exc)", "other.describe_failure(_exc)")):
            problems = assembly.check_entry_calls(tampered, self.contract)
            self.assertTrue(any("MOD-ERR.describe_failure" in item for item in problems))

    def test_ast_check_flags_missing_import(self):
        source = assembly.generate_entry_source(self.contract, self.profile)
        source = source.replace("from calccore.ops import evaluate  # noqa: E402\n", "")
        problems = assembly.check_entry_calls(source, self.contract)
        self.assertTrue(any("没有 import" in item for item in problems), problems)

    def test_ast_check_flags_import_without_call(self):
        source = assembly.generate_entry_source(self.contract, self.profile)
        source = source.replace("        result = evaluate(expression)\n", "        result = 1.0\n")
        problems = assembly.check_entry_calls(source, self.contract)
        self.assertTrue(any("只 import 未调用" in item for item in problems), problems)

    def test_unused_module_is_rejected(self):
        profile = json.loads(json.dumps(self.profile))
        profile["cli"]["steps"] = [step for step in profile["cli"]["steps"]
                                   if step.get("module") != "M-01"]
        with self.assertRaisesRegex(assembly.AssemblyError, "UNUSED_MODULE"):
            assembly.generate_entry_source(self.contract, profile)

    def test_unknown_module_and_export_rejected(self):
        profile = json.loads(json.dumps(self.profile))
        profile["cli"]["steps"][0]["module"] = "M-99"
        with self.assertRaisesRegex(assembly.AssemblyError, "UNKNOWN_MODULE"):
            assembly.generate_entry_source(self.contract, profile)
        profile = json.loads(json.dumps(self.profile))
        profile["cli"]["steps"][0]["function"] = "not_exported"
        with self.assertRaisesRegex(assembly.AssemblyError, "UNKNOWN_EXPORT"):
            assembly.generate_entry_source(self.contract, profile)

    def test_missing_arguments_exit_code_comes_from_profile(self):
        source = assembly.generate_entry_source(self.contract, self.profile)
        self.assertIn("if len(args) != 1:", source)
        self.assertIn("print('error: invalid expression', file=sys.stderr)", source)

    def test_shell_argument_quoting(self):
        self.assertEqual(assembly._shell_arg("main.py"), "main.py")
        self.assertEqual(assembly._shell_arg("3 + 4"), '"3 + 4"')
        self.assertEqual(assembly._usage_command("main.py", ["1 / 0"]), 'python main.py "1 / 0"')


class IntegrationAndReadmeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec, self.profile, self.contract, _ = prepare_workspace(self.tmp.name)
        self.manifest = sc.build_manifest_draft(
            self.spec, self.contract, profile=self.profile)

    def test_integration_test_covers_entry_and_all_modules(self):
        source = assembly.generate_integration_test_source(
            self.contract, self.profile, self.manifest)
        tree = ast.parse(source)
        self.assertTrue(any(isinstance(node, ast.ClassDef) and node.name == "IntegrationTest"
                            for node in tree.body))
        for module in self.contract["modules"]:
            self.assertIn(f"from {module['import_path']} import", source)
        self.assertIn("test_entry_imports_and_calls_upstream_modules", source)
        self.assertIn("test_cli_usage_examples", source)
        self.assertIn("test_entry_runs_as_subprocess", source)
        self.assertIn("MUST_IMPORTS", source)

    def test_integration_test_rejects_profile_without_examples(self):
        profile = json.loads(json.dumps(self.profile))
        profile["usage_examples"] = []
        with self.assertRaisesRegex(assembly.AssemblyError, "BAD_PROFILE"):
            assembly.generate_integration_test_source(self.contract, profile, self.manifest)

    def test_readme_is_runnable_and_quotes_examples(self):
        readme = assembly.generate_readme(self.manifest, self.contract, ["main.py"], self.profile)
        self.assertIn("# IdeaFlow Calculator", readme)
        self.assertIn('python main.py "3 + 4"', readme)
        self.assertIn("python -m unittest discover", readme)
        self.assertIn("scaffold_contract.json", readme)


class AssembleWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spec, self.profile, self.contract, self.plan = prepare_workspace(self.tmp.name)
        entries = testgen.case_mapping_entries(
            self.spec, self.contract, self.plan,
            external_cases=self.profile.get("external_cases"))
        self.mapping = testgen.build_case_mapping_document(entries)

    def test_delivery_files_exclude_only_root_runtime_and_caches(self):
        keep = {"main.py", "spec.v1.json", "src/plan.json", "tests/replay/sample.txt"}
        ignored = {"events.jsonl", "decisions.jsonl", "event_stream_example.json",
                   "runtime_state.json", "plan_review.json", "plan-v1.md",
                   "replay/a.py", "artifacts/g1/log", "src/.pytest_cache/a",
                   "tests/__pycache__/x.pyc"}
        for name in keep | ignored:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"data")
        result = assembly.write_g1_manifest(self.root, {"entrypoint": {"path": "main.py"}})
        paths = {row["path"] for row in result["files"]}
        self.assertEqual(keep, paths & (keep | ignored))
        (self.root / "events.jsonl").write_bytes(b"changed")
        self.assertEqual([], assembly.verify_g1_manifest(self.root))

    def test_assemble_writes_the_five_deliverables(self):
        result = assembly.assemble(self.root, self.spec, self.contract, self.profile,
                                   case_mapping=self.mapping)
        for relative in ("main.py", "README.md", "app_manifest.json",
                         "scaffold_contract.json", "manifest.json",
                         "tests/test_integration.py", "tests/t_acc_cases.json",
                         "requirements.lock"):
            self.assertTrue((self.root / relative).is_file(), relative)
        manifest = result["manifest"]
        self.assertEqual(manifest["stage"], "draft")
        self.assertEqual([], sc.validate_contract(manifest, "app-manifest.schema.json"))
        self.assertEqual([], assembly.verify_g1_manifest(self.root))
        self.assertEqual(assembly.check_entry_calls(
            (self.root / "main.py").read_text(encoding="utf-8"), self.contract), [])

    def test_cli_line_endings(self):
        missing = self.profile["cli"]["missing_args"]
        message = missing["stderr"]
        missing["stderr"] += "\r\n"
        examples = self.profile["usage_examples"]
        examples[0]["stdout"] += "\n"
        examples.append({"argv": [], "exit_code": missing["exit_code"],
                         "stderr": message + "\r\n"})
        manifest = assembly.assemble(
            self.root, self.spec, self.contract, self.profile,
            case_mapping=self.mapping)["manifest"]
        manifest["health_check"]["expected_stdout_contains"] += "\r\n"
        checks = assembly.run_checks(self.root, manifest, self.contract, self.profile)
        self.assertEqual([], checks["problems"], checks["integration"]["stderr"])
        proc = subprocess.run([sys.executable, "main.py"], cwd=self.root,
                              capture_output=True, text=True)
        self.assertEqual(message + "\n", proc.stderr)

    def test_run_checks_passes_on_assembled_project(self):
        manifest = assembly.assemble(
            self.root, self.spec, self.contract, self.profile,
            case_mapping=self.mapping)["manifest"]
        checks = assembly.run_checks(self.root, manifest, self.contract, self.profile)
        self.assertEqual([], checks["problems"], checks["unit"]["stderr"][-2000:])
        self.assertEqual(checks["unit"]["exit_code"], 0)
        self.assertEqual(checks["integration"]["exit_code"], 0)
        self.assertTrue(checks["health"]["passed"])

    def test_run_checks_reports_wrong_expected_output(self):
        profile = json.loads(json.dumps(self.profile))
        profile["usage_examples"][0]["stdout"] = "999"
        manifest = assembly.assemble(
            self.root, self.spec, self.contract, profile,
            case_mapping=self.mapping)["manifest"]
        checks = assembly.run_checks(self.root, manifest, self.contract, profile)
        self.assertTrue(any("使用示例未通过" in item for item in checks["problems"]),
                        checks["problems"])

    def test_finalize_marks_verified_only_when_checks_pass(self):
        manifest = assembly.assemble(
            self.root, self.spec, self.contract, self.profile,
            case_mapping=self.mapping)["manifest"]
        checks = assembly.run_checks(self.root, manifest, self.contract, self.profile)
        final = assembly.finalize_manifest(
            self.root, self.contract, manifest, results=checks,
            acceptance_report_path="tacc/acceptance_report.json",
            verified_at="2026-12-11T12:00:00Z")
        self.assertTrue(final["passed"])
        self.assertEqual(final["stage"], "verified")
        verification = final["manifest"]["verification"]
        self.assertTrue(verification["files_checked"])
        self.assertTrue(verification["anti_shell_passed"])
        self.assertTrue(verification["functional_passed"])
        self.assertEqual(verification["acceptance_report_path"], "tacc/acceptance_report.json")
        self.assertEqual([], assembly.verify_g1_manifest(self.root))
        self.assertEqual([], sc.validate_contract(
            final["manifest"], "app-manifest.schema.json"))

    def test_finalize_keeps_draft_when_checks_fail(self):
        manifest = assembly.assemble(
            self.root, self.spec, self.contract, self.profile,
            case_mapping=self.mapping)["manifest"]
        failed = {"problems": ["单元测试未通过 exit=1"],
                  "unit": {"command": [], "exit_code": 1, "duration_ms": 1},
                  "integration": {"command": [], "exit_code": 1, "duration_ms": 1},
                  "health": None, "examples": []}
        final = assembly.finalize_manifest(self.root, self.contract, manifest, results=failed)
        self.assertFalse(final["passed"])
        self.assertEqual(final["stage"], "draft")
        self.assertNotIn("verification", final["manifest"])
        self.assertEqual([], sc.validate_contract(final["manifest"], "app-manifest.schema.json"))

    def test_g1_manifest_detects_tampered_file(self):
        assembly.assemble(self.root, self.spec, self.contract, self.profile,
                          case_mapping=self.mapping)
        (self.root / "main.py").write_text("# tampered\n", encoding="utf-8")
        problems = assembly.verify_g1_manifest(self.root)
        self.assertTrue(any("哈希不一致" in item for item in problems), problems)

    def test_g1_manifest_smoke_command_is_parseable(self):
        assembly.assemble(self.root, self.spec, self.contract, self.profile,
                          case_mapping=self.mapping)
        payload = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["entry"], "main.py")
        self.assertEqual(payload["artifact_type"], "cli")
        self.assertTrue(payload["smoke_cmd"].startswith("{python} main.py"))
        self.assertEqual(payload["smoke_expect_stdout"], "7")
        self.assertTrue(any(item["path"] == "tests/test_ops.py" for item in payload["files"]))

    def test_static_web_readme_dispatches_file_uri_and_forbids_python_html(self):
        manifest = {
            "app_name": "静态计数器",
            "app_type": "web",
            "summary": "纯前端静态计数器",
            "delivery_contract": {
                "app_type": "web",
                "allows_backend": False,
                "entry": "index.html",
            },
            "entrypoint": {
                "path": "index.html",
                "start_command": ["python", "-c", "import webbrowser; webbrowser.open('index.html')"],
                "url": "file:///C:/demo/index.html",
                "usage_examples": ["浏览器打开 index.html（file://）"],
            },
            "dependencies": {"runtime": "modern browser"},
        }
        scaffold = {
            "testing": {"test_dir": "tests"},
            "modules": [{"module_id": "MOD-M-01", "file_path": "index.html", "language": "html"}],
        }
        readme = assembly.generate_readme(manifest, scaffold, ["index.html"])
        self.assertIn("file://", readme)
        self.assertIn("index.html", readme)
        self.assertNotIn("python index.html", readme)
        self.assertEqual([], assembly.validate_readme_and_manifest(manifest, readme, scaffold=scaffold))
        bad_problems = assembly.validate_readme_and_manifest(
            manifest, "```bash\npython index.html <参数>\n```", scaffold=scaffold)
        self.assertTrue(any("禁止输出 python index.html" in p for p in bad_problems), bad_problems)

    def test_web_app_readme_forbids_cli_placeholder(self):
        manifest = {
            "app_name": "Web 笔记",
            "app_type": "web",
            "summary": "本地 HTTP 笔记应用",
            "delivery_contract": {
                "app_type": "web",
                "allows_backend": True,
                "entry": "main.py",
            },
            "entrypoint": {
                "path": "main.py",
                "start_command": ["python", "main.py"],
                "url": "http://127.0.0.1:8000/",
                "usage_examples": ["python main.py"],
            },
        }
        scaffold = {"testing": {"test_dir": "tests"}, "modules": []}
        readme = assembly.generate_readme(manifest, scaffold, ["main.py"])
        self.assertIn("http://127.0.0.1:8000/", readme)
        self.assertIn("/api/health", readme)
        self.assertNotIn("python main.py <参数>", readme)
        self.assertEqual([], assembly.validate_readme_and_manifest(manifest, readme, scaffold=scaffold))
        missing_health = assembly.validate_readme_and_manifest(
            manifest, "```bash\npython main.py\n```\n访问 http://127.0.0.1:8000/", scaffold=scaffold)
        self.assertTrue(any("/api/health" in p for p in missing_health), missing_health)


if __name__ == "__main__":
    unittest.main()
