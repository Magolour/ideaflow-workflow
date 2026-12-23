"""Offline integration with real JSONL child processes, HTTP and the official T-ACC runner."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "modules/orchestrator/python"
CASES = ROOT / "cases/specs"
sys.path.insert(0, str(ORCH))
import agent
import plan_adapter
from build_project import TranscriptProvider
from modules.visualization import server as web
from tests.test_tacc_repair import failed_report


BOT = r"""
import json, re, sys, time
from pathlib import Path
root = Path(__file__).parent
prompt = sys.stdin.buffer.read().decode("utf-8")
rid = re.search(r"request_id=([A-Za-z0-9_:-]+)", prompt)[1]
role = re.search(r"role=([a-z_]+)", prompt)[1]
codex = "exec" in sys.argv
assert ("--json" in sys.argv and "-" in sys.argv) if codex else "stream-json" in sys.argv
with (root / "calls").open("a", encoding="utf-8") as log:
    print(role, rid, "codex" if codex else "claude", "marked" if "ROLE_MARK" in prompt else "-", file=log)
data = json.loads((root / "replies.json").read_bytes())[rid]
if data == "blocked":
    print(json.dumps(dict(type="turn.started")))
    print(json.dumps(dict(type="error", message="Reconnecting... stream disconnected (os error 10013) PRIVATE")), flush=True)
    time.sleep(20)
if data == "eligibility":
    if (root / "calls").read_text().count("product_profile ") == 1:
        print("Print mode: eligibility check failed: Post PRIVATE EOF", file=sys.stderr)
        sys.exit(7)
    print(json.dumps(dict(event="result", result=dict(status="SUCCESS", response='{"ok":true}'))))
    sys.exit()
if data == "auth":
    print("Print mode: auth timed out PRIVATE", file=sys.stderr)
    sys.exit(7)
if data == "hang":
    print(json.dumps(dict(type="error", message="Reconnecting 1/5 PRIVATE")), flush=True)
    time.sleep(20)
if data == "bad-stream":
    print("not jsonl")
    sys.exit()
text = data if isinstance(data, str) else json.dumps(data)
if codex:
    print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=text))))
    print(json.dumps(dict(type="turn.completed", usage={})))
else:
    print(json.dumps(dict(type="result", subtype="success", result=text)))
"""


class CliIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        script = self.root / "fake bot.py"
        script.write_text(BOT, encoding="utf-8")
        common = dict(command=[sys.executable, str(script)], timeout=10, retries=0)
        self.config = self.root / "cli.json"
        self.settings = dict(default_profile="one", profiles={
            "one": dict(common, protocol="codex-jsonl"),
            "two": dict(common, protocol="claude-jsonl")},
            roles={"ba": {}, "repair": {"profile": "two"}, "impact": {"profile": "two"},
                   "plan_review": {"profile": "two", "instructions": "ROLE_MARK"}})
        self.spec = CASES / "calculator.spec.json"
        self.profile = CASES / "calculator.app.json"
        self.data = json.loads(self.spec.read_bytes())
        tasks = plan_adapter.plan_from_spec(self.data, with_test_tasks=False)["tasks"]
        tasks[0]["name"] = "CLI planned"
        self.replies = {"spec_parse": {"tasks": tasks}, "deps": {"edges": []},
                        "plan_review": {"issues": [], "summary": "CLI reviewed"},
                        "impact": {"impacted_task_ids": ["T1"]},
                        "profile": json.loads(self.profile.read_bytes())}
        bot = TranscriptProvider(CASES / "calculator.transcript.json")
        for key in bot.replies:
            self.replies[key] = bot("", "", request_id=key)
        self.replies["repair:integration:1"] = dict(self.replies["codegen:MOD-M-02"], target="MOD-M-02")
        self.save_config()
        env = patch.dict(os.environ, IDEAFLOW_CLI_CONFIG=str(self.config), IDE_FLOW_LLM="1",
                         IDE_FLOW_DEPS="1", IDE_FLOW_TEST_TASKS="1", IDEAFLOW_ORCH_BACKEND="api",
                         IDEAFLOW_EXECUTION_MODE="legacy")
        env.start()
        self.addCleanup(env.stop)

    def save_config(self):
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")
        (self.root / "replies.json").write_text(json.dumps(self.replies), encoding="utf-8")

    def calls(self):
        return (self.root / "calls").read_text(encoding="utf-8")

    def make_agent(self, **kwargs):
        return agent.RealtimeAgent(self.root / "project", upload_path=self.root / "upload",
                                   backend="cli", **kwargs)

    def test_roles_and_default(self):
        from cli_provider import OrchestratorCLIProvider
        bot = OrchestratorCLIProvider()
        self.assertIsInstance(bot("system", "user", role="plan_review"), str)
        plan = plan_adapter.plan_from_spec_llm(self.data, backend="cli")
        self.assertEqual(plan["tasks"][0]["name"], "CLI planned")
        a = self.make_agent()
        a.start(self.data, self.spec.read_bytes())
        self.assertEqual(a._impact_analysis("update")["impacted_task_ids"], ["T1"])
        self.assertEqual(a._provider("fix", "code", request_id="repair:integration:1")["target"], "MOD-M-02")
        self.assertIn("spec_parse spec_parse codex", self.calls())
        self.assertIn("plan_review plan_review claude marked", self.calls())
        self.assertIn("impact impact claude", self.calls())
        self.assertIn("repair repair:integration:1 claude", self.calls())

    def test_blocked_socket_stops_without_retry_or_prompt_disclosure(self):
        from cli_provider import CLIError, OrchestratorCLIProvider
        self.settings["profiles"]["one"].update(timeout=3, retries=1)
        self.replies["profile"] = "blocked"
        self.save_config()
        with self.assertRaises(CLIError) as caught:
            OrchestratorCLIProvider().json("PRIVATE", "大" * 18000, request_id="profile")
        self.assertEqual(caught.exception.code, "CLI_NETWORK_DENIED")
        self.assertIn("10013", str(caught.exception))
        self.assertIn("stdin=sent", str(caught.exception))
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertEqual(len(self.calls().splitlines()), 1)

    def test_agy_retries_network_eof_but_not_auth_timeout(self):
        from cli_provider import CLIError, OrchestratorCLIProvider
        self.settings["profiles"]["one"].update(protocol="agy-jsonl", retries=1)
        self.replies.update(profile="eligibility", codegen="auth")
        self.save_config()
        bot = OrchestratorCLIProvider()
        self.assertEqual(bot.json("system", "user", request_id="profile"), {"ok": True})
        self.assertEqual(len(self.calls().splitlines()), 2)
        with self.assertRaises(CLIError) as caught:
            bot.json("system", "user", request_id="codegen")
        self.assertEqual(caught.exception.code, "CLI_AUTH_REQUIRED")
        self.assertIn("exit_code=7", str(caught.exception))
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertEqual(len(self.calls().splitlines()), 3)

    def test_reconnect_budget_resets_on_model_progress(self):
        from modules.requirements.ideaflow.cli_process import CliDiagnostics
        diagnostic = CliDiagnostics()
        with patch("time.monotonic", side_effect=[1, 42, 73]):
            diagnostic.observe({"type": "error", "message": "Reconnecting 1/5"})
            diagnostic.observe({"type": "item.completed", "item": {"type": "agent_message"}})
            diagnostic.observe({"type": "error", "message": "Reconnecting 1/5"})
            self.assertIsNone(diagnostic.failure)
            diagnostic.observe({"type": "error", "message": "Reconnecting 2/5"})
            self.assertEqual(diagnostic.failure, "CLI_NETWORK_UNAVAILABLE")

    def test_errors_and_human_gate(self):
        from cli_provider import CLIError, OrchestratorCLIProvider
        self.settings["profiles"]["one"]["timeout"] = 1
        for reply, code in [("bad-stream", "CLI_BAD_OUTPUT"), ("not json", "CLI_BAD_JSON"),
                            ("hang", "CLI_TIMEOUT")]:
            self.replies["spec_parse"] = reply
            self.save_config()
            with self.assertRaises(CLIError) as caught:
                plan_adapter.plan_from_spec_llm(self.data, backend="cli")
            self.assertEqual(caught.exception.code, code)
            if code == "CLI_TIMEOUT":
                self.assertIn("event=error reconnects=1", str(caught.exception))
                self.assertNotIn("PRIVATE", str(caught.exception))
        self.settings["profiles"]["one"]["command"] = ["no-ideaflow-executable-here"]
        self.save_config()
        with self.assertRaisesRegex(CLIError, "CLI_NOT_CONFIGURED"):
            OrchestratorCLIProvider()
        self.settings["profiles"]["one"] = dict(self.settings["profiles"]["two"])
        self.replies["profile"] = "not json"
        self.replies["spec_parse"] = {"tasks": plan_adapter.plan_from_spec(
            self.data, with_test_tasks=False)["tasks"]}
        self.save_config()
        with patch.object(agent.workbench_tacc, "_paired_profile", return_value=None):
            a = self.make_agent()
            a.start(self.data, self.spec.read_bytes())
            with a.lock:
                a.process({"type": "human_op", "action": "approve"})
        self.assertIn("CLI_BAD_JSON", a.waiting_on["reason"])
        self.assertIsNone(a.delivery)

    def test_json_retries_once_on_bad_json(self):
        from cli_provider import OrchestratorCLIProvider
        self.settings["profiles"]["one"]["retries"] = 1
        self.save_config()
        bot = OrchestratorCLIProvider(self.config)
        with patch.object(bot.transport, "call_cli",
                          side_effect=[("not json", None), ('{"ok": true}', None)]) as call:
            self.assertEqual(bot.json("sys", "user", role="spec_parse"), {"ok": True})
        self.assertEqual(call.call_count, 2)

    def test_network_and_json_failures_share_retry_budget(self):
        from cli_provider import CLIError, OrchestratorCLIProvider
        self.settings["profiles"]["one"]["retries"] = 1
        self.save_config()
        bot = OrchestratorCLIProvider(self.config)
        failure = bot.transport.ContractError("CLI_NETWORK_UNAVAILABLE", "offline")
        with patch("cli_provider.time.sleep") as backoff, patch.object(
                bot.transport, "call_cli", side_effect=[failure, ("bad json", None)]) as call:
            with self.assertRaises(CLIError) as caught:
                bot.json("sys", "user", role="spec_parse")
        self.assertEqual(caught.exception.code, "CLI_BAD_JSON")
        self.assertEqual(call.call_count, 2)
        backoff.assert_called_once_with(1)

    def test_cli_commands(self):
        def run(script, *args):
            env = os.environ.copy()
            env.pop("IDEAFLOW_CLI_CONFIG", None)
            result = subprocess.run([sys.executable, ORCH / script, "--provider", "cli",
                                     "--cli-config", self.config, "--spec", self.spec,
                                     "--profile", self.profile, *args], cwd=self.root, env=env,
                                    capture_output=True, timeout=100)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        out = self.root / "build"
        run("build_project.py", "--out", out)
        project = out / "project"
        module = json.loads((project / "scaffold_contract.json").read_bytes())["modules"][1]
        target = project / module["file_path"]
        good = target.read_bytes()
        target.write_bytes(good + b"\nraise RuntimeError('broken')\n")
        report = self.root / "failure.json"
        failed_report(project, failures=[dict(code="TEST_FAILED", category="behavior",
                      target=module["file_path"], retryable=True)], report_path=report)
        original = report.read_bytes()
        run("tacc_repair.py", "--workspace", project, "--report", report)
        self.assertEqual(target.read_bytes(), good)
        self.assertEqual(report.read_bytes(), original)
        self.assertIn("repair repair:integration:1 claude", self.calls())

    def test_workbench_http_gate(self):
        a = self.make_agent(auto_exec=True)
        def serve(handler):
            server = web.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return f"http://127.0.0.1:{server.server_port}"
        orch = serve(type("TestHandler", (agent.AgentHandler,), {"agent": a}))
        with patch.object(web.Config, "orchestrator", orch), patch.object(web.Config, "timeout", 180):
            base = serve(web.Handler)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            def req(path, body=None):
                data = json.dumps(body).encode() if body else None
                request = urllib.request.Request(base + "/api/" + path, data,
                                                 {"Content-Type": "application/json"})
                with opener.open(request, timeout=190) as response:
                    return json.load(response)
            self.assertEqual(req("health")["backend"], "cli")
            self.assertEqual(req("llm/config", {"backend": "api"})["backend"], "api")
            self.assertEqual(req("llm/config", {"backend": "cli"})["backend"], "cli")
            progress = req("start", self.data)["progress"]
            self.assertEqual(progress["waiting_on"]["gate_type"], "plan_approval")
            self.assertEqual(progress["plan_review"]["summary"], "CLI reviewed")
            req("events", {"type": "human_op", "action": "approve"})
            until = time.monotonic() + 180
            while time.monotonic() < until:
                time.sleep(.2)
                if a.delivery or a.last_error or (a.waiting_on and not a._waiting_for_plan()):
                    break
            with a.lock:
                self.assertEqual(a.status, "delivery_pending", (a.last_error, a.waiting_on))
            result = req("tacc/report")
            self.assertEqual(result["pipeline"]["exit_code"], 0)
            self.assertEqual(result["report"]["status"], "passed")
            self.assertFalse((a.out_dir / "acceptance_report.json").exists())
            for route in ("spec_parse spec_parse", "spec_parse deps", "plan_review plan_review",
                          "codegen codegen:MOD-"):
                self.assertIn(route, self.calls())
            # 标准规格有精确配对画像，CLI 后端也不应该再调用模型现场生成画像
            self.assertNotIn("product_profile profile", self.calls())

    def test_level_one_cli_repair_reruns_unittest(self):
        # Break one implementation only. The separate repair reply remains intact.
        first = self.replies["codegen:MOD-M-01"]
        first["code"] += "\nraise RuntimeError('injected failure')\n"
        self.save_config()
        a = self.make_agent(auto_exec=True)
        a.start(self.data, self.spec.read_bytes())
        with a.lock, patch.object(a, "_start_auto_executor"):
            a.process({"type": "human_op", "action": "approve"})
            a.process({"type": "ai_report", "task_id": "T1", "result": "done"})
        self.assertIn("repair repair:MOD-M-01:1 claude", self.calls())
        self.assertEqual(a.tasks["T1T"]["status"], "done", a.waiting_on)
        self.assertIn("unittest", a._latest_evidence(a.tasks["T1T"])["command"])

    def test_shared_config_and_api_override(self):
        from cli_provider import OrchestratorCLIProvider
        bot = OrchestratorCLIProvider(self.config)
        _, catalog = bot.transport.cli_settings()
        self.assertTrue(any(row["id"] == "ba" for row in catalog["roles"]))
        self.assertFalse(any(row["id"] == "codegen" for row in catalog["roles"]))
        with patch.dict(os.environ, IDEAFLOW_ORCH_BACKEND="cli"):
            self.assertEqual(agent.RealtimeAgent(self.root / "env").backend, "cli")
            with patch("plan_adapter.chat_json", return_value=self.replies["spec_parse"]) as api:
                plan_adapter.plan_from_spec_llm(self.data, backend="api")
                api.assert_called_once()
        self.assertFalse((self.root / "calls").exists())

    def test_mock_never_spawns(self):
        a = self.make_agent(mock=True)
        a.start(self.data, self.spec.read_bytes())
        self.assertEqual(a.backend, "mock")
        self.assertFalse((self.root / "calls").exists())

    def test_json_extractor_handles_crlf_fences_and_prose(self):
        from cli_provider import OrchestratorCLIProvider

        extract = OrchestratorCLIProvider._extract_json_object
        self.assertEqual(extract('```json\r\n{"ok": 1}\r\n```'), {"ok": 1})
        self.assertEqual(extract('说明文字：\n```json\n{"a": [1, 2]}\n```\n结束。'), {"a": [1, 2]})
        self.assertEqual(extract('Result: {"nested": {"x": true}} done'), {"nested": {"x": True}})
        with self.assertRaises(ValueError):
            extract("plain text without json")
