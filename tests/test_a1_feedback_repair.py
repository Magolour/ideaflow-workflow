"""Batch 2 (A1 安全局部返修与受控重装配) 回归测试：覆盖 R03 / R04 / R05 / R06 / R18 / R24 / R26。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import agent as agent_mod  # noqa: E402
import agentic_executor  # noqa: E402
import assembly  # noqa: E402
import execution_contract  # noqa: E402
import scaffold_contract  # noqa: E402


def _make_mini_workspace(root: Path):
    """构建带两个 Python 模块、冻结单测、冻结 t_acc_cases.json 与 G1 清单的最小工程。"""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "a.py").write_text("def greet():\n    return 'old-a'\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("def label():\n    return 'old-b'\n", encoding="utf-8")
    (root / "main.py").write_text("from src.a import greet\nfrom src.b import label\n", encoding="utf-8")
    (root / "tests" / "test_a.py").write_text(
        "import unittest\nfrom src.a import greet\n\n"
        "class TestA(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertTrue(isinstance(greet(), str))\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_b.py").write_text(
        "import unittest\nfrom src.b import label\n\n"
        "class TestB(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertTrue(isinstance(label(), str))\n",
        encoding="utf-8",
    )
    frozen_cases = {"schema_version": "1.0", "cases": [{"case_id": "C1", "marker": "FROZEN"}]}
    (root / "tests" / "t_acc_cases.json").write_text(
        json.dumps(frozen_cases, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    spec = {
        "spec_id": "SPEC-TEST-A1",
        "version": 1,
        "status": "confirmed",
        "modules": [
            {"id": "m_a", "name": "A"},
            {"id": "m_b", "name": "B"},
        ],
        "acceptance": [{"id": "ACC-01", "title": "greet"}],
    }
    (root / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    scaffold = {
        "spec_id": "SPEC-TEST-A1",
        "revision": 1,
        "created_at": "2026-12-23T00:00:00Z",
        "assembly": {"entry_file": "main.py"},
        "modules": [
            {
                "module_id": "MOD-m_a",
                "file_path": "src/a.py",
                "test_file": "tests/test_a.py",
                "import_path": "src.a",
                "acceptance_ids": ["ACC-01"],
            },
            {
                "module_id": "MOD-m_b",
                "file_path": "src/b.py",
                "test_file": "tests/test_b.py",
                "import_path": "src.b",
                "acceptance_ids": [],
            },
        ],
    }
    (root / "scaffold_contract.json").write_text(json.dumps(scaffold, ensure_ascii=False), encoding="utf-8")
    (root / "requirements.lock").write_text("", encoding="utf-8")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    manifest = {
        "schema_version": "1.0",
        "spec_id": "SPEC-TEST-A1",
        "spec_version": 1,
        "entrypoint": {"path": "main.py", "start_command": ["{python}", "main.py"]},
        "entry": "main.py",
        "run_cmd": ["{python}", "main.py"],
        "python_version": "3.11",
    }
    (root / "app_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    assembly.write_g1_manifest(root, manifest)
    build = {"mode": "agentic", "scaffold": scaffold, "profile": {"capability": "cli"}, "assembled": True, "done": ["MOD-m_a", "MOD-m_b"]}
    return spec, build


class A1FeedbackRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ideaflow-a1-")
        self.root = Path(self.tmp.name) / "workspace"
        self.root.mkdir(parents=True, exist_ok=True)
        self.spec, self.build = _make_mini_workspace(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_r03_feedback_repair_receives_change_context_and_forbids_frozen_tests(self):
        """R03：feedback_repair 收到真实用户指令，且修改冻结测试直接拒绝、真实工作区不受污染。"""
        captured_prompts = []
        task = {
            "task_id": "T1",
            "name": "模块 A",
            "kind": "code",
            "design_refs": ["m_a"],
            "write_paths": ["src/a.py"],
            "change_context": {
                "change_id": "CR-001",
                "mode": "repair",
                "summary": "把 greet 返回值改为 new-a",
                "instructions": ["返回 new-a"],
            },
        }

        def good_runner(out_dir, prompt, timeout):
            captured_prompts.append(prompt)
            (out_dir / "src" / "a.py").write_text("def greet():\n    return 'new-a'\n", encoding="utf-8")
            return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}

        res = agentic_executor.execute_feedback_repair_batch(
            self.root, self.spec, self.build, [task], ["src/a.py"], runner=good_runner
        )
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["changed_files"], ["src/a.py"])
        self.assertIn("把 greet 返回值改为 new-a", captured_prompts[0])
        self.assertIn("feedback_repair", captured_prompts[0])
        self.assertIn("new-a", (self.root / "src" / "a.py").read_text(encoding="utf-8"))

        # R26 / R03：若 Agent 企图修改冻结测试文件，必须被拒绝且真实工作区测试不变
        orig_test = (self.root / "tests" / "test_a.py").read_bytes()

        def tamper_test_runner(out_dir, prompt, timeout):
            (out_dir / "src" / "a.py").write_text("def greet():\n    return 'tampered'\n", encoding="utf-8")
            (out_dir / "tests" / "test_a.py").write_text("# hacked\n", encoding="utf-8")
            return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}

        with self.assertRaises(agentic_executor.AgenticExecutionError) as ctx:
            agentic_executor.execute_feedback_repair_batch(
                self.root, self.spec, self.build, [task], ["src/a.py"], runner=tamper_test_runner
            )
        self.assertIn(ctx.exception.code, {"FROZEN_FILE_TAMPERED", "PATH_VIOLATION"})
        self.assertEqual((self.root / "tests" / "test_a.py").read_bytes(), orig_test)
        self.assertIn("new-a", (self.root / "src" / "a.py").read_text(encoding="utf-8"))

    def test_r04_out_of_scope_edit_rejected_workspace_bytes_unchanged(self):
        """R04：Agent 越界修改未批准文件，候选副本拒收，真实受保护产品文件字节不变。"""
        orig_a = (self.root / "src" / "a.py").read_bytes()
        orig_b = (self.root / "src" / "b.py").read_bytes()
        task = {"task_id": "T1", "name": "模块 A", "kind": "code", "design_refs": ["m_a"], "write_paths": ["src/a.py"]}

        def violator_runner(out_dir, prompt, timeout):
            (out_dir / "src" / "a.py").write_text("def greet():\n    return 'x'\n", encoding="utf-8")
            (out_dir / "src" / "b.py").write_text("def label():\n    return 'hacked'\n", encoding="utf-8")
            return {"exit_code": 0, "stdout_tail": "", "stderr_tail": ""}

        with self.assertRaises(agentic_executor.AgenticExecutionError) as ctx:
            agentic_executor.execute_feedback_repair_batch(
                self.root, self.spec, self.build, [task], ["src/a.py"], runner=violator_runner
            )
        self.assertEqual(ctx.exception.code, "PATH_VIOLATION")
        self.assertEqual((self.root / "src" / "a.py").read_bytes(), orig_a)
        self.assertEqual((self.root / "src" / "b.py").read_bytes(), orig_b)

    def test_r06_no_effective_change_rejected(self):
        """R06：用户意见未造成有效代码改动，拒绝宣告已修复。"""
        task = {"task_id": "T1", "name": "模块 A", "kind": "code", "design_refs": ["m_a"], "write_paths": ["src/a.py"]}

        def noop_runner(out_dir, prompt, timeout):
            return {"exit_code": 0, "stdout_tail": "nothing changed", "stderr_tail": ""}

        with self.assertRaises(agentic_executor.AgenticExecutionError) as ctx:
            agentic_executor.execute_feedback_repair_batch(
                self.root, self.spec, self.build, [task], ["src/a.py"], runner=noop_runner
            )
        self.assertEqual(ctx.exception.code, "NO_EFFECTIVE_CHANGE")

    def test_r24_multi_task_failure_and_nth_file_commit_io_rollback(self):
        """R24：多任务返修中途失败或提交第 N 个文件 I/O 失败，逆序回滚保证无部分产品提交。"""
        orig_a = (self.root / "src" / "a.py").read_bytes()
        orig_b = (self.root / "src" / "b.py").read_bytes()
        tasks = [
            {"task_id": "T1", "name": "A", "kind": "code", "design_refs": ["m_a"], "write_paths": ["src/a.py"]},
            {"task_id": "T2", "name": "B", "kind": "code", "design_refs": ["m_b"], "write_paths": ["src/b.py"]},
        ]

        # 场景 1：任务 A 成功，任务 B 失败 -> 真实 workspace 字节不变
        def fail_second(out_dir, prompt, timeout):
            if "src/a.py" in prompt:
                (out_dir / "src" / "a.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
                return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}
            return {"exit_code": 1, "stdout_tail": "", "stderr_tail": "boom"}

        with self.assertRaises(agentic_executor.AgenticExecutionError):
            agentic_executor.execute_feedback_repair_batch(
                self.root, self.spec, self.build, tasks, ["src/a.py", "src/b.py"], runner=fail_second
            )
        self.assertEqual((self.root / "src" / "a.py").read_bytes(), orig_a)
        self.assertEqual((self.root / "src" / "b.py").read_bytes(), orig_b)

        # 场景 2：两个任务均成功，但提交第 2 个文件（index=1）时注入 I/O 异常 -> 第 1 个文件逆序回滚
        def both_ok(out_dir, prompt, timeout):
            if "src/a.py" in prompt:
                (out_dir / "src" / "a.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            else:
                (out_dir / "src" / "b.py").write_text("def label():\n    return 'v2'\n", encoding="utf-8")
            return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}

        with self.assertRaises(OSError):
            agentic_executor.execute_feedback_repair_batch(
                self.root, self.spec, self.build, tasks, ["src/a.py", "src/b.py"],
                runner=both_ok, fault_after_index=1
            )
        self.assertEqual((self.root / "src" / "a.py").read_bytes(), orig_a)
        self.assertEqual((self.root / "src" / "b.py").read_bytes(), orig_b)

    def test_r05_assembly_dirty_refreshes_g1_without_overwriting_frozen_cases(self):
        """R05：assembly_dirty 优先级高于 assembled，合法刷新 G1 且不覆盖冻结 t_acc_cases.json。"""
        frozen_before = (self.root / "tests" / "t_acc_cases.json").read_bytes()
        baseline_files = execution_contract.workspace_files(self.root)

        # 模拟受控修改 src/a.py
        (self.root / "src" / "a.py").write_text("def greet():\n    return 'v3'\n", encoding="utf-8")
        # 修改后旧 G1 清单哈希已失配
        self.assertTrue(assembly.verify_g1_manifest(self.root))

        ag = agent_mod.RealtimeAgent(self.root, mock=True)
        try:
            ag.spec = self.spec
            ag._build = self.build
            ag.tasks = {"T1": {"task_id": "T1", "kind": "code", "status": "done"}}
            ag.assembly_dirty = True
            ag._active_feedback_scope = {
                "allowed_write_paths": ["src/a.py"],
                "baseline_files": baseline_files,
            }
            ag._assemble_if_ready(self.build)

            self.assertFalse(ag.assembly_dirty)
            self.assertEqual(assembly.verify_g1_manifest(self.root), [])
            self.assertEqual((self.root / "tests" / "t_acc_cases.json").read_bytes(), frozen_before)
        finally:
            ag.close()

    def test_r18_tacc_passed_but_final_review_failed_not_verified(self):
        """R18：T-ACC 通过但 final_review 未通过时，绝不判定技术验收通过；无自动验证项显式 manual_pending(-1)。"""
        ag = agent_mod.RealtimeAgent(self.root, mock=False)
        try:
            ag.spec = self.spec
            ag.delivery_checks = {
                "t_acc": {"status": "passed", "exit_code": 0},
                "final_review": {"status": "issues_found", "summary": "缺少空态提示"},
            }
            self.assertFalse(ag.is_iteration_technically_verified())

            checks = ag.build_feedback_checks([{"id": "FI-01", "title": "按钮对齐"}])
            self.assertEqual(len(checks), 1)
            self.assertEqual(checks[0]["status"], "manual_pending")
            self.assertEqual(checks[0]["exit_code"], -1)
        finally:
            ag.close()


if __name__ == "__main__":
    unittest.main()
