"""工作台入口联调：样例规格能被编排器 /api/start 导入，任务与骨架图纸一一对齐。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import codegen  # noqa: E402
import entry  # noqa: E402
import scaffold_contract as sc  # noqa: E402
import spec_gate  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def load_spec(name: str) -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


class WorkbenchEntryTest(unittest.TestCase):
    def test_specs_are_importable_by_the_orchestrator(self):
        for name in ("calculator", "wordcount"):
            with self.subTest(spec=name):
                spec = load_spec(name)
                self.assertEqual([], sc.validate_contract(spec, "spec.schema.json"))
                spec_gate.validate_spec_review(spec)
                with tempfile.TemporaryDirectory() as tmp:
                    started = entry.parse_start(spec, Path(tmp) / "requirements", "v1")
                self.assertTrue(started.plan_id.startswith("PLAN-"))
                self.assertEqual(started.spec["spec_id"], spec["spec_id"])
                kinds = {task.get("kind", "code") for task in started.tasks}
                self.assertIn("code", kinds)
                self.assertIn("test", kinds, "计划应包含 T{n}T 测试任务（真单测由成员 4 接）")

    def test_plan_code_tasks_match_scaffold_modules(self):
        for name in ("calculator", "wordcount"):
            with self.subTest(spec=name):
                spec = load_spec(name)
                contract = sc.build_scaffold_contract(spec)
                with tempfile.TemporaryDirectory() as tmp:
                    started = entry.parse_start(spec, Path(tmp) / "requirements", "v1")
                code_tasks = {task["task_id"]: task for task in started.tasks
                              if task.get("kind", "code") == "code"}
                self.assertEqual(set(code_tasks),
                                 {module["task_id"] for module in contract["modules"]})
                for module in contract["modules"]:
                    task = code_tasks[module["task_id"]]
                    self.assertIn(module["file_path"], task["write_paths"])
                    self.assertIs(codegen.match_module(contract, task), module)

    def test_spec_review_is_self_consistent(self):
        spec = load_spec("calculator")
        self.assertEqual(spec["review"]["status"], "approved")
        self.assertEqual(spec_gate.spec_body_hash(spec), spec["hash"])
        broken = json.loads(json.dumps(spec))
        broken["architecture"] = broken["architecture"] + "（改动正文）"
        with self.assertRaises(spec_gate.SpecGateError):
            spec_gate.validate_spec_review(broken)


if __name__ == "__main__":
    unittest.main()
