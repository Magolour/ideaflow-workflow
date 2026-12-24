"""在测试中起真实子进程，验证角色路由和 API 入口兼容。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ideaflow.cli_agent import CLIAgent, _call, _codex_output, _opencode_output, _parse_profile, _workbuddy_output, cli_settings
from ideaflow.contracts import ContractError
from ideaflow.roles import DISCUSSION_ROLES
from ideaflow.server import _parse_generate, ApiError, Job, JobStore


class CliAgentTest(unittest.TestCase):
    def test_live_cli_spec_without_api_configuration(self):
        payload = {"idea": "测试需求", "flow": "spec", "live": True, "backend": "cli",
                   "await_answers": True, "confirmed_by": "tester"}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "roles.json"
            config.write_text(json.dumps({"default": {"command": [sys.executable]}}),
                              encoding="utf-8")
            with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config),
                                         "AI_API_KEY": "", "DASHSCOPE_API_KEY": ""}):
                for runtime in (None, {"default": None, "roles": {}}):
                    with self.subTest(runtime=runtime):
                        options = _parse_generate(payload, runtime)
                        self.assertTrue(options["cli_profiles"])
                        self.assertEqual(options["llm"], {})
                        job = Job(id="test", **options)
                        self.assertIsInstance(JobStore._agent(job), CLIAgent)
                        self.assertTrue(job.view()["live"])
                        self.assertEqual(job.view()["backend"], "cli")

    def test_all_roles_get_independent_subprocess_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = root / "worker.py"
            worker.write_text(
                "import json, sys\n"
                "request = json.loads(sys.stdin.buffer.read())\n"
                "assert request['role'] == sys.argv[1]\n"
                "assert request['model'] == 'test-' + sys.argv[1]\n"
                "assert '额外约定-' + sys.argv[1] in request['messages'][0]['content']\n"
                "print(json.dumps({'content': '{\"questions\":[\"最终由谁验收？\"]}', "
                "'usage': {'prompt_tokens': 13, 'completion_tokens': 3}}))\n",
                encoding="utf-8")
            config = root / "roles.json"
            config.write_text(json.dumps({
                "default": {"command": [sys.executable, str(worker)], "retries": 0},
                "roles": {role.id: {"command": [sys.executable, str(worker), role.id],
                                    "model": f"test-{role.id}", "instructions": f"额外约定-{role.id}"}
                          for role in DISCUSSION_ROLES},
            }), encoding="utf-8")
            with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config),
                                         "AI_API_KEY": "", "DASHSCOPE_API_KEY": ""}):
                options = _parse_generate({"backend": "cli", "idea": "仓库货位登记"})
                self.assertFalse(options["live"])
                agent = CLIAgent(options["cli_profiles"])
                agent.bind_run(root)
                for role in DISCUSSION_ROLES:
                    response = agent.respond("clarify", role, {"idea": "仓库货位登记"})
                    self.assertEqual(response["questions"], ["最终由谁验收？"])
            records = [json.loads(line) for line in (root / "ai_calls.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([record["role"] for record in records], [role.id for role in DISCUSSION_ROLES])
            self.assertTrue(all(record["backend"] == "cli" and record["prompt_tokens"] == 13
                                and record["completion_tokens"] == 3 for record in records))

    def test_catalog_and_independent_web_choices(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "roles.json"
            worker = root / "private-worker.py"
            worker.write_text(
                "import json, sys\n"
                "r = json.loads(sys.stdin.buffer.read())\n"
                "assert (sys.argv[1], r['model']) == {'tech': ('b','b2'), 'ba': ('a','a1')}[r['role']]\n"
                "if r['role'] == 'tech': assert 'private-note' in r['messages'][0]['content']\n"
                "print(json.dumps({'questions': []}))\n", encoding="utf-8")
            config.write_text(json.dumps({
                "default_profile": "a",
                "profiles": {key: {"command": [sys.executable, str(worker), key],
                                   "model": key + "1", "models": [key + "2"]}
                             for key in ("a", "b")},
                "roles": {"tech": {"instructions": "private-note"}, "group-B": {"profile": "b"}},
            }), encoding="utf-8")
            with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config)}):
                original, catalog = cli_settings()
                self.assertEqual(len(catalog["roles"]), 10)
                self.assertNotIn("private", json.dumps(catalog))
                self.assertNotIn("command", json.dumps(catalog))
                payload = {"backend": "cli", "idea": "命令行计算器", "flow": "spec",
                           "confirmed_by": "测试确认人",
                           "await_answers": True, "cli_roles": {"tech": {"profile": "b", "model": "b2"}}}
                options = _parse_generate(payload)
                agent = CLIAgent(options["cli_profiles"])
                self.assertEqual(agent.profiles["group-B"].model, "b1")
                self.assertNotEqual(agent.cache_identity("tech"), CLIAgent(original).cache_identity("tech"))
                self.assertEqual(agent.cache_identity("ba"), CLIAgent(original).cache_identity("ba"))
                agent.bind_run(root)
                for role in DISCUSSION_ROLES:
                    if role.id in ("ba", "tech"):
                        agent.respond("clarify", role, {"idea": payload["idea"]})
                log = (root / "ai_calls.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual([json.loads(line)["profile"] for line in log], ["a", "b"])
                store = JobStore(root)
                job = store.create(**options)
                with patch.object(store, "_retry_spec") as retry:
                    store._retry_execute(job)
                    self.assertEqual(retry.call_args.args[1].profiles["tech"].model, "b2")
                for bad in [{"unknown": {}}, {"tech": {"command": ["echo"]}},
                            {"tech": {"profile": "unknown"}}, {"tech": {"model": "b2"}},
                            {"tech": {"protocol": "json"}}, [], None]:
                    with self.assertRaises(ApiError):
                        _parse_generate({**payload, "cli_roles": bad})

    def test_cli_failure_does_not_send_correction_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "roles.json"
            config.write_text(json.dumps({"default": {"command": [sys.executable], "retries": 2}}))
            with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config)}):
                agent = CLIAgent(cli_settings()[0])
            agent.bind_run(directory)
            with patch("ideaflow.cli_agent._call", side_effect=ContractError(
                    "CLI_TIMEOUT", "timeout", "clarify")) as call:
                with self.assertRaises(ContractError) as caught:
                    agent.respond("clarify", DISCUSSION_ROLES[0], {})
                self.assertEqual(caught.exception.code, "CLI_TIMEOUT")
                call.assert_called_once()
            with patch("ideaflow.cli_agent._call", return_value=("not json", {"prompt_tokens": 13})):
                with self.assertRaises(ContractError):
                    agent.respond("clarify", DISCUSSION_ROLES[0], {})
            logs = (Path(directory) / "ai_calls.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(json.loads(logs[-1])["prompt_tokens"], 13)

    def test_legacy_live_selects_api_and_never_loads_cli(self):
        with patch.dict(os.environ, {"AI_API_KEY": "test", "IDEAFLOW_CLI_CONFIG": "missing"}):
            old = _parse_generate({"live": True, "idea": "仓库货位登记"})
            self.assertEqual(old["backend"], "api")
            self.assertTrue(old["live"])
            self.assertIsNone(old["cli_profiles"])

    def test_workbuddy_stream_output(self):
        output = "\n".join(json.dumps(row) for row in [
            {"type": "system", "subtype": "init", "session_id": "wb-session"},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": '{"questions":[]}'}]}},
            {"type": "result", "subtype": "success", "is_error": False,
             "result": '{"questions":[]}', "session_id": "wb-session",
             "usage": {"input_tokens": 9, "output_tokens": 4,
                       "cache_read_input_tokens": 2}},
        ])
        message, usage, session_id = _workbuddy_output(output)
        self.assertEqual(message, '{"questions":[]}')
        self.assertEqual(usage, {"prompt_tokens": 9, "completion_tokens": 4,
                                 "cached_prompt_tokens": 2})
        self.assertEqual(session_id, "wb-session")

    def test_workbuddy_error_message_is_preserved(self):
        from ideaflow.contracts import ContractError
        output = json.dumps({"type": "result", "subtype": "error_during_execution",
                             "is_error": True,
                             "errors": ["Authentication required. Please use /login"]})
        with self.assertRaises(ContractError) as caught:
            _workbuddy_output(output)
        self.assertEqual(caught.exception.code, "CLI_AUTH_REQUIRED")
        self.assertIn("/login", caught.exception.message)

    def test_workbuddy_top_level_error_event_is_not_bad_output(self):
        from ideaflow.contracts import ContractError
        output = json.dumps({"type": "error",
                             "error": "EPERM: operation not permitted, mkdir 'C:\\\\x'"})
        with self.assertRaises(ContractError) as caught:
            _workbuddy_output(output)
        self.assertEqual(caught.exception.code, "CLI_TURN_FAILED")
        self.assertIn("EPERM", caught.exception.message)

    def test_opencode_stream_output(self):
        output = "\n".join(json.dumps(row) for row in [
            {"type": "step_start", "sessionID": "oc-session"},
            {"type": "text", "part": {"type": "text", "text": '{"questions":[]}'}},
            {"type": "step_finish", "part": {"reason": "stop",
             "tokens": {"input": 7, "output": 3}}},
        ])
        message, usage, session_id = _opencode_output(output)
        self.assertEqual(message, '{"questions":[]}')
        self.assertEqual(usage, {"prompt_tokens": 7, "completion_tokens": 3})
        self.assertEqual(session_id, "oc-session")

    def test_workbuddy_protocol_runs_from_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = root / "workbuddy.py"
            worker.write_text(
                "import json, sys\n"
                "sys.stdin.reconfigure(encoding='utf-8')\n"
                "prompt = sys.stdin.read()\n"
                "assert 'system:' in prompt and '用户需求' in prompt\n"
                "print(json.dumps({'type':'system','subtype':'init','session_id':'s1'}))\n"
                "print(json.dumps({'type':'result','subtype':'success','is_error':False,"
                "'result':'{\\\"questions\\\":[]}',"
                "'usage':{'input_tokens':3,'output_tokens':1}}))\n",
                encoding="utf-8")
            profile = _parse_profile({"command": [sys.executable, str(worker)],
                                      "protocol": "workbuddy-jsonl", "retries": 0})
            message, usage = _call(profile, [
                {"role": "system", "content": "只返回 JSON"},
                {"role": "user", "content": "用户需求"},
            ], stage="clarify", role="ba", temperature=0)
            self.assertEqual(message, '{"questions":[]}')
            self.assertEqual(usage, {"prompt_tokens": 3, "completion_tokens": 1})

    def test_codex_final_message_and_usage(self):
        output = "\n".join(json.dumps(row) for row in [
            {"type": "item.completed", "item": {"type": "reasoning", "text": "work"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": '{"questions":[]}'}},
            {"type": "turn.completed", "usage": {
                "input_tokens": 10, "cached_input_tokens": 6, "output_tokens": 3}},
        ])
        self.assertEqual(_codex_output(output),
                         ('{"questions":[]}', {"prompt_tokens": 10, "cached_prompt_tokens": 6,
                                                "completion_tokens": 3}))

    def test_agy_jsonl_protocol_and_session(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            worker = root / "fake_agy.py"
            worker.write_text(
                "import json, sys\n"
                "assert '--input-format' in sys.argv and 'stream-json' in sys.argv\n"
                "assert '--output-format' in sys.argv and '--disable-slash-commands' in sys.argv\n"
                "req = json.loads(sys.stdin.read().strip())\n"
                "assert req['event'] == 'user' and '用户需求' in req['message']['content']\n"
                "print(json.dumps({'event':'init','conversation_id':'conv-agy-1'}))\n"
                "print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','text_delta':'{\"questions\":[]}'}}))\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'conv-agy-1','status':'SUCCESS',"
                "'response':'{\"questions\":[]}\\n','usage':{'input_tokens':12,'output_tokens':4,'cache_read_tokens':2,'total_tokens':16}}}))\n",
                encoding="utf-8",
            )
            profile = _parse_profile({
                "command": [sys.executable, str(worker)],
                "protocol": "agy-jsonl",
                "model": "gemini-4-hydrogen-low",
                "timeout": 30,
                "retries": 0,
            })
            session = {}
            message, usage = _call(profile, [
                {"role": "system", "content": "只返回 JSON"},
                {"role": "user", "content": "用户需求"},
            ], stage="clarify", role="ba", temperature=0, session=session)
            self.assertEqual(message, '{"questions":[]}')
            self.assertEqual(session.get("id"), "conv-agy-1")
            self.assertEqual(usage["prompt_tokens"], 12)
            self.assertEqual(usage["completion_tokens"], 4)
            self.assertEqual(usage["total_tokens"], 16)

