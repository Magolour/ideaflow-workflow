"""真实本地子进程和内存 API 桩验证回合、会话与预算。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.cli_agent import CLIAgent, _parse_profile, _resolve
from ideaflow.contracts import ContractError
from ideaflow.roles import DISCUSSION_ROLES
from ideaflow.runner import AgentRunRequest, RunLedger
from ideaflow.server import ApiError, make_server, _parse_generate

BA, USER = DISCUSSION_ROLES[:2]
ANSWER = '{"questions":[]}'


class RunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def rows(self, name):
        return [json.loads(line) for line in (self.root / name).read_text(encoding="utf8").splitlines()]

    def test_retry_one_turn_two_attempts_and_cost(self):
        results = iter(["bad", ANSWER])
        def transport(*args):
            return next(results), {"prompt_tokens": 10, "completion_tokens": 2,
                                   "prompt_tokens_details": {"cached_tokens": 4}}
        client = LLMAgent(model="demo", transport=transport, retries=1)
        with patch.dict(os.environ, {"IDEAFLOW_PRICES_USD": '{"api::demo":[2,4,1]}'}):
            client.bind_run(self.root)
        client.run(AgentRunRequest("clarify", BA, {}))
        start, end = self.rows("turns.jsonl")
        calls = self.rows("ai_calls.jsonl")
        self.assertEqual([start["status"], end["status"]], ["running", "completed"])
        self.assertEqual(end["attempt"], 2)
        self.assertEqual([r["turn_id"] for r in calls], [end["turn_id"]] * 2)
        self.assertEqual([r["status"] for r in calls], ["invalid", "ok"])
        stats = client.ledger.snapshot()
        self.assertEqual(stats["roles"]["ba"]["prompt_tokens"], 20)
        self.assertEqual(stats["stages"]["clarify"]["cached_prompt_tokens"], 8)
        self.assertAlmostEqual(stats["estimated_usd"], 48 / 1e6)

    def test_budget_reservations_and_unknown(self):
        for limits, reason, usage in [({"calls": 1}, "calls", {}), ({"tokens": 2}, "tokens",
                                     {"prompt_tokens": 1, "completion_tokens": 3}),
                                     ({"tokens": 2}, "unknown", {})]:
            with self.subTest(reason=reason):
                client = LLMAgent(model="demo", transport=lambda *args: (ANSWER, usage))
                client.ledger = RunLedger(limits)
                threads = [threading.Thread(target=client.respond, args=("clarify", role, {}),
                                            daemon=True) for role in [BA, USER]]
                for thread in threads:
                    thread.start()
                for _ in range(100):
                    if client.ledger.snapshot()["pause_reason"]:
                        break
                    time.sleep(.01)
                snapshot = client.ledger.snapshot()
                self.assertEqual(snapshot["pause_reason"], reason)
                self.assertEqual(snapshot["calls"], 1)
                client.ledger.extend(snapshot["pause_id"])
                with self.assertRaises(ContractError):
                    client.ledger.extend(snapshot["pause_id"])
                for thread in threads:
                    thread.join(1)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(client.ledger.snapshot()["calls"], 2)

    def test_session_scope_and_expired_fallback(self):
        script = self.root / "client.py"
        script.write_text(
            "import json,sys,pathlib\n"
            "r=json.load(sys.stdin.buffer)\n"
            "with pathlib.Path(sys.argv[1]).open('a') as f: print(json.dumps(r.get('session_id')),file=f)\n"
            "print(json.dumps({'error':'session_expired'} if r.get('session_id') else "
            "{'content':'{\\\"questions\\\":[]}', 'session_id':'private-session'}))\n", encoding="utf8")
        profile = _parse_profile({"command": [sys.executable, str(script), str(self.root / "ids")],
                                  "reuse_session": True, "retries": 0})
        client = CLIAgent({"default": profile})
        client.bind_run(self.root / "first")
        for role in [BA, USER, BA]:
            client.respond("clarify", role, {})
        client.bind_run(self.root / "second")
        client.respond("clarify", BA, {})
        self.assertEqual(self.rows("ids"), [None, None, "private-session", None, None])
        last = self.rows("first/turns.jsonl")[-1]
        self.assertTrue(last["session_fallback"])
        self.assertEqual(last["attempt"], 2)
        self.assertNotIn("private-session", str(last))

    def test_independent_review_never_resumes(self):
        profile = _parse_profile({"command": [sys.executable], "reuse_session": True})
        client = CLIAgent({"default": profile})
        with patch("ideaflow.cli_agent._call", return_value=('{"items":[]}', {})) as call:
            for _ in range(2):
                client.respond("human_review", BA, {"items": []})
                self.assertIsNone(call.call_args.kwargs["session"])

    def test_mock_cache_no_request(self):
        agent = MockAgent()
        agent.bind_run(self.root)
        agent.respond("clarify", BA, {})
        agent.cached("clarify", "ba")
        self.assertEqual(self.rows("turns.jsonl")[-1]["status"], "skipped")
        self.assertEqual(agent.ledger.snapshot()["calls"], 0)

    def test_probe_and_reject_invalid_budget(self):
        config = {"default": {"command": [sys.executable], "probe_version": True}}
        self.assertEqual(_resolve(config, {}, probe=True)[1]["profiles"][0]["version"],
                         ".".join(map(str, sys.version_info[:3])))
        for budget in [{"calls": True}, {"calls": 0}, {"tokens": -1}, {"tokens": 1.5}, {"typo": 3}]:
            with self.assertRaises(ApiError):
                _parse_generate({"idea": "计算器", "backend": "cli", "budget": budget})

    def test_missing_unused_cli_does_not_disable_other_profiles(self):
        config = {"profiles": {"a": {"command": [sys.executable]},
                               "b": {"command": ["missing_cli_ideaflow_test_12345"]}},
                  "default_profile": "a"}
        _, choices = _resolve(config, {})
        self.assertEqual(choices["unavailable"], ["b"])
        self.assertEqual([item["id"] for item in choices["profiles"]], ["a"])
        with self.assertRaises(ContractError):
            _resolve(config, {"ba": {"profile": "b"}})

    def test_http_pause_extend_and_cancel(self):
        config = self.root / "config.json"
        config.write_text(json.dumps({"default": {"command": [sys.executable, "-c",
            "import sys;sys.stdin.buffer.read();print('{}')"], "retries": 0}}))
        server = make_server("127.0.0.1", 0, self.root, quiet=True)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def api(path, body=None):
            req = Request(f"http://127.0.0.1:{server.server_port}/api/" + path,
                          data=json.dumps(body).encode() if body is not None else None,
                          headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        def wait(predicate):
            for _ in range(120):
                job = api("job?id=" + jid)["job"]
                if predicate(job):
                    return job
                time.sleep(.04)
            self.fail(str(job))

        with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config)}):
            jid = api("generate", {"idea":"标准库计算器", "flow":"spec", "backend":"cli",
                                   "await_answers":True, "budget":{"calls":1}})["job_id"]
            first = wait(lambda j: j["usage"]["pause_reason"] == "calls")
            self.assertEqual(first["usage"]["calls"], 1)
            api("job/extend-budget", {"job_id": jid, "pause_id": first["usage"]["pause_id"]})
            wait(lambda j: j["usage"]["calls"] == 2 and j["usage"]["pause_reason"])
            api("job/cancel", {"job_id":jid})
            stopped = wait(lambda j: j["state"] == "stopped")
            self.assertEqual(stopped["usage"]["calls"], 2)
            self.assertFalse(stopped["cli_active"])
