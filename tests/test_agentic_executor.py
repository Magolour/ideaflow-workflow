"""Exercise the real workspace, subprocesses and workbench without a model."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
import agent
import assembly
import agentic_executor as executor


SERVER = """
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path in ('/', '/api/health') else 404)
        self.end_headers()
p = argparse.ArgumentParser()
p.add_argument('--host')
p.add_argument('--port', type=int)
args = p.parse_args()
HTTPServer((args.host, args.port), Handler).serve_forever()
"""


class AgenticTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.raw = (ROOT / "cases/specs/wordcount.spec.json").read_bytes()
        self.spec = json.loads(self.raw)
        (self.root / "spec.json").write_bytes(self.raw)
        self.build = executor.prepare_agentic(self.root, self.spec)
        self.module = self.build["scaffold"]["modules"][0]
        self.task = dict(task_id="T1", name="分词", write_paths=[self.module["file_path"]])
        self.source = self.root / self.module["file_path"]

    def execute(self, runner):
        return executor.execute_code_task(self.root, self.spec, self.build, self.task, runner=runner)

    def install_test(self):
        (self.root / self.module["test_file"]).write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        self.assertEqual(m.split_words('a b'), ['a', 'b'])\n")

    def static_retry(self, *, with_evidence=True):
        app = agent.RealtimeAgent(self.root, upload_path=self.root / "input")
        app._build, app.spec = self.build, self.spec
        asset = dict(task_id="T17", module_id="MOD-HTML", file_path="web/index.html", test_file="")
        self.build["scaffold"]["modules"].append(asset)
        (self.root / "scaffold_contract.json").write_text(
            json.dumps(self.build["scaffold"]), encoding="utf-8")
        self.install_test()
        task = dict(task_id="T17T", kind="test", name="HTML", write_paths=[asset["file_path"]],
                    suggested_role="tester", priority="P1", deliverable="report", acceptance_items=[],
                    status="failed", attempts=1, repair_round=1, last_error="MISSING_TARGET")
        app.tasks[task["task_id"]] = task
        if with_evidence:
            app._record_evidence(task, dict(command="repair", exit_code=1, stdout_tail="MISSING_TARGET"))
        return app, task

    def test_static_retry_without_evidence_runs_tests(self):
        app, task = self.static_retry(with_evidence=False)
        self.source.write_text("def split_words(text): return text.split()\n")
        app._run_task_with_command(task)
        self.assertEqual(task["status"], "done")
        self.assertIn("test_split", app._latest_evidence(task)["stdout_tail"])

    def test_static_retry_passes_after_upstream_fix(self):
        app, task = self.static_retry()
        self.source.write_text("def split_words(text): return text.split()\n")
        app._open_gate("task_failed", task["task_id"], task["last_error"])
        with patch.object(app, "_dispatch_ready"):
            app._human_op(dict(action="retry", task_id=task["task_id"]))
        with patch.object(executor, "repair_task", wraps=executor.repair_task) as repair:
            app._run_task_with_command(task)
        repair.assert_not_called()
        self.assertEqual(task["status"], "done")
        self.assertIn("test_split", app._latest_evidence(task)["stdout_tail"])
        self.assertEqual((task["attempts"], task["repair_round"]), (2, 1))

    def test_static_retry_repairs_from_fresh_traceback(self):
        app, task = self.static_retry()
        self.source.write_text("def split_words(text): return []\n")

        def fix(out_dir, prompt, timeout):
            self.assertIn("AssertionError", prompt)
            (out_dir / self.module["file_path"]).write_text("def split_words(text): return text.split()\n")
            return {"exit_code": 0}

        with patch.object(app, "_agentic_runner", return_value=fix), \
                patch.object(executor, "repair_task", wraps=executor.repair_task) as repair:
            app._run_task_with_command(task)
        repair.assert_called_once()
        failure = repair.call_args.args[4]
        self.assertIn("Traceback", failure["stdout_tail"])
        self.assertIn(Path(self.module["test_file"]).name, failure["stdout_tail"])
        self.assertEqual(task["status"], "done", app._latest_evidence(task))
        self.assertIn("text.split()", self.source.read_text())
        self.assertEqual((task["attempts"], task["repair_round"]), (1, 1))

    def test_repair_detail_prefers_test_over_source(self):
        other = self.build["scaffold"]["modules"][1]
        for key in ("error", "last_error", "detail", "candidate_repair"):
            with self.subTest(key=key):
                path = other["test_file"].replace("/", "\\")
                evidence = {"stdout_tail": self.module["file_path"],
                            key: {"detail": path} if key == "candidate_repair" else path}
                self.assertIs(executor._resolve_repair_module_from_evidence(
                    self.build["scaffold"], evidence), other)

    def test_parallel_workspace_and_runtime(self):
        ready = threading.Barrier(2)
        entered = threading.Event()

        def run(index):
            module = self.build["scaffold"]["modules"][index]
            name = module["file_path"]

            def cli(out_dir, **kwargs):
                if entered.is_set():
                    self.fail("overlapping writers")
                entered.set()
                threading.Event().wait(.1)
                (out_dir / name).write_text("pass")
                entered.clear()
                return {"exit_code": 0}

            ready.wait(5)
            return executor.execute_code_task(self.root, self.spec, self.build,
                dict(task_id=module["task_id"], write_paths=[name]), runner=cli)

        with ThreadPoolExecutor(2) as pool:
            self.assertTrue(all(r["changed"] for r in list(pool.map(run, range(2)))))

    def test_runtime_updates_survive_contract_rollback(self):
        names = ["events.jsonl", "decisions.jsonl", "runtime_state.json", "replay/log"]
        (self.root / "replay").mkdir()
        def update(out_dir, **kwargs):
            for name in names:
                (out_dir / name).write_bytes(b"new")
            self.source.write_text("pass")
            return {"exit_code": 0}
        self.execute(update)
        with self.assertRaisesRegex(executor.AgenticExecutionError, "FROZEN_FILE_TAMPERED"):
            with executor.protect_files(self.root):
                (self.root / "events.jsonl").write_bytes(b"later")
                (self.root / "spec.json").write_bytes(b"bad")
        self.assertEqual((self.root / "events.jsonl").read_bytes(), b"later")
        self.assertEqual((self.root / "spec.json").read_bytes(), self.raw)
        for name in names[1:]:
            self.assertEqual((self.root / name).read_bytes(), b"new")

    def test_candidate_failure_and_escape(self):
        self.install_test()
        self.source.write_bytes(b"pass")
        def bad(out_dir, **kwargs):
            (out_dir / self.module["file_path"]).write_text("def split_words(t): return []")
            return {"exit_code": 0}
        result = executor.repair_task(self.root, self.spec, self.build, self.task, {}, runner=bad)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.source.read_bytes(), b"pass")
        def escape(out_dir, **kwargs):
            (out_dir / "extra.py").touch()
            return bad(out_dir)
        with self.assertRaisesRegex(executor.AgenticExecutionError, "PATH_VIOLATION"):
            executor.repair_task(self.root, self.spec, self.build, self.task,
                                 {"stdout_tail": "another failure"}, runner=escape)
        self.assertFalse((self.root / "extra.py").exists())
        self.assertEqual(self.source.read_bytes(), b"pass")

    def test_done_join(self):
        app = agent.RealtimeAgent(self.root, upload_path=self.root / "input")
        self.addCleanup(app.close)
        app._build = self.build
        app.spec = self.spec
        app.tasks = {str(i): dict(task_id=str(i), name="code", kind="code", status="running",
                                  attempts=0, suggested_role="ai", priority="high",
                                  deliverable="code", acceptance_items=[],
                                  write_paths=[m["file_path"]])
                     for i, m in enumerate(self.build["scaffold"]["modules"][:2])}
        barrier = threading.Barrier(2)
        def finish(task):
            barrier.wait(5)
            app._finish_task(task, {"exit_code": 0})
        def assemble(*args):
            self.assertTrue(all(t["status"] == "done" for t in app.tasks.values()))
        with patch.object(executor, "assemble_agentic", side_effect=assemble) as call:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(finish, app.tasks.values()))
            app._finish_task(app.tasks["0"], {"exit_code": 0})
            call.assert_called_once()
            self.assertTrue(self.build["assembled"])

    def test_prepare(self):
        files = [self.root / name for name in ("scaffold_contract.json", "app_manifest.json")]
        before = [p.read_bytes() for p in files]
        with patch("agent.workbench_tacc.prepare", side_effect=AssertionError):
            build = executor.prepare_agentic(self.root, self.spec)
        self.assertEqual(before, [p.read_bytes() for p in files])
        self.assertEqual(build["mode"], "agentic")
        self.assertEqual(json.loads(before[1])["entrypoint"]["path"], "main.py")
        for path in ("tests/__init__.py", "src/textstats/__init__.py"):
            self.assertTrue((self.root / path).is_file())

    def test_generation_and_repair(self):
        def generate(out_dir, prompt, timeout):
            for token in ("spec.json", "split_words", "ACC-01", "py_compile", "unittest"):
                self.assertIn(token, prompt)
            self.source.write_bytes(b"def split_words(text):\n    return []\n")
            return {"exit_code": 0, "stdout_tail": "done"}
        result = self.execute(generate)
        self.assertEqual(result["lines"], 2)
        self.assertEqual(result["content_hash"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(result["changed_files"], [self.module["file_path"]])

        self.install_test()

        def fix(out_dir, prompt, timeout):
            self.assertIn("AssertionError", prompt)
            self.assertIn("broken result", prompt)
            (out_dir / self.module["file_path"]).write_bytes(b"def split_words(text): return text.split()\n")
            return {"exit_code": 0}
        repaired = executor.repair_task(self.root, self.spec, self.build, self.task, {
            "command": "python -m unittest", "stdout_tail": "broken result",
            "stderr_tail": "AssertionError"}, runner=fix)
        self.assertTrue(repaired["changed"])
        self.assertIn("text.split()", self.source.read_text())

    def test_syntax_error_from_runner_rolls_back(self):
        valid = b"def split_words(text):\n    return text.split()\n"
        self.source.write_bytes(valid)

        def broken(out_dir, prompt, timeout):
            (out_dir / self.module["file_path"]).write_bytes(b"def split_words(:\n")
            return {"exit_code": 0}

        with self.assertRaisesRegex(executor.AgenticExecutionError, "SYNTAX_ERROR"):
            self.execute(broken)
        self.assertEqual(self.source.read_bytes(), valid)

    def test_diagnosis_classifies_test_error_and_stalled_history_stops_call(self):
        self.source.write_bytes(b"def split_words(text):\n    return text.split()\n")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n",
            encoding="utf-8")
        evidence = {
            "command": "python -m unittest discover -s tests",
            "stdout_tail": (
                f"ERROR: test_split (tests/test_tokenizer.py)\n"
                f"Traceback (most recent call last):\n"
                f'  File "<candidate>/tests/test_tokenizer.py", line 6, in test_split\n'
                "    self.assertEqual(result['x'], 'a')\n"
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 1 test in 0.001s\nFAILED (errors=1)"),
        }
        diagnosis = executor.diagnose_failure(self.module, self.build["scaffold"], evidence, self.spec)
        self.assertEqual(diagnosis["category"], "test_error")
        calls = []

        def runner(out_dir, prompt, timeout):
            calls.append(prompt)
            return {"exit_code": 0}

        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)
        first = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(len(calls), 1)
        second = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(second["status"], "stalled")
        self.assertIn("相同失败且源码/测试文件哈希未变", second["detail"])
        self.assertEqual(len(calls), 1)

    def test_joint_repair_fixes_source_syntax_and_test_bug_with_revision_record(self):
        self.source.write_bytes(b"def split_words(text):\n    return (\n")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n",
            encoding="utf-8")
        evidence = {"command": "codegen:agentic",
                    "stdout_tail": f"SYNTAX_ERROR: {self.module['file_path']}: invalid syntax"}
        task = dict(self.task, task_id="T5", kind="code", repair_round=1)

        def runner(out_dir, prompt, timeout):
            if "仅修订冻结单测中的测试错误" in prompt:
                (out_dir / self.module["test_file"]).write_text(
                    f"import unittest\nimport {self.module['import_path']} as m\n"
                    "class Check(unittest.TestCase):\n    def test_split(self):\n"
                    "        result = m.split_words('a b')\n"
                    "        self.assertEqual(result[0], 'a')\n",
                    encoding="utf-8")
            else:
                (out_dir / self.module["file_path"]).write_text(
                    "def split_words(text):\n    return text.split()\n", encoding="utf-8")
            return {"exit_code": 0}

        result = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(result["status"], "passed", result)
        self.assertIn("text.split()", self.source.read_text(encoding="utf-8"))
        self.assertIn("result[0]", test_path.read_text(encoding="utf-8"))
        from t_acc_pipeline import control_root
        revisions = list((control_root(self.root) / "test-revisions" / "T5").glob("rev-*.json"))
        self.assertEqual(len(revisions), 1)
        record = json.loads(revisions[0].read_text(encoding="utf-8"))
        self.assertIn("result['x']", record["original_source"])
        self.assertTrue(record["reason"])
        self.assertEqual(record["status"], "committed")
        self.assertEqual(record["review_result"], "结构守卫通过且全量单测通过，已提交正式工程")
        self.assertNotEqual(record["original_hash"], record["candidate_hash"])

    def test_repair_falls_back_to_test_expectation_edit(self):
        self.source.write_bytes(b"def split_words(text):\n    return text.split()\n")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n",
            encoding="utf-8")
        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)
        failure = {
            "command": "python -m unittest discover -s tests",
            "stdout_tail": (
                f"ERROR: test_split ({self.module['test_file']})\n"
                f"Traceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_split\n'
                "    self.assertEqual(result['x'], 'a')\n"
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 1 test in 0.001s\nFAILED (errors=1)"),
        }

        def runner(out_dir, prompt, timeout):
            if "仅修订冻结单测中的测试错误" in prompt:
                (out_dir / self.module["test_file"]).write_text(
                    f"import unittest\nimport {self.module['import_path']} as m\n"
                    "class Check(unittest.TestCase):\n    def test_split(self):\n"
                    "        result = m.split_words('a b')\n"
                    "        self.assertEqual(result[0], 'a')\n",
                    encoding="utf-8")
            return {"exit_code": 0}

        result = executor.repair_task(self.root, self.spec, self.build, task, failure, runner=runner)
        self.assertEqual(result["status"], "passed", result)
        self.assertTrue(result["changed"])
        self.assertEqual(result["path"], self.module["test_file"])
        self.assertIn("result[0]", test_path.read_text(encoding="utf-8"))
        self.assertEqual(self.source.read_bytes(), b"def split_words(text):\n    return text.split()\n")

    def test_frozen_rollback_even_on_exception(self):
        original = (self.root / "scaffold_contract.json").read_bytes()
        def corrupt(out_dir, prompt, timeout):
            (out_dir / "spec.json").unlink()
            (out_dir / "scaffold_contract.json").write_bytes(b"bad")
            (out_dir / "plan-new.json").write_bytes(b"bad")
            raise RuntimeError("runner crashed")
        with self.assertRaisesRegex(executor.AgenticExecutionError, "FROZEN_FILE_TAMPERED"):
            self.execute(corrupt)
        self.assertEqual((self.root / "spec.json").read_bytes(), self.raw)
        self.assertEqual((self.root / "scaffold_contract.json").read_bytes(), original)
        self.assertFalse((self.root / "plan-new.json").exists())

    def test_missing_empty_or_failed(self):
        for data, code in ((None, 0), (b"  ", 0), (b"ok", 1)):
            if data:
                self.source.write_bytes(data)
            with self.assertRaises(executor.AgenticExecutionError):
                self.execute(lambda **kw: {"exit_code": code})

    def test_custom_subprocess(self):
        command = [sys.executable, "-c",
                   "import sys,pathlib; pathlib.Path(sys.argv[1]).write_text("
                   "'# 分词\\ndef split_words(text): return text.split()\\n', encoding='utf-8')",
                   self.module["file_path"]]
        with patch.dict(os.environ, IDEAFLOW_AGENTIC_CLI_CMD=json.dumps(command)):
            self.execute(None)
        self.assertIn("分词", self.source.read_text(encoding="utf8"))

    def test_codex_config_and_argv(self):
        config = {"profiles": {"cli-codex-astra": {"command": ["codex.exe"], "model": "configured"}}}
        with patch.dict(os.environ, IDEAFLOW_AGENTIC_MODEL="", IDEAFLOW_AGENTIC_CLI_CMD=""), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(Path, "read_text", return_value=json.dumps(config)), \
                patch("agentic_executor.shutil.which", return_value="codex.exe"), \
                patch.object(executor, "_process") as process:
            self.assertEqual(executor.resolve_agentic_cli(self.root)["model"], "configured")
            os.environ["IDEAFLOW_AGENTIC_MODEL"] = "override"
            child = process.return_value.__enter__.return_value
            child.communicate.return_value = (b"ok", b"")
            child.returncode = 0
            executor._run_cli(self.root, "测试", 30)
            self.assertEqual(process.call_args.args[0], [
                "codex.exe", "exec", "--skip-git-repo-check", "-m", "override",
                "-s", "workspace-write", "-C", str(self.root), "-"])
            child.communicate.assert_called_once_with("测试".encode(), timeout=30)

    def test_cli_timeout_and_rollback(self):
        command = [sys.executable, "-c", "import pathlib,time; "
                   "pathlib.Path('plan.json').write_bytes(b'bad'); time.sleep(30)"]
        with patch.dict(os.environ, IDEAFLOW_AGENTIC_CLI_CMD=json.dumps(command)):
            with self.assertRaisesRegex(executor.AgenticExecutionError, "FROZEN_FILE_TAMPERED") as err:
                executor.execute_code_task(self.root, self.spec, self.build, self.task, timeout=2)
        self.assertIsInstance(err.exception.__context__, subprocess.TimeoutExpired)
        self.assertFalse((self.root / "plan.json").exists())

    def test_repair_cannot_replace_tests(self):
        path = self.root / self.module["test_file"]
        self.source.write_bytes(b"pass")
        path.write_bytes(b"original")
        def corrupt(**kwargs):
            (kwargs["out_dir"] / self.module["test_file"]).write_bytes(b"changed")
            return {"exit_code": 0}
        with self.assertRaisesRegex(executor.AgenticExecutionError, "FROZEN_FILE_TAMPERED"):
            executor.repair_task(self.root, self.spec, self.build, self.task, {}, runner=corrupt)
        self.assertEqual(path.read_bytes(), b"original")

    def test_mapping_discovers_only_real_unittest_methods(self):
        self.source.write_text("def split_words(text): return text.split()")
        path = self.root / self.module["test_file"]
        path.write_text("""from unittest import TestCase as Base
import textstats.tokenizer as m

class Decoy:
    def test_ignore(self): raise AssertionError

class TokenChecks(Base):
    def test_words(self):
        self.assertEqual(m.split_words('a b'), ['a', 'b'])
    def helper(self): raise AssertionError
""")
        doc = executor.build_agentic_case_mapping(
            self.root, self.spec, self.build["scaffold"], self.build["profile"])
        units = [case for case in doc["cases"] if case["level"] == "unit"]
        self.assertEqual([case["test_ref"] for case in units],
                         ["tests.test_tokenizer.TokenChecks.test_words"])
        self.assertEqual(units[0]["acceptance_ids"], ["ACC-01"])
        self.assertEqual(units[0]["category"], "normal")
        self.assertEqual(units[0]["source_hash"], hashlib.sha256(json.dumps(
            self.spec["acceptance"], ensure_ascii=False, sort_keys=True).encode()).hexdigest())
        from scripts.tacc.runner import run_case
        result = run_case(units[0], self.root, env=executor._env(self.root))
        self.assertEqual(result["status"], "passed", result)

    def test_many_to_many_unittest_scenario_coverage(self):
        from scripts.tacc import coverage
        from scripts.tacc.runner import run_case

        groups = [
            ("store", [1], ["reset"]),
            ("auth", [2], ["login", "login_denied"]),
            ("catalog", [3, 4], ["create_course", "course_conflict", "window_updates"]),
            ("selection", [4, 5, 6, 7], ["closed_window", "drop", "capacity_last_seat",
                                        "capacity_rejected", "history"]),
            ("marks", [4, 5, 8, 9, 10], ["roster", "roster_forbidden", "score_saved",
                                          "score_limits", "transcript"]),
            ("api", list(range(1, 11)), ["score_submission", "transcript_lower"]),
        ]
        topics = ["reset", "login", "course", "window", "drop", "capacity", "history",
                  "roster", "score", "transcript"]
        rows, modules = [], []
        for n, (topic, kinds) in enumerate(zip(topics, ["n", "ne", "ne", "ne", "n", "be",
                                                       "n", "ne", "nbe", "nb"]), 1):
            cats = [c for c in coverage.CATEGORIES if c[0] in kinds]
            rows.append(dict(id=f"ACC-{n:02}", criterion=topic, categories=cats,
                             module_ids=[f"M-{i:02}" for i, (_, ids, _) in enumerate(groups, 1)
                                         if n in ids],
                             category_reasons={c: "outside scope" for c in coverage.CATEGORIES
                                               if c not in cats}))
        (self.root / "tests/school.py").write_text("""
class School:
    def __init__(self):
        self.courses = set()
        self.students = {'amy'}
        self.open = True
        self.scores = [90]

    def login(self, user):
        return {'amy': 'student', 'tom': 'teacher'}[user]

    def create(self, name):
        if name in self.courses:
            raise ValueError(name)
        self.courses.add(name)
        return name

    def enroll(self, name):
        if not self.open or len(self.students) >= 2:
            raise ValueError(name)
        self.students.add(name)
        return 2 - len(self.students)

    def roster(self, actor):
        if self.login(actor) != 'teacher':
            raise PermissionError(actor)
        return sorted(self.students)

    def grade(self, score):
        if not 0 <= score <= 100:
            raise ValueError(score)
        self.scores.append(score)
        return self.scores[-1]
""")
        checks = {
            "reset": "s.create('art')\ns.__init__()\nself.assertFalse(s.courses)",
            "login": "self.assertEqual(s.login('amy'), 'student')",
            "login_denied": "with self.assertRaises(KeyError): s.login('unknown')",
            "create_course": "self.assertEqual(s.create('art'), 'art')",
            "course_conflict": "s.create('art')\nwith self.assertRaises(ValueError): s.create('art')",
            "window_updates": "s.open = False\ns.open = True\nself.assertEqual(s.enroll('bob'), 0)",
            "closed_window": "s.open = False\nwith self.assertRaises(ValueError): s.enroll('bob')",
            "drop": "s.students.remove('amy')\nself.assertFalse(s.roster('tom'))",
            "capacity_last_seat": "self.assertEqual(s.enroll('bob'), 0)",
            "capacity_rejected": "s.enroll('bob')\nwith self.assertRaises(ValueError): s.enroll('eve')",
            "history": "s.grade(80)\nself.assertEqual(s.scores[0], 90)",
            "roster": "self.assertEqual(s.roster('tom'), ['amy'])",
            "roster_forbidden": "with self.assertRaises(PermissionError): s.roster('amy')",
            "score_saved": "self.assertEqual(s.grade(92), 92)",
            "score_limits": "self.assertEqual(s.grade(100), 100)",
            "score_submission": "with self.assertRaises(ValueError): s.grade(101)",
            "transcript": "s.grade(80)\nself.assertEqual(s.scores, [90, 80])",
            "transcript_lower": "s.grade(60)\nself.assertEqual(s.scores[-1], 60)",
        }
        for i, (name, _, methods) in enumerate(groups, 1):
            path = f"tests/test_{name}.py"
            modules.append(dict(module_id=f"MOD-M-{i:02}", test_file=path))
            source = "import unittest\nfrom tests.school import School\nclass Checks(unittest.TestCase):\n"
            for method in methods:
                check = checks[method].replace("\n", "\n        ")
                source += f"    def test_{method}(self):\n        s = School()\n        {check}\n"
            (self.root / path).write_text(source)
        doc = executor.build_agentic_case_mapping(
            self.root, dict(self.spec, acceptance=rows, modules=[]), {"modules": modules},
            dict(self.build["profile"], capability="static_web", web={}))
        saved = json.loads((self.root / "tests/t_acc_cases.json").read_bytes())
        self.assertEqual(doc, saved)
        executor.scaffold_contract.require_valid(saved, "test-case.schema.json", "cases")
        cases = saved["cases"]
        self.assertEqual(len({c["test_ref"] for c in cases}), 18)
        for case in cases:
            acc, = case["acceptance_ids"]
            self.assertIn(topics[int(acc.split("-")[1]) - 1], case["test_ref"].split(".")[-1])
        results = [run_case(c, self.root, env=executor._env(self.root)) for c in cases]
        cats = {r["id"]: r["categories"] for r in rows}
        report = coverage.evaluate(cases, results, required=list(cats), core=list(cats),
                                   categories_by_acceptance=cats)
        self.assertEqual(report["missing_acceptance_ids"], [])
        self.assertEqual(report["missing_scenarios"], [])
        self.assertTrue(coverage.is_complete(report), report)

    def test_refresh_only_before_freeze_and_pass(self):
        app = agent.RealtimeAgent(self.root, auto_exec=True, upload_path=self.root / "input")
        app._build, app.spec = self.build, self.spec
        self.install_test()
        path = self.root / "tests/t_acc_cases.json"
        path.write_text("{}")
        executor.refresh_agentic_g1(self.root)
        app.delivery_checks = {"t_acc": {"status": "failed"}}
        app._refresh_agentic_cases()
        self.assertEqual(json.loads(path.read_bytes()), self.build["cases"])
        self.assertTrue(self.build["cases"]["cases"])
        self.assertEqual(assembly.verify_g1_manifest(self.root), [])
        path.write_text("{}")
        with self.assertRaises(ValueError):
            app._refresh_agentic_cases()
        app._tacc_baseline = {"status": "frozen"}
        app._refresh_agentic_cases()
        app._tacc_baseline = None
        app.delivery_checks = {"t_acc": {"status": "passed"}}
        app._refresh_agentic_cases()
        self.assertEqual(path.read_text(), "{}")

    def test_frozen_category_and_module_ownership(self):
        self.install_test()
        row = dict(self.spec["acceptance"][0], module_ids=["M-01"], categories=["normal"],
                   category_reasons={"boundary": "no range", "error": "no invalid input"})
        spec = dict(self.spec, acceptance=[row])
        profile = dict(self.build["profile"], external_cases=[])
        path = self.root / self.module["test_file"]
        doc = executor.build_agentic_case_mapping(self.root, spec, self.build["scaffold"], profile)
        case, = doc["cases"]
        self.assertEqual(case["module_ids"], ["MOD-M-01"])
        self.assertEqual(case["category"], "normal")
        path.write_text(path.read_text().replace("test_split", "test_error_split"))
        saved = (self.root / "tests/t_acc_cases.json").read_bytes()
        with self.assertRaisesRegex(executor.AgenticExecutionError, "INVALID_CASE_MAPPING"):
            executor.build_agentic_case_mapping(self.root, spec, self.build["scaffold"], profile)
        self.assertEqual((self.root / "tests/t_acc_cases.json").read_bytes(), saved)
        row["module_ids"] = ["M-02"]
        with self.assertRaisesRegex(executor.AgenticExecutionError, "NO_TESTS"):
            executor.build_agentic_case_mapping(self.root, spec, self.build["scaffold"], profile)

    def test_failed_cli_logged_once(self):
        app = agent.RealtimeAgent(self.root, upload_path=self.root / "input")
        self.addCleanup(app.close)
        with patch.object(executor, "_run_cli", side_effect=subprocess.TimeoutExpired("cli", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                app._agentic_runner("repair", "T1")(self.root, "private prompt", 1)
        self.assertEqual(app.model_calls, 1)
        call, = app.model_call_log
        self.assertEqual((call["provider"], call["task_id"], call["status"]),
                         ("agentic_cli", "T1", "error"))
        self.assertNotIn("private prompt", str(call))

    def test_g1_uses_runtime_port_for_start_and_restart(self):
        import release_gate
        from scripts.tacc import g1_adapter
        runtime = ["python", "main.py", "--host", "127.0.0.1", "--port", "{port}"]
        manifest = {"app_type": "web", "entrypoint": {"start_command": runtime[:-1] + ["8000"]},
                    "web_runtime": {"start_command": runtime, "health_path": "/api/health"}}
        (self.root / "main.py").write_text(SERVER)
        (self.root / "src").mkdir(exist_ok=True)
        (self.root / "src/sample.py").write_text("value = 1")
        legacy = g1_adapter.adapt(manifest, self.root, actual_python="3.11")
        self.assertEqual(legacy["run_cmd"], runtime)
        checks = release_gate._runtime_body(self.root, legacy, self.root, 4, None, None,
                                            False, sys.executable, os.environ.copy())
        for name in ("start", "restart"):
            argv = json.loads((self.root / f"g1-{name}.txt").read_text().splitlines()[0][2:])
            probe = json.loads((self.root / "g1-probe.json").read_bytes())
            self.assertEqual(probe["url"], f"http://127.0.0.1:{int(argv[-1])}/api/health")
            self.assertEqual(next(c["status"] for c in checks if c["id"] == name), "passed")

    def test_persistent_candidate_preserves_first_fix_and_does_not_rerun_passed(self):
        self.source.write_text("def split_words(text):\n    return text.split()\n", encoding="utf-8")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        buggy = (
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n"
            "    def test_two(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['y'], 'b')\n"
        )
        test_path.write_text(buggy, encoding="utf-8")
        evidence = {
            "command": "python -m unittest discover -s tests",
            "stdout_tail": (
                f"ERROR: test_one (test_tokenizer.Check.test_one)\n"
                "Traceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_one\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "=" * 70 + "\n"
                f"ERROR: test_two (test_tokenizer.Check.test_two)\n"
                "Traceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 9, in test_two\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 2 tests in 0.001s\nFAILED (errors=2)"),
        }
        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)
        calls = []

        def runner(out_dir, prompt, timeout):
            calls.append(prompt)
            content = (out_dir / self.module["test_file"]).read_text(encoding="utf-8")
            if len(calls) == 1:
                content = content.replace("result['x']", "result[0]")
            else:
                content = content.replace("result['y']", "result[1]")
            (out_dir / self.module["test_file"]).write_text(content, encoding="utf-8")
            return {"exit_code": 0}

        first = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertTrue(first.get("candidate_updated"), first)
        self.assertNotEqual(first["status"], "passed")
        self.assertIn("result['x']", test_path.read_text(encoding="utf-8"),
                      "正式工程在候选未通过时不得被修改")
        from t_acc_pipeline import control_root
        candidate_test = control_root(self.root) / "repair-candidates" / "T1T" / "workspace" / self.module["test_file"]
        self.assertIn("result[0]", candidate_test.read_text(encoding="utf-8"))
        revisions = sorted((control_root(self.root) / "test-revisions" / "T1T").glob("rev-*.json"))
        self.assertEqual(len(revisions), 1)
        candidate_record = json.loads(revisions[0].read_text(encoding="utf-8"))
        self.assertEqual(candidate_record["status"], "candidate")
        self.assertNotIn("已提交", candidate_record["review_result"])
        second = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(second["status"], "passed", second)
        final = test_path.read_text(encoding="utf-8")
        self.assertIn("result[0]", final)
        self.assertIn("result[1]", final)
        revisions = sorted((control_root(self.root) / "test-revisions" / "T1T").glob("rev-*.json"))
        self.assertEqual(len(revisions), 2)
        self.assertEqual(json.loads(revisions[0].read_text(encoding="utf-8"))["status"], "candidate")
        self.assertEqual(json.loads(revisions[1].read_text(encoding="utf-8"))["status"], "committed")
        before_calls = len(calls)
        third = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(third["status"], "unchanged")
        self.assertEqual(len(calls), before_calls)

    def test_revision_guard_rejection_keeps_official_unchanged(self):
        self.source.write_text("def split_words(text):\n    return text.split()\n", encoding="utf-8")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        original = (
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n"
        )
        test_path.write_text(original, encoding="utf-8")
        evidence = {
            "command": "python -m unittest discover -s tests",
            "stdout_tail": (
                f"ERROR: test_split (test_tokenizer.Check.test_split)\n"
                "Traceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_split\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 1 test in 0.001s\nFAILED (errors=1)"),
        }
        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)

        def weak_runner(out_dir, prompt, timeout):
            (out_dir / self.module["test_file"]).write_text(
                original.replace("self.assertEqual(result['x'], 'a')",
                                 "self.assertTrue(True)"), encoding="utf-8")
            return {"exit_code": 0}

        result = executor.repair_task(self.root, self.spec, self.build, task, evidence,
                                      runner=weak_runner)
        self.assertEqual(result["status"], "rejected", result)
        self.assertEqual(test_path.read_text(encoding="utf-8"), original)
        from t_acc_pipeline import control_root
        meta = json.loads((control_root(self.root) / "repair-candidates" / "T1T" / "meta.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(meta["version"], 0)
        revisions = list((control_root(self.root) / "test-revisions" / "T1T").glob("rev-*.json"))
        self.assertEqual(len(revisions), 1)
        rejected = json.loads(revisions[0].read_text(encoding="utf-8"))
        self.assertEqual(rejected["status"], "rejected")
        self.assertTrue(rejected["review_result"].startswith("rejected:"))

    def test_binding_stale_rejects_commit_after_official_changed(self):
        self.source.write_text("def split_words(text):\n    return text.split()\n", encoding="utf-8")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        buggy = (
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n"
            "    def test_two(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['y'], 'b')\n"
        )
        test_path.write_text(buggy, encoding="utf-8")
        evidence = {
            "stdout_tail": (
                f"ERROR: test_one (test_tokenizer.Check.test_one)\nTraceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_one\n'
                "TypeError: list indices must be integers or slices, not str\n"
                + "=" * 70 + "\n"
                f"ERROR: test_two (test_tokenizer.Check.test_two)\nTraceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 9, in test_two\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 2 tests in 0.001s\nFAILED (errors=2)"),
        }
        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)
        calls = []

        def runner(out_dir, prompt, timeout):
            calls.append(prompt)
            content = (out_dir / self.module["test_file"]).read_text(encoding="utf-8")
            if len(calls) == 1:
                content = content.replace("result['x']", "result[0]")
            else:
                content = content.replace("result['y']", "result[1]")
            (out_dir / self.module["test_file"]).write_text(content, encoding="utf-8")
            return {"exit_code": 0}

        first = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertTrue(first.get("candidate_updated"), first)
        self.source.write_text("def split_words(text):\n    return text.split()\n# changed\n",
                               encoding="utf-8")
        second = executor.repair_task(self.root, self.spec, self.build, task, evidence, runner=runner)
        self.assertEqual(second["status"], "rejected", second)
        self.assertIn("BINDING_STALE", second["detail"])
        self.assertNotIn("result[0]", test_path.read_text(encoding="utf-8"),
                         "旧绑定失效时不得提交候选改动")

    def test_no_progress_ignores_timing_and_temp_directories(self):
        self.source.write_text("def split_words(text):\n    return text.split()\n", encoding="utf-8")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n    def test_split(self):\n"
            "        result = m.split_words('a b')\n"
            "        self.assertEqual(result['x'], 'a')\n", encoding="utf-8")
        first_evidence = {
            "stdout_tail": (
                f"ERROR: test_split (test_tokenizer.Check.test_split)\nTraceback (most recent call last):\n"
                f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_split\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 1 test in 0.001s\nFAILED (errors=1)"),
        }
        second_evidence = {
            "stdout_tail": (
                f"ERROR: test_split (test_tokenizer.Check.test_split)\nTraceback (most recent call last):\n"
                f'  File "C:/Temp/another-run/{self.module["test_file"]}", line 6, in test_split\n'
                "TypeError: list indices must be integers or slices, not str\n"
                "Ran 1 test in 9.99s\nFAILED (errors=1)"),
        }
        calls = []

        def runner(out_dir, prompt, timeout):
            calls.append(prompt)
            return {"exit_code": 0}

        task = dict(self.task, task_id="T1T", kind="test", repair_round=1)
        first = executor.repair_task(self.root, self.spec, self.build, task, first_evidence, runner=runner)
        self.assertEqual(first["status"], "failed")
        second = executor.repair_task(self.root, self.spec, self.build, task, second_evidence, runner=runner)
        self.assertEqual(second["status"], "stalled")
        self.assertEqual(len(calls), 1)

    def test_diagnosis_per_failure_and_filename_in_body_not_traceback(self):
        output = (
            "ERROR: test_a (test_tokenizer.Check.test_a)\n"
            "Traceback (most recent call last):\n"
            f'  File "<candidate>/{self.module["test_file"]}", line 6, in test_a\n'
            "    self.fail('server.py exploded')\n"
            "TypeError: server.py exploded\n"
            + "=" * 70 + "\n"
            "FAIL: test_b (test_tokenizer.Check.test_b)\n"
            "Traceback (most recent call last):\n"
            f'  File "<candidate>/{self.module["file_path"]}", line 2, in split_words\n'
            "    return []\n"
            "AssertionError: [] != ['a']\n"
            "Ran 2 tests in 0.001s\nFAILED (failures=1, errors=1)"
        )
        diagnosis = executor.diagnose_failure(
            self.module, self.build["scaffold"], {"stdout_tail": output}, self.spec)
        by_test = {row["test_id"]: row["category"] for row in diagnosis["failures"]}
        self.assertEqual(by_test["test_tokenizer.Check.test_a"], "test_error")
        self.assertEqual(by_test["test_tokenizer.Check.test_b"], "implementation_error")
        self.assertEqual(len(diagnosis["failures"]), 2)
        self.assertFalse(any(row["source_frames"] for row in diagnosis["failures"]
                             if row["test_id"].endswith("test_a")))

    def test_failure_summary_shows_real_failure_not_ok_line(self):
        import execution_loop
        output = (
            "test_ok (tests.test_x.Case.test_ok) ... ok\n"
            "test_bad (tests.test_x.Case.test_bad) ... ERROR\n"
            "=" * 70 + "\n"
            "ERROR: test_bad (tests.test_x.Case.test_bad)\n"
            "Traceback (most recent call last):\n"
            '  File "<candidate>/tests/test_x.py", line 9, in test_bad\n'
            "TypeError: bad argument\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n"
            "FAILED (errors=1)"
        )
        parsed = execution_loop.parse_unittest_output(output)
        summary = execution_loop.unittest_failure_summary(parsed)
        self.assertIn("test_bad", summary)
        self.assertIn("TypeError", summary)
        self.assertNotIn("ok", summary)
        self.assertNotIn("test_ok", summary)

    def test_probe_redirect_scenarios(self):
        template = """
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
ROUTES = %s
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        status, headers, body = ROUTES.get(self.path, (404, {}, 'missing'))
        raw = body.encode('utf-8')
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def log_message(self, *args):
        pass
p = argparse.ArgumentParser()
p.add_argument('--host')
p.add_argument('--port', type=int)
args = p.parse_args()
HTTPServer((args.host, args.port), H).serve_forever()
"""
        health = (200, {}, "ok")
        cases = [
            ("home-200", {"/api/health": health, "/": (200, {}, "home")}, None),
            ("redirect-login", {"/api/health": health,
                                "/": (302, {"Location": "/login"}, ""),
                                "/login": (200, {}, "login")}, None),
            ("redirect-loop", {"/api/health": health,
                               "/": (302, {"Location": "/a"}, ""),
                               "/a": (302, {"Location": "/"}, "")}, "WEB_REDIRECT_LOOP"),
            ("redirect-external", {"/api/health": health,
                                   "/": (302, {"Location": "http://evil.example/"}, "")},
             "WEB_REDIRECT_EXTERNAL"),
            ("login-missing", {"/api/health": health,
                               "/": (302, {"Location": "/login"}, "")}, "WEB_HEALTH_FAILED"),
            ("health-failed", {"/api/health": (500, {}, "bad"), "/": (200, {}, "home")},
             "WEB_HEALTH_FAILED"),
        ]
        for name, routes, expected in cases:
            with self.subTest(name=name):
                (self.root / "main.py").write_text(template % json.dumps(routes), encoding="utf-8")
                if expected:
                    with self.assertRaisesRegex(executor.AgenticExecutionError, expected):
                        executor._probe(self.root, "main.py", 6)
                else:
                    result = executor._probe(self.root, "main.py", 6)
                    self.assertEqual(result["status"], "passed")
                    self.assertEqual(result["responses"]["/api/health"], 200)
                    if name == "redirect-login":
                        self.assertEqual(result["responses"]["/"], 302)
                        self.assertEqual(result["responses"]["/login"], 200)
                        self.assertEqual(result["entry"], "/login")

    def test_web_delivery(self):
        spec = json.loads((ROOT / "cases/specs/jiaowu.spec.json").read_bytes())
        (self.root / "spec.json").write_text(json.dumps(spec))
        build = executor.prepare_agentic(self.root, spec)
        def assemble(out_dir, prompt, timeout):
            self.assertIn("/api/health", prompt)
            (out_dir / "main.py").write_text(SERVER)
            (out_dir / "README.md").write_text("python main.py")
            return {"exit_code": 0}
        manifest = executor.assemble_agentic(self.root, spec, build, runner=assemble)
        self.assertEqual(manifest["web_runtime"]["stage"], "assembled")
        self.assertEqual(manifest["delivery_contract"], spec["delivery_contract"])
        from scripts.tacc.runner import run_cases
        from project_adapters import WebAdapter
        cases = build["cases"]["cases"]
        self.assertEqual([c["executor"] for c in cases], ["http", "page"])
        adapter = WebAdapter()
        session = adapter.start(self.root, contract=manifest["web_runtime"], timeout=1)
        try:
            results = run_cases(cases, self.root, web={"adapter": adapter, "session": session})
            # The fixture returns HTTP 200 with an empty page. Smoke alone must not certify it.
            self.assertEqual([r["status"] for r in results], ["passed", "failed"], results)
        finally:
            adapter.stop(session)
            self.assertIsNotNone(session.process.poll())
        result = executor.verify_agentic_delivery(self.root, spec, build, timeout=8)
        self.assertEqual(result["status"], "passed", result)
        check = result["checks"][-1]
        self.assertEqual(check["responses"], {"/api/health": 200, "/": 200})
        with socket.socket() as client:
            client.settimeout(1)
            self.assertNotEqual(client.connect_ex(("127.0.0.1", check["port"])), 0)
        self.assertEqual(json.loads(Path(result["report_path"]).read_bytes())["status"], "passed")

    def test_failed_checks_open_human_gate(self):
        app = agent.RealtimeAgent(self.root, auto_exec=True, upload_path=self.root / "input")
        app._build = self.build
        app.spec = self.spec
        (self.root / "main.py").write_text("print(1)")
        (self.root / "tests/test_empty.py").write_text("import unittest")
        with app.lock:
            app._run_delivery_checks()
        self.assertEqual(app.status, "waiting_human")
        self.assertTrue(app.pending_gates)
        self.assertEqual(app.delivery_checks["agentic"]["status"], "failed")
        self.assertFalse(app.delivery_gate()["can_confirm"])

    def test_workbench(self):
        out = self.root / "project"
        app = agent.RealtimeAgent(out, auto_exec=True, upload_path=self.root / "input")
        app.auto_deps = False
        repairs = []
        self.addCleanup(app.close)

        def reviewer(system, user, request_id):
            self.assertTrue(request_id.startswith("final_review"))
            return {"schema_version": "1.0", "verdict": "passed", "summary": "逐条复核",
                    "stack": {"languages": ["python"], "project_type": "cli"}, "findings": [],
                    "checked_acceptance": [{"acceptance_id": row["id"], "status": "covered",
                                            "evidence": row["verify"]} for row in self.spec["acceptance"]]}
        app.provider = reviewer

        def run(out_dir, prompt, timeout):
            paths = json.loads(prompt.splitlines()[0].split("=", 1)[1])
            target = next((p for p in app._build["scaffold"]["modules"] if p["file_path"] in paths), None)
            if target:
                source = out_dir / target["file_path"]
                source.write_bytes((ROOT / "cases/specs/replies/wordcount" / source.name).read_bytes())
                if len(paths) == 1:
                    repairs.append(prompt)
                    return {"exit_code": 0}
                if source.stem == "tokenizer":
                    source.write_text("def split_words(text):\n    return []\n")
                acc, normal, boundary, invalid, error = {
                    "tokenizer": ("acc_01", "m.split_words('Hello!'), ['hello']",
                                  "m.split_words(' '), []", "m.split_words(None)", "TypeError"),
                    "stats": ("acc_02", "m.summarize('A')['words'], 1",
                              "m.summarize('')['chars'], 0", "m.summarize(None)", "TypeError"),
                    "formatting": ("acc_03", "m.format_summary(dict(words=1, chars=2)), 'words=1 chars=2'",
                                   "m.format_summary(dict(words=0, chars=0)), 'words=0 chars=0'",
                                   "m.format_summary({})", "ValueError"),
                }[source.stem]
                (out_dir / target["test_file"]).write_text(
                    f"""import unittest
import {target['import_path']} as m


class Check(unittest.TestCase):
    def test_{acc}_normal(self):
        self.assertEqual({normal})

    def test_{acc}_boundary(self):
        self.assertEqual({boundary})

    def test_{acc}_error(self):
        with self.assertRaises({error}):
            {invalid}
""")
            else:
                entry = assembly.generate_entry_source(app._build["scaffold"], app._build["profile"])
                (out_dir / "main.py").write_text(entry, encoding="utf8")
            return {"exit_code": 0}

        with patch.dict(os.environ, IDEAFLOW_EXECUTION_MODE=" Agentic "), \
                patch.object(executor, "_run_cli", side_effect=run), \
                patch.object(app, "_start_auto_executor"), \
                patch("agent.workbench_tacc.prepare", side_effect=AssertionError):
            app.start(self.spec, self.raw)
            with app.lock:
                app.process({"type": "human_op", "action": "approve"})
                for _ in range(20):
                    task = next((t for t in app.tasks.values() if t["status"] == "running"), None)
                    if not task:
                        break
                    app.process({"type": "ai_report", "result": "done", "task_id": task["task_id"]})
            self.assertEqual(app.status, "delivery_pending", (app.pending_gates, app.delivery_checks))
            self.assertEqual(app.delivery_checks["agentic"]["status"], "passed")
            self.assertEqual(app.delivery["status"], "draft")
            self.assertEqual(len(repairs), 1)
            self.assertIn("AssertionError", repairs[0])
            self.assertIn("unittest", app._latest_evidence(app.tasks["T1T"])["command"])
            gate = app.delivery_gate()
            self.assertIs(gate["can_confirm"], True, gate)
            tacc = app.delivery_checks["t_acc"]
            self.assertEqual((tacc["status"], tacc["exit_code"]), ("passed", 0))
            self.assertEqual(app.delivery_checks["final_review"]["status"], "passed")
            report = Path(tacc["report_path"])
            self.assertEqual(gate["evidence_hash"], hashlib.sha256(report.read_bytes()).hexdigest())
            self.assertEqual(assembly.verify_g1_manifest(out), [])
            self.assertTrue(all((out / name).is_file() for name in ("requirements.lock", "README.md")))
            cases = (out / "tests/t_acc_cases.json").read_bytes()
            self.assertNotIn(b"\r", cases)
            self.assertEqual(json.loads(cases), app._build["cases"])
            calls = [c for c in app.model_call_log if c["provider"] == "agentic_cli"]
            self.assertEqual(len(calls), 5)
            self.assertTrue(all(c["task_id"] and c["duration_ms"] >= 0 for c in calls))
            self.assertEqual(app.model_calls, len(calls) + 1)
            entry = out / "main.py"
            original = entry.read_bytes()
            entry.write_bytes(original + b"\n")
            self.assertFalse(app.delivery_gate()["can_confirm"])
            self.assertTrue(assembly.verify_g1_manifest(out))
            entry.write_bytes(original)
            self.assertTrue(app.delivery_gate()["can_confirm"])
            report.write_bytes(report.read_bytes() + b" ")
            self.assertFalse(app.delivery_gate()["can_confirm"])
            self.assertTrue(all(t["status"] == "done" for t in app.tasks.values()))

    def test_default_agentic_and_explicit_legacy(self):
        build = {"mode": "agentic", "scaffold": self.build["scaffold"],
                 "profile": self.build["profile"], "plan": {}, "cases": {"cases": []},
                 "done": []}
        app = agent.RealtimeAgent(self.root / "agentic", auto_exec=True,
                                  upload_path=self.root / "input")
        self.addCleanup(app.close)
        app.auto_deps = False
        app.provider = object()
        with patch.dict(os.environ, IDEAFLOW_EXECUTION_MODE=""), \
                patch("agent.workbench_tacc.prepare", side_effect=AssertionError) as legacy, \
                patch.object(executor, "prepare_agentic", return_value=build) as agentic:
            self.assertTrue(executor.is_agentic_mode())
            app.start(self.spec, self.raw)
            with patch.object(app, "_start_auto_executor"):
                app.process({"type": "human_op", "action": "approve"})
            agentic.assert_called_once()
            legacy.assert_not_called()

        legacy_app = agent.RealtimeAgent(self.root / "legacy", auto_exec=True,
                                         upload_path=self.root / "input")
        self.addCleanup(legacy_app.close)
        legacy_app.auto_deps = False
        legacy_app.provider = object()
        with patch.dict(os.environ, IDEAFLOW_EXECUTION_MODE="legacy"), \
                patch("agent.workbench_tacc.prepare", side_effect=ValueError("legacy")) as legacy, \
                patch.object(executor, "prepare_agentic") as agentic:
            self.assertFalse(executor.is_agentic_mode())
            legacy_app.start(self.spec, self.raw)
            legacy_app.process({"type": "human_op", "action": "approve"})
            legacy.assert_called_once()
            agentic.assert_not_called()
            self.assertEqual(legacy_app.pending_gates[0]["gate_type"], "scaffold_failed")

    def test_agentic_cli_uses_configured_workbuddy_profile(self):
        config = {"agentic_cli": {
            "command": ["codebuddy", "-p", "--permission-mode", "acceptEdits"],
            "model": "codebuddy"}}
        with patch.dict(os.environ, IDEAFLOW_AGENTIC_MODEL="", IDEAFLOW_AGENTIC_CLI_CMD="",
                        IDEAFLOW_CLI_CONFIG=""), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(Path, "read_text", return_value=json.dumps(config)), \
                patch("agentic_executor.shutil.which", return_value="codebuddy"):
            resolved = executor.resolve_agentic_cli(self.root)
            self.assertEqual(resolved["model"], "codebuddy")
            self.assertEqual(resolved["command"],
                             ["codebuddy", "-p", "--permission-mode", "acceptEdits"])

    def test_module_path_overrides_plan_placeholder_and_env_timeout(self):
        captured = {}
        placeholder_task = dict(task_id="T1", name="分词", write_paths=["t1.py"])

        def runner(out_dir, prompt, timeout):
            captured["prompt"] = prompt
            captured["timeout"] = timeout
            paths = json.loads(prompt.splitlines()[0].split("=", 1)[1])
            captured["allowed"] = paths
            (out_dir / self.module["file_path"]).write_text("def split_words(text):\n    return text.split()\n")
            return {"exit_code": 0, "stdout_tail": "ok"}

        with patch.dict(os.environ, IDEAFLOW_AGENTIC_TIMEOUT="600"):
            result = executor.execute_code_task(self.root, self.spec, self.build, placeholder_task, runner=runner)
        self.assertEqual(captured["timeout"], 600)
        self.assertEqual(captured["allowed"], [self.module["file_path"], self.module["test_file"]])
        self.assertNotIn("t1.py", captured["allowed"])
        self.assertEqual(result["path"], self.module["file_path"])
        self.assertIn("勿通读整份大文件", captured["prompt"])

    def test_assemble_ignores_descriptive_required_artifacts(self):
        self.assertTrue(executor._is_concrete_artifact_path("app.py"))
        self.assertTrue(executor._is_concrete_artifact_path("web/index.html"))
        self.assertTrue(executor._is_concrete_artifact_path("../evil.py"))
        self.assertFalse(executor._is_concrete_artifact_path("本地网页及静态资源"))
        self.assertFalse(executor._is_concrete_artifact_path("多学期示例数据"))
        self.assertFalse(executor._is_concrete_artifact_path("一键启动脚本"))

    def test_external_cases_and_adapter_module_acc_tags(self):
        spec = dict(
            self.spec,
            acceptance=[
                {"id": "ACC-R-01-01", "requirement_id": "R-01",
                 "criterion": "自动打开本地首页，页面样式和交互可用",
                 "input": "启动服务", "expected": "显示首页", "categories": ["normal"],
                 "category_reasons": {"boundary": "无数值范围", "error": "仅验证正常启动"}},
                {"id": "ACC-R-02-01", "requirement_id": "R-02",
                 "criterion": "切换预置账号", "input": "切换", "expected": "成功", "categories": ["normal"],
                 "category_reasons": {"boundary": "无边界", "error": "仅验证正常切换"}},
            ],
        )
        profile = {
            "capability": "web_service",
            "web": {"health_path": "/api/health"},
            "delivery_contract": {"references": {"requirements": ["R-01", "R-02"]}},
        }
        ext = executor._external_cases(spec, profile)
        self.assertEqual([c["acc"] for c in ext], ["ACC-R-01-01", "ACC-R-01-01"])
        self.assertEqual([c["execution"]["path"] for c in ext], ["/api/health", "/"])

        # Adapter module with no acceptance_ids using shorthand test_acc_01_* should not abort mapping
        (self.root / "tests/test_adapter.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_acc_01_normal_smoke(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (self.root / "tests/test_main.py").write_text(
            "import unittest\nclass M(unittest.TestCase):\n"
            "    def test_acc_r_01_01_normal_home(self):\n        self.assertTrue(True)\n"
            "    def test_acc_r_02_01_normal_switch(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        scaffold = {
            "modules": [
                {"module_id": "MOD-M-01", "file_path": "m1.py", "test_file": "tests/test_main.py",
                 "acceptance_ids": ["ACC-R-01-01", "ACC-R-02-01"]},
                {"module_id": "MOD-M-10", "file_path": "web_backend.py", "test_file": "tests/test_adapter.py",
                 "acceptance_ids": []},
            ]
        }
        doc = executor.build_agentic_case_mapping(self.root, spec, scaffold, profile, write=False)
        covered = {a for c in doc["cases"] for a in c["acceptance_ids"]}
        self.assertEqual(covered, {"ACC-R-01-01", "ACC-R-02-01"})

    def test_repair_task_resolved_module_overrides_static_design_refs(self):
        static_mod = {
            "module_id": "M-11",
            "file_path": "web/index.html",
            "language": "html",
            "test_file": "",
        }
        build = {
            "mode": "agentic",
            "scaffold": {"modules": [self.module, static_mod]},
        }
        (self.root / "web").mkdir(parents=True, exist_ok=True)
        (self.root / "web/index.html").write_text("<html></html>\n", encoding="utf-8")
        # 制造一个当前失败的源码
        (self.root / self.module["file_path"]).write_text("def split_words(text):\n    return []\n", encoding="utf-8")
        (self.root / self.module["test_file"]).write_text(
            f"import unittest\nimport {self.module['import_path']} as m\n"
            "class Check(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(m.split_words('Hello!'), ['hello'])\n",
            encoding="utf-8",
        )
        task = {
            "task_id": "T17T",
            "name": "测试：Web 页面结构",
            "design_refs": ["M-11"],
            "write_paths": [],
            "repair_round": 1,
        }
        evidence = {
            "command": "python -m unittest discover -s tests -p test_*.py -v",
            "stdout_tail": f"FAIL: test_ok ({self.module['test_file']})\nAssertionError: [] != ['hello']",
        }
        captured = {}

        def runner(out_dir, prompt, timeout):
            captured["allowed"] = json.loads(prompt.splitlines()[0].split("=", 1)[1])
            (out_dir / self.module["file_path"]).write_text(
                "import re\ndef split_words(text):\n    return re.findall(r'[a-z]+', text.lower())\n",
                encoding="utf-8",
            )
            return {"exit_code": 0, "stdout_tail": "fixed"}

        res = executor.repair_task(self.root, self.spec, build, task, evidence, runner=runner)
        self.assertEqual(captured["allowed"], [self.module["file_path"]])
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["path"], self.module["file_path"])

    def test_case_mapping_accepts_valid_spec_acc_across_module_reassignment(self):
        spec = dict(
            self.spec,
            acceptance=[
                {"id": "ACC-R-03-01", "requirement_id": "R-03",
                 "criterion": "课程创建", "input": "创建课程", "expected": "成功", "categories": ["normal"],
                 "category_reasons": {"boundary": "无", "error": "无"}},
                {"id": "ACC-R-04-01", "requirement_id": "R-04",
                 "criterion": "选课开关持久化", "input": "切换开关", "expected": "持久化", "categories": ["normal"],
                 "category_reasons": {"boundary": "无", "error": "无"}},
            ],
        )
        profile = {
            "capability": "web_service",
            "web": {"health_path": "/api/health"},
            "delivery_contract": {"references": {"requirements": ["R-03", "R-04"]}},
        }
        (self.root / "tests/test_m_06.py").write_text(
            "import unittest\nclass M6(unittest.TestCase):\n"
            "    def test_acc_r_03_01_normal_course(self):\n        self.assertTrue(True)\n"
            "    def test_acc_r_04_01_normal_switch(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        scaffold = {
            "modules": [
                {"module_id": "MOD-M-06", "file_path": "m6.py", "test_file": "tests/test_m_06.py",
                 "acceptance_ids": ["ACC-R-03-01"]},
            ]
        }
        doc = executor.build_agentic_case_mapping(self.root, spec, scaffold, profile, write=False)
        covered = {a for c in doc["cases"] for a in c["acceptance_ids"]}
        self.assertEqual(covered, {"ACC-R-03-01", "ACC-R-04-01"})

    def test_pending_gates_dedupe_and_prune_on_task_done(self):
        app = agent.RealtimeAgent(self.root / "gates", mock=True, upload_path=self.root / "in")
        app.tasks = {
            "T17T": {"task_id": "T17T", "name": "测试", "status": "failed"},
            "T19T": {"task_id": "T19T", "name": "测试2", "status": "failed"},
        }
        app._gate_start("task_failed", "T17T", reason="first")
        app._gate_start("task_failed", "T17T", reason="second")
        app._gate_start("task_failed", "T19T", reason="other")
        self.assertEqual(len(app.pending_gates), 2)
        self.assertEqual(app.pending_gates[0]["object_id"], "T17T")
        self.assertEqual(app.pending_gates[0]["reason"], "second")
        app.tasks["T17T"]["status"] = "done"
        pruned = app._prune_stale_task_gates()
        self.assertEqual(pruned, 1)
        self.assertEqual([g["object_id"] for g in app.pending_gates], ["T19T"])
        self.assertEqual(app.waiting_on["object_id"], "T19T")

    def test_refresh_agentic_g1_syncs_stale_project_files_on_upgrade(self):
        app_manifest = {
            "app_type": "web",
            "entrypoint": {"path": "app.py", "start_command": ["python", "app.py"]},
            "health_check": {"command": ["python", "app.py"]},
        }
        (self.root / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (self.root / "app_manifest.json").write_text(json.dumps(app_manifest), encoding="utf-8")
        # 模拟 v1 遗留的旧 project_files.json，缺少 v2 新增的 spec.v2.json 与新模块
        (self.root / "project_files.json").write_text(
            json.dumps({"files": ["app.py", "app_manifest.json"]}), encoding="utf-8"
        )
        (self.root / "spec.v2.json").write_text("{}", encoding="utf-8")
        (self.root / "src/m_auth.py").parent.mkdir(parents=True, exist_ok=True)
        (self.root / "src/m_auth.py").write_text("def login():\n    return True\n", encoding="utf-8")
        executor.refresh_agentic_g1(self.root)
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        listed = {row["path"] for row in manifest["files"]}
        self.assertIn("spec.v2.json", listed)
        self.assertIn("src/m_auth.py", listed)

    def test_shared_sqlite_schema_owner_rule_in_scaffold_and_route_b_prompt(self):
        import scaffold_contract

        spec = {
            "spec_id": "SPEC-SQLITE-001", "version": 1, "hash": "a" * 64, "status": "confirmed",
            "app_type": "web",
            "architecture": "Python Web 服务，统一使用 SQLite 持久化表结构",
            "decisions": [{"id": "DEC-01", "scope": "数据库", "choice": "SQLite 单文件数据库"}],
            "modules": [
                {
                    "id": "M-01", "name": "数据存储与建表层",
                    "responsibility": "提供 SQLite 连接与统一 schema 建表初始化",
                    "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
                    "interfaces": [
                        {"name": "init_db", "signature": "init_db(db_path: str) -> None",
                         "input_contract": "db_path: str 数据库路径", "output_contract": "None 完成统一建表",
                         "errors": ["ValueError"]},
                        {"name": "get_connection", "signature": "get_connection(db_path: str) -> object",
                         "input_contract": "db_path: str 数据库路径", "output_contract": "sqlite3.Connection 连接对象",
                         "errors": ["ValueError"]},
                    ],
                    "deliverable": "src/edu/db.py", "write_paths": ["src/edu/db.py"],
                    "depends_on": [], "acceptance_items": ["ACC-01"],
                },
                {
                    "id": "M-02", "name": "选课业务模块",
                    "responsibility": "管理学生选课与退课",
                    "requirement_ids": ["R-02"], "decision_ids": ["DEC-01"],
                    "interfaces": [
                        {"name": "enroll_student", "signature": "enroll_student(student_id: str, course_id: str) -> dict",
                         "input_contract": "student_id: str, course_id: str", "output_contract": "dict 选课记录",
                         "errors": ["ValueError"]},
                    ],
                    "deliverable": "src/edu/enroll.py", "write_paths": ["src/edu/enroll.py"],
                    "depends_on": [], "acceptance_items": ["ACC-02"],
                },
            ],
            "mapping": [
                {"requirement_id": "R-01", "module_ids": ["M-01"]},
                {"requirement_id": "R-02", "module_ids": ["M-02"]},
            ],
            "acceptance": [
                {"id": "ACC-01", "requirement_id": "R-01", "criterion": "初始化数据库表"},
                {"id": "ACC-02", "requirement_id": "R-02", "criterion": "学生选课写入数据库"},
            ],
            "delivery_contract": {
                "app_type": "web", "capability": "web_service", "supported": True,
                "interaction": "web", "delivery": "service", "entry": "app.py",
                "launch": "http", "offline": False, "allows_backend": True,
                "allows_network": True, "allows_external_dependencies": False,
                "required_artifacts": [], "source": "user_requirement",
            },
        }
        scaffold = scaffold_contract.build_scaffold_contract(spec)
        owner = scaffold_contract.identify_shared_schema_owner(spec, scaffold)
        self.assertIsNotNone(owner)
        self.assertEqual(owner["module_id"], "MOD-M-01")
        # 骨架契约自动授权下游业务模块导入数据层 M-01，防止越权拦截迫使重复建表
        m2 = next(m for m in scaffold["modules"] if m["module_id"] == "MOD-M-02")
        self.assertIn("MOD-M-01", m2["allowed_imports"])

        prompts = {}

        def fake_runner(out_dir, prompt, timeout):
            idx = len(prompts)
            prompts[idx] = prompt
            rel = "src/edu/db.py" if idx == 0 else "src/edu/enroll.py"
            p = Path(out_dir) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("def stub():\n    return 1\n", encoding="utf-8")
            return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}

        build = {"mode": "agentic", "scaffold": scaffold, "profile": {"capability": "web_service"}, "done": []}
        (self.root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        (self.root / "scaffold_contract.json").write_text(json.dumps(scaffold), encoding="utf-8")
        executor.execute_code_task(
            self.root, spec, build,
            {"task_id": "T1", "name": "数据层", "write_paths": ["src/edu/db.py"]},
            runner=fake_runner, timeout=30)
        executor.execute_code_task(
            self.root, spec, build,
            {"task_id": "T2", "name": "选课业务", "write_paths": ["src/edu/enroll.py"]},
            runner=fake_runner, timeout=30)
        self.assertIn("共享 Schema 唯一来源", prompts[0])
        self.assertIn("禁止重复建表", prompts[1])
        self.assertIn("edu.db", prompts[1])

    def test_workspace_lock_is_fifo_fair_and_reentrant(self):
        import threading
        import time

        lock = executor._workspace_lock(self.root / "fifo_ws")
        # 可重入校验
        with lock:
            with lock:
                pass

        order = []
        ready = [threading.Event() for _ in range(4)]

        def worker(idx):
            ready[idx].set()
            with lock:
                order.append(idx)
                time.sleep(0.01)

        with lock:
            threads = []
            for i in range(4):
                t = threading.Thread(target=worker, args=(i,))
                t.start()
                ready[i].wait(timeout=2)
                # 等待当前线程进入等待队列后再启动下一个，确保到达顺序严格为 0,1,2,3
                deadline = time.monotonic() + 2
                while len(lock._waiters) < i + 1 and time.monotonic() < deadline:
                    time.sleep(0.005)
                threads.append(t)
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(order, [0, 1, 2, 3])

    def test_assemble_agentic_and_run_t_acc_release_agent_lock_for_progress(self):
        import threading
        import time
        from unittest.mock import patch

        runtime = agent.RealtimeAgent(self.root, mock=False, auto_exec=True,
                                      upload_path=self.root / "uploaded.json")
        runtime.started = True
        runtime.spec = self.spec
        runtime.plan = {"plan_id": "PLAN-LOCK", "version": 1, "tasks": []}
        runtime.tasks = {
            "T1": {"task_id": "T1", "name": "mod", "kind": "code", "status": "done",
                   "priority": 1, "suggested_role": "ai", "deliverable": "src/a.py",
                   "acceptance_items": [], "attempts": 1, "last_error": "",
                   "artifact_ids": [], "evidence": []},
        }
        build = {"mode": "agentic", "scaffold": {"modules": []}, "profile": {}, "done": [], "assembled": False}
        runtime._build = build

        entered = threading.Event()
        release = threading.Event()

        def slow_assemble(*args, **kwargs):
            entered.set()
            release.wait(timeout=5)
            return {}

        with patch.object(agent.agentic_executor, "assemble_agentic", side_effect=slow_assemble):
            def run_nested():
                with runtime.lock:
                    with runtime.lock:  # 故意嵌套持锁两层，验证 _without_lock 能完全释放
                        runtime._assemble_if_ready(build)

            worker = threading.Thread(target=run_nested)
            worker.start()
            self.assertTrue(entered.wait(timeout=2))
            t0 = time.monotonic()
            with runtime.lock:
                snap = runtime.snapshot()
            elapsed = time.monotonic() - t0
            release.set()
            worker.join(timeout=5)
        self.assertLess(elapsed, 0.5)
        self.assertIn("tasks", snap)
        self.assertTrue(build["assembled"])

        # 同样验证 _run_delivery_checks 执行 run_t_acc 期间不阻塞 /api/progress
        tacc_entered = threading.Event()
        tacc_release = threading.Event()

        def slow_tacc(*args, **kwargs):
            tacc_entered.set()
            tacc_release.wait(timeout=5)
            return {"status": "passed", "exit_code": 0}

        runtime._build = None
        with patch.object(agent, "check_scaffold", return_value={"status": "skipped", "issues": []}), \
                patch.object(agent, "probe_manifest", return_value={"status": "skipped", "issues": []}), \
                patch.object(runtime, "_ensure_tacc_baseline", return_value={"status": "missing", "detail": ""}), \
                patch.object(runtime, "_final_review_required", return_value=False), \
                patch.object(agent, "run_t_acc", side_effect=slow_tacc):
            def run_checks():
                with runtime.lock:
                    runtime._run_delivery_checks()

            worker2 = threading.Thread(target=run_checks)
            worker2.start()
            self.assertTrue(tacc_entered.wait(timeout=2))
            t0 = time.monotonic()
            with runtime.lock:
                snap2 = runtime.snapshot()
            elapsed2 = time.monotonic() - t0
            tacc_release.set()
            worker2.join(timeout=5)
        self.assertLess(elapsed2, 0.5)
        self.assertIn("tasks", snap2)

    def test_zero_exit_quota_exhaustion_without_changes_raises_auth_required(self):
        self.source.write_text("def split_words(text): return text.split()\n", encoding="utf-8")

        def quota_runner(out_dir, prompt, timeout):
            return {
                "exit_code": 0,
                "stdout_tail": "429 额度已用尽，请购买加量包以获取更多额度",
                "stderr_tail": "",
            }

        with self.assertRaises(executor.AgenticExecutionError) as caught:
            executor.execute_code_task(
                self.root, self.spec, self.build, self.task, runner=quota_runner,
            )
        self.assertEqual(caught.exception.code, "CLI_AUTH_REQUIRED")

    def test_reopen_tasks_attaches_change_context_and_requires_effective_change(self):
        from unittest.mock import patch
        runtime = agent.RealtimeAgent(self.root, mock=False, auto_exec=False,
                                      upload_path=self.root / "uploaded.json")
        base_task = {
            "kind": "code", "status": "done", "priority": 1, "suggested_role": "ai",
            "deliverable": "web/app.js", "acceptance_items": [], "attempts": 1,
            "last_error": "", "artifact_ids": [], "evidence": [],
        }
        runtime.tasks = {
            "T1": {**base_task, "task_id": "T1", "name": "界面体验"},
            "T2": {
                **base_task, "task_id": "T2", "name": "已有上下文",
                "change_context": {"change_id": "CR-KEEP", "summary": "rich", "mode": "repair"},
            },
        }
        runtime.edges = []
        runtime.layers = [["T1", "T2"]]
        runtime.order = ["T1", "T2"]
        with patch.object(runtime, "_prepare_rework"), patch.object(runtime, "_dispatch_ready"):
            runtime._reopen_tasks(["T1"], "CR-MANUAL-1", "修复三个前端交互细节")
            runtime._reopen_tasks(["T2"], "CR-KEEP", "rich")
        self.assertEqual(
            runtime.tasks["T1"].get("change_context"),
            {"change_id": "CR-MANUAL-1", "summary": "修复三个前端交互细节"},
        )
        self.assertEqual(runtime.tasks["T2"]["change_context"]["mode"], "repair")

        self.source.write_text("def split_words(text): return text.split()\n", encoding="utf-8")
        captured_prompts = []

        def noop_runner(out_dir, prompt, timeout):
            captured_prompts.append(prompt)
            return {"exit_code": 0, "stdout_tail": "done", "stderr_tail": ""}

        reopened_task = dict(self.task, change_context=runtime.tasks["T1"]["change_context"])
        with self.assertRaises(executor.AgenticExecutionError) as caught:
            executor.execute_code_task(
                self.root, self.spec, self.build, reopened_task, runner=noop_runner,
            )
        self.assertEqual(caught.exception.code, "NO_EFFECTIVE_CHANGE")
        self.assertIn("修复三个前端交互细节", captured_prompts[0])

        # Legacy change-reopen (prepared=False) clears paused/unknown state while keeping task_failed gate
        runtime.tasks["T1"]["status"] = "failed"
        runtime.tasks["T1"]["execution"] = {"process_state": "unknown", "status": "interrupted"}
        runtime.paused.add("T1")
        runtime.status = "waiting_human"
        runtime.pending_gates = [{"gate_type": "task_failed", "object_id": "T1", "waiting_for": "human", "pending": True}]
        runtime.waiting_on = runtime.pending_gates[0]
        with patch.object(runtime, "_prepare_rework"), patch.object(runtime, "_dispatch_ready"):
            runtime._reopen_tasks(["T1"], "CR-REOPEN-LEGACY", "传统重开")
        self.assertEqual(len(runtime.pending_gates), 1)
        self.assertEqual(runtime.status, "waiting_human")
        self.assertNotIn("T1", runtime.paused)
        self.assertEqual(runtime.tasks["T1"]["execution"]["process_state"], "exited")

        # Confirmed rework (prepared=True) must close stale task_failed gate and resume running
        runtime.tasks["T1"]["status"] = "failed"
        runtime.tasks["T1"]["execution"] = {"process_state": "unknown", "status": "interrupted"}
        runtime.paused.add("T1")
        runtime.status = "waiting_human"
        runtime.pending_gates = [{"gate_type": "task_failed", "object_id": "T1", "waiting_for": "human", "pending": True}]
        runtime.waiting_on = runtime.pending_gates[0]
        with patch.object(runtime, "_prepare_rework"), patch.object(runtime, "_dispatch_ready"):
            runtime._reopen_tasks(["T1"], "CR-REOPEN-2", "修复失败任务", prepared=True)
        self.assertEqual(runtime.pending_gates, [])
        self.assertEqual(runtime.status, "running")
        self.assertNotIn("T1", runtime.paused)
        self.assertEqual(runtime.tasks["T1"]["execution"]["process_state"], "exited")

    def test_web_service_case_mapping_covers_non_python_frontend_only_accs(self):
        spec = {
            "spec_id": "SPEC-WS-FE",
            "version": 1,
            "modules": [
                {"id": "M-01", "name": "后端", "write_paths": ["app.py"], "acceptance_ids": ["ACC-R-01-01"]},
                {"id": "M-02", "name": "前端", "write_paths": ["static/index.html"], "acceptance_ids": ["ACC-R-02-01"]},
            ],
            "acceptance": [
                {
                    "id": "ACC-R-01-01", "requirement_id": "R-01", "module_ids": ["M-01"],
                    "criterion": "GET /api/health 返回 ok", "input": "GET /api/health", "expected": "200 ok",
                    "category_applicability": {"normal": "required", "boundary": "not_applicable", "error": "not_applicable"},
                    "category_reasons": {"boundary": "健康检查无边界分支", "error": "仅正常路径"},
                },
                {
                    "id": "ACC-R-02-01", "requirement_id": "R-02", "module_ids": ["M-02"],
                    "criterion": "前端棋盘正常渲染", "input": "打开首页", "expected": "显示棋盘",
                    "category_applicability": {"normal": "required", "boundary": "not_applicable", "error": "not_applicable"},
                    "category_reasons": {"boundary": "初始渲染无边界", "error": "无错误分支"},
                },
            ],
        }
        scaffold = {
            "modules": [
                {
                    "module_id": "MOD-M-01", "file_path": "app.py", "language": "python",
                    "import_path": "app", "test_file": "tests/test_app.py",
                    "acceptance_ids": ["ACC-R-01-01"], "requirement_ids": ["R-01"],
                },
                {
                    "module_id": "MOD-M-02", "file_path": "static/index.html", "language": "html",
                    "import_path": "static/index.html", "test_file": "",
                    "acceptance_ids": ["ACC-R-02-01"], "requirement_ids": ["R-02"],
                },
            ],
        }
        profile = {"capability": "web_service", "entry_file": "app.py", "web": {"health_path": "/api/health"}, "delivery_contract": {}}
        (self.root / "tests").mkdir(parents=True, exist_ok=True)
        (self.root / "tests" / "test_app.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_acc_r_01_01_normal(self):\n        self.assertEqual(200, 200)\n",
            encoding="utf-8",
        )
        doc = executor.build_agentic_case_mapping(self.root, spec, scaffold, profile, write=False)
        covered = {acc for row in doc["cases"] for acc in row.get("acceptance_ids", [])}
        self.assertIn("ACC-R-01-01", covered)
        self.assertIn("ACC-R-02-01", covered)
        fe_cases = [row for row in doc["cases"] if "ACC-R-02-01" in row.get("acceptance_ids", [])]
        self.assertEqual(fe_cases[0]["executor"], "page")
