import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests.test_api_gaps import running_server, get_json, post_json
from modules.visualization import server as viz
from plan_adapter import configure_models, role_config


class ModelProfilesTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(viz, "CLI_CONFIG_PATH", Path(folder) / "cli.json"))

    def test_proxy_seed_mask_update_and_sync(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".llm_config.json"
            seed = Path(folder) / ".env"
            seed.write_text("AI_API_KEY=secret-123456789\nAI_MODEL=a\nAI_BASE_URL=https://example.com/v1")
            with patch.object(viz, "CONFIG_PATH", path), patch.object(viz, "SEED_PATH", seed), patch.object(viz, "SYNC", {}), patch.object(viz, "_active_cli_config_path", return_value=Path(folder) / "missing-cli-config.json"), patch.object(viz, "_http_json", return_value=(200, {})) as sync:
                http = ThreadingHTTPServer(("127.0.0.1", 0), viz.Handler)
                thread = threading.Thread(target=http.serve_forever)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{http.server_port}/api/llm/config"
                    data = get_json(url)
                    self.assertNotIn("secret-123456789", json.dumps(data))
                    self.assertTrue(data["profiles"][0]["has_key"])
                    self.assertNotIn("api_key", data["profiles"][0])
                    data["profiles"][0].update(api_key="", model="b")
                    data["bindings"]["requirements"]["ba"] = "p-default"
                    self.assertTrue(all(post_json(url, data)["sync"].values()))
                    self.assertEqual(json.loads(path.read_text(encoding="utf8"))["profiles"][0]["api_key"], "secret-123456789")
                    self.assertEqual(sync.call_count, 4)
                    self.assertEqual(sync.call_args_list[2].args[2]["roles"]["ba"]["model"], "b")
                    self.assertEqual(sync.call_args_list[3].args[2]["default"]["api_key"], "secret-123456789")
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join()

    def test_orchestrator_config_endpoint_routes(self):
        default = dict(base_url="https://example.com/v1", model="a", api_key="test")
        self.addCleanup(configure_models, {})
        with tempfile.TemporaryDirectory() as folder, running_server(Path(folder)) as (url, _):
            result = post_json(url+"/api/llm/config", {"default":default, "roles":{"deps":dict(default,model="b")}})
            self.assertEqual(result, {"ok":True})
            self.assertEqual(role_config("deps")["model"], "b")
            self.assertEqual(role_config("spec_parse")["model"], "a")
            self.assertEqual(role_config("codegen")["model"], "a")

    def test_list_remote_models_endpoint(self):
        class _FakeResp:
            def __init__(self, body):
                self._raw = json.dumps(body).encode("utf-8")
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class _FakeOpener:
            def __init__(self):
                self.urls = []
            def open(self, req, timeout=None):
                self.urls.append((req.full_url, req.get_header("Authorization")))
                return _FakeResp({"data": [{"id": "deepseek-v4-pro"}, {"id": "deepseek-flash"}, {"id": "deepseek-flash"}]})

        fake = _FakeOpener()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".llm_config.json"
            seed = Path(folder) / ".env"
            seed.write_text("AI_API_KEY=secret-abc123\nAI_MODEL=deepseek-flash\nAI_BASE_URL=https://api.deepseek.com")
            with patch.object(viz, "CONFIG_PATH", path), patch.object(viz, "SEED_PATH", seed), patch.object(viz, "SYNC", {}), patch.object(viz, "_http_json", return_value=(200, {})), patch.object(viz.urllib.request, "build_opener", return_value=fake):
                http = ThreadingHTTPServer(("127.0.0.1", 0), viz.Handler)
                thread = threading.Thread(target=http.serve_forever)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{http.server_port}"
                    # 1. Direct base_url + api_key
                    res1 = post_json(base + "/api/llm/models", {"base_url": "https://api.deepseek.com", "api_key": "sk-live-test"})
                    self.assertTrue(res1["ok"])
                    self.assertEqual(res1["models"], ["deepseek-flash", "deepseek-v4-pro"])
                    self.assertEqual(fake.urls[-1], ("https://api.deepseek.com/models", "Bearer sk-live-test"))
                    # 2. Reuse saved profile_id without re-sending api_key
                    get_json(base + "/api/llm/config")
                    res2 = post_json(base + "/api/llm/models", {"profile_id": "p-default", "base_url": "https://api.deepseek.com"})
                    self.assertTrue(res2["ok"])
                    self.assertEqual(res2["models"], ["deepseek-flash", "deepseek-v4-pro"])
                    self.assertEqual(fake.urls[-1], ("https://api.deepseek.com/models", "Bearer secret-abc123"))
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join()

    def test_cli_profiles_export_sync_and_probe(self):
        import os
        import sys
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".llm_config.json"
            seed = Path(folder) / ".env"
            cli_out = Path(folder) / "cli-config.local.json"
            with (
                patch.object(viz, "CONFIG_PATH", path),
                patch.object(viz, "SEED_PATH", seed),
                patch.object(viz, "CLI_CONFIG_PATH", cli_out),
                patch.object(viz, "SYNC", {}),
                patch.object(viz, "_http_json", return_value=(200, {})),
                patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(cli_out)}),
            ):
                http = ThreadingHTTPServer(("127.0.0.1", 0), viz.Handler)
                thread = threading.Thread(target=http.serve_forever)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{http.server_port}"
                    payload = {
                        "profiles": [
                            {
                                "id": "cli-agy",
                                "name": "Antigravity (agy)",
                                "mode": "cli",
                                "cli_config": {
                                    "command": [sys.executable],
                                    "protocol": "agy-jsonl",
                                    "model": "gemini-4-hydrogen-medium",
                                    "reasoning_effort": "high",
                                    "timeout_seconds": 180,
                                    "max_retries": 1,
                                    "reuse_session": False,
                                },
                            },
                            {
                                "id": "cli-codex",
                                "name": "Codex Astra",
                                "mode": "cli",
                                "cli_config": {
                                    "command": [sys.executable],
                                    "protocol": "codex-jsonl",
                                    "model": "gpt-6.3-astra",
                                    "timeout_seconds": 240,
                                    "max_retries": 1,
                                },
                            },
                        ],
                        "bindings": {
                            "requirements": {"default": "cli-agy", "synthesizer": "cli-codex"},
                            "orchestrator": {"default": "cli-agy", "codegen": "cli-codex", "repair": "cli-codex",
                                             "final_review": "cli-codex"},
                        },
                    }
                    saved = post_json(base + "/api/llm/config", payload)
                    self.assertTrue(saved["sync"].get("cli"))
                    self.assertIn("agy-jsonl", saved["cli_protocols"])
                    exported = json.loads(cli_out.read_text(encoding="utf-8"))
                    self.assertEqual(exported["default_profile"], "cli-agy")
                    self.assertEqual(exported["profiles"]["cli-agy"]["protocol"], "agy-jsonl")
                    self.assertEqual(exported["profiles"]["cli-agy"]["reasoning_effort"], "high")
                    self.assertNotIn("synth", exported["roles"])
                    self.assertEqual(exported["roles"]["synthesizer"]["profile"], "cli-codex")
                    self.assertEqual(exported["roles"]["codegen"]["profile"], "cli-codex")
                    self.assertEqual(exported["roles"]["repair"]["profile"], "cli-codex")

                    repo_root = Path(__file__).resolve().parents[1]
                    req_dir = str(repo_root / "modules/requirements")
                    if req_dir not in sys.path:
                        sys.path.insert(0, req_dir)
                    from ideaflow import cli_agent
                    from modules import llm_profiles
                    req_profiles, _ = cli_agent.cli_settings(config_path=str(cli_out), orchestrator=False)
                    orch_profiles, _ = cli_agent.cli_settings(config_path=str(cli_out), orchestrator=True)
                    self.assertEqual(req_profiles["synthesizer"].profile_id, "cli-codex")
                    self.assertEqual(orch_profiles["codegen"].profile_id, "cli-codex")
                    self.assertEqual(orch_profiles["final_review"].profile_id, "cli-codex")
                    self.assertLessEqual(set(exported["roles"]), req_profiles.keys() | orch_profiles.keys())

                    legacy = dict(exported, roles={**exported["roles"], "synth": {"profile": "cli-codex"}})
                    legacy["roles"].pop("synthesizer", None)
                    _, legacy_bindings = llm_profiles.import_cli_config_data(legacy)
                    self.assertEqual(legacy_bindings["requirements"]["synthesizer"], "cli-codex")

                    probe_res = post_json(base + "/api/llm/test", {
                        "mode": "cli",
                        "cli_config": payload["profiles"][0]["cli_config"],
                    })
                    self.assertTrue(probe_res["ok"])
                    self.assertIn("已就绪", probe_res["reply"])

                    models_res = post_json(base + "/api/llm/models", {
                        "mode": "cli",
                        "cli_config": payload["profiles"][1]["cli_config"],
                    })
                    self.assertTrue(models_res["ok"])
                    self.assertIn("gpt-6.3-astra", models_res["models"])
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join()



