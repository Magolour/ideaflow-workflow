import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from t_acc_pipeline import (MAX_T_ACC_REPAIR_ROUNDS, control_root, ensure_baseline,
                            run_t_acc)  # noqa: E402

RUNNER = """import json, sys
from pathlib import Path
args = sys.argv[1:]
out = Path(args[args.index('--out') + 1])
(out.parent / 'args.json').write_text(json.dumps(args), encoding='utf-8')
out.write_text(json.dumps({{
    'schema': 'ideaflow-acceptance/v1',
    'status': '{status}',
    'exit_code': {code},
    'failures': {failures},
}}), encoding='utf-8')
sys.exit({code})
"""


class TAccPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.out = self.root / "project"
        self.out.mkdir()
        self.runner_path = None
        # 有清单才算进入 T-ACC 阶段
        (self.out / "app_manifest.json").write_text('{"app_type": "cli"}', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, code=0, status="passed", failures="[]"):
        path = self.root / "run_t_acc.py"
        path.write_text(RUNNER.format(code=code, status=status, failures=failures),
                        encoding="utf-8")
        self.runner_path = path
        return path

    def go(self, **kwargs):
        """用假门禁脚本跑一次，避免真的去调仓库里的 run_t_acc.py。"""
        with patch("t_acc_pipeline.resolve_runner", return_value=self.runner_path):
            return run_t_acc(self.out, **kwargs)

    def frozen_baseline(self):
        path = control_root(self.out) / "baseline" / "baseline-v1.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"version": 1, "baseline_id": "B-1"}', encoding="utf-8")
        return path

    def test_missing_runner_degrades_outside_the_project(self):
        result = self.go()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["category"], "missing_runner")
        self.assertFalse((self.out / "acceptance_report.json").exists())
        self.assertTrue(Path(result["report_path"]).is_file())
        self.assertTrue(Path(result["attempt_dir"]).is_dir())

    def test_project_without_gate_inputs_is_skipped(self):
        (self.out / "app_manifest.json").unlink()
        self.runner()
        result = self.go()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["category"], "missing_inputs")

    def test_exit_zero_passes_and_keeps_gate_report_intact(self):
        self.runner(code=0, status="passed")
        self.frozen_baseline()
        result = self.go()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["exit_code"], 0)
        saved = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
        # 管道元信息不能回写进门禁报告
        self.assertEqual(set(saved), {"schema", "status", "exit_code", "failures"})

    def test_exit_one_is_repairable_and_carries_failures(self):
        self.runner(code=1, status="failed",
                    failures='[{"code": "CASE_FAILED", "target": "ACC-01"}]')
        self.frozen_baseline()
        result = self.go()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["repair_eligible"])
        self.assertEqual(result["failures"][0]["code"], "CASE_FAILED")
        self.assertEqual(result["repair_rounds_max"], MAX_T_ACC_REPAIR_ROUNDS)

    def test_exit_two_is_input_error_not_repairable(self):
        self.runner(code=2, status="error")
        self.frozen_baseline()
        result = self.go()
        self.assertEqual(result["status"], "input_error")
        self.assertFalse(result["repair_eligible"])

    def test_exit_three_is_internal_error_not_repairable(self):
        self.runner(code=3, status="error")
        self.frozen_baseline()
        result = self.go()
        self.assertEqual(result["status"], "internal_error")
        self.assertFalse(result["repair_eligible"])

    def test_baseline_is_frozen_outside_project_and_passed_to_runner(self):
        self.runner()
        baseline = self.frozen_baseline()
        result = self.go()
        args = json.loads((Path(result["attempt_dir"]) / "args.json").read_text(encoding="utf-8"))
        self.assertIn("--baseline", args)
        passed = Path(args[args.index("--baseline") + 1])
        self.assertEqual(passed, baseline.resolve())
        self.assertNotIn(self.out.resolve(), passed.parents)

    def test_each_attempt_gets_its_own_directory(self):
        self.runner()
        self.frozen_baseline()
        first = self.go(attempt=1)
        second = self.go(attempt=1)
        self.assertNotEqual(first["attempt_dir"], second["attempt_dir"])
        self.assertTrue(Path(first["report_path"]).is_file())
        self.assertTrue(Path(second["report_path"]).is_file())

    def test_missing_spec_blocks_before_calling_the_gate(self):
        self.runner()
        result = self.go()
        self.assertEqual(result["status"], "input_error")
        self.assertIn("基线未冻结", result["detail"])

    def test_ensure_baseline_reuses_frozen_file(self):
        path = self.frozen_baseline()
        state = ensure_baseline(self.out)
        self.assertEqual(state["status"], "frozen")
        self.assertTrue(state["reused"])
        self.assertEqual(Path(state["path"]), path.resolve())

    def test_ensure_baseline_without_spec_is_reported(self):
        state = ensure_baseline(self.out)
        self.assertNotEqual(state["status"], "frozen")
        self.assertIsNone(state["path"])


if __name__ == "__main__":
    unittest.main()
