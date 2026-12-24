"""受控测试修订、基线升版与恢复绑定的生产路径回归。"""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "modules/orchestrator/python", ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import agent
import agentic_executor as executor
import t_acc_pipeline
from tacc import baseline as baseline_tools
from tests.test_run_t_acc import POLICY, build_sample_project


def frozen_sample(root):
    workspace, raw_spec = build_sample_project(root)
    spec = workspace / "spec.json"
    spec.write_bytes(raw_spec.read_bytes())
    state = t_acc_pipeline.ensure_baseline(workspace, spec)
    if state.get("status") != "frozen":
        raise AssertionError(state)
    return workspace, spec, state


def reviewed_revision(workspace, original, candidate):
    return executor._save_test_revision(
        workspace, {"task_id": "T5T"}, {"test_file": "tests/test_calc.py"},
        original, candidate, {"category": "test_error", "reasons": ["等价断言写法"]},
        "人工复核确认测试修订未弱化验收",
        status="reviewed", review_result="人工复核确认未弱化验收",
        source="reviewed_test_revision",
        manual_participation="人工确认实际差异，非流水线自动修复")


class TestRevisionBaselineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_reviewed_test_revision_upgrades_to_v2_and_new_attempt(self):
        workspace, spec, baseline = frozen_sample(self.root)
        v1 = Path(baseline["path"])
        v1_bytes = v1.read_bytes()
        test_file = workspace / "tests/test_calc.py"
        original = test_file.read_bytes()
        candidate = original.replace(b"self.assertEqual(add(2, 3), 5)",
                                     b"self.assertEqual(add(2, 3), 2 + 3)")
        self.assertNotEqual(original, candidate)
        record_path = reviewed_revision(workspace, original, candidate)
        self.assertTrue(Path(record_path).is_file())
        test_file.write_bytes(candidate)

        runtime = agent.RealtimeAgent(workspace, mock=True,
                                      upload_path=self.root / "upload.json")
        self.addCleanup(runtime.close)
        pending = runtime._baseline_drift_review(baseline)
        self.assertIsNotNone(pending)
        self.assertEqual(pending["status"], "pending_approval", pending)
        self.assertEqual(pending["candidate"]["version"], 2)
        self.assertEqual(pending["diff_summary"]["modified"], ["tests/test_calc.py"])
        self.assertEqual(pending["changed_tests"][0]["path"], "tests/test_calc.py")
        self.assertEqual(v1.read_bytes(), v1_bytes, "旧 baseline-v1 不得被改写")
        v2 = v1.with_name("baseline-v2.json")
        self.assertFalse(v2.exists(), "审批前不得生成新版基线")

        runtime._tacc_baseline = pending
        snap = runtime.snapshot()["baseline_approval"]
        self.assertTrue(snap["required"])
        self.assertEqual(snap["modified_tests"], ["tests/test_calc.py"])
        self.assertEqual(snap["changed_files"], ["tests/test_calc.py"])
        self.assertEqual(snap["baseline_version"], 2)
        runtime.delivery_checks = {"t_acc": {"status": "passed"}}
        runtime._verification_pin = {"workspace_hash": "old"}
        runtime._open_gate("baseline_approval", runtime.iteration_id,
                           pending["detail"], reason=pending["error"])
        runtime.approve_baseline(runtime.iteration_id, {
            "approved_by": "human:test", "reason": "确认测试修订未弱化验收"})

        self.assertTrue(v2.is_file())
        child = json.loads(v2.read_bytes())
        self.assertEqual(child["version"], 2)
        self.assertEqual(child["parent_hash"], hashlib.sha256(v1_bytes).hexdigest())
        self.assertEqual(child["approval"]["approved_by"], "human:test")
        self.assertEqual(child["approval_reason"], "确认测试修订未弱化验收")
        self.assertEqual(child["diff_summary"]["modified"], ["tests/test_calc.py"])
        self.assertEqual(v1.read_bytes(), v1_bytes)
        self.assertIsNone(runtime.delivery_checks, "旧验收证据必须失效")
        self.assertIsNone(runtime._verification_pin)
        approved = runtime._tacc_baseline
        self.assertEqual((approved["status"], approved["version"]), ("frozen", 2))
        self.assertIsNone(runtime._baseline_drift_review(approved))

        result = t_acc_pipeline.run_t_acc(workspace, spec_path=spec,
                                          attempt=1, baseline=approved)
        self.assertEqual((result["status"], result["exit_code"]), ("passed", 0), result)
        self.assertTrue(Path(result["report_path"]).is_file())

    def test_unreviewed_or_non_test_change_never_upgrades(self):
        workspace, spec, baseline = frozen_sample(self.root)
        v1 = Path(baseline["path"])
        v2 = v1.with_name("baseline-v2.json")
        test_file = workspace / "tests/test_calc.py"
        original = test_file.read_bytes()
        candidate = original.replace(b"self.assertEqual(add(2, 3), 5)",
                                     b"self.assertEqual(add(2, 3), 2 + 3)")
        test_file.write_bytes(candidate)

        runtime = agent.RealtimeAgent(workspace, mock=True,
                                      upload_path=self.root / "upload.json")
        self.addCleanup(runtime.close)
        unreviewed = runtime._baseline_drift_review(baseline)
        self.assertEqual(unreviewed["status"], "unreviewed", unreviewed)
        self.assertIn("缺少已复核修订记录", unreviewed["detail"])
        self.assertFalse(v2.exists())

        reviewed_revision(workspace, original, candidate)
        self.assertEqual(runtime._baseline_drift_review(baseline)["status"],
                         "pending_approval")
        spec.write_text(json.dumps({**json.loads(spec.read_text(encoding="utf-8")),
                                    "acceptance": [{"id": "ACC-E2E", "text": "被篡改"}]},
                                   ensure_ascii=False), encoding="utf-8")
        changed = runtime._baseline_drift_review(baseline)
        self.assertEqual(changed["status"], "unreviewed", changed)
        self.assertIn("spec.json", changed["detail"])
        self.assertFalse(v2.exists())

        policy = self.root / "policy.json"
        raw = json.loads(POLICY.read_text(encoding="utf-8"))
        raw["version"] = raw.get("version", 1) + 1
        policy.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不得更换考纲"):
            baseline_tools.baseline_candidate(workspace, v1, spec_path=spec, policy_path=policy)

    def test_baseline_drift_failure_never_dispatches_code_repair(self):
        runtime = agent.RealtimeAgent(self.root, mock=True,
                                      upload_path=self.root / "upload.json")
        self.addCleanup(runtime.close)
        drift = {"code": "BASELINE_DRIFT", "category": "contract",
                 "target": "tests/test_server.py", "expected": "a", "actual": "b"}
        report = {"status": "failed", "exit_code": 1, "failures": [drift]}
        classes = runtime._classify_t_acc_failures(report)
        self.assertEqual(len(classes["groups"]["baseline"]), 1)
        self.assertEqual(classes["input_blockers"], 1)
        self.assertFalse(classes["code_repairable"])
        self.assertFalse(runtime._schedule_t_acc_repair("基线漂移", t_acc=report))
        self.assertFalse([key for key in runtime.tasks if key.startswith("T-ACC-R")])
        self.assertEqual(runtime._t_acc_round, 0)

        mixed = {"status": "failed", "exit_code": 1, "failures": [
            drift,
            {"code": "ASSERT", "category": "behavior", "target": "tests/test_a.py"}]}
        classes = runtime._classify_t_acc_failures(mixed)
        self.assertEqual(classes["input_blockers"], 1)
        self.assertFalse(classes["code_repairable"])
        self.assertFalse(runtime._schedule_t_acc_repair("混合失败", t_acc=mixed))
        self.assertFalse([key for key in runtime.tasks if key.startswith("T-ACC-R")])

        for category in ("environment", "contract", "coverage"):
            report = {"status": "failed", "exit_code": 1, "failures": [
                {"code": "X", "category": category}]}
            classes = runtime._classify_t_acc_failures(report)
            self.assertGreater(classes["input_blockers"], 0, category)
            self.assertFalse(classes["code_repairable"], category)
        behavior = {"status": "failed", "exit_code": 1, "failures": [
            {"code": "ASSERT", "category": "behavior"}]}
        self.assertTrue(runtime._classify_t_acc_failures(behavior)["code_repairable"])
        integration = {"status": "failed", "exit_code": 1, "failures": [
            {"code": "MODULE_NOT_CALLED", "category": "integration"}]}
        self.assertTrue(runtime._classify_t_acc_failures(integration)["code_repairable"])
        mixed_integration = {"status": "failed", "exit_code": 1, "failures": [
            drift, {"code": "MODULE_NOT_CALLED", "category": "integration"}]}
        self.assertFalse(runtime._classify_t_acc_failures(mixed_integration)["code_repairable"])

    def test_ensure_baseline_records_real_actor(self):
        workspace, spec, state = frozen_sample(self.root / "auto")
        data = json.loads(Path(state["path"]).read_bytes())
        self.assertEqual(data["approval"]["approved_by"], "policy:ideaflow-auto-freeze")
        self.assertNotEqual(data["approval"]["approved_by"], "human:成员4")
        self.assertTrue(data["approval"]["reason"])

        workspace, raw_spec = build_sample_project(self.root / "manual")
        spec = workspace / "spec.json"
        spec.write_bytes(raw_spec.read_bytes())
        explicit = t_acc_pipeline.ensure_baseline(
            workspace, spec, approved_by="human:tester", reason="人工冻结")
        data = json.loads(Path(explicit["path"]).read_bytes())
        self.assertEqual(data["approval"]["approved_by"], "human:tester")
        self.assertEqual(data["approval"]["reason"], "人工冻结")

    def test_restore_does_not_silently_refresh_scaffold_binding(self):
        spec = json.loads((ROOT / "cases/specs/wordcount.spec.json").read_bytes())
        app = agent.RealtimeAgent(self.root, mock=True,
                                  upload_path=self.root / "upload.json")
        self.addCleanup(app.close)
        build = executor.prepare_agentic(self.root, spec)
        app._build, app.spec = build, spec
        app._input_pin = {"spec_hash": "old"}
        app.delivery_checks = {"t_acc": {"status": "passed"}}
        app._verification_pin = {"workspace_hash": "old"}
        state = app.export_state()

        stale = copy.deepcopy(state)
        stale["_build"]["scaffold"]["contract_hash"] = "stale-hash"
        runtime = agent.RealtimeAgent(self.root, mock=True,
                                      upload_path=self.root / "upload.json")
        self.addCleanup(runtime.close)
        runtime.restore_state(stale)
        self.assertEqual(runtime._input_pin, {"spec_hash": "old"})
        self.assertEqual(runtime.recovery_diagnostics["status"], "migration_required")
        self.assertIn("contract_hash", runtime.recovery_diagnostics["changed_fields"])
        self.assertIsNone(runtime.delivery_checks)
        self.assertIsNone(runtime._verification_pin)
        self.assertTrue(runtime.global_paused)
        self.assertTrue(runtime.last_error.startswith("SCAFFOLD_MIGRATION_REQUIRED"))
        self.assertEqual(runtime.snapshot()["recovery_diagnostics"]["status"],
                         "migration_required")

        unchanged = agent.RealtimeAgent(self.root, mock=True,
                                        upload_path=self.root / "upload.json")
        self.addCleanup(unchanged.close)
        unchanged.restore_state(state)
        self.assertIsNone(unchanged.recovery_diagnostics)
        self.assertEqual(unchanged._input_pin, {"spec_hash": "old"})
        self.assertEqual(unchanged.delivery_checks, {"t_acc": {"status": "passed"}})

        failed = agent.RealtimeAgent(self.root, mock=True,
                                     upload_path=self.root / "upload.json")
        self.addCleanup(failed.close)
        with patch.object(agent.scaffold_contract, "build_scaffold_contract",
                          side_effect=RuntimeError("boom")):
            failed.restore_state(state)
        self.assertEqual(failed.recovery_diagnostics["status"], "failed")
        self.assertIn("boom", failed.recovery_diagnostics["error"])
        self.assertTrue(failed.last_error.startswith("RECOVERY_MIGRATION_FAILED"))
        self.assertIsNone(failed.delivery_checks)
        self.assertIsNone(failed._verification_pin)
        self.assertTrue(failed.global_paused)


if __name__ == "__main__":
    unittest.main()
