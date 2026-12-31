"""任务计划生成：无悬空示例、程序任务身份、冻结依赖、定向修复与失败落盘。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import plan_adapter  # noqa: E402
from cli_provider import CLIError  # noqa: E402
from plan_adapter import PlanValidationError, _validate_plan_tasks, plan_from_spec, plan_from_spec_llm  # noqa: E402

SPEC_PATH = ROOT / "cases" / "specs" / "calculator.spec.json"


def spec_data() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


def valid_tasks(spec: dict) -> list[dict]:
    return plan_from_spec(spec, with_test_tasks=False)["tasks"]


class PlanRecoveryTest(unittest.TestCase):
    def test_initial_prompt_has_no_dangling_t0_and_repair_contains_errors(self):
        spec = spec_data()
        prompts: list[str] = []
        tasks = valid_tasks(spec)
        bad = json.loads(json.dumps(tasks))
        bad[1]["depends_on"] = ["T0"]

        def provider(system, prompt, request_id="spec_parse"):
            prompts.append(prompt)
            return {"tasks": json.loads(json.dumps(bad if len(prompts) == 1 else tasks))}

        log: list[dict] = []
        plan = plan_from_spec_llm(spec, with_test_tasks=False, provider=provider,
                                  attempt_log=log)
        self.assertEqual([task["task_id"] for task in plan["tasks"]],
                         ["T1", "T2", "T3"])
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("T0", prompts[0])
        self.assertIn("T0", prompts[1])
        self.assertIn("field_errors", prompts[1])
        self.assertIn("原计划", prompts[1])
        self.assertIn("spec_ref", prompts[1])
        self.assertIn("M-01→T1", prompts[1])
        self.assertEqual(len(log), 2)
        self.assertEqual(log[0]["status"], "invalid")
        self.assertTrue(any("T0" in error for error in log[0]["errors"]))
        self.assertTrue(log[0]["errors"])
        self.assertTrue(log[0]["duration_ms"] >= 0)
        self.assertGreater(log[0]["input_chars"], 0)
        self.assertGreater(log[0]["output_chars"], 0)
        self.assertEqual(log[1]["status"], "ok")

    def test_api_fallback_prompt_example_has_no_t0(self):
        spec = spec_data()
        prompts: list[str] = []

        def fake_chat(system, user):
            prompts.append(user)
            if len(prompts) == 1:
                return {"tasks": []}
            return {"tasks": valid_tasks(spec)}

        with patch("plan_adapter.chat_json", side_effect=fake_chat):
            plan = plan_from_spec_llm(spec, with_test_tasks=False)
        self.assertEqual(len(plan["tasks"]), 3)
        self.assertNotIn("T0", prompts[0])

    def test_cli_missing_module_rejected_with_specific_error(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        bad = tasks[:-1]
        calls = []

        def provider(system, prompt, request_id="spec_parse"):
            calls.append(prompt)
            return {"tasks": json.loads(json.dumps(bad))}

        with self.assertRaises(CLIError) as caught:
            plan_from_spec_llm(spec, with_test_tasks=False, provider=provider)
        self.assertEqual(caught.exception.code, "CLI_INVALID_PLAN")
        self.assertIn("M-03", str(caught.exception))
        self.assertEqual(len(calls), 2)

    def test_cli_task_identity_cannot_be_changed(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        bad = json.loads(json.dumps(tasks))
        bad[0]["task_id"] = "T9"
        calls = []

        def provider(system, prompt, request_id="spec_parse"):
            calls.append(prompt)
            return {"tasks": json.loads(json.dumps(bad))}

        with self.assertRaises(CLIError) as caught:
            plan_from_spec_llm(spec, with_test_tasks=False, provider=provider)
        self.assertIn("T9", str(caught.exception))
        self.assertEqual(len(calls), 2)

    def test_cli_frozen_module_dependency_must_be_preserved(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        bad = json.loads(json.dumps(tasks))
        bad[1]["depends_on"] = []

        def provider(system, prompt, request_id="spec_parse"):
            return {"tasks": json.loads(json.dumps(bad))}

        with self.assertRaises(CLIError) as caught:
            plan_from_spec_llm(spec, with_test_tasks=False, provider=provider)
        self.assertIn("必须保留冻结模块依赖", str(caught.exception))

    def test_extra_dependency_requires_reason_and_unknown_dependency_rejected(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        extra = json.loads(json.dumps(tasks))
        extra[2]["depends_on"] = ["T1"]
        with self.assertRaises(PlanValidationError) as caught:
            _validate_plan_tasks({"tasks": extra}, spec, cli=True,
                                 mapping=plan_adapter._module_task_map(spec),
                                 module_deps=plan_adapter._module_dependencies(
                                     spec, plan_adapter._module_task_map(spec)))
        self.assertIn("dependency_reason", "；".join(caught.exception.errors))

        extra[2]["dependency_reason"] = "M-03 需要复用 M-01 的数据结构"
        validated = _validate_plan_tasks(
            {"tasks": extra}, spec, cli=True,
            mapping=plan_adapter._module_task_map(spec),
            module_deps=plan_adapter._module_dependencies(
                spec, plan_adapter._module_task_map(spec)))
        self.assertEqual(validated[2]["depends_on"], ["T1"])

        unknown = json.loads(json.dumps(tasks))
        unknown[1]["depends_on"] = ["T1", "T0"]
        with self.assertRaises(PlanValidationError) as caught:
            _validate_plan_tasks({"tasks": unknown}, spec, cli=True,
                                 mapping=plan_adapter._module_task_map(spec),
                                 module_deps=plan_adapter._module_dependencies(
                                     spec, plan_adapter._module_task_map(spec)))
        self.assertIn("T0", "；".join(caught.exception.errors))

    def test_self_dependency_and_cycle_are_rejected(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        cyclic = json.loads(json.dumps(tasks))
        cyclic[0]["depends_on"] = ["T2"]
        with self.assertRaises(PlanValidationError) as caught:
            _validate_plan_tasks({"tasks": cyclic}, spec, cli=True,
                                 mapping=plan_adapter._module_task_map(spec),
                                 module_deps=plan_adapter._module_dependencies(
                                     spec, plan_adapter._module_task_map(spec)))
        self.assertIn("环", "；".join(caught.exception.errors))
        self_dep = json.loads(json.dumps(tasks))
        self_dep[0]["depends_on"] = ["T1"]
        with self.assertRaises(PlanValidationError) as caught:
            _validate_plan_tasks({"tasks": self_dep}, spec, cli=True,
                                 mapping=plan_adapter._module_task_map(spec),
                                 module_deps=plan_adapter._module_dependencies(
                                     spec, plan_adapter._module_task_map(spec)))
        self.assertIn("自依赖", "；".join(caught.exception.errors))

    def test_start_failure_saves_plan_attempt_and_snapshot(self):
        from agent import RealtimeAgent

        spec = spec_data()
        tasks = valid_tasks(spec)
        bad = json.loads(json.dumps(tasks))
        bad[1]["depends_on"] = ["T0"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            agent = RealtimeAgent(root / "project", upload_path=root / "upload",
                                  mock=False, backend="api")
            agent._cli = lambda system, prompt, request_id="spec_parse": {"tasks": json.loads(
                json.dumps(bad))}
            with self.assertRaises(CLIError):
                agent.start(spec, SPEC_PATH.read_bytes(), request_meta={
                    "project_id": "prj_test", "run_id": "run-1",
                    "spec_id": spec["spec_id"], "spec_version": str(spec["version"]),
                    "spec_hash": spec["hash"], "attempt": "PA-1",
                })
            saved = json.loads((agent.out_dir / "plan_attempts.json").read_text(
                encoding="utf-8"))
            self.assertEqual(saved["status"], "failed")
            self.assertEqual(len(saved["attempts"]), 2)
            self.assertEqual(saved["request_meta"]["attempt"], "PA-1")
            self.assertIn("T0", saved["error"])
            self.assertEqual(agent.snapshot()["plan_generation"]["status"], "failed")

    def test_cli_topological_task_order_canonicalized_and_repair_includes_frozen_deps(self):
        spec = spec_data()
        tasks = valid_tasks(spec)
        # Reorder tasks as [T3, T1, T2] while keeping each task_id <-> design_refs binding exact
        reordered = [tasks[2], tasks[0], tasks[1]]
        calls = []

        def provider_topo(system, prompt, request_id="spec_parse"):
            calls.append(prompt)
            return {"tasks": json.loads(json.dumps(reordered))}

        plan = plan_from_spec_llm(spec, with_test_tasks=False, provider=provider_topo)
        self.assertEqual(len(calls), 1)
        self.assertEqual([t["task_id"] for t in plan["tasks"]], ["T1", "T2", "T3"])
        self.assertEqual([t["design_refs"] for t in plan["tasks"]], [["M-01"], ["M-02"], ["M-03"]])

        # Swapped design_refs must still be rejected even when task_id set is {T1, T2, T3}
        bad_binding = json.loads(json.dumps(reordered))
        bad_binding[0]["design_refs"] = ["M-01"]
        with self.assertRaises(PlanValidationError):
            _validate_plan_tasks({"tasks": bad_binding}, spec, cli=True,
                                 mapping=plan_adapter._module_task_map(spec),
                                 module_deps=plan_adapter._module_dependencies(
                                     spec, plan_adapter._module_task_map(spec)))

        # When attempt 1 fails estimate_days > 3, attempt 2 repair prompt includes frozen_dependencies
        bad_days = json.loads(json.dumps(tasks))
        bad_days[1]["estimate_days"] = 3.8
        repair_prompts = []

        def provider_repair(system, prompt, request_id="spec_parse"):
            repair_prompts.append(prompt)
            if len(repair_prompts) == 1:
                return {"tasks": json.loads(json.dumps(bad_days))}
            return {"tasks": json.loads(json.dumps(tasks))}

        repaired_plan = plan_from_spec_llm(spec, with_test_tasks=False, provider=provider_repair)
        self.assertEqual(len(repair_prompts), 2)
        self.assertIn("frozen_dependencies", repair_prompts[1])
        self.assertEqual([t["task_id"] for t in repaired_plan["tasks"]], ["T1", "T2", "T3"])


if __name__ == "__main__":
    unittest.main()
