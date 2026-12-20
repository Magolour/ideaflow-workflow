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
import workbench_tacc  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def load_spec(name: str) -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


class WorkbenchEntryTest(unittest.TestCase):
    def test_import_rejects_invalid_categories_before_planning(self):
        spec = load_spec('wordcount')
        row = spec['acceptance'][-1]
        row['categories'] = ['normal']
        spec['hash'] = spec_gate.spec_body_hash(spec)
        audit = spec['review']['audit']
        spec['review']['spec_ref']['hash'] = audit['spec_ref']['hash'] = spec['hash']
        audit['hash'] = spec_gate._digest({key: audit[key] for key in ('spec_ref', 'issues', 'checks')})
        spec_gate.validate_spec_review(spec)
        with tempfile.TemporaryDirectory() as tmp:
            for validate in (entry.validate_imported_spec,
                             lambda data: entry.parse_start(data, Path(tmp), 'v1')):
                with self.assertRaises(spec_gate.SpecGateError) as caught:
                    validate(spec)
                self.assertEqual(caught.exception.code, 'CATEGORY_REASON_MISSING')
                self.assertEqual(caught.exception.status, 422)
                self.assertIn(row['id'], str(caught.exception))
                self.assertIn('category_reasons', str(caught.exception))

    def test_import_accepts_standard_and_declared_categories(self):
        for name in ('calculator.standard', 'wordcount', 'jiaowu'):
            with self.subTest(spec=name):
                spec = load_spec(name)
                self.assertIs(entry.validate_imported_spec(spec), spec)

    def test_specs_are_importable_by_the_orchestrator(self):
        for name in ("calculator", "calculator.standard", "wordcount"):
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
        for name in ("calculator", "calculator.standard", "wordcount"):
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
        for name in ("calculator", "calculator.standard"):
            with self.subTest(spec=name):
                spec = load_spec(name)
                self.assertEqual(spec["review"]["status"], "approved")
                self.assertEqual(spec_gate.spec_body_hash(spec), spec["hash"])
                broken = json.loads(json.dumps(spec))
                broken["architecture"] = broken["architecture"] + "（改动正文）"
                with self.assertRaises(spec_gate.SpecGateError):
                    spec_gate.validate_spec_review(broken)

    def test_standard_spec_paired_profile_validates_without_model(self):
        spec = load_spec("calculator.standard")

        def fail_provider(*_args, **_kwargs):
            raise AssertionError("标准规格有配对 app profile，不应调用模型生成画像")

        profile = workbench_tacc.product_profile(spec, fail_provider, use_paired=True)
        self.assertEqual(profile["package"], "calccore")
        scaffold, plan, cases = workbench_tacc._validate_profile_and_plan(spec, profile, None)
        self.assertEqual([module["module_id"] for module in scaffold["modules"]],
                         ["MOD-M-01", "MOD-M-02", "MOD-M-03", "MOD-M-04"])
        self.assertTrue(all(module_id in plan for module_id in (
            "MOD-M-01", "MOD-M-02", "MOD-M-03", "MOD-M-04")))
        self.assertTrue(cases["cases"])

    def test_standard_calculator_spec_preserves_full_traceability_without_legacy_cmd(self):
        spec = load_spec("calculator.standard")
        self.assertEqual(spec["spec_id"], "SPEC-CALC-001")
        self.assertEqual(len(spec["decisions"]), 6)
        self.assertEqual(len(spec["mapping"]), 6)
        self.assertEqual(len(spec["acceptance"]), 6)
        self.assertEqual(len(spec["modules"]), 4)
        for module in spec["modules"]:
            for item in module.get("acceptance_items") or []:
                self.assertFalse(
                    str(item).strip().lower().startswith(("cmd:", "command:")),
                    f"标准规格代码模块不应含短路 codegen 的旧 cmd 项：{item}",
                )


if __name__ == "__main__":
    unittest.main()
