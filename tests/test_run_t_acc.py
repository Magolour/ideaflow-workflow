"""T-ACC 接口桩：输入校验、报告格式、独占 attempt 与退出码契约。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_t_acc.py"
SCHEMA = ROOT / "contracts" / "v2" / "acceptance-report.schema.json"
POLICY = ROOT / "docs" / "testing_policy.json"


def load_module():
    spec = importlib.util.spec_from_file_location("run_t_acc_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class RunTaccStubTest(unittest.TestCase):
    def make_workspace(self, root: Path, *, scaffold: bool = True,
                       acceptance: list[dict] | None = None) -> tuple[Path, Path]:
        workspace = root / "workspace"
        workspace.mkdir()
        manifest = json.loads((ROOT / "contracts" / "examples"
                               / "app-manifest.normal.json").read_text(encoding="utf-8"))
        manifest["spec_id"] = "SPEC-TACC"
        manifest["stage"] = "draft"
        (workspace / "app_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        if scaffold:
            contract = json.loads((ROOT / "contracts" / "examples"
                                   / "scaffold-contract.normal.json").read_text(encoding="utf-8"))
            contract["spec_id"] = "SPEC-TACC"
            contract["assembly"]["manifest_path"] = "app_manifest.json"
            (workspace / "scaffold_contract.json").write_text(
                json.dumps(contract, ensure_ascii=False), encoding="utf-8")
        spec = root / "spec.json"
        rows = acceptance if acceptance is not None else [{"id": "ACC-REAL"}]
        spec.write_text(json.dumps({
            "spec_id": "SPEC-TACC",
            "version": 1,
            "acceptance": rows,
        }), encoding="utf-8")
        return workspace, spec

    def call(self, workspace: Path, spec: Path, out: Path, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--workspace", str(workspace),
             "--spec", str(spec), "--out", str(out), *extra],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )

    def validate(self, payload: dict) -> list[str]:
        try:
            from jsonschema import Draft202012Validator
        except ImportError:  # pragma: no cover
            self.skipTest("未安装 jsonschema")
            return []
        validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
        return [error.message for error in validator.iter_errors(payload)]

    def test_stub_writes_schema_valid_report_and_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            out = root / "attempt-0001" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(3, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual("error", report["status"])
            self.assertEqual(3, report["exit_code"])
            self.assertEqual("NOT_IMPLEMENTED", report["checks"][0]["code"])
            self.assertEqual("NOT_IMPLEMENTED", report["failures"][0]["code"])
            self.assertEqual(["ACC-REAL"], report["coverage"]["required_acceptance_ids"])
            self.assertEqual(["ACC-REAL"], report["coverage"]["core_acceptance_ids"])
            self.assertEqual(["ACC-REAL"], report["coverage"]["missing_acceptance_ids"])
            self.assertEqual("not_frozen", report["baseline_ref"]["status"])
            self.assertFalse(out.with_name(out.name + ".tmp").exists())
            self.assertFalse((out.parent / ".tacc-attempt.lock").exists())

    def test_spec_acceptance_drives_required_ids_not_policy(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root, acceptance=[{"id": "ACC-REAL"}])
            out = root / "attempt-0002" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(3, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(["ACC-REAL"], report["coverage"]["required_acceptance_ids"])
            self.assertNotIn("ACC-01", json.dumps(report, ensure_ascii=False))

    def test_missing_workspace_is_input_error_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, spec = self.make_workspace(root)
            out = root / "attempt-0003" / "acceptance_report.json"
            result = self.call(root / "missing", spec, out)
            self.assertEqual(2, result.returncode)
            self.assertTrue(out.is_file())
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual("error", report["status"])
            self.assertEqual(2, report["exit_code"])
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_missing_scaffold_is_input_error_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root, scaffold=False)
            out = root / "attempt-0004" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_spec_without_acceptance_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root, acceptance=[])
            out = root / "attempt-0005" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_explicit_core_must_belong_to_spec(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root, acceptance=[{"id": "ACC-REAL"}])
            policy = json.loads(POLICY.read_text(encoding="utf-8"))
            policy["core_selection"] = "explicit"
            policy["core_acceptance_ids"] = ["ACC-OTHER"]
            policy_path = root / "policy.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            out = root / "attempt-0006" / "acceptance_report.json"
            result = self.call(workspace, spec, out, "--policy", str(policy_path))
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])
            self.assertIn("ACC-OTHER", report["failures"][0]["actual"])

    def test_refuses_to_overwrite_existing_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            out = root / "attempt-0007" / "acceptance_report.json"
            out.parent.mkdir()
            out.write_text("keep", encoding="utf-8")
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            self.assertEqual("keep", out.read_text(encoding="utf-8"))

    def test_missing_policy_is_input_error_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            out = root / "attempt-0008" / "acceptance_report.json"
            result = self.call(workspace, spec, out, "--policy", str(root / "no-policy.json"))
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])
            self.assertNotIn("policy_ref", report)

    def test_invalid_spec_version_produces_schema_valid_error_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            spec.write_text(json.dumps({
                "spec_id": "SPEC-TACC", "version": -1,
                "acceptance": [{"id": "ACC-REAL"}],
            }), encoding="utf-8")
            out = root / "attempt-0009" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual(0, report["spec_ref"]["version"])
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_empty_manifest_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            (workspace / "app_manifest.json").write_text("{}", encoding="utf-8")
            out = root / "attempt-0010" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_scaffold_revision_zero_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            contract = json.loads((workspace / "scaffold_contract.json").read_text(encoding="utf-8"))
            contract["revision"] = 0
            (workspace / "scaffold_contract.json").write_text(
                json.dumps(contract, ensure_ascii=False), encoding="utf-8")
            out = root / "attempt-0011" / "acceptance_report.json"
            result = self.call(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_semantic_validation_requires_named_checks(self) -> None:
        module = load_module()
        report = json.loads((ROOT / "contracts" / "examples"
                             / "acceptance-report.normal.json").read_text(encoding="utf-8"))
        report["checks"] = [{"id": "anything", "status": "passed",
                             "code": "OK", "message": "伪装通过"}]
        with self.assertRaises(module.TaccInternalError):
            module.validate_report_semantics(report)

    def test_semantic_validation_rejects_fake_passed_report(self) -> None:
        module = load_module()
        report = json.loads((ROOT / "contracts" / "examples"
                             / "acceptance-report.normal.json").read_text(encoding="utf-8"))
        report["exit_code"] = 3
        report["failures"] = [{
            "code": "FAKE", "category": "coverage", "target": "ACC-01",
            "expected": "x", "actual": "y", "retryable": False,
        }]
        with self.assertRaises(module.TaccInternalError):
            module.validate_report_semantics(report)

    def test_cases_are_wired_into_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            (workspace / "calc.py").write_text(
                "def add(a, b):" + chr(10) + "    return a + b" + chr(10),
                encoding="utf-8")
            tests = workspace / "tests"
            tests.mkdir()
            (tests / "__init__.py").write_text("", encoding="utf-8")
            test_source = chr(10).join([
                "import unittest",
                "from calc import add",
                "",
                "class TestCalc(unittest.TestCase):",
                "    def test_normal(self):",
                "        self.assertEqual(add(2, 3), 5)",
                "",
                "    def test_boundary(self):",
                "        self.assertEqual(add(0, 0), 0)",
                "",
                "    def test_error(self):",
                "        self.assertRaises(TypeError, add, 'a', 1)",
                "",
            ])
            (tests / "test_calc.py").write_text(test_source, encoding="utf-8")
            manifest = {"schema_version": "1.0", "cases": [{
                "case_id": f"CASE-ACC-REAL-{cat.upper()}-01",
                "acceptance_ids": ["ACC-REAL"], "category": cat,
                "level": "unit", "framework": "unittest",
                "test_ref": f"tests.test_calc.TestCalc.test_{cat}",
                "expected": {"exit_code": 0}, "oracle_ref": "spec.json#ACC-REAL",
                "timeout_seconds": 30,
            } for cat in ("normal", "boundary", "error")]}
            cases = tests / "t_acc_cases.json"
            cases.write_text(json.dumps(manifest), encoding="utf-8")
            out = root / "attempt-cases" / "acceptance_report.json"
            result = self.call(workspace, spec, out, "--cases", str(cases))
            self.assertEqual(3, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("error", checks["case_execution"])
            self.assertEqual("error", checks["baseline"])
            self.assertEqual(0, report["coverage"]["executed_cases"])

            from scripts.tacc import create_baseline, save_baseline
            baseline = create_baseline(
                workspace=workspace, cases_path=cases,
                policy_path=ROOT / "docs" / "testing_policy.json",
                spec_path=spec, approved_by="human:test")
            baseline_path = save_baseline(baseline, root / "baseline.json")
            out2 = root / "attempt-cases-2" / "acceptance_report.json"
            result2 = self.call(workspace, spec, out2, "--cases", str(cases),
                                "--baseline", str(baseline_path))
            self.assertEqual(3, result2.returncode, result2.stderr)
            report2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report2))
            checks2 = {row["id"]: row["status"] for row in report2["checks"]}
            self.assertEqual("passed", checks2["case_execution"])
            self.assertEqual("passed", checks2["coverage"])
            self.assertEqual("passed", checks2["baseline"])
            self.assertEqual("error", checks2["t_acc_complete"])
            self.assertEqual("frozen", report2["baseline_ref"]["status"])
            self.assertEqual(["ACC-REAL"], report2["coverage"]["covered_acceptance_ids"])


if __name__ == "__main__":
    unittest.main()
