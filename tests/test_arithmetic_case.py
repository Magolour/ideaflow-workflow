"""端到端执行案例：300 道四则运算，验证执行链路可重复、有证据。"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

from test_api_gaps import (  # noqa: E402
    ROOT, approve_plan, get_json, post_json, running_server, wait_for_progress,
)

EVAL = ROOT / "eval"


class ArithmeticCaseTest(unittest.TestCase):
    """真实跑 300 题：命令执行、退出码、输出摘要、交付判定都要对得上。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        for name in ("arith_check.py", "arith_ref.py"):
            shutil.copy2(EVAL / name, self.out / name)

    def test_300_cases_run_and_record_evidence(self):
        tasks = {"tasks": [{
            "task_id": "T1", "name": "300 题四则运算", "deliverable": "测试结果",
            "acceptance_items": ["cmd: python -B arith_check.py --target arith_ref.py --count 300"],
            "suggested_role": "ai", "priority": "high",
        }]}
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", tasks)["progress"]
            approve_plan(base)
            pending = wait_for_progress(base, lambda p: p["status"] == "delivery_pending")

        item = pending["delivery"]["items"][0]
        self.assertEqual(item["acceptance"], "passed")

        evidence = pending["tasks"][0]["evidence"][0]
        self.assertEqual(evidence["exit_code"], 0)

        payload = json.loads(
            (self.out / "artifacts" / evidence["artifact_id"] / "evidence.json")
            .read_text(encoding="utf-8"))
        self.assertIn("300/300 passed", payload["stdout_tail"])
        self.assertGreater(payload["duration_ms"], 0)
        self.assertIn("arith_check.py", payload["command"])

    def test_broken_implementation_fails(self):
        broken = self.out / "arith_ref.py"
        broken.write_text(
            "def evaluate(expression):\n    return 0\n", encoding="utf-8")
        tasks = {"tasks": [{
            "task_id": "T1", "name": "故意算错", "deliverable": "测试结果",
            "acceptance_items": ["cmd: python -B arith_check.py --target arith_ref.py --count 300"],
            "suggested_role": "ai", "priority": "high",
        }]}
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", tasks)["progress"]
            approve_plan(base)
            state = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")

        evidence = state["tasks"][0]["evidence"][0]
        self.assertNotEqual(evidence["exit_code"], 0)
        payload = json.loads(
            (self.out / "artifacts" / evidence["artifact_id"] / "evidence.json")
            .read_text(encoding="utf-8"))
        tail = payload["stdout_tail"]
        self.assertRegex(tail, r"\d+/300 passed")
        self.assertNotIn("300/300 passed", tail, "算错的实现不应全过")


class DemoSpecTest(unittest.TestCase):
    """演示用规格：能被规格门禁放行，且把 300 题命令带到测试任务上。"""

    def test_demo_spec_passes_gate_and_carries_command(self):
        sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))
        from plan_adapter import plan_from_spec
        from spec_gate import validate_spec_review

        spec = json.loads((ROOT / "eval" / "cases" / "arith_spec.json")
                          .read_text(encoding="utf-8"))
        validate_spec_review(spec)

        plan = plan_from_spec(spec)
        tasks = {task["task_id"]: task for task in plan["tasks"]}
        self.assertIn("cmd: python -B arith_check.py --target arith.py --count 300",
                      tasks["T1T"]["acceptance_items"])
        self.assertFalse(any(str(item).startswith("cmd:")
                             for item in tasks["T1"]["acceptance_items"]))


if __name__ == "__main__":
    unittest.main()
