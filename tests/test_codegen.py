import hashlib
import json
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

    def test_unit_discovery_prepends_src_and_workspace_to_pythonpath(self):
        agent = self._agent()
        package = self.out / "src" / "sample_pkg"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
        tests = self.out / "tests"
        tests.mkdir()
        (tests / "test_sample.py").write_text(
            "import os, unittest\n"
            "from pathlib import Path\n"
            "from sample_pkg import VALUE\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(VALUE, 42)\n"
            "        root = Path.cwd()\n"
            "        self.assertEqual(os.environ['PYTHONPATH'].split(os.pathsep),\n"
            "                         [str(root / 'src'), str(root), 'existing'])\n",
            encoding="utf-8")
        module = {"task_id": "U1", "test_file": "tests/test_sample.py"}
        (self.out / "scaffold_contract.json").write_text(
            json.dumps({"modules": [module]}), encoding="utf-8")
        task = {"kind": "test", "task_id": "U1"}
        with mock.patch.dict(os.environ, PYTHONPATH="existing"):
            result = agent._execute_command(task, " ".join(agent._unit_spec(task)))
            self.assertEqual(os.environ["PYTHONPATH"], "existing")
        self.assertEqual(result["exit_code"], 0, result["stdout_tail"])
        self.assertIn("Ran 1 test", result["stdout_tail"])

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


class CodegenScaffoldTest(unittest.TestCase):
    """骨架模式：按 scaffold_contract.json 生成兄弟模块与配对单测。"""

    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "modules" / "orchestrator" / "python"))
        import scaffold_contract

        cls.specs = root / "cases" / "specs"
        cls.spec = __import__("json").loads(
            (cls.specs / "calculator.spec.json").read_text(encoding="utf-8"))
        cls.contract = scaffold_contract.build_scaffold_contract(cls.spec)
        cls.modules = {module["module_id"]: module for module in cls.contract["modules"]}
        cls.replies = cls.specs / "replies" / "calculator"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name)
        (self.out / "scaffold_contract.json").write_text(
            __import__("json").dumps(self.contract, ensure_ascii=False), encoding="utf-8")

    def module_source(self, module_id: str) -> str:
        module = self.modules[module_id]
        return (self.replies / Path(module["file_path"]).name).read_text(encoding="utf-8")

    def task(self, module_id: str, **overrides) -> dict:
        module = self.modules[module_id]
        data = {
            "task_id": module["task_id"],
            "name": "生成模块",
            "kind": "code",
            "deliverable": module["file_path"],
            "acceptance_items": ["实现公开接口"],
            "write_paths": [module["file_path"]],
            "design_refs": [module_id[4:]],
            "requirement_refs": ["R-01"],
        }
        data.update(overrides)
        return data

    def test_load_and_match_module(self):
        from codegen import load_scaffold, match_module

        scaffold = load_scaffold(self.out)
        self.assertIsNotNone(scaffold)
        self.assertEqual(match_module(scaffold, self.task("MOD-M-02"))["module_id"], "MOD-M-02")
        by_ref = self.task("MOD-M-02", task_id="TX")
        self.assertEqual(match_module(scaffold, by_ref)["module_id"], "MOD-M-02")
        by_path = self.task("MOD-M-02", task_id="TX", design_refs=[])
        self.assertEqual(match_module(scaffold, by_path)["module_id"], "MOD-M-02")
        self.assertIsNone(match_module(scaffold, self.task("MOD-M-02", task_id="TX",
                                                          design_refs=[],
                                                          write_paths=["other.py"])))
        self.assertIsNone(load_scaffold(self.out / "missing"))

    def test_generate_writes_module_and_paired_test(self):
        from codegen import generate

        test_code = (
            "import unittest\n"
            "from calccore.parser import tokenize\n"
            "\n"
            "class TokenizeTest(unittest.TestCase):\n"
            "    def test_tokens(self):\n"
            "        self.assertEqual(tokenize('1 + 2'), ['1', '+', '2'])\n"
        )
        reply = {"code": self.module_source("MOD-M-01"),
                 "test_code": test_code, "notes": "按图纸生成"}
        result = generate(self.task("MOD-M-01"), self.out,
                          chat=lambda system, user: reply, model="stub")
        self.assertEqual(result["path"], "src/calccore/parser.py")
        self.assertEqual(result["test_path"], "tests/test_parser.py")
        self.assertTrue((self.out / "src/calccore/parser.py").is_file())
        self.assertEqual((self.out / "tests/test_parser.py").read_text(encoding="utf-8"),
                         test_code)
        self.assertEqual(result["notes"], "按图纸生成")

    def test_unused_test_draft_is_ignored_only_in_code_only_mode(self):
        from codegen import generate_scaffolded

        module = self.contract["modules"][0]
        key = module["module_id"]
        code = self.module_source(key)
        weak = "def test_empty(): pass\n"

        def generate_pair(draft, required, write):
            return generate_scaffolded(
                self.task(key), self.out, lambda *_: {"code": code, "test_code": draft},
                module=module, scaffold=self.contract, require_test=required, write_test=write)

        for draft in (weak, ""):
            with self.subTest(draft=draft):
                result = generate_pair(draft, False, False)
                self.assertTrue((self.out / module["file_path"]).is_file())
                self.assertNotIn("test_path", result)
                self.assertFalse((self.out / module["test_file"]).exists())
        for required, write in ((True, False), (False, True)):
            with self.subTest(required=required, write=write):
                with self.assertRaises(CodegenError) as ctx:
                    generate_pair(weak, required, write)
                self.assertEqual(ctx.exception.reason, "WEAK_TEST")

    def test_parent_import_allows_only_target_module(self):
        from codegen import validate_test_source_quality

        module = {"import_path": "pkg.target_mod"}
        for names in ("target_mod", "target_mod as target", "other_mod", "target_mod, other_mod", "*"):
            with self.subTest(names=names):
                source = (f"from pkg import {names}\n"
                          "def test_value(self): self.assertEqual(target_mod.value(), 42)\n")
                problems = validate_test_source_quality(source, module)
                if names in ("target_mod", "target_mod as target"):
                    self.assertEqual(problems, [])
                else:
                    self.assertTrue(any("越权 import" in p for p in problems), problems)

    def test_generate_requires_paired_test_when_requested(self):
        from codegen import CodegenError, generate_scaffolded

        with self.assertRaises(CodegenError) as ctx:
            generate_scaffolded(
                self.task("MOD-M-01"), self.out,
                chat=lambda system, user: {"code": self.module_source("MOD-M-01")},
                module=self.modules["MOD-M-01"], scaffold=self.contract)
        self.assertEqual(ctx.exception.reason, "MISSING_TEST")

    def test_generate_rejects_missing_export(self):
        from codegen import CodegenError, generate

        with self.assertRaises(CodegenError) as ctx:
            generate(self.task("MOD-M-01"), self.out,
                     chat=lambda system, user: {"code": "VALUE = 1\n"})
        self.assertEqual(ctx.exception.reason, "CONTRACT_VIOLATION")
        self.assertIn("缺少图纸要求的导出", ctx.exception.detail)
        self.assertFalse((self.out / "src/calccore/parser.py").exists())

    def test_generate_rejects_weak_paired_test(self):
        from codegen import CodegenError, generate

        weak = ("import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n")
        with self.assertRaises(CodegenError) as ctx:
            generate(self.task("MOD-M-01"), self.out,
                     chat=lambda system, user: {"code": self.module_source("MOD-M-01"),
                                                "test_code": weak})
        self.assertEqual(ctx.exception.reason, "WEAK_TEST")

    def test_validate_module_source_allows_stdlib_and_allowed_sibling(self):
        from codegen import validate_module_source

        module = self.modules["MOD-M-02"]
        self.assertEqual([], validate_module_source(self.module_source("MOD-M-02"),
                                                    module, self.contract))
        illegal = "import requests\n\n\ndef evaluate(expression):\n    return 0\n"
        problems = validate_module_source(illegal, module, self.contract)
        self.assertTrue(any("越权 import" in item for item in problems), problems)
        cross = "from calccore.formatting import format_result\n\n\ndef evaluate(expression):\n    return 0\n"
        problems = validate_module_source(cross, module, self.contract)
        self.assertTrue(any("越权 import" in item for item in problems), problems)
        relative = "from .parser import tokenize\n\n\ndef evaluate(expression):\n    return 0\n"
        self.assertTrue(validate_module_source(relative, module, self.contract))

    def test_validate_test_source_quality(self):
        from codegen import validate_test_source_quality

        module = self.modules["MOD-M-01"]
        self.assertEqual([], validate_test_source_quality(
            "import unittest\nfrom calccore.parser import tokenize\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(tokenize('1'), ['1'])\n", module))
        problems = validate_test_source_quality(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_x(self):\n        pass\n", module)
        self.assertIn("没有任何断言", "；".join(problems))
        problems = validate_test_source_quality(
            "import unittest, os\nfrom calccore.ops import evaluate\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n        self.assertTrue(evaluate('1'))\n", module)
        self.assertTrue(any("越权 import" in item for item in problems), problems)
        problems = validate_test_source_quality(
            "import unittest\nfrom calccore.parser import tokenize\n"
            "class T(unittest.TestCase):\n"
            "    @unittest.skip('x')\n"
            "    def test_x(self):\n        self.assertEqual(tokenize('1'), ['1'])\n", module)
        self.assertTrue(any("skip" in item for item in problems), problems)

    def test_pair_prompt_carries_sibling_and_testing_contract(self):
        from codegen import build_pair_prompt

        system, user = build_pair_prompt(self.task("MOD-M-02"),
                                         self.modules["MOD-M-02"], self.contract)
        self.assertIn("配对单测", system)
        self.assertIn("calccore.parser", user)
        self.assertIn("allow_test_mutation_in_heal", user)
        self.assertIn('"test_code"', user)

    def test_generate_scaffolded_retries_once_on_contract_violation_and_bad_json(self):
        from codegen import generate_scaffolded

        calls = []

        def fake_chat_contract(system, user):
            calls.append(user)
            if len(calls) == 1:
                return {"code": "import requests\n\ndef tokenize(expression):\n    return []\n"}
            return {"code": self.module_source("MOD-M-01"), "notes": "fixed"}

        result = generate_scaffolded(
            self.task("MOD-M-01"), self.out, chat=fake_chat_contract,
            module=self.modules["MOD-M-01"], scaffold=self.contract,
            require_test=False, write_test=False)
        self.assertEqual(2, len(calls))
        self.assertIn("越权 import", calls[1])
        self.assertEqual(result["path"], "src/calccore/parser.py")

        json_calls = []

        def fake_chat_bad_json(system, user):
            json_calls.append(user)
            if len(json_calls) == 1:
                raise ValueError("模型未返回 JSON 对象")
            return {"code": self.module_source("MOD-M-01"), "notes": "fixed"}

        result2 = generate_scaffolded(
            self.task("MOD-M-01"), self.out, chat=fake_chat_bad_json,
            module=self.modules["MOD-M-01"], scaffold=self.contract,
            require_test=False, write_test=False)
        self.assertEqual(2, len(json_calls))
        self.assertEqual(result2["path"], "src/calccore/parser.py")


class WorkbenchCodegenIntegrationTest(unittest.TestCase):
    """工作台既有执行路径：agent._execute_task -> codegen.generate -> 模块+配对单测。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name)
        root = Path(__file__).resolve().parents[1]
        import json
        import scaffold_contract

        specs = root / "cases" / "specs"
        spec = json.loads((specs / "calculator.spec.json").read_text(encoding="utf-8"))
        self.contract = scaffold_contract.build_scaffold_contract(spec)
        (self.out / "scaffold_contract.json").write_text(
            json.dumps(self.contract, ensure_ascii=False), encoding="utf-8")
        self.replies = specs / "replies" / "calculator"

    def test_agent_codegen_writes_module_and_test_through_existing_hook(self):
        import json
        import os

        import agent as agent_module

        module = next(item for item in self.contract["modules"]
                      if item["module_id"] == "MOD-M-02")
        code = (self.replies / "ops.py").read_text(encoding="utf-8")
        test_code = (
            "import unittest\n"
            "from calccore.ops import evaluate\n"
            "\n"
            "class OpsTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(evaluate('3 + 4'), 7)\n"
        )
        reply = {"code": code, "test_code": test_code, "notes": "工作台接入验证"}

        agent = agent_module.RealtimeAgent(out_dir=self.out, mock=False)
        agent.started = True
        task = {
            "task_id": module["task_id"], "name": "求值模块", "kind": "code",
            "deliverable": module["file_path"], "status": "running", "attempts": 0,
            "evidence": [], "acceptance_items": ["实现 evaluate(expression)"],
            "write_paths": [module["file_path"]], "design_refs": ["M-02"],
            "suggested_role": "ai", "priority": "high", "depends_on": [],
            "requirement_refs": ["R-01"], "review_required": False,
        }
        agent.tasks = {task["task_id"]: task}
        agent.order = [task["task_id"]]
        with mock.patch.dict(os.environ, {"IDE_FLOW_CODEGEN": "1",
                                          "AI_API_KEY": "stub"}), \
                mock.patch.object(agent_module, "chat_json", return_value=reply):
            evidence = agent._execute_task(task)

        self.assertEqual(evidence["exit_code"], 0)
        self.assertTrue(evidence["command"].startswith("codegen:"))
        self.assertTrue((self.out / module["file_path"]).is_file())
        self.assertTrue((self.out / module["test_file"]).is_file())
        self.assertEqual((self.out / module["test_file"]).read_text(encoding="utf-8"), test_code)
        task["status"] = "done"
        self.assertEqual(agent._acceptance_for_task(task), "unverified")
        self.assertIn("CODEGEN", evidence["stdout_tail"])

    def test_bare_container_contract_accepts_parameterized_generics_only(self):
        """裸容器契约（dict/list/tuple 等）允许同类型参数化泛型细化，严禁反向放宽、跨类型或顶层联合 None。"""
        import codegen

        positive_pairs = [
            ("dict", "dict[str, Any]"),
            ("dict", "dict[str, str]"),
            ("dict", "Dict[str, Any]"),
            ("list", "list[dict]"),
            ("list", "list[dict[str, Any]]"),
            ("tuple", "tuple[int, str]"),
        ]
        for expected, actual in positive_pairs:
            self.assertTrue(
                codegen._annotation_compatible(expected, actual),
                f"Expected {expected} to accept {actual}",
            )

        negative_pairs = [
            ("dict[str, int]", "dict"),
            ("dict[str, int]", "dict[str, str]"),
            ("dict", "list[dict]"),
            ("dict", "dict[str, Any] | None"),
        ]
        for expected, actual in negative_pairs:
            self.assertFalse(
                codegen._annotation_compatible(expected, actual),
                f"Expected {expected} to reject {actual}",
            )

    def test_contextmanager_decorator_accepts_iterator_and_generator_returns(self):
        """@contextmanager 修饰函数标注 Iterator[T] / Generator[T, None, None] 应兼容 ContextManager[T]，未修饰或类型不匹配仍拒绝。"""
        import ast
        import codegen

        export = {
            "name": "open_session",
            "signature": "open_session(epoch: int | None, write: bool) -> ContextManager[StoreSession]",
        }
        src_ok = (
            "from contextlib import contextmanager\n"
            "@contextmanager\n"
            "def open_session(epoch: int | None, write: bool) -> Iterator[StoreSession]:\n"
            "    yield None\n"
        )
        fn_ok = ast.parse(src_ok).body[1]
        self.assertEqual(codegen._signature_problems(export, fn_ok), [])

        src_gen_ok = (
            "@contextlib.contextmanager\n"
            "def open_session(epoch: int | None, write: bool) -> Generator[StoreSession, None, None]:\n"
            "    yield None\n"
        )
        fn_gen_ok = ast.parse(src_gen_ok).body[0]
        self.assertEqual(codegen._signature_problems(export, fn_gen_ok), [])

        # Without @contextmanager decorator, Iterator[StoreSession] must still be rejected
        src_no_dec = (
            "def open_session(epoch: int | None, write: bool) -> Iterator[StoreSession]:\n"
            "    yield None\n"
        )
        fn_no_dec = ast.parse(src_no_dec).body[0]
        self.assertTrue(codegen._signature_problems(export, fn_no_dec))

        # Wrong yielded type must still be rejected
        src_wrong_inner = (
            "@contextmanager\n"
            "def open_session(epoch: int | None, write: bool) -> Iterator[OtherSession]:\n"
            "    yield None\n"
        )
        fn_wrong_inner = ast.parse(src_wrong_inner).body[0]
        self.assertTrue(codegen._signature_problems(export, fn_wrong_inner))


if __name__ == "__main__":
    unittest.main()
