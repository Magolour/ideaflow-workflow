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


if __name__ == "__main__":
    unittest.main()
