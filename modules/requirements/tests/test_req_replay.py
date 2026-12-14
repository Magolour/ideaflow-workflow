"""Requirements playback preserves the lifecycle rather than final artifacts."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, Request

from ideaflow.server import make_server
from ideaflow.specflow import run


class RequirementReplayTest(unittest.TestCase):
    def test_mock_gate_and_confirmation_are_saved_and_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seen = []
            def answer(items):
                seen.extend(items)
                return {row["id"]: "两周内交付" for row in items}

            result = run("登记共享设备", confirm="test-reviewer", out_dir=root, discuss=True, discuss_rounds=1,
                         await_answers=True, answer_gate=answer)
            self.assertTrue(seen)
            self.assertTrue((result.out_dir / "replay/seq-000000.json").is_file())

            server = make_server("127.0.0.1", 0, root)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            opener = build_opener(ProxyHandler({}))

            def request(path, params=None, payload=None):
                if params:
                    path += "?" + urlencode(params)
                body = json.dumps(payload).encode("utf-8") if payload else None
                request = Request(f"http://127.0.0.1:{server.server_port}{path}", data=body,
                                  headers={"Content-Type": "application/json"})
                try:
                    with opener.open(request, timeout=5) as response:
                        return response.status, json.load(response)
                except HTTPError as error:
                    with error:
                        return error.code, json.load(error)

            confirmation = {"run_id": result.run_id, "actor": "test", "reason": "已核对规格"}
            self.assertEqual(request("/api/spec/confirm", payload=confirmation)[0], 200)
            self.assertEqual(request("/api/spec/confirm", payload=confirmation)[0], 200)
            path = "/api/req/replay"
            params = {"run_id": result.run_id}
            status, index = request(path, params)
            self.assertEqual(status, 200)
            actions = {r["action"]: r["seq"] for r in index["frames"]}
            self.assertEqual(index["frames"][0]["action"], "run_created")
            self.assertEqual(index["frames"][-1]["action"], "spec_confirmed")
            self.assertEqual(sum(row["action"] == "spec_confirmed" for row in index["frames"]), 1)
            self.assertEqual([row["seq"] for row in index["frames"]], list(range(index["total"])))
            self.assertTrue({"clarify_completed", "diverge_completed", "critique_completed",
                             "respond_completed", "questions_pending", "answers_submitted",
                             "snapshot_created", "draft_created", "review_completed",
                             "spec_generated", "spec_confirmed"} <= actions.keys())
            first = request(path, {**params, "seq": 0})[1]["state"]
            self.assertEqual(first["idea"], "登记共享设备")
            self.assertNotIn("spec", first)
            gate = request(path, {**params, "seq": actions["questions_pending"]})[1]["state"]
            self.assertTrue(gate["pending_questions"])
            self.assertEqual(gate["answered_questions"], [])
            answered = request(path, {**params, "seq": actions["answers_submitted"]})[1]["state"]
            self.assertEqual(answered["pending_questions"], [])
            self.assertTrue(answered["answered_questions"])
            self.assertEqual(request(path, {**params, "seq": index["total"]})[0], 400)
            (root / "old").mkdir()
            self.assertEqual(request(path, {"run_id": "old"})[1]["frames"], [])
            self.assertEqual(request(path, {"run_id": "old", "seq": 0})[0], 404)
