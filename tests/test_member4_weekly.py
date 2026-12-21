"""成员 4 本周修复回归：stdin_session、浏览器 URI、外部错误分级、计划评审定级。"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH) not in sys.path:
    sys.path.insert(0, str(ORCH))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent  # noqa: E402
import model_failure  # noqa: E402
import project_adapters  # noqa: E402
import workbench_tacc  # noqa: E402
from scripts import browser_driver  # noqa: E402
from scripts.run_t_acc import _case_failure_category  # noqa: E402
from scripts.tacc.runner import (_assertion_problem, run_case)  # noqa: E402


class StdinSessionRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "interactive.py").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "store = {}\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    parts = line.split(' ', 2)\n"
            "    cmd = parts[0]\n"
            "    if cmd == 'add':\n"
            "        store[parts[1]] = parts[2]\n"
            "        print('added ' + parts[1] + ' ' + parts[2], flush=True)\n"
            "    elif cmd == 'get':\n"
            "        print('get ' + parts[1] + ' ' + store.get(parts[1], 'N/A'), flush=True)\n"
            "    elif cmd == 'delete':\n"
            "        store.pop(parts[1], None)\n"
            "        print('deleted ' + parts[1], flush=True)\n"
            "    elif cmd == 'quit':\n"
            "        break\n",
            encoding="utf-8", newline="\n")

    def case(self, steps, expected=None, timeout=10):
        return {
            "case_id": "CASE-ACC-01-EXTERNAL-01", "acceptance_ids": ["ACC-01"],
            "category": "normal", "level": "external", "framework": "unittest",
            "test_ref": "cli-session:ACC-01",
            "execution": {"mode": "stdin_session", "command": ["python", "interactive.py"],
                          "stdin_steps": steps, "state_scope": "process", "eof": True},
            "expected": expected or {"exit_code": 0},
            "oracle_ref": "spec.json#ACC-01", "timeout_seconds": timeout,
        }

    def test_single_process_session_shares_state_and_chinese_args(self):
        case = self.case([
            {"input": "add S001 张三 软件2301", "stdout_contains": "added S001 张三 软件2301"},
            {"input": "get S001", "stdout_contains": ["get S001 张三 软件2301"]},
            {"input": "delete S001", "stdout_contains": "deleted S001"},
            {"input": "get S001", "stdout_contains": "get S001 N/A"},
        ])
        result = run_case(case, self.root, python=sys.executable)
        self.assertEqual("passed", result["status"], result)
        self.assertEqual("stdin_session", result["session"]["mode"])
        self.assertEqual(4, len(result["session"]["steps"]))
        self.assertEqual("process", result["session"]["state_scope"])

    def test_step_assertion_failure_is_behavior_not_runner(self):
        case = self.case([
            {"input": "get S999", "stdout_contains": "get S999 N/A", "timeout_seconds": 0.5},
        ])
        # 让脚本立即退出触发提前退出分支
        (self.root / "interactive.py").write_text("import sys\nprint('bye', flush=True)\n",
                                                   encoding="utf-8")
        result = run_case(case, self.root, python=sys.executable)
        self.assertEqual("failed", result["status"], result)
        self.assertIn(result["code"], {"SESSION_STEP_FAILED", "SESSION_EXITED"})

    def test_step_timeout_is_error_and_kills_process(self):
        (self.root / "interactive.py").write_text(
            "import time\nprint('ready', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
        case = self.case([
            {"input": "ping", "stdout_contains": "pong", "timeout_seconds": 0.5},
        ], timeout=5)
        started = time.monotonic()
        result = run_case(case, self.root, python=sys.executable)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual("error", result["status"], result)
        self.assertEqual("CASE_TIMEOUT", result["code"])

    def test_assertion_problem_requires_steps_and_known_mode(self):
        case = self.case([])
        self.assertIn("stdin_steps", _assertion_problem(case))
        case = self.case([{"input": "x", "stdout_contains": "y"}])
        case["execution"]["mode"] = "unknown"
        self.assertIn("执行模型", _assertion_problem(case))

    def test_case_mapping_preserves_stdin_session_fields(self):
        import testgen
        spec = {"acceptance": [{"id": "ACC-01", "criterion": "会话"}]}
        scaffold = {"modules": []}
        cases = []
        for category in ("normal", "boundary", "error"):
            cases.append({
                "acc": "ACC-01", "category": category,
                "test_ref": f"cli-session:ACC-01:{category}",
                "execution": {"mode": "stdin_session", "command": ["python", "main.py"],
                              "stdin_steps": [{"input": "hi", "stdout_contains": "ok"}],
                              "eof": True, "state_scope": "process"},
                "expected": {"exit_code": 0},
            })
        profile = {"external_cases": cases}
        entries = testgen.case_mapping_entries(spec, scaffold, {}, external_cases=profile["external_cases"])
        self.assertEqual("stdin_session", entries[0]["execution"]["mode"])
        self.assertEqual(1, len(entries[0]["execution"]["stdin_steps"]))
        self.assertTrue(entries[0]["execution"]["eof"])


class WorkbenchCapabilityGateTest(unittest.TestCase):
    def spec(self):
        return {
            "spec_id": "SPEC-STDIN", "version": 1, "app_type": "cli",
            "delivery_contract": {"app_type": "cli", "capability": "cli",
                                  "interaction": "stdin_session", "entry": "main.py",
                                  "delivery": "multi_file"},
            "stdin_session": {
                "start_argv": ["python", "main.py"], "eof": True, "state_scope": "process",
                "cases": [{"acc": "ACC-01", "category": "normal",
                           "steps": [{"input": "add 1", "stdout_contains": "ok"}]}],
            },
            "acceptance": [{"id": "ACC-01", "criterion": "会话"}],
            "modules": [], "decisions": [], "mapping": [],
        }

    def test_missing_capability_blocks_before_profile_model(self):
        called = []

        def provider(*args, **kwargs):
            called.append(1)
            return {}

        with tempfile.TemporaryDirectory() as tmp, patch.object(
                workbench_tacc, "STDIN_SESSION_SUPPORTED", False):
            with self.assertRaises(ValueError) as error:
                workbench_tacc.prepare(Path(tmp), self.spec(), provider, use_paired=False)
        self.assertIn("stdin_session", str(error.exception))
        self.assertEqual([], called)

    def test_missing_structured_fields_blocks_before_profile_model(self):
        spec = self.spec()
        spec.pop("stdin_session")
        called = []

        def provider(*args, **kwargs):
            called.append(1)
            return {}

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                workbench_tacc.prepare(Path(tmp), spec, provider, use_paired=False)
        self.assertEqual([], called)

    def test_canonical_cases_include_session_rows(self):
        spec = self.spec()
        spec["acceptance"] = [
            {"id": "ACC-01", "criterion": "会话", "input": "连续会话", "expected": "逐步输出"},
        ]
        rows = workbench_tacc.canonical_cli_external_cases(spec, "main.py")
        session = [row for row in rows if row["execution"].get("mode") == "stdin_session"]
        self.assertEqual(1, len(session))
        self.assertEqual(["python", "main.py"], session[0]["execution"]["command"])
        self.assertEqual("process", session[0]["execution"]["state_scope"])


class BrowserTargetUrlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "sub").mkdir()
        self.base = (self.root / "index.html").as_uri()

    def test_empty_path_reuses_entry(self):
        self.assertEqual(self.base, browser_driver._target_url(self.base, ""))

    def test_relative_resource_resolves_against_entry_dir(self):
        self.assertEqual((self.root / "app.js").as_uri(),
                         browser_driver._target_url(self.base, "app.js"))
        self.assertEqual((self.root / "sub" / "x.js").as_uri(),
                         browser_driver._target_url(self.base, "sub/x.js"))

    def test_absolute_file_uri_inside_project_is_allowed(self):
        target = (self.root / "sub" / "page.html").as_uri()
        self.assertEqual(target, browser_driver._target_url(self.base, target, self.root))

    def test_invalid_file_uri_is_rejected(self):
        with self.assertRaises(ValueError):
            browser_driver._target_url(self.base, "file://index.html", self.root)

    def test_file_uri_outside_project_is_rejected(self):
        outside = (self.root.parent / "outside.js").as_uri()
        with self.assertRaises(ValueError):
            browser_driver._target_url(self.base, outside, self.root)
        with self.assertRaises(ValueError):
            browser_driver._target_url(self.base, "../outside.js", self.root)

    def test_http_base_still_works(self):
        self.assertEqual("http://127.0.0.1:8000", browser_driver._target_url("http://127.0.0.1:8000", ""))
        self.assertEqual("http://127.0.0.1:8000/a", browser_driver._target_url("http://127.0.0.1:8000", "/a"))
        self.assertEqual("http://127.0.0.1:8000/a", browser_driver._target_url("http://127.0.0.1:8000", "a"))
        # web_service 基地址带页面路径时，相对资源应回到同目录而不是拼在页面路径后面
        self.assertEqual("http://127.0.0.1:8000/app.js",
                         browser_driver._target_url("http://127.0.0.1:8000/index.html", "app.js"))
        self.assertEqual("http://127.0.0.1:8000/index.html",
                         browser_driver._target_url("http://127.0.0.1:8000/index.html", ""))

    def test_runner_errors_are_not_dispatched_to_frontend_repair(self):
        adapter = project_adapters.WebAdapter()
        failures = [{"id": "b", "type": "browser", "target": "runner", "status": "error",
                     "category": "runner", "detail": "RUNNER_URL_INVALID"}]
        self.assertEqual([], adapter.resolve_repair_targets(failures))
        self.assertEqual("runner", _case_failure_category("RUNNER_URL_INVALID"))


class ExternalErrorGradingTest(unittest.TestCase):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

    def config(self):
        return {"api_key": "k", "base_url": "http://127.0.0.1:1/v1",
                "candidates": ["m1"], "timeout": 1}

    def test_transient_503_retries_then_succeeds(self):
        busy = urllib.error.HTTPError("http://x", 503, "busy", {}, io.BytesIO(b"busy"))
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise busy
            return self.Response({"choices": [{"message": {"content": '{"ok": true}'}}]})

        with patch.object(agent.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(agent.time, "sleep") as sleep:
            result = agent.chat_json("s", "u", self.config())
        self.assertEqual({"ok": True}, result)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, sleep.call_count)
        self.assertEqual(model_failure.backoff(0), sleep.call_args[0][0])

    def test_kimi_k3_omits_temperature(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return self.Response({"choices": [{"message": {"content": '{"ok": true}'}}]})

        config = {**self.config(), "candidates": ["kimi-k3.1-pro"]}
        with patch.object(agent.urllib.request, "urlopen", side_effect=fake_urlopen):
            agent.chat_json("s", "u", config)
        self.assertNotIn("temperature", captured[0])
        self.assertFalse(model_failure.supports_temperature("kimi-k3.1-pro"))
        self.assertTrue(model_failure.supports_temperature("qwen4-max"))

    def test_auth_401_is_permanent_and_not_retried(self):
        denied = urllib.error.HTTPError("http://x", 401, "denied", {}, io.BytesIO(b"denied"))
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise denied

        with patch.object(agent.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(agent.time, "sleep") as sleep:
            with self.assertRaises(model_failure.ProviderUnavailable) as error:
                agent.chat_json("s", "u", self.config())
        self.assertEqual("authentication", error.exception.category)
        self.assertEqual(1, len(calls))
        self.assertEqual(0, sleep.call_count)
        self.assertTrue(model_failure.permanent(error.exception))
        self.assertFalse(model_failure.retryable(error.exception))

    def test_timeout_has_process_tree_session_and_log_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired) as error:
                agent._run_command_capture(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    env=dict(os.environ), cwd=Path(tmp), timeout=0.8)
            self.assertLess(time.monotonic() - started, 4)
            diagnostics = getattr(error.exception, "diagnostics", {})
            self.assertEqual("CLI_TIMEOUT", diagnostics.get("kind"))
            self.assertIn("session", diagnostics)
            self.assertIsInstance(diagnostics.get("process_tree"), list)
            self.assertTrue(diagnostics.get("process_tree"))

    def test_execute_command_persists_timeout_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = agent.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
            with patch.object(agent, "EXEC_TIMEOUT", 0.8):
                evidence = runtime._execute_command(
                    {"task_id": "T1", "kind": "code"}, "python -c \"import time; time.sleep(5)\"")
            self.assertEqual(-1, evidence["exit_code"])
            self.assertIn("DIAGNOSTICS:", evidence["stdout_tail"])
            files = list((root / "artifacts" / "timeouts").glob("T1-*.json"))
            self.assertTrue(files)
            payload = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual("CLI_TIMEOUT", payload["kind"])
            self.assertTrue(payload["process_tree"])

    def test_thinking_truncated_response_retries_with_reasoning_effort_none_and_caches(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            captured.append(body)
            if len(captured) == 1:
                return self.Response({"choices": [{
                    "finish_reason": "length",
                    "message": {"content": "", "reasoning": "thinking " * 200},
                }]})
            return self.Response({"choices": [{
                "finish_reason": "stop",
                "message": {"content": '{"ok": true}'},
            }]})

        model_failure._NO_THINKING_ENDPOINTS.clear()
        self.addCleanup(model_failure._NO_THINKING_ENDPOINTS.clear)
        cfg = {**self.config(), "candidates": ["qwen3.5:4b"]}
        with patch.object(agent.urllib.request, "urlopen", side_effect=fake_urlopen):
            first = agent.chat_json("s", "u", cfg)
            second = agent.chat_json("s", "u", cfg)
        self.assertEqual({"ok": True}, first)
        self.assertEqual({"ok": True}, second)
        self.assertEqual(3, len(captured))
        self.assertNotIn("reasoning_effort", captured[0])
        self.assertEqual("none", captured[1].get("reasoning_effort"))
        # 缓存生效：第二次调用直接携带 reasoning_effort="none"，无需再次撞截断
        self.assertEqual("none", captured[2].get("reasoning_effort"))

    def test_env_extra_body_propagates_to_plan_adapter_resolve_connection(self):
        import plan_adapter

        with patch.dict(os.environ, {
            "AI_EXTRA_BODY": '{"reasoning_effort":"none","model":"blocked","api_key":"x"}',
        }):
            cfg = plan_adapter.resolve_connection("codegen", "http://127.0.0.1:1/v1", ["m1"])
        self.assertEqual({"reasoning_effort": "none"}, cfg["extra_body"])


class PlanReviewSeverityTest(unittest.TestCase):
    def test_model_high_risk_is_upgraded_to_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = agent.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
            runtime.auto_deps = True
            runtime._cli = lambda system, user, request_id=None: {
                "summary": "有高风险",
                "issues": [{"message": "入口契约可能缺失", "severity": "high"},
                           {"message": "补充边界用例"},
                           {"message": "阻断项", "blocking": True}],
            }
            spec = {"spec_id": "SPEC-REVIEW-001", "version": 1, "modules": [],
                    "acceptance": [], "decisions": [], "mapping": []}
            plan = {"plan_id": "PLAN-1", "version": 1, "tasks": []}
            review = runtime._review(spec, plan)
        by_message = {row["message"]: row["severity"] for row in review["issues"]}
        self.assertEqual("blocking", by_message["入口契约可能缺失"])
        self.assertEqual("minor", by_message["补充边界用例"])
        self.assertEqual("blocking", by_message["阻断项"])
        self.assertEqual(2, review["counts"]["blocking"])
        self.assertEqual(1, review["counts"]["minor"])
        self.assertEqual(3, review["counts"]["total"])
        self.assertEqual("blocking", review["policy"]["model_high_risk"])


if __name__ == "__main__":
    unittest.main()
