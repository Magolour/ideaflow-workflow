import json
import sys
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "contracts" / "v2"
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from plan_adapter import plan_from_spec  # noqa: E402


def load_schema(name: str) -> dict:
    return json.loads((V2 / name).read_text(encoding="utf-8"))


def inline(node, by_file):
    if isinstance(node, dict):
        if "$ref" in node:
            file_name, _, fragment = node["$ref"].partition("#")
            target = by_file[file_name]
            for part in [p for p in fragment.split("/") if p]:
                target = target[part]
            return inline(target, by_file)
        return {key: inline(value, by_file) for key, value in node.items()}
    if isinstance(node, list):
        return [inline(item, by_file) for item in node]
    return node


class PlanAdapterTest(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(
            (ROOT / "contracts" / "examples" / "spec.normal.json").read_text(encoding="utf-8")
        )

    def test_plan_from_spec(self):
        plan = plan_from_spec(self.spec, created_at="2026-11-20T11:00:00+08:00")
        self.assertEqual(plan["spec_ref"]["spec_id"], self.spec["spec_id"])
        self.assertEqual(plan["tasks"][0]["task_id"], "T1")
        self.assertEqual(plan["tasks"][0]["design_refs"], ["M-01"])
        self.assertIn("R-01", plan["tasks"][0]["requirement_refs"])
        self.assertEqual(plan["status"], "draft")

    def test_plan_matches_schema(self):
        plan = plan_from_spec(self.spec, created_at="2026-11-20T11:00:00+08:00")
        files = {
            "enums.schema.json": load_schema("enums.schema.json"),
            "plan.schema.json": load_schema("plan.schema.json"),
        }
        validator = Draft202012Validator(inline(files["plan.schema.json"], files))
        self.assertEqual([], sorted(validator.iter_errors(plan), key=str))

    def test_empty_modules_rejected(self):
        with self.assertRaises(ValueError):
            plan_from_spec({"spec_id": "SPEC-1", "version": 1, "modules": []})

    def test_human_role_requires_review(self):
        spec = json.loads(json.dumps(self.spec))
        spec["modules"][0]["suggested_role"] = "human"
        plan = plan_from_spec(spec)
        self.assertTrue(plan["tasks"][0]["review_required"])

    def test_acceptance_command_moves_to_test_task(self):
        spec = json.loads(json.dumps(self.spec))
        spec["modules"][0]["acceptance_items"] = [
            "完成四则运算求值", "cmd: python -m pytest -q"]
        plan = plan_from_spec(spec)
        tasks = {task["task_id"]: task for task in plan["tasks"]}

        self.assertEqual(tasks["T1"]["acceptance_items"], ["完成四则运算求值"])
        self.assertIn("cmd: python -m pytest -q", tasks["T1T"]["acceptance_items"])
        self.assertEqual(tasks["T1T"]["kind"], "test")

    def test_test_task_defaults_to_syntax_check(self):
        spec = json.loads(json.dumps(self.spec))
        spec["modules"][0]["write_paths"] = ["arith.py"]
        spec["modules"][0]["acceptance_items"] = ["实现 evaluate(expression)"]
        plan = plan_from_spec(spec)
        tasks = {task["task_id"]: task for task in plan["tasks"]}

        self.assertIn("cmd: python -B -m py_compile arith.py", tasks["T1T"]["acceptance_items"])
        self.assertEqual(tasks["T1R"]["kind"], "review")

    def test_empty_paths_keep_reviews_for_core_acceptance_and_human_nodes(self):
        for role, acceptance in (("ai", "实现核心流程"), ("human", "记录结果")):
            with self.subTest(role=role):
                module = self.spec["modules"][0]
                module.update(write_paths=[], suggested_role=role, acceptance_items=[acceptance])
                tasks = {task["task_id"]: task for task in plan_from_spec(self.spec)["tasks"]}
                self.assertEqual(tasks["T1R"]["kind"], "review")
                self.assertEqual(tasks["T1R"]["depends_on"], ["T1T"])

    def test_empty_code_paths_get_unique_codegen_targets_and_compile_checks(self):
        from codegen import target_path

        first = self.spec["modules"][0]
        self.spec["modules"].append({**first, "id": "M-02", "name": "统计模块"})
        for module in self.spec["modules"]:
            module["write_paths"] = []
            module["acceptance_items"] = ["记录执行结果"]
        tasks = {task["task_id"]: task for task in plan_from_spec(self.spec)["tasks"]}
        paths = []
        for task_id, task in tasks.items():
            if task["kind"] == "code":
                path = target_path(task)
                self.assertEqual(task["write_paths"], [path])
                self.assertIn(f"cmd: python -B -m py_compile {path}",
                              tasks[f"{task_id}T"]["acceptance_items"])
                paths.append(path)
        self.assertGreaterEqual(len(paths), 2)
        self.assertEqual(len(set(paths)), len(paths))
        self.assertFalse(any(task["kind"] == "review" for task in tasks.values()))

    def test_model_plan_with_empty_paths_compiles_the_distinct_fallback_targets(self):
        from unittest.mock import patch

        from plan_adapter import plan_from_spec_llm

        module = self.spec["modules"][0]
        module["write_paths"] = []
        module["acceptance_items"] = ["记录执行结果"]
        data = {"tasks": [
            {"task_id": f"T-{index}", "name": f"实现功能 {index}", "estimate_days": 0.5,
             "design_refs": [module["id"]], "write_paths": []}
            for index in range(1, 3)
        ]}
        with patch("plan_adapter.chat_json", return_value=data):
            tasks = {task["task_id"]: task for task in plan_from_spec_llm(self.spec)["tasks"]}

        for index in range(1, 3):
            self.assertEqual(tasks[f"T-{index}"]["write_paths"], [f"t-{index}.py"])
            self.assertIn(f"cmd: python -B -m py_compile t-{index}.py",
                          tasks[f"T-{index}T"]["acceptance_items"])
        self.assertFalse(any(task["kind"] == "review" for task in tasks.values()))

    def test_multi_py_module_splits_one_file_per_task(self):
        spec = json.loads(json.dumps(self.spec))
        spec["modules"][0]["write_paths"] = ["arith.py", "ops.py", "io.py"]
        spec["modules"][0]["acceptance_items"] = ["实现计算入口"]
        plan = plan_from_spec(spec)
        code_tasks = [t for t in plan["tasks"] if t["kind"] == "code"]

        self.assertEqual(len(code_tasks), 3)
        for task in code_tasks:
            py_paths = [p for p in task["write_paths"] if p.endswith(".py")]
            self.assertEqual(len(py_paths), 1)

    def test_cross_task_same_py_rejected(self):
        spec = json.loads(json.dumps(self.spec))
        module = spec["modules"][0]
        spec["modules"] = [module, {**module, "id": "M-02", "name": "第二模块"}]
        module["write_paths"] = ["arith.py"]
        spec["modules"][1]["write_paths"] = ["arith.py"]
        spec["modules"][1]["depends_on"] = []

        with self.assertRaises(ValueError):
            plan_from_spec(spec)

    def test_spec_command_wins_over_rewritten_copy(self):
        from plan_adapter import _attach_test_review

        tasks = [{"task_id": "T1", "name": "四则运算", "kind": "code",
                  "design_refs": ["M-01"], "write_paths": [],
                  "acceptance_items": ["cmd: python check.py --count 300 全部通过"],
                  "suggested_role": "ai"}]
        result = _attach_test_review(tasks, {"M-01": ["python check.py --count 300"]})
        test_task = next(task for task in result if task["task_id"] == "T1T")

        self.assertIn("cmd: python check.py --count 300", test_task["acceptance_items"])
        self.assertFalse(any("全部通过" in str(item) for item in test_task["acceptance_items"]))
        self.assertEqual(tasks[0]["acceptance_items"], ["完成 四则运算"])

    def test_human_task_test_has_no_default_command(self):
        spec = json.loads(json.dumps(self.spec))
        spec["modules"][0]["write_paths"] = ["arith.py"]
        spec["modules"][0]["suggested_role"] = "human"
        plan = plan_from_spec(spec)
        tasks = {task["task_id"]: task for task in plan["tasks"]}

        self.assertFalse(any(str(item).startswith("cmd:")
                             for item in tasks["T1T"]["acceptance_items"]))


if __name__ == "__main__":
    unittest.main()
