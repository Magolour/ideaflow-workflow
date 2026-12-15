"""T-ACC 入口：输入校验、默认 case、可信基线、真实退出码与端到端流程。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_t_acc.py"
SCHEMA = ROOT / "contracts" / "v2" / "acceptance-report.schema.json"
POLICY = ROOT / "docs" / "testing_policy.json"

if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc import create_baseline, save_baseline  # noqa: E402


def load_module():
    spec = importlib.util.spec_from_file_location("run_t_acc_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def run_gate(workspace: Path, spec: Path, out: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--workspace", str(workspace),
         "--spec", str(spec), "--out", str(out), *extra],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def build_sample_project(root: Path) -> tuple[Path, Path]:
    """A minimal complete standard-library project that must pass T-ACC."""
    workspace = root / "workspace"
    (workspace / "src" / "calc").mkdir(parents=True)
    (workspace / "tests").mkdir()
    (workspace / "requirements.lock").write_text(
        "# 无第三方依赖\n", encoding="utf-8")
    (workspace / "src" / "calc" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "src" / "calc" / "core.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    (workspace / "src" / "calc" / "cli.py").write_text(textwrap.dedent("""
        import argparse
        from calc.core import add

        def main(argv=None):
            parser = argparse.ArgumentParser(prog="calc")
            parser.add_argument("a", type=int)
            parser.add_argument("b", type=int)
            args = parser.parse_args(argv)
            print(add(args.a, args.b))
            return 0

        if __name__ == "__main__":
            raise SystemExit(main())
    """), encoding="utf-8")
    (workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "tests" / "test_calc.py").write_text(textwrap.dedent("""
        import unittest
        from calc.core import add

        class TestCalc(unittest.TestCase):
            def test_normal(self):
                self.assertEqual(add(2, 3), 5)

            def test_boundary(self):
                self.assertEqual(add(0, 0), 0)

            def test_error(self):
                self.assertRaises(TypeError, add, "a", 1)
    """), encoding="utf-8")
    (workspace / "README.md").write_text("# calc\n", encoding="utf-8")

    spec_path = root / "spec.json"
    spec_path.write_text(json.dumps({
        "spec_id": "SPEC-E2E", "version": 1,
        "acceptance": [{"id": "ACC-E2E", "text": "加法结果正确"}],
    }), encoding="utf-8")

    scaffold = {
        "schema_version": "v2", "scaffold_id": "SCF-E2E", "spec_id": "SPEC-E2E",
        "revision": 1, "root_package": "src/calc",
        "directories": ["src/calc", "tests"],
        "testing": {
            "test_dir": "tests", "framework": "unittest",
            "unit_command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "integration_command": ["python", "-m", "unittest", "tests.test_calc", "-v"],
            "allow_test_mutation_in_heal": False,
        },
        "modules": [{
            "module_id": "MOD-CORE", "task_id": "T-01",
            "file_path": "src/calc/core.py", "import_path": "calc.core",
            "test_file": "tests/test_calc.py", "responsibility": "加法",
            "exports": [{"name": "add", "kind": "function",
                         "signature": "def add(a, b)", "description": "返回两数之和"}],
            "allowed_imports": [],
        }],
        "assembly": {
            "entry_file": "src/calc/cli.py", "integration_test_file": "tests/test_calc.py",
            "must_import_modules": ["MOD-CORE"], "manifest_path": "app_manifest.json",
        },
        "created_at": "2026-12-12T00:00:00Z",
    }
    manifest = {
        "schema_version": "v2", "manifest_id": "MAN-E2E", "spec_id": "SPEC-E2E",
        "stage": "draft", "app_name": "calc", "app_type": "cli", "summary": "加法",
        "entrypoint": {
            "path": "src/calc/cli.py", "start_command": ["python", "-m", "calc.cli"],
            "readme_path": "README.md", "usage_examples": ["python -m calc.cli 1 2"],
        },
        "dependencies": {"runtime": "python>=3.11", "packages": []},
        "health_check": {
            "mode": "cli_smoke", "command": ["python", "-m", "calc.cli", "--help"],
            "expected_exit_codes": [0], "expected_stdout_contains": "usage",
            "timeout_seconds": 10,
        },
        "functional_check": {
            "command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "expected_exit_codes": [0], "covers_acceptance_ids": ["ACC-E2E"],
            "timeout_seconds": 60,
        },
        "user_journeys": [{
            "journey_id": "UJ-01", "title": "求和",
            "steps": ["python -m calc.cli 2 3"], "expected_outcome": "输出 5",
        }],
        "created_at": "2026-12-12T00:00:00Z",
    }
    (workspace / "scaffold_contract.json").write_text(
        json.dumps(scaffold, ensure_ascii=False), encoding="utf-8")
    (workspace / "app_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    cases = {"schema_version": "1.0", "cases": [{
        "case_id": f"CASE-ACC-E2E-{category.upper()}",
        "acceptance_ids": ["ACC-E2E"], "category": category,
        "level": "unit", "framework": "unittest",
        "test_ref": f"tests.test_calc.TestCalc.test_{category}",
        "expected": {"exit_code": 0}, "oracle_ref": "spec.json#ACC-E2E",
        "timeout_seconds": 30,
    } for category in ("normal", "boundary", "error")] + [{
        "case_id": "CASE-ACC-E2E-CLI",
        "acceptance_ids": ["ACC-E2E"], "category": "normal",
        "level": "external", "framework": "unittest",
        "test_ref": "calc.cli",
        "execution": {"command": ["python", "-m", "calc.cli", "2", "3"]},
        "expected": {"stdout": "5\n", "exit_code": 0},
        "oracle_ref": "spec.json#ACC-E2E", "timeout_seconds": 30,
    }]}
    (workspace / "tests" / "t_acc_cases.json").write_text(
        json.dumps(cases), encoding="utf-8")
    return workspace, spec_path


def freeze(workspace: Path, spec: Path, path: Path) -> Path:
    baseline = create_baseline(
        workspace=workspace, cases_path=workspace / "tests" / "t_acc_cases.json",
        policy_path=POLICY, spec_path=spec, approved_by="human:test")
    return save_baseline(baseline, path)


class RunTaccInputTest(unittest.TestCase):
    def test_snapshot_omits_runtime_but_keeps_nested_project_data(self):
        from tacc.runtime import _copy_snapshot
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "source", Path(folder) / "snapshot"
            for name in ("replay/log", "artifacts/g1/report", "events.jsonl", "src/replay/log"):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"log")
            _copy_snapshot(source, target)
            self.assertEqual(["src"], [p.name for p in target.iterdir()])
            self.assertTrue((target / "src/replay/log").is_file())

    def make_workspace(self, root: Path, *, scaffold: bool = True,
                       acceptance: list[dict] | None = None) -> tuple[Path, Path]:
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "requirements.lock").write_text("# test\n", encoding="utf-8")
        manifest = json.loads((ROOT / "contracts" / "examples"
                               / "app-manifest.normal.json").read_text(encoding="utf-8"))
        manifest["spec_id"] = "SPEC-TACC"
        manifest["stage"] = "draft"
        manifest["functional_check"]["covers_acceptance_ids"] = ["ACC-REAL"]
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
            "spec_id": "SPEC-TACC", "version": 1, "acceptance": rows,
        }), encoding="utf-8")
        return workspace, spec

    def write_cases(self, workspace: Path) -> Path:
        tests = workspace / "tests"
        tests.mkdir(exist_ok=True)
        (tests / "__init__.py").write_text("", encoding="utf-8")
        (tests / "test_calc.py").write_text(
            "import unittest\n\nclass TestCalc(unittest.TestCase):\n"
            "    def test_normal(self):\n        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8")
        cases = {"schema_version": "1.0", "cases": [{
            "case_id": "CASE-ACC-REAL-NORMAL",
            "acceptance_ids": ["ACC-REAL"], "category": "normal",
            "level": "unit", "framework": "unittest",
            "test_ref": "tests.test_calc.TestCalc.test_normal",
            "expected": {"exit_code": 0}, "oracle_ref": "spec.json#ACC-REAL",
            "timeout_seconds": 30,
        }]}
        path = tests / "t_acc_cases.json"
        path.write_text(json.dumps(cases), encoding="utf-8")
        return path

    def validate(self, payload: dict) -> list[str]:
        try:
            from jsonschema import Draft202012Validator
        except ImportError:  # pragma: no cover
            self.skipTest("未安装 jsonschema")
            return []
        validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
        return [error.message for error in validator.iter_errors(payload)]

    def test_missing_case_mapping_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            out = root / "attempt-0001" / "acceptance_report.json"
            result = run_gate(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual([], self.validate(report))
            self.assertEqual("error", report["status"])
            self.assertEqual(2, report["exit_code"])
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])
            self.assertIn("case 映射", report["failures"][0]["actual"])
            self.assertFalse((out.parent / ".tacc-attempt.lock").exists())

    def test_missing_trusted_baseline_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            self.write_cases(workspace)
            out = root / "attempt-baseline" / "acceptance_report.json"
            result = run_gate(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertIn("基线", report["failures"][0]["actual"])

    def test_baseline_inside_workspace_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            self.write_cases(workspace)
            baseline = freeze(workspace, spec, workspace / "baseline.json")
            out = root / "attempt-inside" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(2, result.returncode)
            self.assertIn("工程目录之外", result.stderr)

    def test_spec_acceptance_drives_required_ids_not_policy(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(
                root, acceptance=[{"id": "ACC-REAL"}])
            self.write_cases(workspace)
            baseline = freeze(workspace, spec, root / "baseline.json")
            (workspace / "tests" / "test_extra.py").write_text(
                "import unittest\n", encoding="utf-8")
            out = root / "attempt-0002" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(["ACC-REAL"], report["coverage"]["required_acceptance_ids"])
            self.assertNotIn("ACC-01", json.dumps(report, ensure_ascii=False))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["baseline"])

    def test_missing_workspace_is_input_error_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, spec = self.make_workspace(root)
            out = root / "attempt-0003" / "acceptance_report.json"
            result = run_gate(root / "missing", spec, out)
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
            result = run_gate(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("INPUT_ERROR", report["failures"][0]["code"])

    def test_spec_without_acceptance_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root, acceptance=[])
            out = root / "attempt-0005" / "acceptance_report.json"
            result = run_gate(workspace, spec, out)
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
            result = run_gate(workspace, spec, out, "--policy", str(policy_path))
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
            result = run_gate(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            self.assertEqual("keep", out.read_text(encoding="utf-8"))

    def test_missing_policy_is_input_error_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = self.make_workspace(root)
            out = root / "attempt-0008" / "acceptance_report.json"
            result = run_gate(workspace, spec, out,
                              "--policy", str(root / "no-policy.json"))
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
            result = run_gate(workspace, spec, out)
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
            result = run_gate(workspace, spec, out)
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
            result = run_gate(workspace, spec, out)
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


class TaccEndToEndTest(unittest.TestCase):
    def prepare(self, root: Path) -> tuple[Path, Path, Path]:
        workspace, spec = build_sample_project(root)
        baseline = freeze(workspace, spec, root / "baseline.json")
        return workspace, spec, baseline

    def test_complete_project_passes_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec, baseline = self.prepare(root)
            out = root / "attempt-pass" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(0, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("passed", report["status"])
            checks = {row["id"]: row["status"] for row in report["checks"]}
            for check_id in ("functional_check", "g1_engineering", "coverage",
                             "anti_shell", "baseline"):
                self.assertEqual("passed", checks[check_id], check_id)
            self.assertEqual(["ACC-E2E"], report["coverage"]["covered_acceptance_ids"])
            self.assertTrue(report["evidence"])
            cleanup = out.parent / "environment" / "cleanup.json"
            self.assertTrue(cleanup.is_file())
            self.assertEqual("ok", json.loads(cleanup.read_text(encoding="utf-8"))["status"])

    def test_wrong_business_logic_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "src" / "calc" / "core.py").write_text(
                "def add(a, b):\n    return a - b\n", encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-wrong" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["case_execution"])
            self.assertEqual("failed", checks["functional_check"])
            self.assertEqual("failed", checks["coverage"])

    def test_fake_entry_is_blocked_by_anti_shell(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "src" / "calc" / "cli.py").write_text(textwrap.dedent("""
                import argparse
                from calc.core import add

                def main(argv=None):
                    parser = argparse.ArgumentParser(prog="calc")
                    parser.add_argument("a", type=int)
                    parser.add_argument("b", type=int)
                    args = parser.parse_args(argv)
                    print(args.a + args.b)
                    return 0

                if __name__ == "__main__":
                    raise SystemExit(main())
            """), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-shell" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["anti_shell"])
            self.assertIn("MODULE_NOT_CALLED",
                          json.dumps(report["failures"], ensure_ascii=False))

    def test_missing_lock_is_input_error_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec, baseline = self.prepare(root)
            (workspace / "requirements.lock").unlink()
            out = root / "attempt-lock" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(2, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("error", report["status"])
            self.assertEqual("LOCK_MISSING", report["failures"][0]["code"])
            self.assertFalse((out.parent / "acceptance_cases.json").exists())


    def test_fixed_output_with_unused_upstream_call_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "src" / "calc" / "cli.py").write_text(textwrap.dedent("""
                import argparse
                from calc.core import add

                def unused():
                    return add(1, 2)

                def main(argv=None):
                    parser = argparse.ArgumentParser(prog="calc")
                    parser.add_argument("a", type=int)
                    parser.add_argument("b", type=int)
                    parser.parse_args(argv)
                    print(999)
                    return 0

                if __name__ == "__main__":
                    raise SystemExit(main())
            """), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-999" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["anti_shell"])
            self.assertIn("MODULE_NOT_CALLED",
                          json.dumps(report["failures"], ensure_ascii=False))

    def test_functional_stage_modifying_tests_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "mutate.py").write_text(textwrap.dedent("""
                from pathlib import Path

                target = Path("tests/test_calc.py")
                target.write_text(
                    target.read_text(encoding="utf-8") + "# mutated" + chr(10),
                    encoding="utf-8")
            """), encoding="utf-8")
            manifest_path = workspace / "app_manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["functional_check"]["command"] = ["python", "mutate.py"]
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False),
                                     encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-mutate" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["baseline"])
            self.assertEqual("failed", checks["integrity"])
            targets = json.dumps(report["failures"], ensure_ascii=False)
            self.assertIn("tests/test_calc.py", targets)


    def test_integration_label_without_entry_execution_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            cases_path = workspace / "tests" / "t_acc_cases.json"
            data = json.loads(cases_path.read_text(encoding="utf-8"))
            rows = [row for row in data["cases"] if row["level"] != "external"]
            for row in rows:
                if row["case_id"].endswith("NORMAL"):
                    row["level"] = "integration"
            data["cases"] = rows
            cases_path.write_text(json.dumps(data), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-label" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["entry_behavior"])
            self.assertIn("ENTRY_BEHAVIOR_MISSING",
                          json.dumps(report["failures"], ensure_ascii=False))

    def test_class_based_entry_passes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "src" / "calc" / "cli.py").write_text(textwrap.dedent("""
                import argparse
                from calc.core import add

                class Application:
                    def run(self, argv=None):
                        parser = argparse.ArgumentParser(prog="calc")
                        parser.add_argument("a", type=int)
                        parser.add_argument("b", type=int)
                        args = parser.parse_args(argv)
                        print(add(args.a, args.b))
                        return 0

                if __name__ == "__main__":
                    raise SystemExit(Application().run())
            """), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-class" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(0, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("passed", checks["anti_shell"])
            self.assertEqual("passed", checks["entry_behavior"])


    def test_python_c_argument_spoof_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            cases_path = workspace / "tests" / "t_acc_cases.json"
            data = json.loads(cases_path.read_text(encoding="utf-8"))
            for row in data["cases"]:
                if row["level"] == "external":
                    row["execution"]["command"] = [
                        "python", "-c", "print(5)", "calc.cli"]
                    row["expected"] = {"stdout": "5\n", "exit_code": 0}
            cases_path.write_text(json.dumps(data), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-spoof" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["entry_behavior"])


    def test_external_case_without_output_assertion_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            cases_path = workspace / "tests" / "t_acc_cases.json"
            data = json.loads(cases_path.read_text(encoding="utf-8"))
            for row in data["cases"]:
                if row["level"] == "external":
                    row["expected"] = {"exit_code": 0}
            cases_path.write_text(json.dumps(data), encoding="utf-8")
            out = root / "attempt-no-output" / "acceptance_report.json"
            result = run_gate(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertIn("必须断言 stdout 或 stderr",
                          json.dumps(report["failures"], ensure_ascii=False))

    def test_missing_scenario_fails_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            cases_path = workspace / "tests" / "t_acc_cases.json"
            data = json.loads(cases_path.read_text(encoding="utf-8"))
            data["cases"] = [row for row in data["cases"]
                             if row["category"] != "boundary"]
            cases_path.write_text(json.dumps(data), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-no-boundary" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            checks = {row["id"]: row["status"] for row in report["checks"]}
            self.assertEqual("failed", checks["coverage"])

    def test_unexecuted_test_ref_fails_case_execution(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            cases_path = workspace / "tests" / "t_acc_cases.json"
            data = json.loads(cases_path.read_text(encoding="utf-8"))
            for row in data["cases"]:
                if row["case_id"].endswith("NORMAL"):
                    row["test_ref"] = "tests.test_calc.TestCalc.test_missing"
            cases_path.write_text(json.dumps(data), encoding="utf-8")
            baseline = freeze(workspace, spec, root / "baseline.json")
            out = root / "attempt-missing-test" / "acceptance_report.json"
            result = run_gate(workspace, spec, out, "--baseline", str(baseline))
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertIn("TEST_NOT_EXECUTED",
                          json.dumps(report["failures"], ensure_ascii=False))


class EntryBehaviorContractTest(unittest.TestCase):
    manifest = {"app_type": "cli", "entrypoint": {"path": "src/calc/cli.py"}}

    def covered(self, command: list[str], level: str = "external") -> bool:
        module = load_module()
        cases = [{"case_id": "CASE-X", "level": level,
                  "execution": {"command": command}}]
        results = [{"case_id": "CASE-X", "status": "passed"}]
        ok, _ = module._entry_behavior_covered(
            cases, results, self.manifest, {}, Path.cwd())
        return ok

    def test_module_launch_counts(self) -> None:
        self.assertTrue(self.covered(["python", "-m", "calc.cli", "2", "3"]))

    def test_script_launch_counts(self) -> None:
        self.assertTrue(self.covered(["python", "src/calc/cli.py", "2", "3"]))

    def test_python_c_cannot_spoof_entry(self) -> None:
        self.assertFalse(self.covered(["python", "-c", "print(5)", "calc.cli"]))

    def test_bare_argument_cannot_spoof_entry(self) -> None:
        self.assertFalse(self.covered(["python", "calc.cli"]))

    def test_help_command_does_not_count(self) -> None:
        self.assertFalse(self.covered(["python", "-m", "calc.cli", "--help"]))

    def test_integration_label_does_not_count(self) -> None:
        self.assertFalse(self.covered(["python", "-m", "calc.cli"], level="integration"))

    def test_wrapper_script_requires_evidence(self) -> None:
        self.assertFalse(self.covered(["python", "run_wrapper.py"]))


if __name__ == "__main__":
    unittest.main()
