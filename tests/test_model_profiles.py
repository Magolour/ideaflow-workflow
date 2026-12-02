import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from test_api_gaps import running_server, get_json, post_json
from modules.visualization import server as viz
from plan_adapter import configure_models, role_config


class ModelProfilesTest(unittest.TestCase):
    def test_proxy_seed_mask_update_and_sync(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".llm_config.json"
            seed = Path(folder) / ".env"
            seed.write_text("AI_API_KEY=secret-123456789\nAI_MODEL=a\nAI_BASE_URL=https://example.com/v1")
            with patch.object(viz, "CONFIG_PATH", path), patch.object(viz, "SEED_PATH", seed), patch.object(viz, "SYNC", {}), patch.object(viz, "_http_json", return_value=(200, {})) as sync:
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

