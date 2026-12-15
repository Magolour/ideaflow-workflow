"""T-ACC core: case loading, execution, coverage and baseline protection."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.tacc import (compare, create_baseline, evaluate, is_complete,
                          load_cases, run_cases)

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "docs" / "testing_policy.json"


class TaccCoreTest(unittest.TestCase):
    def make_project(self, root: Path, *, failing: bool = False) -> Path:
        workspace = root / "workspace"
        workspace.mkdir()
        body = "def add(a, b):\n    return 0\n" if failing else "def add(a, b):\n    return a + b\n"
        (workspace / "calc.py").write_text(body, encoding="utf-8")
        tests = workspace / "tests"
        tests.mkdir()
        (tests / "__init__.py").write_text("", encoding="utf-8")
        (tests / "test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_normal(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_boundary(self):\n"
            "        self.assertEqual(add(0, 0), 0)\n\n"
            "    def test_error(self):\n"
            "        self.assertRaises(TypeError, add, 'a', 1)\n",
            encoding="utf-8",
        )
        cases = {
            "schema_version": "1.0",
            "cases": [{
                "case_id": f"CASE-ACC-01-{category.upper()}-01",
                "acceptance_ids": ["ACC-01"],
                "category": category,
                "level": "unit",
                "framework": "unittest",
                "test_ref": f"tests.test_calc.TestCalc.test_{category}",
                "expected": {"exit_code": 0},
                "oracle_ref": "spec.json#ACC-01",
                "timeout_seconds": 30,
            } for category in ("normal", "boundary", "error")],
        }
        (tests / "t_acc_cases.json").write_text(
            json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        spec = root / "spec.json"
        spec.write_text(json.dumps({
            "spec_id": "SPEC-TACC", "version": 1,
            "acceptance": [{"id": "ACC-01"}],
        }), encoding="utf-8")
        return workspace

    def test_good_project_passes_all_cases(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            results = run_cases(cases, workspace)
            self.assertEqual(["passed"] * 3, [row["status"] for row in results])
            coverage = evaluate(cases, results, required=["ACC-01"], core=["ACC-01"])
            self.assertTrue(is_complete(coverage))
            self.assertEqual([], coverage["missing_scenarios"])

    def test_bad_project_fails_the_failing_case(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root, failing=True)
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            results = run_cases(cases, workspace)
            by_id = {row["case_id"]: row for row in results}
            self.assertEqual("failed", by_id["CASE-ACC-01-NORMAL-01"]["status"])
            coverage = evaluate(cases, results, required=["ACC-01"], core=["ACC-01"])
            self.assertFalse(is_complete(coverage))

    def test_missing_scenario_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            filtered = [case for case in cases if case["category"] != "error"]
            results = run_cases(filtered, workspace)
            coverage = evaluate(filtered, results, required=["ACC-01"], core=["ACC-01"])
            self.assertIn("ACC-01:error", coverage["missing_scenarios"])
            self.assertFalse(is_complete(coverage))

    def test_external_stream_line_endings(self):
        from scripts.tacc.runner import _compare_expected
        expected = {"stdout": "one\r\ntwo\r\n", "stderr": "warning\n"}
        self.assertEqual([], _compare_expected(
            expected, stdout="one\ntwo\n", stderr="warning\r\n", exit_code=0))
        self.assertEqual(2, len(_compare_expected(
            expected, stdout="one\nother", stderr="wrong", exit_code=0)))

    def test_external_case_compares_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            manifest = json.loads((workspace / "tests" / "t_acc_cases.json")
                                  .read_text(encoding="utf-8"))
            manifest["cases"] = [{
                "case_id": "CASE-ACC-01-EXTERNAL-01",
                "acceptance_ids": ["ACC-01"],
                "category": "normal",
                "level": "external",
                "framework": "unittest",
                "test_ref": "external",
                "execution": {"command": ["python", "-c", "print('ok')"]},
                "expected": {"stdout": "ok\n", "exit_code": 0},
                "oracle_ref": "spec.json#ACC-01",
                "timeout_seconds": 30,
            }]
            path = workspace / "tests" / "t_acc_cases.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            results = run_cases(load_cases(path), workspace)
            self.assertEqual("passed", results[0]["status"])

    def test_baseline_detects_modified_added_and_deleted_tests(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            cases = workspace / "tests" / "t_acc_cases.json"
            spec = root / "spec.json"
            baseline = create_baseline(workspace=workspace, cases_path=cases,
                                       policy_path=POLICY, spec_path=spec,
                                       approved_by="human:test")
            self.assertEqual([], compare(baseline, workspace, cases_path=cases))

            test_file = workspace / "tests" / "test_calc.py"
            test_file.write_text(test_file.read_text(encoding="utf-8") + "\n# changed\n",
                                 encoding="utf-8")
            kinds = {row["kind"] for row in compare(baseline, workspace, cases_path=cases)}
            self.assertIn("modified", kinds)

            (workspace / "tests" / "conftest.py").write_text("# new\n", encoding="utf-8")
            kinds = {row["kind"] for row in compare(baseline, workspace, cases_path=cases)}
            self.assertIn("added", kinds)

            test_file.unlink()
            kinds = {row["kind"] for row in compare(baseline, workspace, cases_path=cases)}
            self.assertIn("deleted", kinds)

    def test_skipped_test_is_not_passed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            skipped = "\n".join([
                "import unittest",
                "",
                "class TestCalc(unittest.TestCase):",
                "    @unittest.skip('skip')",
                "    def test_normal(self):",
                "        pass",
                "",
            ])
            (workspace / "tests" / "test_calc.py").write_text(skipped, encoding="utf-8")
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            results = run_cases(cases, workspace)
            self.assertEqual("skipped", results[0]["status"])
            coverage = evaluate(cases, results, required=["ACC-01"], core=["ACC-01"])
            self.assertFalse(is_complete(coverage))

    def test_same_test_cannot_fill_three_categories(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            path = workspace / "tests" / "t_acc_cases.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            for case in manifest["cases"]:
                case["test_ref"] = "tests.test_calc.TestCalc.test_normal"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            cases = load_cases(path)
            results = run_cases(cases, workspace)
            coverage = evaluate(cases, results, required=["ACC-01"], core=["ACC-01"])
            self.assertIn("ACC-01:boundary", coverage["missing_scenarios"])
            self.assertIn("ACC-01:error", coverage["missing_scenarios"])

    def test_unsupported_external_assertion_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            path = workspace / "tests" / "t_acc_cases.json"
            path.write_text(json.dumps({"schema_version": "1.0", "cases": [{
                "case_id": "CASE-ACC-01-EXTERNAL-01",
                "acceptance_ids": ["ACC-01"], "category": "error",
                "level": "external", "framework": "unittest",
                "test_ref": "external",
                "execution": {"command": ["python", "-c", "print('ok')"]},
                "expected": {"exception": "ValueError"},
                "oracle_ref": "spec.json#ACC-01", "timeout_seconds": 30,
            }]}, ensure_ascii=False), encoding="utf-8")
            result = run_cases(load_cases(path), workspace)[0]
            self.assertEqual("error", result["status"])
            self.assertEqual("ASSERTION_UNSUPPORTED", result["code"])

    def test_baseline_detects_spec_and_policy_change(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            cases = workspace / "tests" / "t_acc_cases.json"
            spec = root / "spec.json"
            policy = root / "policy.json"
            policy.write_text(POLICY.read_text(encoding="utf-8"), encoding="utf-8")
            baseline = create_baseline(workspace=workspace, cases_path=cases,
                                       policy_path=policy, spec_path=spec,
                                       approved_by="human:test")
            spec.write_text(spec.read_text(encoding="utf-8").replace("ACC-01", "ACC-02"),
                            encoding="utf-8")
            policy.write_text(policy.read_text(encoding="utf-8") + chr(10),
                              encoding="utf-8")
            issues = compare(baseline, workspace, cases_path=cases,
                             spec_path=spec, policy_path=policy)
            kinds = {row["kind"] for row in issues}
            self.assertIn("spec_changed", kinds)
            self.assertIn("policy_changed", kinds)

    def test_subtest_failure_is_failed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            (workspace / "tests" / "test_calc.py").write_text(chr(10).join([
                "import unittest",
                "",
                "class TestCalc(unittest.TestCase):",
                "    def test_normal(self):",
                "        for value in (1, 2):",
                "            with self.subTest(value=value):",
                "                self.assertEqual(value, 1)",
                "",
            ]), encoding="utf-8")
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            result = run_cases(cases, workspace)[0]
            self.assertEqual("failed", result["status"])
            self.assertEqual("SUBTEST_FAILED", result["code"])

    def test_expected_failure_is_not_passed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = self.make_project(root)
            (workspace / "tests" / "test_calc.py").write_text(chr(10).join([
                "import unittest",
                "",
                "class TestCalc(unittest.TestCase):",
                "    @unittest.expectedFailure",
                "    def test_normal(self):",
                "        self.fail('expected failure')",
                "",
            ]), encoding="utf-8")
            cases = load_cases(workspace / "tests" / "t_acc_cases.json")
            result = run_cases(cases, workspace)[0]
            self.assertEqual("error", result["status"])
            self.assertEqual("EXPECTED_FAILURE", result["code"])


if __name__ == "__main__":
    unittest.main()
