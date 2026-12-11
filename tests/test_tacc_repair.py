"""T-ACC 失败报告 -> 集成级定向返修：适配层测试。"""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import assembly  # noqa: E402
import build_project  # noqa: E402
import repair  # noqa: E402
import tacc_repair  # noqa: E402

SPECS = ROOT / "cases" / "specs"
POLICY = ROOT / "docs" / "testing_policy.json"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_cases_transcript() -> dict:
    data = json.loads((SPECS / "calculator.transcript.json").read_text(encoding="utf-8"))
    replies = {}
    for key, reply in data.items():
        reply = dict(reply)
        if reply.get("code_file"):
            reply["code"] = (SPECS / reply.pop("code_file")).read_text(encoding="utf-8")
        replies[key] = reply
    return replies


class Provider:
    def __init__(self, replies: dict):
        self.replies = replies
        self.calls: list[str] = []

    def __call__(self, system: str, user: str, request_id: str | None = None):
        self.calls.append(str(request_id))
        return self.replies[str(request_id)]


def build_calculator(tmp: Path) -> Path:
    transcript_path = tmp / "transcript.json"
    transcript_path.write_text(json.dumps(load_cases_transcript(), ensure_ascii=False),
                               encoding="utf-8")
    result = build_project.build(
        spec_path=SPECS / "calculator.spec.json",
        profile_path=SPECS / "calculator.app.json",
        out_dir=tmp / "out",
        provider=build_project.TranscriptProvider(transcript_path),
        transcript_path=transcript_path,
    )
    return Path(result["project"])


def failed_report(workspace: Path, *, failures: list[dict],
                  checks: list[dict] | None = None,
                  report_path: Path | None = None) -> dict:
    spec = SPECS / "calculator.spec.json"
    accs = ["ACC-01", "ACC-02", "ACC-03", "ACC-04", "ACC-05", "ACC-06"]
    manifest = workspace / "app_manifest.json"
    scaffold = json.loads((workspace / "scaffold_contract.json").read_text(encoding="utf-8"))
    report = {
        "schema_version": "1.0",
        "report_id": "TACC-DRILL-001",
        "attempt_id": "DRILL-A1",
        "status": "failed",
        "exit_code": 1,
        "spec_ref": {"spec_id": "SPEC-CALC-AUTO-001", "version": 1,
                     "hash": sha256_file(spec)},
        "policy_ref": {"policy_id": "POLICY-IDEAFLOW-TACC", "version": 1,
                       "hash": sha256_file(POLICY)},
        "subject": {
            "workspace_sha256": tacc_repair.workspace_digest(workspace),
            "scaffold_revision": int(scaffold["revision"]),
            "manifest_sha256": sha256_file(manifest),
        },
        "baseline_ref": {"baseline_id": "BASELINE-DRILL", "version": 1,
                         "hash": "a" * 64, "status": "frozen"},
        "environment": {"platform": "win32", "python_version": "3.13.0",
                        "dependency_lock_sha256": ""},
        "checks": checks if checks is not None else [{
            "id": "functional_check", "status": "failed", "code": "FUNCTIONAL_FAILED",
            "message": "行为断言失败", "affected_acceptance_ids": ["ACC-01"],
            "affected_modules": ["M-02"],
        }],
        "coverage": {
            "required_acceptance_ids": accs,
            "core_acceptance_ids": accs,
            "covered_acceptance_ids": accs,
            "missing_acceptance_ids": [],
            "required_cases": 33,
            "executed_cases": 33,
            "missing_scenarios": [],
        },
        "failures": failures,
        "evidence": [],
        "started_at": "2026-12-11T00:00:00Z",
        "finished_at": "2026-12-11T00:00:30Z",
    }
    if report_path is not None:
        report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return report


class ValidateReportTest(unittest.TestCase):
    def test_passed_example_is_no_action(self):
        example = json.loads((ROOT / "contracts" / "examples" /
                              "acceptance-report.normal.json").read_text(encoding="utf-8"))
        result = tacc_repair.validate_report(
            example, workspace=ROOT, spec_path=SPECS / "calculator.spec.json",
            policy_path=POLICY, scaffold={"revision": 1})
        self.assertEqual(result["status"], "passed")

    def test_not_implemented_report_is_blocked_before_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_calculator(Path(tmp))
            report = failed_report(workspace, failures=[{
                "code": "NOT_IMPLEMENTED", "category": "environment",
                "target": "run_t_acc", "retryable": False,
            }])
            report["status"], report["exit_code"] = "error", 3
            report["checks"] = [{"id": "t_acc_complete", "status": "error",
                                 "code": "NOT_IMPLEMENTED", "message": "未接入"}]
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            provider = Provider({})
            result = tacc_repair.repair_from_report(
                workspace=workspace, report_path=path,
                spec_path=SPECS / "calculator.spec.json",
                scaffold=json.loads((workspace / "scaffold_contract.json")
                                    .read_text(encoding="utf-8")),
                profile=json.loads((SPECS / "calculator.app.json").read_text(encoding="utf-8")),
                provider=provider)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["bridge"]["final"]["reason"], "NOT_IMPLEMENTED")
            self.assertEqual([], provider.calls)

    def test_hash_mismatch_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_calculator(Path(tmp))
            report = failed_report(workspace, failures=[{
                "code": "TEST_FAILED", "category": "behavior",
                "target": "tests.test_ops.OpsTest.test_integer_addition",
                "retryable": True,
            }])
            report["subject"]["workspace_sha256"] = "b" * 64
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            provider = Provider({})
            result = tacc_repair.repair_from_report(
                workspace=workspace, report_path=path,
                spec_path=SPECS / "calculator.spec.json",
                scaffold=json.loads((workspace / "scaffold_contract.json")
                                    .read_text(encoding="utf-8")),
                profile=json.loads((SPECS / "calculator.app.json").read_text(encoding="utf-8")),
                provider=provider)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["bridge"]["final"]["reason"], "WORKSPACE_HASH_MISMATCH")
            self.assertEqual([], provider.calls)


class ClassificationTest(unittest.TestCase):
    def setUp(self):
        self.contract = json.loads(
            (ROOT / "contracts" / "examples" / "scaffold-contract.normal.json")
            .read_text(encoding="utf-8"))

    def test_contract_and_coverage_failures_are_blocked(self):
        report = {
            "checks": [{"id": "g1_engineering", "status": "failed", "code": "G1_FAILED",
                        "message": "", "affected_modules": ["M-01"]}],
            "failures": [
                {"code": "ENV_BROKEN", "category": "environment", "target": "venv",
                 "retryable": False},
                {"code": "COVERAGE_INCOMPLETE", "category": "coverage", "target": "coverage",
                 "retryable": True},
                {"code": "TEST_FAILED", "category": "behavior",
                 "target": "src/taskpad/store.py", "retryable": True},
            ],
        }
        result = tacc_repair.classify_failures(report, self.contract)
        self.assertEqual(1, len(result["repairable"]))
        self.assertEqual(2, len(result["blocked"]))
        self.assertEqual(["MOD-STORE"], result["module_hints"])

    def test_plan_targets_prefers_failure_hint(self):
        classification = {"repairable": [{"category": "behavior"}],
                          "module_hints": ["MOD-STORE"], "blocked": []}
        targets = tacc_repair.plan_targets(classification, self.contract, max_rounds=2)
        self.assertEqual("MOD-STORE", targets[0])
        self.assertNotIn("MOD-STORE", targets[1:])

    def test_integration_failure_without_hint_targets_entry_first(self):
        classification = {"repairable": [{"category": "integration"}],
                          "module_hints": [], "blocked": []}
        targets = tacc_repair.plan_targets(classification, self.contract, max_rounds=2)
        self.assertEqual("entry", targets[0])


class RepairFromReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = build_calculator(self.root)
        self.scaffold = json.loads((self.workspace / "scaffold_contract.json")
                                   .read_text(encoding="utf-8"))
        self.profile = json.loads((SPECS / "calculator.app.json").read_text(encoding="utf-8"))
        self.fixed_ops = (SPECS / "replies" / "calculator" / "ops.py").read_text(encoding="utf-8")

    def _break_ops(self) -> None:
        ops = self.workspace / "src" / "calccore" / "ops.py"
        text = ops.read_text(encoding="utf-8")
        broken = text.replace(
            "value = value + right if operator == \"+\" else value - right",
            "value = value - right if operator == \"+\" else value + right")
        self.assertNotEqual(text, broken)
        ops.write_text(broken, encoding="utf-8", newline="\n")
        manifest = json.loads((self.workspace / "app_manifest.json").read_text(encoding="utf-8"))
        assembly.write_g1_manifest(self.workspace, manifest)

    def _write_report(self, failures: list[dict], *, checks: list[dict] | None = None) -> Path:
        path = self.root / "acceptance_report.json"
        failed_report(self.workspace, failures=failures, checks=checks, report_path=path)
        return path

    def test_behavior_failure_repairs_whitelisted_module(self):
        self._break_ops()
        report_path = self._write_report([{
            "code": "TEST_FAILED", "category": "behavior",
            "target": "tests.test_ops.OpsTest.test_integer_addition",
            "retryable": True,
        }])
        provider = Provider({"repair:integration:1": {
            "target": "MOD-M-02", "code": self.fixed_ops, "notes": "修复加减写反"}})
        evidence = self.root / "evidence"
        result = tacc_repair.repair_from_report(
            workspace=self.workspace, report_path=report_path,
            spec_path=SPECS / "calculator.spec.json", scaffold=self.scaffold,
            profile=self.profile, provider=provider, evidence_dir=evidence)
        self.assertEqual("repaired", result["status"], result)
        self.assertEqual(1, len(result["bridge"]["rounds"]))
        round_record = result["bridge"]["rounds"][0]
        self.assertEqual("MOD-M-02", round_record["target"])
        self.assertTrue(round_record["tests_unchanged"])
        self.assertEqual([], round_record["checks_problems"])
        self.assertEqual([], assembly.verify_g1_manifest(self.workspace))
        bridge = json.loads((evidence / "report_bridge.json").read_text(encoding="utf-8"))
        self.assertEqual("repaired", bridge["final"]["status"])
        self.assertEqual("MOD-M-02", bridge["targets"][0])

    def test_test_mutation_guard_is_enforced(self):
        self._break_ops()
        report_path = self._write_report([{
            "code": "TEST_FAILED", "category": "behavior",
            "target": "tests.test_ops.OpsTest.test_integer_addition", "retryable": True,
        }])
        provider = Provider({"repair:integration:1": {
            "target": "MOD-M-02", "code": self.fixed_ops}})
        with mock.patch.object(repair, "verify_tests_unchanged",
                               return_value=["tests/test_ops.py"]):
            with self.assertRaisesRegex(repair.RepairError, "TEST_MUTATION"):
                repair.apply_integration_repair(
                    self.workspace, self.scaffold, {"failures": []},
                    lambda system, user: provider(system, user, "repair:integration:1"),
                    round_no=1, preferred_target="MOD-M-02")

    def test_preferred_target_mismatch_is_rejected(self):
        with self.assertRaisesRegex(repair.RepairError, "BAD_TARGET"):
            repair.apply_integration_repair(
                self.workspace, self.scaffold, {},
                lambda system, user: {"target": "entry", "code": "print(1)\n"},
                round_no=1, preferred_target="MOD-M-02")

    def test_repair_purges_stale_bytecode(self):
        cache = self.workspace / "src" / "calccore" / "__pycache__"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "ops.cpython-313.pyc").write_bytes(b"stale")
        repair.apply_integration_repair(
            self.workspace, self.scaffold, {},
            lambda system, user: {"target": "MOD-M-02", "code": self.fixed_ops},
            round_no=1, preferred_target="MOD-M-02")
        self.assertFalse(cache.exists())

    def test_provider_failure_is_recorded_not_raised(self):
        self._break_ops()
        report_path = self._write_report([{
            "code": "TEST_FAILED", "category": "behavior",
            "target": "tests.test_ops.OpsTest.test_integer_addition", "retryable": True,
        }])
        evidence = self.root / "evidence"
        result = tacc_repair.repair_from_report(
            workspace=self.workspace, report_path=report_path,
            spec_path=SPECS / "calculator.spec.json", scaffold=self.scaffold,
            profile=self.profile, provider=Provider({}), evidence_dir=evidence)
        self.assertEqual("failed", result["status"])
        self.assertEqual("provider_error",
                         result["bridge"]["rounds"][0]["result"])
        self.assertTrue((evidence / "report_bridge.json").is_file())

    def test_exhausted_rounds_do_not_fake_pass(self):
        self._break_ops()
        report_path = self._write_report(
            [{"code": "TEST_FAILED", "category": "integration",
              "target": "headless", "retryable": True}],
            checks=[{"id": "anti_shell", "status": "failed", "code": "SHELL_ENTRY",
                     "message": "入口调用链失败", "affected_modules": []}])
        entry_text = (self.workspace / "main.py").read_text(encoding="utf-8")
        parser_text = (self.workspace / "src" / "calccore" / "parser.py").read_text(
            encoding="utf-8")
        provider = Provider({
            "repair:integration:1": {"target": "entry", "code": entry_text},
            "repair:integration:2": {"target": "MOD-M-01", "code": parser_text},
        })
        result = tacc_repair.repair_from_report(
            workspace=self.workspace, report_path=report_path,
            spec_path=SPECS / "calculator.spec.json", scaffold=self.scaffold,
            profile=self.profile, provider=provider, max_rounds=2)
        self.assertEqual("failed", result["status"])
        self.assertIn("最大返修轮次", result["detail"])
        self.assertEqual(2, len(result["bridge"]["rounds"]))
        self.assertEqual([], [r for r in result["bridge"]["rounds"]
                              if r.get("checks_problems") == []])

    def test_blocked_report_never_calls_provider(self):
        report_path = self._write_report([{
            "code": "COVERAGE_INCOMPLETE", "category": "coverage",
            "target": "coverage", "retryable": True,
        }])
        provider = Provider({})
        result = tacc_repair.repair_from_report(
            workspace=self.workspace, report_path=report_path,
            spec_path=SPECS / "calculator.spec.json", scaffold=self.scaffold,
            profile=self.profile, provider=provider)
        self.assertEqual("blocked", result["status"])
        self.assertEqual([], provider.calls)


class BaselineToolTest(unittest.TestCase):
    def test_freeze_baseline_outside_workspace(self):
        import tacc_baseline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = build_calculator(root)
            out = root / "BASELINE.json"
            baseline = tacc_baseline.freeze_baseline(
                workspace=workspace, cases=workspace / "tests" / "t_acc_cases.json",
                spec=SPECS / "calculator.spec.json", policy=POLICY, out=out,
                approved_by="human:member6", reason="演练冻结")
            self.assertTrue(out.is_file())
            self.assertEqual("frozen", "frozen")
            self.assertTrue(baseline["protected_files"])
            self.assertEqual("human:member6", baseline["approval"]["approved_by"])
            self.assertEqual(baseline["case_manifest_hash"],
                             sha256_file(workspace / "tests" / "t_acc_cases.json"))

    def test_baseline_inside_workspace_or_without_approver_rejected(self):
        import tacc_baseline

        with tempfile.TemporaryDirectory() as tmp:
            workspace = build_calculator(Path(tmp))
            with self.assertRaisesRegex(ValueError, "工程目录之外"):
                tacc_baseline.freeze_baseline(
                    workspace=workspace,
                    cases=workspace / "tests" / "t_acc_cases.json",
                    spec=SPECS / "calculator.spec.json", policy=POLICY,
                    out=workspace / "BASELINE.json", approved_by="human:member6")
            with self.assertRaisesRegex(ValueError, "审批人"):
                tacc_baseline.freeze_baseline(
                    workspace=workspace,
                    cases=workspace / "tests" / "t_acc_cases.json",
                    spec=SPECS / "calculator.spec.json", policy=POLICY,
                    out=Path(tmp) / "BASELINE.json", approved_by=" ")


if __name__ == "__main__":
    unittest.main()
