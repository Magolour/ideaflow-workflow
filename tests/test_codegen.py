import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from codegen import CodegenError, build_prompt, generate, parse_reply, target_path  # noqa: E402


def task(**overrides) -> dict:
    data = {
        "task_id": "T1",
        "name": "实现四则运算求值",
        "deliverable": "arith.py",
        "kind": "code",
        "acceptance_items": ["实现 evaluate(expression) 返回整数结果"],
        "write_paths": ["arith.py"],
        "requirement_refs": ["REQ-001"],
        "design_refs": [],
    }
    data.update(overrides)
    return data


def stub(reply):
    return lambda system, user: reply


class CodegenTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_generate_writes_single_file(self):
        code = "def evaluate(expression):\n    return eval(expression)\n"
        result = generate(task(), self.out, chat=stub({"code": code, "notes": "用 eval"}))

        self.assertEqual(result["path"], "arith.py")
        written = (self.out / "arith.py").read_text(encoding="utf-8")
        self.assertEqual(written, code)
        self.assertEqual(result["lines"], 2)
        self.assertEqual(result["content_hash"], hashlib.sha256(written.encode()).hexdigest())
        self.assertEqual(result["notes"], "用 eval")

    def test_prompt_carries_task_contract(self):
        system, user = build_prompt(task())
        self.assertIn("一个文件", system)
        self.assertIn("evaluate(expression)", user)
        self.assertIn("arith.py", user)

    def test_codegen_accepts_larger_source_with_an_explicit_upper_bound(self):
        from codegen import CODEGEN_MAX_CHARS

        self.assertEqual(CODEGEN_MAX_CHARS, 40000)
        code = "# " + "x" * 39997
        self.assertEqual(parse_reply({"code": code})[0], code + "\n")
        with self.assertRaisesRegex(CodegenError, "CODE_TOO_LONG"):
            parse_reply({"code": code + "x"})
        system, _ = build_prompt(task())
        self.assertIn("精简", system)
        self.assertIn("冗余", system)

    def test_multi_file_reply_rejected(self):
        reply = {"code": "```python\na = 1\n```\n```python\nb = 2\n```"}
        with self.assertRaises(CodegenError) as ctx:
            generate(task(), self.out, chat=stub(reply))
        self.assertEqual(ctx.exception.reason, "MULTI_FILE")
        self.assertFalse((self.out / "arith.py").exists())

    def test_files_list_rejected(self):
        reply = {"files": [{"code": "a = 1\n"}, {"code": "b = 2\n"}]}
        with self.assertRaises(CodegenError) as ctx:
            parse_reply(reply)
        self.assertEqual(ctx.exception.reason, "MULTI_FILE")

    def test_empty_code_rejected(self):
        with self.assertRaises(CodegenError) as ctx:
            parse_reply({"code": "   "})
        self.assertEqual(ctx.exception.reason, "EMPTY_CODE")

    def test_fenced_single_block_is_unwrapped(self):
        code, _ = parse_reply({"code": "```python\nprint(1)\n```"})
        self.assertEqual(code, "print(1)\n")

    def test_indented_code_is_dedented_before_write(self):
        code = "    def evaluate(expression):\n        return 1\n"
        result = generate(task(), self.out, chat=stub({"code": code}))
        written = (self.out / "arith.py").read_text(encoding="utf-8")
        self.assertEqual(written, "def evaluate(expression):\n    return 1\n")
        self.assertEqual(result["path"], "arith.py")

    def test_syntax_error_does_not_reach_disk(self):
        with self.assertRaises(CodegenError) as ctx:
            generate(task(), self.out,
                     chat=stub({"code": "def evaluate(expression):\n    return (\n"}))
        self.assertEqual(ctx.exception.reason, "SYNTAX_ERROR")
        self.assertFalse((self.out / "arith.py").exists())

    def test_multiple_python_paths_rejected(self):
        with self.assertRaises(CodegenError) as ctx:
            target_path(task(write_paths=["a.py", "b.py"]))
        self.assertEqual(ctx.exception.reason, "MULTI_PATH")

    def test_non_python_path_rejected(self):
        with self.assertRaises(CodegenError) as ctx:
            target_path(task(write_paths=["web/index.html"]))
        self.assertEqual(ctx.exception.reason, "NO_PYTHON_PATH")

    def test_default_path_uses_task_id(self):
        self.assertEqual(target_path(task(task_id="T7", write_paths=[])), "t7.py")

    def test_directory_write_path_puts_file_inside(self):
        self.assertEqual(target_path(task(write_paths=["src/modules/list_search/"])),
                         "src/modules/list_search/t1.py")
        self.assertEqual(target_path(task(write_paths=["src/modules/detail"])),
                         "src/modules/detail/t1.py")

    def test_ungeneratable_paths_are_not_attempted(self):
        from codegen import generatable

        self.assertTrue(generatable(task()))
        self.assertFalse(generatable(task(write_paths=["a.py", "b.py"])))
        self.assertFalse(generatable(task(write_paths=["web/index.html", "web/app.js"])))
        self.assertFalse(generatable(task(write_paths=["README.md"])))

    def test_path_traversal_rejected(self):
        with self.assertRaises(CodegenError) as ctx:
            generate(task(write_paths=["../evil.py"]), self.out, chat=stub({"code": "a = 1\n"}))
        self.assertEqual(ctx.exception.reason, "PATH_OUT_OF_SCOPE")
        self.assertFalse((self.out.parent / "evil.py").exists())


class CodegenGateTest(unittest.TestCase):
    @staticmethod
    def _applicable(item, **kwargs):
        from agent import _codegen_applicable

        return _codegen_applicable(item, **kwargs)

    def test_code_task_without_command_is_eligible(self):
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1"}):
            self.assertTrue(self._applicable(task(), mock=False))

    def test_mock_human_failure_and_command_tasks_are_not(self):
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1"}):
            self.assertFalse(self._applicable(task(), mock=True))
            self.assertFalse(self._applicable(task(), mock=False, manual_failure=True))
            self.assertFalse(self._applicable(task(kind="test"), mock=False))
            cmd_task = task(acceptance_items=['cmd: python -c "print(1)"'])
            self.assertFalse(self._applicable(cmd_task, mock=False))
            html_task = task(write_paths=["web/index.html"])
            self.assertFalse(self._applicable(html_task, mock=False))

    def test_switch_can_be_turned_off(self):
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "0"}):
            self.assertFalse(self._applicable(task(), mock=False))

    def test_single_run_can_disable_codegen(self):
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1"}):
            self.assertFalse(self._applicable(task(), mock=False, codegen=False))


class CodegenExecutionTest(unittest.TestCase):
    """接入编排器后：code 任务生成代码，证据记 codegen 且不算 passed。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _agent(self):
        from agent import RealtimeAgent

        agent = RealtimeAgent(out_dir=self.out, mock=False)
        agent.started = True
        return agent

    def _task(self):
        return {"task_id": "T1", "name": "实现四则运算", "deliverable": "arith.py",
                "kind": "code", "status": "running", "attempts": 0, "evidence": [],
                "acceptance_items": ["实现 evaluate(expression)"],
                "write_paths": ["arith.py"], "suggested_role": "ai",
                "priority": "high", "depends_on": [], "requirement_refs": [],
                "design_refs": [], "review_required": False}

    def test_generated_code_stays_unverified(self):
        import agent as agent_module

        agent = self._agent()
        task = self._task()
        agent.tasks = {"T1": task}
        agent.order = ["T1"]
        result = {"path": "arith.py", "lines": 3, "content_hash": "a" * 64,
                  "model": "stub", "notes": "", "duration_ms": 1}
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1"}), \
                mock.patch.object(agent_module, "generate_code", return_value=result):
            evidence = agent._execute_task(task)

        self.assertTrue(evidence["command"].startswith("codegen:"))
        self.assertEqual(evidence["exit_code"], 0)
        self.assertIn("arith.py", evidence["stdout_tail"])
        task["status"] = "done"
        self.assertEqual(agent._acceptance_for_task(task), "unverified")

    def test_passing_downstream_command_covers_generated_code(self):
        agent = self._agent()
        code_task = {**self._task(), "status": "done"}
        test_task = {**self._task(), "task_id": "T1T", "name": "测试：四则运算",
                     "kind": "test", "deliverable": "测试记录", "write_paths": [],
                     "depends_on": ["T1"], "status": "done"}
        agent.tasks = {"T1": code_task, "T1T": test_task}
        agent.order = ["T1", "T1T"]
        evidence = {
            "T1": {"command": "codegen:stub", "exit_code": 0},
            "T1T": {"command": "python -B arith_check.py --target arith.py --count 300",
                    "exit_code": 0},
        }
        agent._latest_evidence = lambda item: evidence.get(item["task_id"])

        self.assertEqual(agent._own_acceptance(code_task), "unverified")
        self.assertEqual(agent._acceptance_verifier(code_task), "T1T")
        self.assertEqual(agent._acceptance_for_task(code_task), "passed")

        agent._write_delivery = lambda: None
        agent._gate_start = lambda *args, **kwargs: None
        agent.emit = lambda *args, **kwargs: {"ts": "2026-12-01T00:00:00+08:00"}
        agent._create_delivery()
        self.assertEqual(agent.delivery["items"][0]["acceptance"], "passed")
        self.assertEqual(agent.delivery["items"][0]["note"], "由 T1T 的验收命令验证")

    def test_failing_downstream_command_does_not_cover(self):
        agent = self._agent()
        code_task = {**self._task(), "status": "done"}
        test_task = {**self._task(), "task_id": "T1T", "kind": "test",
                     "deliverable": "测试记录", "write_paths": [],
                     "depends_on": ["T1"], "status": "done"}
        agent.tasks = {"T1": code_task, "T1T": test_task}
        agent.order = ["T1", "T1T"]
        evidence = {
            "T1": {"command": "codegen:stub", "exit_code": 0},
            "T1T": {"command": "python -B arith_check.py --target arith.py --count 300",
                    "exit_code": 1},
        }
        agent._latest_evidence = lambda item: evidence.get(item["task_id"])

        self.assertIsNone(agent._acceptance_verifier(code_task))
        self.assertEqual(agent._acceptance_for_task(code_task), "unverified")

    def test_codegen_failure_records_minus_one(self):
        import agent as agent_module

        agent = self._agent()
        task = self._task()
        agent.tasks = {"T1": task}
        agent.order = ["T1"]
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1"}), \
                mock.patch.object(agent_module, "generate_code",
                                  side_effect=CodegenError("MULTI_FILE", "两个代码块")):
            evidence = agent._execute_task(task)

        self.assertEqual(evidence["exit_code"], -1)
        self.assertIn("CODEGEN_FAILED: MULTI_FILE", evidence["stdout_tail"])


if __name__ == "__main__":
    unittest.main()
